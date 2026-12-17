"""Pemeriksaan kesiapan akun OKX untuk FUTURES LIVE:  python main.py futures-check [--roundtrip]

Tanpa --roundtrip : HANYA MEMBACA (tidak ada order). Mengecek API key, jam PC, izin trade,
                    mode akun (Futures/Margin), position mode, saldo, fee SWAP, universe SWAP.
Dengan --roundtrip: uji siklus eksekusi LIVE memakai kode yang SAMA dengan bot:
                    OPEN SHORT kecil (~6 USDT notional DOGE @ 2x) -> pasang 2-OCO (SL+TP1 & SL+TP2)
                    -> cek pending algo -> amend SL atomik -> cancel algo -> CLOSE market.
                    Wajib konfirmasi ketik TEST (biaya fee ~0.01 USDT).
"""
from __future__ import annotations

import time

import ccxt

from .check import FAIL, OK, WARN, Report, _summary


def run_futures_check(cfg, roundtrip: bool = False):
    r = Report()
    fcfg = cfg.futures
    print(f"\nPEMERIKSAAN OKX FUTURES (SWAP)  ·  ISOLATED {fcfg.risk.leverage}x  ·  host {cfg.get('okx', {}).get('hostname', 'www.okx.com')}\n")
    from .futures_exchange import FuturesMarketData, OkxFuturesBroker

    try:
        b = OkxFuturesBroker(cfg, require_futures_acct=False)
        r.add(OK, "API key & koneksi", f"{b.ex.hostname} ({'DEMO' if b.demo else 'LIVE'} SWAP)")
    except SystemExit as e:
        r.add(FAIL, "API key", str(e))
        return _summary(r)
    except ccxt.AuthenticationError as e:
        r.add(FAIL, "API key ditolak", f"{e}"[:160])
        return _summary(r)
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Koneksi OKX", f"{type(e).__name__}: {e}"[:160])
        return _summary(r)

    ex = b.ex
    try:
        server = ex.fetch_time()
        skew = (time.time() * 1000 - server) / 1000
        r.add(OK if abs(skew) < 5 else WARN if abs(skew) < 25 else FAIL,
              "Selisih jam PC vs server", f"{skew:+.1f} dtk")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Jam server", str(e)[:120])

    try:
        c = ex.private_get_account_config()["data"][0]
        perm = c.get("perm", "")
        r.add(OK if "trade" in perm else FAIL, "Izin trade", perm or "-")
        r.add(FAIL if "withdraw" in perm else OK, "Izin withdraw",
              "AKTIF -> buat ulang key TANPA withdraw!" if "withdraw" in perm else "tidak ada (aman)")
        r.add(OK if c.get("ip") else WARN, "IP whitelist",
              c.get("ip") or "kosong (aman dipakai dgn WARP selama bot rutin aktif)")
        lv = {"1": "Spot mode", "2": "Futures mode (Single-currency margin)",
              "3": "Multi-currency margin", "4": "Portfolio margin"}
        lv_code = str(c.get("acctLv", "1"))
        r.add(
            FAIL if lv_code == "1" else OK,
            "Mode akun (untuk Futures)",
            f"{lv.get(lv_code, lv_code)}"
            + (" -> UBAH ke Futures mode di app OKX: Trade > Settings > Account mode" if lv_code == "1" else ""),
        )
        r.add(OK, "Position mode", f"{c.get('posMode', 'net_mode')} (didukung otomatis)")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Konfigurasi akun", f"{type(e).__name__}: {e}"[:140])

    try:
        free = b.cash()
        k_max = max([1.0] + [float(v) for v in (fcfg.risk.get("regime_size_mult") or {}).values()])
        mmax = float(fcfg.risk.get("max_margin_usdt") or 0)
        if mmax <= 0:   # batas margin ikut modal: % dari porsi modal yang dipakai
            use = float(fcfg.risk.get("equity_use_pct") or 100) / 100.0
            mmax = free * use * float(fcfg.risk.get("max_margin_pct") or 0) / 100.0
        per_trade = round(mmax * k_max, 2)     # porsi per kondisi bisa menaikkan batas margin
        need = per_trade * int(fcfg.risk.max_open_positions)
        r.add(OK if free >= fcfg.risk.min_margin_usdt else WARN,
              f"Saldo {cfg.quote} (Trading account)",
              f"{free:,.2f} tersedia · maks terpakai ~{need:,.0f} ({fcfg.risk.max_open_positions}x{per_trade:g}, "
              f"perkiraan dari saldo bebas)")
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Saldo", str(e)[:140])

    try:
        f = ex.private_get_account_trade_fee({"instType": "SWAP", "instFamily": "BTC-USDT"})["data"][0]
        maker = -float(f.get("makerU") or f.get("maker") or 0) * 100
        taker = -float(f.get("takerU") or f.get("taker") or 0) * 100
        ok = taker <= float(fcfg.fees.taker_pct) + 1e-9
        r.add(OK if ok else WARN, "Fee SWAP akun",
              f"maker {maker:.3f}% · taker {taker:.3f}% (config: {fcfg.fees.maker_pct}% / {fcfg.fees.taker_pct}%)")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Fee SWAP", str(e)[:140])

    try:
        md = FuturesMarketData()
        uni = md.universe(cfg)
        r.add(OK if uni else FAIL, "Koin SWAP universe", f"{len(uni)} perpetual aktif")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Universe SWAP", str(e)[:140])

    try:
        open_p = b.exchange_positions()
        desc = ", ".join(f"{sym} ({sd.upper()})" for sym, sd in open_p)
        r.add(OK, "Posisi SWAP terbuka di OKX", f"{len(open_p)} posisi" + (f" ({desc})" if desc else ""))
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Posisi SWAP", str(e)[:140])

    if roundtrip and r.fails == 0:
        _roundtrip(cfg, b, r)
    elif roundtrip:
        print("\n Uji order Futures dilewati karena ada FAIL di atas.")
    return _summary(r)


def _roundtrip(cfg, b, r: Report, symbol: str = "DOGE/USDT:USDT", notional: float = 6.0):
    lev = float(cfg.futures.risk.leverage)
    ans = input(
        f"\n Uji order FUTURES LIVE: buka SHORT ~{notional} USDT notional (~{notional/lev:.1f} USDT margin @ {lev:.0f}x) "
        f"{symbol}, pasang 2-OCO (SL+TP1 & SL+TP2), amend SL, lalu tutup semua (fee ~0.01 USDT).\n"
        f" Ketik TEST untuk lanjut: "
    )
    if ans.strip() != "TEST":
        print(" Uji order Futures dibatalkan.")
        return

    # Jangan sentuh simbol yang sedang ada posisinya (milik bot / manual): di net_mode order uji
    # akan mengurangi/membalik posisi itu.
    if any(s == symbol for (s, _side) in b.exchange_positions(any_margin=True)):
        r.add(FAIL, "Uji roundtrip Futures", f"{symbol} sedang punya posisi terbuka -> uji dibatalkan "
                                             "(jalankan saat tidak ada posisi di simbol ini)")
        return
    print(f"\n UJI EKSEKUSI FUTURES ({symbol}, ~{notional} USDT notional @ {lev:.0f}x isolated)")
    px = float(b.ex.fetch_ticker(symbol)["last"])
    filled_ct = 0.0
    main_id = tp1_id = ""
    try:
        filled_ct, ct_val, avg, fee_in, act_lev = b.open_position(symbol, "short", notional, px, lev)
        r.add(OK if filled_ct > 0 else FAIL, "1. Market OPEN SHORT",
              f"{filled_ct} kontrak (ctVal={ct_val}) @ {avg:.6g} · {act_lev:.0f}x · fee {fee_in:.4f}")
        if filled_ct <= 0:
            return

        stop = avg * 1.05
        tp1 = avg * 0.97
        tp2 = avg * 0.94
        main_id, tp1_id = b.place_exit_bracket(symbol, "short", filled_ct, stop, tp1, tp2, 0.5, tp1_done=False)
        r.add(OK if (main_id and tp1_id) else FAIL, "2. Pasang 2-OCO (SL+TP1 & SL+TP2)",
              f"main={main_id or '-'} · tp1={tp1_id or '-'}")

        time.sleep(0.6)
        pend = b.pending_algo_ids(symbol)
        both_live = bool(main_id and main_id in pend and tp1_id and tp1_id in pend)
        r.add(OK if both_live else FAIL, "3. Cek pending 2-OCO di OKX",
              f"ditemukan di OKX: main={main_id in pend}, tp1={tp1_id in pend}")

        ok_am1 = b.amend_algo_sl(symbol, main_id, avg * 1.045) if main_id else False
        ok_am2 = b.amend_algo_sl(symbol, tp1_id, avg * 1.045) if tp1_id else False
        r.add(OK if (ok_am1 and ok_am2) else FAIL, "4. Amend SL atomik (amend-algos)",
              f"main={ok_am1} · tp1={ok_am2}")

        b.cancel_algo_orders(symbol, main_id, tp1_id)
        main_id = tp1_id = ""
        time.sleep(0.5)
        pend_after = b.pending_algo_ids(symbol)
        r.add(OK if not pend_after else WARN, "5. Cancel 2-OCO", f"sisa algo pending: {len(pend_after)}")

        closed_ct, avg_out, fee_out = b.close_position(symbol, "short", filled_ct, px)
        pnl = (avg - avg_out) * closed_ct * ct_val - fee_in - fee_out
        r.add(OK if closed_ct > 0 else FAIL, "6. Market CLOSE SHORT",
              f"tutup {closed_ct} kontrak @ {avg_out:.6g} · PnL bersih {pnl:+.4f} USDT")
        filled_ct = 0.0

        time.sleep(0.5)
        rem = b.exchange_positions()
        r.add(OK if (symbol, "short") not in rem else FAIL, "7. Verifikasi posisi 0 di OKX",
              "bersih (0 kontrak tersisa)" if (symbol, "short") not in rem else f"masih ada: {rem.get((symbol, 'short'))}")
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Uji roundtrip Futures", f"{type(e).__name__}: {e}"[:180])
    finally:
        if main_id or tp1_id:
            b.cancel_algo_orders(symbol, main_id, tp1_id)
        if filled_ct > 0:
            try:
                b.close_position(symbol, "short", filled_ct, px)
            except Exception:  # noqa: BLE001
                pass
