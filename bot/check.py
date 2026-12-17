"""Pemeriksaan kesiapan akun OKX (LIVE):  python main.py check [--roundtrip]

Tanpa --roundtrip : HANYA MEMBACA (tidak ada order). Mengecek jam, API key, izin, mode akun,
                    pinjaman otomatis, saldo, fee, dan koin di universe.
Dengan --roundtrip: menjalankan siklus order sungguhan memakai kode yang SAMA dengan bot:
                    market BUY ~10 USDT -> market SELL -> limit BUY jauh di bawah harga -> cancel.
                    Wajib konfirmasi ketik TEST (uang asli, biaya fee ~0.02 USDT).
"""
from __future__ import annotations

import time

import ccxt

OK, WARN, FAIL = "OK  ", "WARN", "FAIL"


class Report:
    def __init__(self):
        self.rows, self.fails, self.warns = [], 0, 0

    def add(self, status: str, item: str, detail: str = ""):
        self.rows.append((status, item, detail))
        self.fails += status == FAIL
        self.warns += status == WARN
        print(f" [{status}] {item:<30} {detail}")


def run_check(cfg, roundtrip: bool = False):
    r = Report()
    print(f"\nPEMERIKSAAN OKX  ·  mode {cfg.mode.upper()}  ·  host {cfg.get('okx', {}).get('hostname', 'www.okx.com')}\n")
    if cfg.mode != "live":
        print(" Paket ini hanya mode live. Set `mode: live` di config.yaml.")
        return
    from .exchange import MarketData, OkxBroker

    # 1. koneksi + API key
    try:
        b = OkxBroker(cfg)
        r.add(OK, "API key & koneksi", f"{b.ex.hostname} ({'DEMO' if b.ex.headers.get('x-simulated-trading') else 'LIVE'})")
    except SystemExit as e:
        r.add(FAIL, "API key", str(e)); return _summary(r)
    except ccxt.AuthenticationError as e:
        r.add(FAIL, "API key ditolak", f"{e}"[:160])
        print("   -> Cek key/secret/passphrase. okx.demo: true -> pakai key Demo Trading "
              "(OKX_DEMO_API_*); okx.demo: false -> key akun LIVE.\n"
              "   -> Akun dari app.okx.com (US/AU) atau my.okx.com (EU)? set okx.hostname di config.")
        return _summary(r)
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Koneksi OKX", f"{type(e).__name__}: {e}"[:160]); return _summary(r)
    ex = b.ex

    # 2. jam komputer
    try:
        server = ex.fetch_time()
        skew = (time.time() * 1000 - server) / 1000
        r.add(OK if abs(skew) < 5 else WARN if abs(skew) < 25 else FAIL, "Selisih jam PC vs server",
              f"{skew:+.1f} dtk (batas OKX 30 dtk; bot menyesuaikan otomatis)")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Jam server", str(e)[:120])

    # 3. konfigurasi akun & izin API key
    try:
        c = ex.private_get_account_config()["data"][0]
        perm = c.get("perm", "")
        r.add(OK if "trade" in perm else FAIL, "Izin trade", perm or "-")
        r.add(FAIL if "withdraw" in perm else OK, "Izin withdraw",
              "AKTIF -> buat ulang key TANPA withdraw!" if "withdraw" in perm else "tidak ada (aman)")
        r.add(OK if c.get("ip") else WARN, "IP whitelist",
              c.get("ip") or "kosong -> key trade tanpa IP kedaluwarsa setelah 14 hari tidak dipakai")
        lv = {"1": "Spot mode", "2": "Futures mode", "3": "Multi-currency margin", "4": "Portfolio margin"}
        r.add(OK, "Mode akun", lv.get(str(c.get("acctLv")), str(c.get("acctLv"))))
        borrow = [k for k in ("enableSpotBorrow", "autoLoan") if str(c.get(k)).lower() == "true"]
        r.add(WARN if borrow else OK, "Pinjaman otomatis",
              f"{', '.join(borrow)} AKTIF -> sebaiknya matikan (bot pakai tdMode=cash, tanpa pinjaman)"
              if borrow else "nonaktif")
        r.add(OK if str(c.get("feeType", "0")) == "0" else WARN, "Tipe fee",
              "fee buy dipotong koin, fee sell dipotong USDT" if str(c.get("feeType", "0")) == "0"
              else "fee selalu USDT (didukung)")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Konfigurasi akun", f"{type(e).__name__}: {e}"[:140])

    # 4. saldo
    try:
        free = b.cash()
        cap = float(cfg.get("capital", {}).get("max_usdt") or 0)
        need = cap if cap > 0 else cfg.risk.min_order_usdt
        r.add(OK if free >= need else WARN, f"Saldo {cfg.quote} (Trading account)",
              f"{free:,.2f} tersedia" + (f" · modal bot {cap:,.0f}" if cap else "")
              + ("" if free >= need else " -> transfer dari Funding ke Trading account"))
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Saldo", str(e)[:140])

    # 5. fee aktual vs config
    try:
        f = ex.private_get_account_trade_fee({"instType": "SPOT", "instId": "BTC-USDT"})["data"][0]
        maker, taker = -float(f["maker"]) * 100, -float(f["taker"]) * 100   # negatif = biaya
        ok = taker <= cfg.fees.taker_pct + 1e-9
        r.add(OK if ok else WARN, "Fee spot akun",
              f"maker {maker:.3f}% · taker {taker:.3f}% (config: {cfg.fees.maker_pct}% / {cfg.fees.taker_pct}%)")
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Fee spot", str(e)[:140])

    # 6. universe bisa ditradingkan
    try:
        md = MarketData()
        uni = md.universe(cfg)
        bad = [s for s in uni if s not in ex.markets or ex.markets[s]["info"].get("state") != "live"]
        r.add(OK if not bad else WARN, "Koin universe", f"{len(uni)} koin" + (f", tidak aktif: {bad}" if bad else " aktif"))
    except Exception as e:  # noqa: BLE001
        r.add(WARN, "Universe", str(e)[:140])

    if roundtrip and r.fails == 0:
        _roundtrip(cfg, b, r)
    elif roundtrip:
        print("\n Uji order dilewati karena ada FAIL di atas.")
    return _summary(r)


def _roundtrip(cfg, b, r: Report, symbol: str = "DOGE/USDT", usdt: float = 10.0):
    ans = input(f"\n Uji order LIVE: beli {usdt} USDT {symbol} lalu langsung jual (fee ~0.02 USDT). "
                f"Ketik TEST untuk lanjut: ")
    if ans.strip() != "TEST":
        print(" Uji order dibatalkan."); return
    print(f"\n UJI ORDER ({symbol}, ~{usdt} USDT) memakai kode eksekusi yang sama dengan bot")
    price = b.ex.fetch_ticker(symbol)["last"]
    try:
        qty, avg, spent = b.buy(symbol, usdt, price)
        r.add(OK if qty > 0 else FAIL, "Market BUY", f"qty bersih {qty:.4f} @ {avg:.6g} · biaya {spent:.4f} USDT")
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Market BUY", f"{type(e).__name__}: {e}"[:160]); return
    try:
        sold, avg2, proceeds = b.sell(symbol, qty, price)
        r.add(OK if sold > 0 else FAIL, "Market SELL", f"terjual {sold:.4f} @ {avg2:.6g} · terima {proceeds:.4f} USDT"
              f" · selisih {proceeds - spent:+.4f} (fee+spread)")
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Market SELL", f"{type(e).__name__}: {e}"[:160])
    try:
        o = b.limit_buy(symbol, usdt, price * 0.8)
        q, _, _, done = b.check_limit(o, price)
        r.add(OK if not done else WARN, "Limit BUY (terpasang)", f"@ {o['limit']:.6g} · id {o['id']}")
        q, _, _ = b.cancel_limit(o)
        st = b.ex.fetch_order(o["id"], symbol)["status"]
        r.add(OK if st == "canceled" else FAIL, "Cancel limit", f"status {st}, terisi {q}")
    except Exception as e:  # noqa: BLE001
        r.add(FAIL, "Limit / cancel", f"{type(e).__name__}: {e}"[:160])


def _summary(r: Report):
    print()
    if r.fails:
        print(f" HASIL: {r.fails} FAIL, {r.warns} WARN -> JANGAN jalankan bot sebelum FAIL diperbaiki.")
    elif r.warns:
        print(f" HASIL: siap, dengan {r.warns} peringatan (baca WARN di atas).")
    else:
        print(" HASIL: semua pemeriksaan lulus.")
    return r
