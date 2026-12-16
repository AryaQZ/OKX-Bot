"""Backtest portofolio Futures (OKX USDT-SWAP Long & Short, Isolated Margin).
Memakai logika identik dengan futures_live.py:
  - fee taker 0.05%/sisi, slippage 0.05%/sisi, funding 0.01%/8 jam
  - perbandingan Dominance ON vs OFF + breakdown Long vs Short & bulanan
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from .config import DATA_DIR
from .dominance import DominanceFeed, dominance_features
from .futures_exchange import FuturesMarketData
from .futures_risk import (
    FuturesPosition,
    after_futures_tp1,
    check_futures_intrabar,
    entry_fcfg_for,
    futures_unrealized_pnl,
    on_futures_candle_close,
    plan_futures_entry,
)
from .futures_strategy import BTC_SWAP, btc_long_route_on, compute_futures_signals, is_btc_symbol
from . import futures_drought as fd
from . import futures_daily as fdl

log = logging.getLogger(__name__)
WARMUP = 210   # butuh minimal 200 bar untuk EMA200


def load_futures_data(cfg, symbols: list[str], days: int):
    fcfg = cfg.futures
    md = FuturesMarketData()
    symbols = md.filter_symbols(symbols, cfg)
    log.info("Mengambil histori SWAP %d hari untuk %d koin + BTC ...", days, len(symbols))
    btc = md.ohlcv_history("BTC/USDT:USDT", days + 15)
    data = {}
    min_bars = int(days * 24 * 0.85)  # hanya koin yang punya histori memadai di periode backtest
    for s in symbols:
        try:
            df = md.ohlcv_history(s, days + 15)
            if len(df) >= max(WARMUP + 50, min_bars):
                data[s] = df
            else:
                log.info("%s: histori hanya %d bar (kurang dari %d), dilewati", s, len(df), min_bars)
        except Exception as e:  # noqa: BLE001
            log.warning("%s gagal: %s", s, e)
    dom = DominanceFeed(cfg).history(n_bars=(days + 20) * 24)
    log.info("Dominance: %d bar (%s -> %s)", len(dom), dom.index[0] if len(dom) else "-",
             dom.index[-1] if len(dom) else "-")
    return btc, data, dom


def run_futures_backtest(cfg, btc, data, dom, use_dominance: bool = True, verbose: bool = True,
                         daily_prehist: dict | None = None):
    """daily_prehist: {simbol: candle harian lama} untuk pemanasan indikator long harian (opsional)."""
    fcfg = cfg.futures
    domf = dominance_features(dom, cfg) if (use_dominance and len(dom) > 60) else None
    dcfg = fdl.daily_cfg(fcfg)        # long harian (None = mati)
    if (btc_long_route_on(fcfg) or dcfg) and BTC_SWAP not in data and btc is not None and len(btc):
        data = {**data, BTC_SWAP: btc}   # rute long BTC / long harian: BTC ikut diperdagangkan (sama dgn bot live)
    sig = {s: compute_futures_signals(df, btc, domf, fcfg, symbol=s) for s, df in data.items()}
    # Slot "hari sepi": sinyal hampir-lolos per tier (aturan sama, syarat dilonggarkan)
    dc = fd.drought_cfg(fcfg)
    nm_sig = ([{s: compute_futures_signals(df, btc, domf, fd.relaxed_fcfg(fcfg, ov), symbol=s)
                for s, df in data.items()}
               for _, ov in fd.TIERS] if dc else [])
    # Long harian: sinyal per candle harian UTC, diberi label candle 1H terakhir hari itu (23:00 UTC) ->
    # saat candle itu tutup, candle harian juga tutup (bot live: scan 00:00 UTC = 07:00 WIB).
    dsig = {}
    if dcfg:
        pre = daily_prehist or {}
        btc_d = fdl.to_daily(btc, pre.get(BTC_SWAP))
        for s_, df_ in data.items():
            x = fdl.daily_signals(fdl.to_daily(df_, pre.get(s_)), btc_d, dcfg)
            x.index = x.index + pd.Timedelta(hours=23)
            dsig[s_] = x
    dpar = fdl.daily_params(fcfg)
    last_entry_wib = None
    timeline = sorted(set().union(*[d.index[WARMUP:] for d in sig.values()]))

    f = fcfg.fees
    fee = float(f.taker_pct) / 100.0
    slip = float(f.slippage_pct) / 100.0
    funding_bar = float(f.get("funding_8h_pct", 0.01)) / 100.0 / 8.0
    rk = fcfg.risk

    start_eq = float(fcfg.capital.max_usdt or 325.0)
    cash = start_eq
    positions: dict[str, FuturesPosition] = {}
    last_close: dict[str, float] = {}
    cooldown: dict[str, pd.Timestamp] = {}
    trades, equity_curve = [], []
    day, day_start_eq = None, cash

    def close_pos(p: FuturesPosition, price: float, t, reason: str, frac: float = 1.0):
        nonlocal cash
        c_close = p.contracts if frac >= 0.999 else p.contracts * frac
        q_close = c_close * p.ct_val
        fill = price * (1.0 - slip) if p.side == "long" else price * (1.0 + slip)
        gross = (fill - p.entry_price) * q_close if p.side == "long" else (p.entry_price - fill) * q_close
        exit_fee = q_close * fill * fee
        net = gross - exit_fee
        m_rel = p.margin * (c_close / p.contracts) if p.contracts > 0 else p.margin
        cash += m_rel + net
        p.margin -= m_rel
        p.realized_pnl += net
        p.fees_paid += exit_fee
        p.contracts -= c_close
        if frac >= 0.999 or p.contracts <= 1e-12:
            pnl = p.realized_pnl
            trades.append({
                "symbol": p.symbol, "side": p.side, "entry_time": p.entry_time, "exit_time": str(t),
                "entry_price": p.entry_price, "exit_price": fill, "qty": p.initial_qty,
                "cost": p.initial_margin, "proceeds": p.initial_margin + pnl,
                "pnl": pnl, "pnl_pct": pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0,
                "r_multiple": pnl / (p.initial_qty * p.r) if p.r else 0.0,
                "bars": p.bars_held, "reason": reason, "regime": p.regime,
                "entry_score": p.entry_score, "trigger": p.trigger,
                "leverage": p.leverage, "fees": p.fees_paid,
                "kind": fd.NEAR if fd.is_near(p) else (fdl.DAILY if fdl.is_daily(p) else "strict"),
            })
            del positions[p.symbol]
            cooldown[p.symbol] = t + pd.Timedelta(hours=int(rk.cooldown_bars))

    for t in timeline:
        # ---- kelola posisi terbuka ----
        for sym in list(positions):
            d = sig[sym]
            if t not in d.index:
                continue
            row = d.loc[t]
            p = positions[sym]
            # biaya funding tiap jam
            fund = p.qty * float(row["close"]) * funding_bar
            cash -= fund
            p.realized_pnl -= fund
            p.fees_paid += fund

            for act in check_futures_intrabar(p, float(row["high"]), float(row["low"]), fcfg):
                if sym not in positions:
                    break
                if act[0] == "close_all":
                    px = min(act[1], float(row["open"])) if p.side == "long" else max(act[1], float(row["open"]))
                    if act[2] == "tp2":
                        px = max(act[1], float(row["open"])) if p.side == "long" else min(act[1], float(row["open"]))
                    close_pos(p, px, t, act[2], 1.0)
                else:
                    _, price, frac, _ = act
                    px = max(price, float(row["open"])) if p.side == "long" else min(price, float(row["open"]))
                    close_pos(p, px, t, "tp1", frac)
                    if sym in positions:
                        after_futures_tp1(p, fcfg)

            if sym in positions:
                res = on_futures_candle_close(p, row, fcfg)
                if res:
                    close_pos(p, float(row["close"]), t, res[1], 1.0)
            if sym in positions and fdl.is_daily(p) and sym in dsig and t in dsig[sym].index:
                dr = dsig[sym].loc[t]         # candle harian baru tutup -> SL long harian ikut naik
                fdl.on_daily_close(p, float(dr["close"]), float(dr["atr"]), dpar)

        # ---- hitung equity ----
        for sym, d in sig.items():
            if t in d.index:
                last_close[sym] = float(d.at[t, "close"])
        equity = cash + sum(
            p.margin + futures_unrealized_pnl(p, last_close.get(s, p.entry_price))
            for s, p in positions.items()
        )
        equity_curve.append((t, equity))
        if day != t.date():
            day, day_start_eq = t.date(), equity
        if equity < day_start_eq * (1.0 - float(rk.daily_loss_limit_pct) / 100.0):
            continue

        # ---- entry baru ----
        mp = int(rk.max_open_positions)
        drought = fd.in_drought(t, last_entry_wib, dc)
        n_near = sum(1 for p in positions.values() if fd.is_near(p))
        n_daily = sum(1 for p in positions.values() if fdl.is_daily(p))
        # slot sinyal 1H (max_open_positions), slot hari sepi dan slot long harian dihitung terpisah
        strict_full = len(positions) - n_near - n_daily >= mp and not (drought and n_near < dc["slots"])
        daily_due = bool(dcfg) and t.hour == 23 and n_daily < dcfg["max_positions"]
        if strict_full and not daily_due:
            continue
        cands = []
        for sym, d in sig.items():
            if strict_full:
                break
            if sym in positions or t not in d.index or (sym in cooldown and t < cooldown[sym]):
                continue
            row = d.loc[t]
            if row["long_sig"]:
                cands.append((int(row["long_score"]), float(row["vol_ratio"]), "long", sym, row, False))
            elif row["short_sig"]:
                cands.append((int(row["short_score"]), float(row["vol_ratio"]), "short", sym, row, False))
            elif drought and not is_btc_symbol(sym):
                nc = fd.near_candidate([ns[sym].loc[t] if t in ns[sym].index else None for ns in nm_sig], t, dc)
                if nc:
                    cands.append((nc[0], nc[1], nc[2], sym, nc[3], True))
        cands.sort(key=lambda x: (x[0], x[1]), reverse=True)

        for score, _, side, sym, row, near in cands:
            n_near = sum(1 for p in positions.values() if fd.is_near(p))
            n_daily = sum(1 for p in positions.values() if fdl.is_daily(p))
            if (near and n_near >= dc["slots"]) or (not near and len(positions) - n_near - n_daily >= mp):
                continue
            entry = float(row["close"]) * (1.0 + slip if side == "long" else 1.0 - slip)
            plan = plan_futures_entry(side, entry, float(row["atr"]), equity, cash, entry_fcfg_for(row, fcfg, side))
            if plan and near:
                plan = fd.scale_plan(plan, dc, fcfg)
            if not plan:
                continue
            entry_fee = plan["notional"] * fee
            if cash < plan["margin"] + entry_fee:
                continue
            cash -= (plan["margin"] + entry_fee)
            qty = plan["notional"] / entry
            positions[sym] = FuturesPosition(
                symbol=sym, side=side, entry_time=str(t), entry_price=entry,
                contracts=qty, initial_contracts=qty, ct_val=1.0,
                leverage=plan["leverage"], margin=plan["margin"], initial_margin=plan["margin"],
                notional=plan["notional"], stop=plan["stop"], r=plan["r"],
                tp1=plan["tp1"], tp2=plan["tp2"], extreme_close=float(row["close"]),
                realized_pnl=-entry_fee, fees_paid=entry_fee,
                entry_score=score, regime=str(row["regime"]), trigger=str(row["trigger"]),
            )
            if near:
                positions[sym].notes = [fd.NEAR]
                positions[sym].trigger = "near:" + str(row["trigger"])
            last_entry_wib = str(fd.wib_date(t))

        # ---- entry long harian (sekali sehari saat candle harian tutup; slot terpisah) ----
        if daily_due:
            drows = {sym: x.loc[t] for sym, x in dsig.items()
                     if sym not in positions and t in x.index and t in sig[sym].index
                     and not (sym in cooldown and t < cooldown[sym])}
            for score, sym, dr, dside in fdl.rank_candidates(drows, with_side=True):
                if sum(1 for p in positions.values() if fdl.is_daily(p)) >= dcfg["max_positions"]:
                    break
                if sym in positions:
                    continue
                row = sig[sym].loc[t]
                entry = float(row["close"]) * (1.0 + slip if dside == "long" else 1.0 - slip)
                plan = fdl.plan_daily_entry(entry, float(dr["atr"]), equity, cash, fcfg, dcfg, side=dside)
                if not plan:
                    continue
                entry_fee = plan["notional"] * fee
                if cash < plan["margin"] + entry_fee:
                    continue
                cash -= (plan["margin"] + entry_fee)
                qty = plan["notional"] / entry
                p = FuturesPosition(
                    symbol=sym, side=dside, entry_time=str(t), entry_price=entry,
                    contracts=qty, initial_contracts=qty, ct_val=1.0,
                    leverage=plan["leverage"], margin=plan["margin"], initial_margin=plan["margin"],
                    notional=plan["notional"], stop=plan["stop"], r=plan["r"],
                    tp1=0.0, tp2=None, extreme_close=float(row["close"]),
                    realized_pnl=-entry_fee, fees_paid=entry_fee,
                    entry_score=int(round(score)), regime=str(row["regime"]),
                    trigger=fdl.TRIGGER if dside == "long" else fdl.TRIGGER_SHORT,
                )
                fdl.mark_daily(p)
                positions[sym] = p

    for sym in list(positions):
        close_pos(positions[sym], last_close[sym], timeline[-1], "end_of_test", 1.0)

    eq = pd.Series(dict(equity_curve)).sort_index()
    tr = pd.DataFrame(trades)
    stats = _stats(tr, eq, start_eq, btc)
    if verbose:
        _print(stats, tr, use_dominance)
    return stats, tr, eq


def _stats(tr: pd.DataFrame, eq: pd.Series, start: float, btc: pd.DataFrame) -> dict:
    if tr.empty:
        return {"trades": 0, "return_pct": 0.0}
    wins, losses = tr[tr.pnl > 0], tr[tr.pnl <= 0]
    dd = (eq / eq.cummax() - 1).min() * 100.0
    btc_slice = btc["close"].loc[eq.index[0]:eq.index[-1]]
    longs, shorts = tr[tr.side == "long"], tr[tr.side == "short"]
    return {
        "period": f"{eq.index[0]:%Y-%m-%d} -> {eq.index[-1]:%Y-%m-%d}",
        "trades": len(tr),
        "long_trades": len(longs),
        "short_trades": len(shorts),
        "return_pct": (eq.iloc[-1] / start - 1) * 100.0,
        "final_equity": eq.iloc[-1],
        "win_rate": len(wins) / len(tr) * 100.0,
        "long_win_rate": (longs.pnl > 0).mean() * 100.0 if len(longs) else 0.0,
        "short_win_rate": (shorts.pnl > 0).mean() * 100.0 if len(shorts) else 0.0,
        "long_pnl": longs.pnl.sum(),
        "short_pnl": shorts.pnl.sum(),
        "profit_factor": wins.pnl.sum() / abs(losses.pnl.sum()) if len(losses) and losses.pnl.sum() else np.inf,
        "expectancy_R": tr.r_multiple.mean(),
        "max_drawdown_pct": dd,
        "avg_bars_held": tr.bars.mean(),
        "btc_buy_hold_pct": (btc_slice.iloc[-1] / btc_slice.iloc[0] - 1) * 100.0 if len(btc_slice) else np.nan,
    }


def _print(stats: dict, tr: pd.DataFrame, use_dom: bool):
    print("\n" + "=" * 68)
    print(f" FUTURES BACKTEST  ({'DENGAN' if use_dom else 'TANPA'} filter dominance USDT.D/BTC.D)")
    print("=" * 68)
    for k, v in stats.items():
        print(f" {k:<18} {v:,.2f}" if isinstance(v, (int, float, np.floating)) else f" {k:<18} {v}")
    if not tr.empty:
        print("\n Per bulan:")
        m = tr.assign(month=pd.to_datetime(tr["exit_time"]).dt.strftime("%Y-%m")).groupby("month")
        print(m.agg(
            n=("pnl", "size"),
            L=("side", lambda x: (x == "long").sum()),
            S=("side", lambda x: (x == "short").sum()),
            win_pct=("pnl", lambda x: (x > 0).mean() * 100),
            pnl=("pnl", "sum"),
        ).round(2).to_string())
        print("\n Exit reason:")
        g = tr.groupby("reason")
        print(g.agg(n=("pnl", "size"), pnl=("pnl", "sum"), avg_R=("r_multiple", "mean")).round(2).to_string())


def save_futures_results(tr: pd.DataFrame, eq: pd.Series, tag: str = ""):
    out = DATA_DIR / "backtest"
    out.mkdir(exist_ok=True)
    tr.to_csv(out / f"futures_trades{tag}.csv", index=False)
    eq.rename("equity").to_csv(out / f"futures_equity{tag}.csv")
    return out
