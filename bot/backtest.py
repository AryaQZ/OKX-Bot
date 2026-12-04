"""Backtest portofolio multi-koin 1H dengan logika identik dengan bot live."""
from __future__ import annotations

import copy
import logging

import numpy as np
import pandas as pd

from .config import DATA_DIR
from .dominance import DominanceFeed, dominance_features
from .exchange import MarketData
from .risk import Position, after_tp1, check_intrabar, on_candle_close, plan_entry
from .strategy import compute_signals

log = logging.getLogger(__name__)
WARMUP = 120


def load_data(cfg, symbols: list[str], days: int):
    md = MarketData()
    symbols = md.filter_symbols(symbols, cfg)   # buang saham tokenized dll
    log.info("Mengambil histori %d hari untuk %d koin + BTC ...", days, len(symbols))
    btc = md.ohlcv_history("BTC/USDT", days + 10)
    data = {}
    for s in symbols:
        try:
            df = md.ohlcv_history(s, days + 10)
            if len(df) > WARMUP + 50:
                data[s] = df
            else:
                log.warning("%s: data terlalu sedikit (%d bar), dilewati", s, len(df))
        except Exception as e:  # noqa: BLE001
            log.warning("%s gagal: %s", s, e)
    dom = DominanceFeed(cfg).history(n_bars=(days + 15) * 24)
    log.info("Dominance: %d bar (%s -> %s)", len(dom), dom.index[0] if len(dom) else "-",
             dom.index[-1] if len(dom) else "-")
    return btc, data, dom


def run_backtest(cfg, btc, data, dom, use_dominance: bool = True, verbose: bool = True):
    domf = dominance_features(dom, cfg) if (use_dominance and len(dom) > 60) else None
    sig = {s: compute_signals(df, btc, domf, cfg) for s, df in data.items()}
    timeline = sorted(set().union(*[d.index[WARMUP:] for d in sig.values()]))
    f = cfg.fees
    fee, slip = f.taker_pct / 100, f.slippage_pct / 100
    rk = cfg.risk

    cash = float(cfg.capital.max_usdt or 250)
    positions: dict[str, Position] = {}
    last_close: dict[str, float] = {}
    cooldown: dict[str, pd.Timestamp] = {}
    trades, equity_curve = [], []
    day, day_start_eq = None, cash

    def close_pos(p: Position, price: float, t, reason: str, qty: float | None = None):
        nonlocal cash
        q = p.qty if qty is None else qty
        fill = price * (1 - slip)
        proceeds = q * fill * (1 - fee)
        cash += proceeds
        p.proceeds += proceeds
        p.qty -= q
        if qty is None or p.qty <= 1e-12:
            pnl = p.proceeds - p.cost
            trades.append({
                "symbol": p.symbol, "entry_time": p.entry_time, "exit_time": str(t),
                "entry_price": p.entry_price, "exit_price": fill, "cost": p.cost,
                "pnl": pnl, "pnl_pct": pnl / p.cost * 100,
                "r_multiple": pnl / (p.initial_qty * p.r) if p.r else 0, "bars": p.bars_held,
                "reason": reason, "regime": p.regime, "entry_score": p.entry_score,
                "trigger": p.trigger})
            del positions[p.symbol]
            cooldown[p.symbol] = t + pd.Timedelta(hours=rk.cooldown_bars)

    for t in timeline:
        # ---------- kelola posisi terbuka ----------
        for sym in list(positions):
            d = sig[sym]
            if t not in d.index:
                continue
            row = d.loc[t]
            p = positions[sym]
            for act in check_intrabar(p, row["high"], row["low"], cfg):
                if act[0] == "sell_all":
                    close_pos(p, min(act[1], row["open"]), t, act[2])
                else:
                    _, price, frac, _ = act
                    close_pos(p, max(price, row["open"]), t, "tp1", qty=p.qty * frac)
                    after_tp1(p, cfg)
            if sym in positions:
                res = on_candle_close(p, row, cfg)
                if res:
                    close_pos(p, row["close"], t, res[1])

        # ---------- equity ----------
        for sym, d in sig.items():
            if t in d.index:
                last_close[sym] = d.at[t, "close"]
        equity = cash + sum(p.qty * last_close.get(s, p.entry_price) for s, p in positions.items())
        equity_curve.append((t, equity))
        if day != t.date():
            day, day_start_eq = t.date(), equity
        if equity < day_start_eq * (1 - rk.daily_loss_limit_pct / 100):
            continue

        # ---------- entry baru ----------
        if len(positions) >= rk.max_open_positions:
            continue
        cands = []
        for sym, d in sig.items():
            if sym in positions or t not in d.index or (sym in cooldown and t < cooldown[sym]):
                continue
            row = d.loc[t]
            if row["buy"]:
                cands.append((row["entry_score"], row["vol_ratio"], sym, row))
        cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
        for score, _, sym, row in cands:
            if len(positions) >= rk.max_open_positions:
                break
            price = row["close"] * (1 + slip)
            plan = plan_entry(price, row["atr"], equity, cash, cfg)
            if not plan:
                continue
            value, stop, r = plan
            qty = value / price * (1 - fee)
            cash -= value
            positions[sym] = Position(
                symbol=sym, entry_time=str(t), entry_price=price, qty=qty, initial_qty=qty,
                stop=stop, r=r, cost=value, entry_score=int(score), regime=row["regime"],
                trigger=row["trig_type"], highest_close=row["close"])

    # tutup posisi tersisa di harga terakhir
    for sym in list(positions):
        close_pos(positions[sym], last_close[sym], timeline[-1], "end_of_test")

    eq = pd.Series(dict(equity_curve)).sort_index()
    tr = pd.DataFrame(trades)
    stats = _stats(tr, eq, float(cfg.capital.max_usdt or 250), btc)
    if verbose:
        _print(stats, tr, use_dominance)
    return stats, tr, eq


def _stats(tr: pd.DataFrame, eq: pd.Series, start: float, btc: pd.DataFrame) -> dict:
    if tr.empty:
        return {"trades": 0, "return_pct": 0.0}
    wins, losses = tr[tr.pnl > 0], tr[tr.pnl <= 0]
    dd = (eq / eq.cummax() - 1).min() * 100
    btc_slice = btc["close"].loc[eq.index[0]:eq.index[-1]]
    return {
        "period": f"{eq.index[0]:%Y-%m-%d} -> {eq.index[-1]:%Y-%m-%d}",
        "trades": len(tr),
        "return_pct": (eq.iloc[-1] / start - 1) * 100,
        "final_equity": eq.iloc[-1],
        "win_rate": len(wins) / len(tr) * 100,
        "avg_win_pct": wins.pnl_pct.mean() if len(wins) else 0,
        "avg_loss_pct": losses.pnl_pct.mean() if len(losses) else 0,
        "profit_factor": wins.pnl.sum() / abs(losses.pnl.sum()) if len(losses) and losses.pnl.sum() else np.inf,
        "expectancy_R": tr.r_multiple.mean(),
        "max_drawdown_pct": dd,
        "avg_bars_held": tr.bars.mean(),
        "btc_buy_hold_pct": (btc_slice.iloc[-1] / btc_slice.iloc[0] - 1) * 100 if len(btc_slice) else np.nan,
    }


def _print(stats: dict, tr: pd.DataFrame, use_dom: bool):
    print("\n" + "=" * 64)
    print(f" BACKTEST  ({'DENGAN' if use_dom else 'TANPA'} filter dominance USDT.D/BTC.D)")
    print("=" * 64)
    for k, v in stats.items():
        print(f" {k:<18} {v:,.2f}" if isinstance(v, (int, float, np.floating)) else f" {k:<18} {v}")
    if not tr.empty:
        print("\n Exit reason:")
        g = tr.assign(reason=tr.reason.str.split("(").str[0]).groupby("reason")
        print(g.agg(n=("pnl", "size"), pnl=("pnl", "sum"), avg_pct=("pnl_pct", "mean")).round(2).to_string())
        print("\n Per regime saat entry:")
        print(tr.groupby("regime").agg(n=("pnl", "size"), win=("pnl", lambda x: (x > 0).mean() * 100),
                                       avg_pct=("pnl_pct", "mean")).round(2).to_string())
        print("\n Top / bottom koin:")
        by = tr.groupby("symbol").pnl.sum().sort_values()
        print(pd.concat([by.tail(5), by.head(5)]).drop_duplicates().round(2).to_string())


def save_results(tr: pd.DataFrame, eq: pd.Series, tag: str = ""):
    out = DATA_DIR / "backtest"
    out.mkdir(exist_ok=True)
    tr.to_csv(out / f"trades{tag}.csv", index=False)
    eq.rename("equity").to_csv(out / f"equity{tag}.csv")
    return out
