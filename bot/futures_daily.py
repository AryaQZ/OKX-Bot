"""LONG HARIAN (ikut tren, kerangka waktu harian) - dipakai IDENTIK oleh backtest dan bot live.

Strategi long tersendiri, terpisah dari sinyal 1H (short altcoin + rute long dominance):
  - Dicek SEKALI sehari saat candle harian UTC tutup (00:00 UTC = 07:00 WIB).
  - Gerbang pasar : close harian BTC > rata-rata `btc_sma_days` hari (default 100).
  - Entry (long)  : close harian koin > harga tertinggi `breakout_days` hari sebelumnya (default 20)
                    DAN close > rata-rata `sma_days` hari (default 50). Koin = BTC + universe altcoin.
  - SL awal       : `stop_atr` x ATR harian (default 3x), dibatasi `min_stop_pct`..`max_stop_pct` % harga.
  - Ukuran        : rugi jika kena SL = `risk_pct` % modal (dari equity_use_pct). SL jauh -> posisi kecil.
  - Exit          : TANPA take profit. SL mengikuti close harian tertinggi sejak entry dikurangi
                    `trail_atr` x ATR harian (default 5x), hanya naik, digeser sekali sehari.
  - Slot          : maks `max_positions` posisi (default 3), TERPISAH dari max_open_positions (sinyal 1H).
  - Satu simbol hanya boleh punya satu posisi: koin yang sedang dipegang long harian tidak di-short
    sinyal 1H, dan sebaliknya.

Posisi long harian = FuturesPosition bertanda notes=["daily"], tp1_done=True, tp2=None, sehingga:
  - di server OKX hanya dipasang 1 order SL (conditional), tanpa TP;
  - on_futures_candle_close (trailing 1H, pelindung SL, time stop) TIDAK menyentuhnya.

Matikan kapan saja:  config.yaml -> futures.daily_long.enabled: false  (posisi yang sudah terbuka tetap
dikelola sampai tertutup).

short_enabled (cermin short: tembus terendah n hari, BTC di bawah rata-ratanya) hanya untuk riset BACKTEST;
bot live tidak pernah membuka short harian. Uji 4 tahun 2022-12..2026-12: short harian rugi (-9 s/d -12R).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

DAILY = "daily"              # penanda di FuturesPosition.notes
TRIGGER = "daily_breakout"   # nilai kolom trigger di riwayat trade (long)
TRIGGER_SHORT = "daily_breakdown"   # short harian
DAY = pd.Timedelta(days=1)

DEFAULTS = {
    "breakout_days": 20, "sma_days": 50, "btc_sma_days": 100, "atr_days": 20,
    "stop_atr": 3.0, "trail_atr": 5.0, "min_stop_pct": 2.0, "max_stop_pct": 25.0,
    "risk_pct": 1.0, "max_positions": 3, "max_margin_pct": 15.0, "min_margin_usdt": 2.0,
    "entry_window_hours": 3,
    "long_enabled": True, "short_enabled": False,
}


def daily_params(fcfg) -> dict:
    """Parameter long harian (selalu tersedia: posisi yang masih terbuka tetap dikelola walau fitur dimatikan)."""
    d = fcfg.get("daily_long") or {}
    out = {}
    for k, v in DEFAULTS.items():
        x = d.get(k, v)
        out[k] = bool(x) if isinstance(v, bool) else type(v)(x if x is not None else v)
    return out


def daily_cfg(fcfg) -> dict | None:
    """Parameter long harian jika fitur aktif, None jika dimatikan."""
    if not bool((fcfg.get("daily_long") or {}).get("enabled", False)):
        return None
    return daily_params(fcfg)


def is_daily(p) -> bool:
    return DAILY in (getattr(p, "notes", None) or [])


def mark_daily(p) -> None:
    """Jadikan posisi ini long harian: tanpa TP1/TP2 (hanya SL), dikelola on_daily_close."""
    p.notes = [DAILY]
    p.tp1_done = True
    p.tp1 = 0.0
    p.tp2 = None


def bars_needed(dc: dict) -> int:
    """Jumlah candle harian yang perlu diambil bot live."""
    return max(dc["btc_sma_days"], dc["sma_days"], dc["breakout_days"] + 1, dc["atr_days"] + 1) + 20


def last_closed_day(bar: pd.Timestamp) -> pd.Timestamp:
    """Hari UTC terakhir yang sudah tutup penuh pada saat candle 1H berlabel `bar` tutup."""
    return (bar + pd.Timedelta(hours=1)).floor("1D") - DAY


def to_daily(df_1h: pd.DataFrame, prehist: pd.DataFrame | None = None) -> pd.DataFrame:
    """Candle harian UTC dari candle 1H (dipakai backtest). Hanya hari yang lengkap: candle 23:00 ada dan
    minimal 20 dari 24 candle tersedia. `prehist` = candle harian lebih lama untuk pemanasan indikator."""
    g = df_1h.groupby(df_1h.index.floor("1D"))
    dd = pd.DataFrame({
        "open": g["open"].first(), "high": g["high"].max(), "low": g["low"].min(),
        "close": g["close"].last(), "volume": g["volume"].sum(),
    })
    ok = (g.size() >= 20) & (g.apply(lambda x: x.index[-1].hour) == 23)
    dd = dd[ok.reindex(dd.index).fillna(False).to_numpy(bool)]
    if prehist is not None and len(prehist) and len(dd):
        old = prehist[prehist.index < dd.index[0]][["open", "high", "low", "close", "volume"]]
        dd = pd.concat([old, dd])
    return dd


def daily_signals(dd: pd.DataFrame, btc_dd: pd.DataFrame, dc: dict) -> pd.DataFrame:
    """Sinyal long harian per candle harian (indeks = awal hari UTC). Semua nilai hanya memakai candle
    harian yang sudah tutup sampai dan termasuk hari itu (bebas look-ahead)."""
    c, h, l = dd["close"], dd["high"], dd["low"]
    pc = c.shift(1)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    atr = tr.rolling(dc["atr_days"]).mean()
    n = dc["breakout_days"]
    prior_high = h.shift(1).rolling(n).max()
    sma = c.rolling(dc["sma_days"]).mean()
    bc = btc_dd["close"]
    btc_ok = (bc > bc.rolling(dc["btc_sma_days"]).mean()).reindex(dd.index).fillna(False).astype(bool)
    prior_low = l.shift(1).rolling(n).min()
    btc_dn = (bc < bc.rolling(dc["btc_sma_days"]).mean()).reindex(dd.index).fillna(False).astype(bool)
    valid = atr.notna() & (atr > 0) & sma.notna() & prior_high.notna()
    entry = ((c > prior_high) & (c > sma) & btc_ok & valid).fillna(False).astype(bool)
    # cermin short: close < harga terendah n hari sebelumnya, di bawah rata-rata, BTC di bawah rata-ratanya
    entry_s = ((c < prior_low) & (c < sma) & btc_dn & valid).fillna(False).astype(bool)
    if not dc.get("long_enabled", True):
        entry = entry & False
    if not dc.get("short_enabled", False):
        entry_s = entry_s & False
    mom = (c / c.shift(n) - 1.0) / (atr / c)            # gerak n hari dibagi volatilitas -> ranking kandidat
    return pd.DataFrame({
        "close": c, "atr": atr, "entry": entry, "entry_short": entry_s, "score": mom, "score_short": -mom,
        "prior_high": prior_high, "prior_low": prior_low, "sma": sma, "btc_ok": btc_ok, "btc_dn": btc_dn,
    })


def stop_distance(price: float, atr_d: float, dc: dict) -> float:
    """Jarak SL awal (dalam harga): stop_atr x ATR harian, dibatasi min/max % harga."""
    return min(max(dc["stop_atr"] * atr_d, price * dc["min_stop_pct"] / 100.0), price * dc["max_stop_pct"] / 100.0)


def plan_daily_entry(price: float, atr_d: float, equity: float, free_cash: float, fcfg, dc: dict,
                     side: str = "long") -> dict | None:
    """Sizing posisi harian (long atau short). Return {notional, margin, leverage, stop, r, tp1, tp2} atau None jika tidak layak."""
    if atr_d is None or atr_d != atr_d or atr_d <= 0 or price <= 0:
        return None
    rk = fcfg.risk
    lev = float(rk.get("leverage", 2.0))
    dist = stop_distance(price, atr_d, dc)
    eq = equity * float(rk.get("equity_use_pct") or 100.0) / 100.0
    risk_usdt = eq * dc["risk_pct"] / 100.0
    caps = [risk_usdt / dist * price, free_cash * 0.92 * lev]
    if dc["max_margin_pct"] > 0:
        caps.append(eq * dc["max_margin_pct"] / 100.0 * lev)
    notional = min(caps)
    margin = notional / lev
    if margin < dc["min_margin_usdt"]:
        return None
    return {"notional": notional, "margin": margin, "leverage": lev,
            "stop": price - dist if side == "long" else price + dist, "r": dist, "tp1": 0.0, "tp2": None}


def on_daily_close(pos, close_d: float, atr_d: float, dc: dict) -> None:
    """Saat candle harian tutup: catat close terbaik dan geser SL searah profit (tidak pernah mundur)."""
    ok = atr_d == atr_d and atr_d > 0
    if pos.side == "short":
        pos.extreme_close = min(pos.extreme_close or pos.entry_price, float(close_d))
        if ok:
            pos.stop = min(pos.stop, pos.extreme_close + dc["trail_atr"] * float(atr_d))
        return
    pos.extreme_close = max(pos.extreme_close or pos.entry_price, float(close_d))
    if ok:
        pos.stop = max(pos.stop, pos.extreme_close - dc["trail_atr"] * float(atr_d))


def rank_candidates(rows: dict, with_side: bool = False) -> list:
    """rows: {simbol: baris daily_signals hari terakhir}. Return kandidat entry urut skor tertinggi:
    (skor, simbol, baris) atau, jika with_side, (skor, simbol, baris, "long"/"short")."""
    out = []
    for sym, r in rows.items():
        for col, sc_col, side in (("entry", "score", "long"), ("entry_short", "score_short", "short")):
            if col not in r or not bool(r[col]):
                continue
            sc = float(r[sc_col]) if r[sc_col] == r[sc_col] else float("nan")
            if not np.isnan(sc):
                out.append((sc, sym, r, side))
    out.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return out if with_side else [x[:3] for x in out if x[3] == "long"]
