"""Tampilan terminal yang ringkas & mudah dibaca (maks ~80 kolom).

Terminal hanya menampilkan ringkasan + kejadian penting (BUY/SELL/peringatan).
Log detail lengkap tetap ditulis ke logs/run.log.
"""
from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timezone

import pandas as pd

out = logging.getLogger("console")
W = 78

if os.name == "nt":
    os.system("")  # aktifkan warna ANSI di terminal Windows
_COLOR = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()
_C = {"g": "\033[32m", "r": "\033[31m", "y": "\033[33m", "c": "\033[36m", "m": "\033[35m",
      "d": "\033[90m", "b": "\033[1m", "x": "\033[0m"}


def c(text, *styles) -> str:
    if not _COLOR or not styles:
        return str(text)
    return "".join(_C[s] for s in styles) + str(text) + _C["x"]


def pnl_c(v: float, text: str) -> str:
    return c(text, "g") if v > 0 else c(text, "r") if v < 0 else text


def px(v) -> str:
    if v is None or v != v:
        return "-"
    a = abs(v)
    return f"{v:,.2f}" if a >= 100 else f"{v:,.4f}" if a >= 1 else f"{v:.5f}" if a >= 0.01 else f"{v:.8f}"


def local(ts: datetime | None = None) -> str:
    return (ts or datetime.now(timezone.utc)).astimezone().strftime("%H:%M")


def base(sym: str) -> str:
    return sym.split("/")[0]


REGIME_TXT = {
    "ALTSEASON":    ("g", "kondisi terbaik untuk altcoin"),
    "RISK_ON":      ("g", "uang masuk dari stablecoin ke crypto"),
    "BTC_LED":      ("c", "BTC memimpin, altcoin biasanya ikut"),
    "ALT_ROTATE":   ("c", "uang berputar dari BTC ke altcoin"),
    "NEUTRAL":      ("d", "belum ada arah yang jelas"),
    "BTC_DOMINANT": ("y", "BTC menyedot uang, altcoin tertinggal"),
    "RISK_OFF":     ("r", "uang lari ke stablecoin (bearish)"),
    "ALT_BLEED":    ("r", "altcoin paling tertekan"),
}


def _arrow(t: int) -> str:
    """Untuk USDT.D maupun BTC.D: turun = bagus untuk altcoin (hijau), naik = buruk (merah)."""
    if t == 0:
        return c("■ datar", "d")
    return c("▼ turun", "g") if t < 0 else c("▲ naik", "r")


# ---------------------------------------------------------------------
def banner(cfg, cash: float, n_pos: int):
    d = cfg.get("dashboard", {})
    mode = cfg.mode.upper()
    mode_c = "r"
    order = cfg.get("execution", {}).get("order_type", "market")
    cap = float(cfg.get("capital", {}).get("max_usdt") or 0)
    max_trade = float(cfg.risk.get("max_position_usdt") or 0)
    lines = [
        c("═" * W, "d"),
        f" {c('OKX ALTCOIN BOT', 'b')}   mode {c(mode, mode_c, 'b')}   order {order}",
        f" Modal bot  : {cash:,.2f} {cfg.quote}"
        + (c(f"  (dibatasi capital.max_usdt = {cap:,.0f})", "d") if cap else "")
        + f"   ·   posisi terbuka {n_pos}/{cfg.risk.max_open_positions}"
        + (f"   ·   maks {max_trade:,.0f} {cfg.quote}/trade" if max_trade else ""),
        (f" Dashboard  : " + c(f"http://127.0.0.1:{d.get('port', 8787)}", "c"))
        if d.get("enabled", True) else " Dashboard  : nonaktif",
        f" Jadwal     : analisa tiap candle 1H tutup · cek stop loss tiap {cfg.loop.monitor_seconds} dtk",
        " " + c("UANG ASLI", "r", "b") + " · stop loss dijalankan bot → PC & internet harus tetap menyala",
        c("═" * W, "d"),
    ]
    out.info("\n".join(lines))


def universe(symbols: list[str]):
    names = [base(s) for s in symbols]
    shown = " ".join(names[:14])
    more = f" +{len(names) - 14} lagi" if len(names) > 14 else ""
    out.info(f"{local()}  Memantau {len(names)} altcoin: {shown}{c(more, 'd')}")


# ---------------------------------------------------------------------
#  TABEL POSISI (dipakai analisa per jam & update berkala)
# ---------------------------------------------------------------------
def _usd(v: float, w: int) -> str:
    return pnl_c(v, f"{v:+.2f}".rjust(w))


def spot_position_lines(positions: dict, prices: dict, cfg, status: dict | None = None) -> list[str]:
    """Baris tabel posisi spot: PnL USDT & %, R, stop + rugi/untung jika stop kena."""
    from .risk import pnl_at
    status = status or {}
    L = [c(f" {'POSISI':<8}{'ENTRY':>11}{'HARGA':>11}{'PNL USDT':>10}{'PNL %':>9}{'R':>6}"
           f"{'STOP':>11}{'JIKA SL':>9}{'JAM':>5}  STATUS", "d")]
    tot = tot_sl = 0.0
    for sym, p in positions.items():
        last = prices.get(sym, p.entry_price)
        pnl = last * p.qty + p.proceeds - p.cost
        pct = pnl / p.cost * 100 if p.cost else 0.0
        rr = pnl / (p.initial_qty * p.r) if p.r else 0.0
        at_sl = pnl_at(p, p.stop, cfg)
        tot += pnl
        tot_sl += at_sl
        st = status.get(sym) or (c("TP1 terisi · trailing", "g") if p.tp1_done
                                 else c("trailing rapat", "y") if p.tight else "tahan")
        L.append(f" {c(f'{base(sym):<8}', 'b')}{px(p.entry_price):>11}{px(last):>11}"
                 f"{_usd(pnl, 10)}{_usd(pct, 8)}%{_usd(rr, 6)}{px(p.stop):>11}{_usd(at_sl, 9)}"
                 f"{p.bars_held:>5}  {st}")
    L.append(f" {'Total':<30}{_usd(tot, 10)} USDT terbuka"
             + c(f" · jika semua kena SL: {tot_sl:+.2f} USDT", "d"))
    return L


def positions_update(spot_lines: list[str], every_min: int):
    """Update posisi berkala di antara analisa per jam (harga live)."""
    title = f" POSISI TERBUKA · {local()} "
    L = ["", c(f"──{title}" + "─" * (W - len(title) - 2), "b")]
    L += spot_lines
    L.append(c(f" harga live · update tiap {every_min} mnt · stop loss dicek tiap 60 dtk", "d"))
    out.info("\n".join(L))


def analysis(bar_utc, dom: dict | None, rows: dict, positions: dict, cfg, explain_fn, entry_allowed: bool,
             entry_note: str = ""):
    """Ringkasan setiap candle 1H tutup."""
    start = bar_utc.to_pydatetime().astimezone()
    end = (bar_utc + pd.Timedelta(hours=1)).to_pydatetime().astimezone()
    title = f" ANALISA candle {start:%H:%M}–{end:%H:%M} "
    L = ["", c(f"──{title}" + "─" * (W - len(title) - 2), "b")]

    # ---- kondisi pasar ----
    if dom:
        col, txt = REGIME_TXT.get(dom["regime"], ("d", ""))
        ok = dom["regime_score"] >= cfg.strategy.get("min_regime_score", -99) and not dom["block"]
        status = c("✔ boleh beli", "g") if ok else c("✖ tidak beli", "r")
        L.append(f" Pasar   : {c(dom['regime'], col, 'b')} — {txt}")
        L.append(f"           USDT.D {dom['usdt_d']:.3f}% {_arrow(dom['usdt_trend'])}   "
                 f"BTC.D {dom['btc_d']:.2f}% {_arrow(dom['btc_trend'])}   → {status}")
    else:
        L.append(f" Pasar   : {c('data dominance tidak tersedia', 'y')} → tidak beli (demi aman)")

    # ---- posisi terbuka ----
    if positions:
        L.append("")
        status, prices = {}, {}
        for sym, p in positions.items():
            r = rows.get(sym)
            prices[sym] = float(r["close"]) if r is not None else p.entry_price
            tighten = cfg.strategy.peak_tighten_score
            own_peak = int(r["peak_score"]) - int(r["dom_peak"]) if r is not None else 0
            if r is not None and own_peak >= tighten:        # pola chart koin ini sendiri
                flags = ",".join(f for f in str(r["peak_flags"]).split(",") if f and f != "dom")
                st = c(f"tanda puncak ({flags}) → stop rapat", "y")
            elif r is not None and int(r["peak_score"]) >= tighten:   # dipicu kondisi pasar
                st = c("pasar melemah → stop dirapatkan", "y")
            elif p.tp1_done:
                st = c("TP1 terisi · trailing", "g")
            else:
                st = "tahan"
            status[sym] = st
        L += spot_position_lines(positions, prices, cfg, status)

    # ---- kandidat ----
    cands = [(s, r) for s, r in rows.items() if s not in positions]
    cands.sort(key=lambda x: (bool(x[1]["buy"]), int(x[1]["entry_score"])), reverse=True)
    buys = [x for x in cands if bool(x[1]["buy"])]
    show = buys + [x for x in cands if not bool(x[1]["buy"])][: max(0, 6 - len(buys))]
    if show:
        L.append("")
        L.append(c(f" {'KANDIDAT':<8}{'HARGA':>11}{'SKOR':>6}  {'MOMENTUM':<9}{'RSI':>4}{'VOLUME':>8}  STATUS", "d"))
        for sym, r in show:
            trig = r["trig_type"] or "-"
            vol = f"{float(r['vol_ratio']):.1f}x"
            if bool(r["buy"]):
                st = c("SINYAL BELI", "g", "b") if entry_allowed else c(f"sinyal, tapi {entry_note}", "y")
            else:
                st = c(explain_fn(r, cfg), "d")
            L.append(f" {base(sym):<8}{px(float(r['close'])):>11}{int(r['entry_score']):>6}  "
                     f"{trig:<9}{float(r['rsi']):>4.0f}{vol:>8}  {st}")
        n_other = len(cands) - len(show)
        if n_other > 0:
            L.append(c(f" … {n_other} koin lain belum memenuhi syarat", "d"))
    out.info("\n".join(L))


def footer(n_pos: int, max_pos: int, n_pend: int, equity: float, cash: float, quote: str, secs: float):
    nxt = (datetime.now().replace(minute=0, second=0, microsecond=0).timestamp() + 3600)
    pend = f" · limit pending {n_pend}" if n_pend else ""
    L = ["", f" Akun    : equity {c(f'{equity:,.2f}', 'b')} {quote} · cash {cash:,.2f} · "
         f"posisi {n_pos}/{max_pos}{pend}",
         c(f" selesai {secs:.0f} dtk · analisa berikutnya {datetime.fromtimestamp(nxt):%H:%M}", "d"),
         c("─" * W, "d")]
    out.info("\n".join(L))


def event(kind: str, sym: str, text: str):
    """Kejadian penting: BUY / SELL / TP1 / LIMIT / CANCEL."""
    style = {"BUY": ("g", "b"), "SELL": ("m", "b"), "TP1": ("g",), "LIMIT": ("c",), "BATAL": ("d",),
             "SKIP": ("y",), "GAGAL": ("r", "b")}
    icon = {"BUY": "▲", "SELL": "▼", "TP1": "◆", "LIMIT": "◇", "BATAL": "×", "SKIP": "×",
            "GAGAL": "!"}.get(kind, "•")
    out.info(f"{local()}  {c(f'{icon} {kind:<5}', *style.get(kind, ()))} {c(f'{base(sym):<7}', 'b')} {text}")


# ---------------------------------------------------------------------
class ConsoleFormatter(logging.Formatter):
    """Logger 'console' tampil apa adanya; peringatan/error lain tampil singkat dengan jam."""

    def format(self, record):
        if record.name == "console":
            return record.getMessage()
        msg = record.getMessage().split("\n")[0]
        if len(msg) > W - 10:
            msg = msg[: W - 13] + "..."
        tag = c("⚠", "y") if record.levelno == logging.WARNING else c("✖ ERROR", "r", "b")
        return f"{datetime.fromtimestamp(record.created):%H:%M}  {tag} {msg}"


class ConsoleFilter(logging.Filter):
    def filter(self, record):
        return record.name == "console" or record.levelno >= logging.WARNING
