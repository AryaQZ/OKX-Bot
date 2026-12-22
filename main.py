"""OKX Spot Altcoin Momentum Bot - LIVE (uang asli)

  python main.py scan                       # analisa sekali: rezim dominance + skor semua koin
  python main.py backtest --days 180        # backtest (dengan & tanpa filter dominance)
  python main.py run                        # bot 24/7: scan + order + monitor + dashboard
  python main.py dashboard                  # dashboard saja (baca state, tanpa trading)
  python main.py check [--roundtrip]        # cek kesiapan akun OKX (WAJIB sebelum run)
  python main.py status                     # posisi terbuka & riwayat trade
"""
from __future__ import annotations

import argparse
import sys

import pandas as pd

from bot.config import futures_store_name, load_config, okx_demo, okx_mode_label, setup_logging

pd.set_option("display.width", 200)
pd.set_option("display.max_columns", 20)


def cmd_scan(cfg, args):
    from bot.dominance import DominanceFeed, dominance_features
    from bot.exchange import MarketData
    from bot.strategy import compute_signals

    md = MarketData()
    dom = DominanceFeed(cfg).history(400)
    domf = dominance_features(dom, cfg)
    d = domf.iloc[-1]
    print(f"\nDOMINANCE @ {domf.index[-1]:%Y-%m-%d %H:%M} UTC")
    print(f"  USDT.D {d.usdt_d:.3f}%  trend {d.usdt_trend:+d}  RSI {d.usdt_rsi:.0f}")
    print(f"  BTC.D  {d.btc_d:.2f}%  trend {d.btc_trend:+d}")
    print(f"  REGIME {d.regime}  | entry adj {d.dom_entry:+d} | peak adj {d.dom_peak:+d}"
          f"{'  | ENTRY DIBLOK' if d.dom_block else ''}")
    print("  last 12 jam regime:", " ".join(domf.regime.tail(12).str[:6]))

    btc = md.ohlcv("BTC/USDT", "1h", cfg.candles)
    syms = md.filter_symbols(args.symbols, cfg) if args.symbols else md.universe(cfg)
    rows = {}
    for s in syms:
        try:
            rows[s] = compute_signals(md.ohlcv(s, "1h", cfg.candles), btc, domf, cfg).iloc[-1]
        except Exception as e:  # noqa: BLE001
            print(f"  {s}: {e}")
    t = pd.DataFrame(rows).T
    cols = ["close", "entry_score", "buy", "trig_type", "rsi", "vol_ratio", "adx", "trend_4h",
            "rs_up", "peak_score", "peak_flags"]
    t = t[cols].sort_values("entry_score", ascending=False)
    for c in ("rsi", "vol_ratio", "adx"):
        t[c] = t[c].astype(float).round(1)
    print(f"\nSKOR ENTRY (min {cfg.strategy.entry_score_min}) - candle tutup terakhir\n")
    print(t.to_string())


def cmd_backtest(cfg, args):
    from bot.backtest import load_data, run_backtest, save_results
    from bot.exchange import MarketData

    syms = args.symbols
    if not syms:
        syms = MarketData().universe(cfg)
        print(f"Universe saat ini ({len(syms)}): {', '.join(syms)}")
        print("Catatan: memakai koin top-volume HARI INI -> ada survivorship bias.\n")
    btc, data, dom = load_data(cfg, syms, args.days)
    stats, tr, eq = run_backtest(cfg, btc, data, dom, use_dominance=True)
    out = save_results(tr, eq, "_dom")
    if not args.no_compare:
        s2, tr2, eq2 = run_backtest(cfg, btc, data, dom, use_dominance=False)
        save_results(tr2, eq2, "_nodom")
        print("\n" + "=" * 64)
        print(" PERBANDINGAN  dominance ON vs OFF")
        print("=" * 64)
        cmp = pd.DataFrame({"dominance_ON": stats, "dominance_OFF": s2})
        print(cmp.to_string())
    print(f"\nDetail trade & equity tersimpan di {out}")


def cmd_run(cfg, args):
    from bot.live import Bot
    if cfg.mode == "live" and not args.yes:
        ans = input("MODE LIVE = UANG ASLI. Ketik 'LIVE' untuk lanjut: ")
        if ans.strip() != "LIVE":
            sys.exit("Dibatalkan.")
    bot = Bot(cfg)
    if cfg.get("dashboard", {}).get("enabled", True):
        from bot.dashboard import start_dashboard
        try:
            start_dashboard(cfg, background=True)
        except OSError as e:
            print(f"Dashboard gagal start (port dipakai?): {e}")
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\nBot dihentikan. Posisi terbuka tetap tersimpan & akan dilanjutkan saat start lagi.")


def cmd_check(cfg, args):
    from bot.check import run_check
    run_check(cfg, roundtrip=args.roundtrip)


def cmd_dashboard(cfg, args):
    from bot.dashboard import start_dashboard
    start_dashboard(cfg, background=False)


def cmd_status(cfg, args):
    from bot.state import Store
    st = Store(cfg.mode)
    pos = st.positions()
    print(f"\nMODE {cfg.mode.upper()} | posisi terbuka: {len(pos)}")
    for p in pos.values():
        print(f"  {p.symbol:<12} entry {p.entry_price:.6g} qty {p.qty:.6g} stop {p.stop:.6g} "
              f"TP1 {'done' if p.tp1_done else '-'} bars {p.bars_held} {'TIGHT' if p.tight else ''}")
    tr = st.trades(args.n)
    if tr:
        df = pd.DataFrame(tr)[["symbol", "entry_time", "exit_time", "pnl", "pnl_pct", "r_multiple",
                               "reason", "regime"]]
        print(f"\n{len(df)} trade terakhir | total PnL {df.pnl.sum():+.2f} | "
              f"win rate {(df.pnl > 0).mean() * 100:.0f}%")
        print(df.round(3).to_string(index=False))


# =====================================================================
#  Perintah FUTURES (OKX USDT Perpetual SWAP - terpisah dari Spot)
# =====================================================================
_LOCK_HANDLES: list = []


LOCK_HELD_EXIT = 75


def _single_instance_lock(name: str) -> None:
    """Cegah 2 proses bot yang sama berjalan bersamaan (berbagi DB state & akun = order ganda)."""
    from bot.config import DATA_DIR
    DATA_DIR.mkdir(exist_ok=True)
    fh = open(DATA_DIR / f"{name}.lock", "a+")
    try:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:   # Windows
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print(f"Bot {name} SUDAH berjalan di proses lain (lock {fh.name}). "
              f"Hentikan proses itu dulu (cek: ps aux | grep main.py).", file=sys.stderr)
        sys.exit(LOCK_HELD_EXIT)   # kode khusus: systemd TIDAK restart berulang (RestartPreventExitStatus)
    _LOCK_HANDLES.append(fh)   # file harus tetap terbuka selama proses hidup


def cmd_futures_check(cfg, args):
    from bot.futures_check import run_futures_check
    run_futures_check(cfg, roundtrip=args.roundtrip)


def cmd_futures_scan(cfg, args):
    from bot.dominance import DominanceFeed, dominance_features
    from bot.futures_exchange import FuturesMarketData
    from bot.futures_strategy import (BTC_SWAP, btc_long_route_on, compute_futures_signals, explain_futures,
                                      long_routes_on)

    fcfg = cfg.futures
    md = FuturesMarketData()
    dom = DominanceFeed(cfg).history(400)
    domf = dominance_features(dom, cfg)
    d = domf.iloc[-1]
    print(f"\nDOMINANCE @ {domf.index[-1]:%Y-%m-%d %H:%M} UTC")
    print(f"  USDT.D {d.usdt_d:.3f}%  trend {d.usdt_trend:+d}  RSI {d.usdt_rsi:.0f}")
    print(f"  BTC.D  {d.btc_d:.2f}%  trend {d.btc_trend:+d}")
    sc = int(d.regime_score)
    st = fcfg.strategy
    if long_routes_on(fcfg) and not bool(d.dom_block) and d.regime in (st.get("long_btc_regimes") or []):
        mode_hint = "MODE LONG BTC (BTC-led)"
    elif long_routes_on(fcfg) and not bool(d.dom_block) and d.regime in (st.get("long_alt_regimes") or []):
        mode_hint = "MODE LONG ALT (Altseason)"
    elif long_routes_on(fcfg):
        mode_hint = ("MODE SHORT (Risk-Off)" if sc <= int(st.short_max_regime_score) or bool(d.dom_block)
                     else "TUNGGU (long hanya BTC_LED/ALTSEASON)")
    else:
        mode_hint = ("MODE LONG (Risk-On)" if sc >= int(fcfg.strategy.long_min_regime_score) and not bool(d.dom_block)
                 else "MODE SHORT (Risk-Off)" if sc <= int(fcfg.strategy.short_max_regime_score) or bool(d.dom_block)
                     else "NETRAL (tunggu arah)")
    print(f"  REGIME {d.regime} ({sc:+d})  ->  {mode_hint}")

    btc = md.ohlcv(BTC_SWAP, "1h", max(600, cfg.candles))   # = bot live (EMA200 & support 480 candle)
    syms = md.filter_symbols(args.symbols, cfg) if args.symbols else md.universe(cfg)
    if btc_long_route_on(fcfg) and not args.symbols:
        syms = [BTC_SWAP] + [x for x in syms if x != BTC_SWAP]   # rute long BTC: BTC ikut dipindai
    rows = {}
    for s in syms:
        try:
            df = btc if s == BTC_SWAP else md.ohlcv(s, "1h", max(600, cfg.candles))
            if len(df) < 210:
                continue
            r = compute_futures_signals(df, btc, domf, fcfg, symbol=s).iloc[-1]
            rows[s] = {
                "close": float(r["close"]),
                "side": str(r["signal_side"]) or "-",
                "score": int(r["signal_score"]),
                "rsi": round(float(r["rsi"]), 1),
                "vol": round(float(r["vol_ratio"]), 1),
                "4h": "UP" if bool(r["trend_4h_up"]) else "DN",
                "ema200": ">" if float(r["close"]) > float(r["ema200"]) else "<",
                "status": explain_futures(r, fcfg),
            }
        except Exception as e:  # noqa: BLE001
            print(f"  {s}: {e}")
    t = pd.DataFrame(rows).T.sort_values(["side", "score"], ascending=[False, False])
    print(f"\nFUTURES SCAN ({len(t)} SWAP aktif) — candle tutup terakhir\n")
    print(t.to_string())


def cmd_futures_backtest(cfg, args):
    from bot.futures_backtest import load_futures_data, run_futures_backtest, save_futures_results
    from bot.futures_exchange import FuturesMarketData

    syms = args.symbols
    if not syms:
        syms = FuturesMarketData().universe(cfg)
        print(f"Universe SWAP ({len(syms)}): {', '.join(s.split('/')[0] for s in syms)}")
    btc, data, dom = load_futures_data(cfg, syms, args.days)
    stats, tr, eq = run_futures_backtest(cfg, btc, data, dom, use_dominance=True)
    out = save_futures_results(tr, eq, "_dom")
    if not args.no_compare:
        s2, tr2, eq2 = run_futures_backtest(cfg, btc, data, dom, use_dominance=False)
        save_futures_results(tr2, eq2, "_nodom")
        print("\n" + "=" * 68)
        print(" PERBANDINGAN FUTURES  dominance ON vs OFF")
        print("=" * 68)
        cmp = pd.DataFrame({"dominance_ON": stats, "dominance_OFF": s2})
        print(cmp.to_string())
    print(f"\nDetail trade & equity Futures tersimpan di {out}")


def cmd_futures_run(cfg, args):
    from bot.grid_strategy import grid_enabled, grid_params
    if grid_enabled(cfg):
        return _run_grid(cfg, args, grid_params(cfg))
    from bot.futures_live import FuturesBot
    if not args.yes:
        ans = input(f"MODE FUTURES {okx_mode_label(cfg)} (ISOLATED {cfg.futures.risk.leverage}x) = "
                    f"{'UANG VIRTUAL (OKX Demo)' if okx_demo(cfg) else 'UANG ASLI'}. "
                    "Ketik 'FUTURES' untuk lanjut: ")
        if ans.strip() != "FUTURES":
            sys.exit("Dibatalkan.")
    _single_instance_lock("futures")
    bot = FuturesBot(cfg)
    if cfg.futures.get("dashboard", {}).get("enabled", True):
        from bot.dashboard import start_dashboard
        try:
            start_dashboard(cfg, background=True, futures=True)
        except OSError as e:
            print(f"Dashboard Futures gagal start (port dipakai?): {e}")
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\nBot Futures dihentikan. Posisi & server SL di OKX tetap aktif.")


def _run_grid(cfg, args, gp):
    from bot.grid_bot import GridBot
    if not args.yes:
        ans = input(f"MODE GRID FUTURES {okx_mode_label(cfg)} ({gp['leverage']}x) = "
                    f"{'UANG VIRTUAL (OKX Demo)' if okx_demo(cfg) else 'UANG ASLI'}. Ketik 'GRID' untuk lanjut: ")
        if ans.strip() != "GRID":
            sys.exit("Dibatalkan.")
    _single_instance_lock("futures")      # lock yang sama: bot futures tren & grid tidak boleh jalan bersamaan
    bot = GridBot(cfg)
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\nGrid Bot dihentikan. Grid & stop-loss tetap jalan di server OKX.")


def cmd_grid_check(cfg, args):
    """Cek koneksi & rencana grid saat ini TANPA membuka/menutup apa pun."""
    import math
    from bot import grid_strategy as gs
    from bot.grid_bot import GridApi
    from bot.futures_exchange import FuturesMarketData, OkxFuturesBroker
    from bot.dominance import DominanceFeed, dominance_features
    gp = gs.grid_params(cfg)
    print(f"\nPEMERIKSAAN GRID FUTURES · mode {okx_mode_label(cfg)} · {gp['leverage']}x · "
          f"grid.enabled={gp['enabled']} · koin {', '.join(gp['coins'])}\n")
    b = OkxFuturesBroker(cfg, require_futures_acct=True)
    api = GridApi(b.ex)
    pend = api.pending()
    print(f" [OK] API grid OKX terjangkau · contract grid aktif di akun: {len(pend)}")
    for d in pend:
        print(f"      - {d.get('instId')} {d.get('direction')} algoId {d.get('algoId')} PnL {d.get('totalPnl')}")
    data = b.ex.private_get_account_balance({"ccy": cfg.quote})["data"]
    free = next((float(x.get("availBal") or 0) for x in (data[0].get("details", []) if data else [])
                 if x.get("ccy") == cfg.quote), 0.0)
    print(f" [OK] saldo {cfg.quote} bebas: {free:,.2f}")
    md = FuturesMarketData()
    dom = DominanceFeed(cfg).history(n_bars=400)
    f = dominance_features(dom, cfg).iloc[-1]
    score = float(f["regime_score"])
    print(f" [OK] dominance: {f['regime']} (skor {score:+.0f}) · data terakhir {dom.index[-1]:%d %b %H:%M} UTC")
    btc = md.ohlcv_history(gs.swap_symbol("BTC", cfg.quote), int(gp["history_days"]))
    bs = gs.btc_sma(btc, gp)
    bc, bv = float(btc["close"].iloc[-1]), float(bs.iloc[-1])
    print(f" [OK] BTC {bc:,.1f} vs rata-rata 100 hari {bv:,.1f} ({len(btc)} candle 1H)\n")
    n_coins = min(len(gp["coins"]), int(gp.get("max_active_grids") or len(gp["coins"])))
    if n_coins < len(gp["coins"]):
        print(f" SCANNER: maks {n_coins} grid aktif · prioritas {' → '.join(gp['coins'])}\n")
    for coin in gp["coins"]:
        sym = gs.swap_symbol(coin, cfg.quote)
        if sym not in b.ex.markets:
            print(f" {coin:<4} TIDAK tersedia di akun ini")
            continue
        df = btc if coin == "BTC" else md.ohlcv_history(sym, int(gp["history_days"]))
        ind = gs.indicators(df, gp).iloc[-1].to_dict()
        st = gs.evaluate(ind, bc, bv, score, gp)
        lo, hi, n = gs.plan_range(float(ind["close"]), float(ind["atrp"]), gp)
        inst = b.ex.market(sym)["id"]
        lo_s, hi_s = b.ex.price_to_precision(sym, lo), b.ex.price_to_precision(sym, hi)
        mx = api.max_grid_qty(inst, lo_s, hi_s, int(gp.get("okx_lever") or gp["leverage"]))
        sz = math.floor(free * float(gp["equity_use_pct"]) / 100 / n_coins * 100) / 100
        side = "short" if st.get("gate_short") and not st.get("gate_long") else "long"
        try:
            need = api.min_investment(inst, side, lo_s, hi_s, min(n, mx or n), int(gp.get("okx_lever") or gp["leverage"]))
        except Exception as e:  # noqa: BLE001
            need = None
            print(f"      (modal minimum OKX belum bisa dicek: {str(e)[:120]})")
        print(f" {coin:<4} {st['why']}\n      rencana: range {lo_s}–{hi_s} · {min(n, mx or n)} grid (maks OKX {mx}) · "
              f"modal ~{sz:,.2f} {cfg.quote}" + (f" · minimum OKX {need:,.2f}" if need else ""))
    print("\nTidak ada order yang dibuat. Bot membuka grid hanya di candle 1H berikutnya jika ada SINYAL.")


def cmd_grid_status(cfg, args):
    from bot.config import grid_store_name
    from bot.state import Store
    st = Store(grid_store_name(cfg))
    grids = st.get("grids", {}) or {}
    print(f"\nGRID FUTURES {okx_mode_label(cfg)} | grid aktif: {len(grids)}")
    for c, g in grids.items():
        d = g.get("last") or {}
        print(f"  {c:<4} {g['side'].upper():<5} {g['lo']:.6g}–{g['hi']:.6g} {g['n']} grid modal {g['sz']:.2f} "
              f"PnL {float(d.get('totalPnl') or 0):+.2f} (grid {float(d.get('gridProfit') or 0):+.2f} / "
              f"mengambang {float(d.get('floatProfit') or 0):+.2f}) TP {d.get('arbitrageNum', 0)}x state {g.get('state')}")
    tr = st.trades(args.n)
    if tr:
        df = pd.DataFrame(tr)[["symbol", "side", "entry_time", "exit_time", "cost", "pnl", "pnl_pct", "bars",
                               "entry_score", "reason"]].rename(columns={"cost": "modal", "bars": "jam",
                                                                          "entry_score": "TP"})
        print(f"\n{len(df)} grid selesai | total PnL {df.pnl.sum():+.2f} | untung {(df.pnl > 0).mean() * 100:.0f}%")
        print(df.round(3).to_string(index=False))


def cmd_futures_dashboard(cfg, args):
    from bot.dashboard import start_dashboard
    start_dashboard(cfg, background=False, futures=True)


def cmd_futures_status(cfg, args):
    from bot.futures_risk import FuturesPosition
    from bot.state import Store
    st = Store(futures_store_name(cfg), pos_cls=FuturesPosition)
    pos = st.positions()
    print(f"\nMODE FUTURES {okx_mode_label(cfg)} (ISOLATED {cfg.futures.risk.leverage}x) | posisi terbuka: {len(pos)}")
    for p in pos.values():
        print(f"  {p.side.upper():<5} {p.symbol:<16} entry {p.entry_price:.6g} margin {p.margin:.2f} "
              f"stop {p.stop:.6g} SL_OKX={'Y' if p.sl_algo_id else 'N'} TP1={'done' if p.tp1_done else '-'}")
    tr = st.trades(args.n)
    if tr:
        df = pd.DataFrame(tr)[["symbol", "side", "entry_time", "exit_time", "pnl", "pnl_pct",
                               "r_multiple", "reason", "regime"]]
        print(f"\n{len(df)} trade terakhir | total PnL {df.pnl.sum():+.2f} | "
              f"win rate {(df.pnl > 0).mean() * 100:.0f}%")
        print(df.round(3).to_string(index=False))


def main():
    ap = argparse.ArgumentParser(description="OKX Spot & Futures Altcoin Momentum Bot")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan"); s.add_argument("--symbols", nargs="*")
    b = sub.add_parser("backtest")
    b.add_argument("--days", type=int, default=180)
    b.add_argument("--symbols", nargs="*")
    b.add_argument("--no-compare", action="store_true")
    r = sub.add_parser("run"); r.add_argument("--yes", action="store_true")
    st = sub.add_parser("status"); st.add_argument("-n", type=int, default=30)
    sub.add_parser("dashboard")
    ck = sub.add_parser("check"); ck.add_argument("--roundtrip", action="store_true")

    # Subcommands Futures
    fck = sub.add_parser("futures-check"); fck.add_argument("--roundtrip", action="store_true")
    fs = sub.add_parser("futures-scan"); fs.add_argument("--symbols", nargs="*")
    fb = sub.add_parser("futures-backtest")
    fb.add_argument("--days", type=int, default=180)
    fb.add_argument("--symbols", nargs="*")
    fb.add_argument("--no-compare", action="store_true")
    fr = sub.add_parser("futures-run"); fr.add_argument("--yes", action="store_true")
    fst = sub.add_parser("futures-status"); fst.add_argument("-n", type=int, default=30)
    sub.add_parser("futures-dashboard")
    sub.add_parser("grid-check")
    gst = sub.add_parser("grid-status"); gst.add_argument("-n", type=int, default=30)
    args = ap.parse_args()

    cfg = load_config(args.config) if args.config else load_config()
    setup_logging(args.cmd, pretty=args.cmd in ("run", "futures-run"))
    {
        "scan": cmd_scan, "backtest": cmd_backtest, "run": cmd_run,
        "status": cmd_status, "dashboard": cmd_dashboard, "check": cmd_check,
        "futures-check": cmd_futures_check, "futures-scan": cmd_futures_scan,
        "futures-backtest": cmd_futures_backtest, "futures-run": cmd_futures_run,
        "futures-status": cmd_futures_status, "futures-dashboard": cmd_futures_dashboard,
        "grid-check": cmd_grid_check, "grid-status": cmd_grid_status,
    }[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
