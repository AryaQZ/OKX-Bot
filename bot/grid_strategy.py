"""Logika GRID FUTURES ikut tren (long + short) di koin besar. Fungsi murni: dipakai bot live & tes.

Riset 4 tahun (2022-12..2026-12, data 1H, 5 koin BTC/ETH/SOL/BNB/XRP, fee + funding):
  long+short 2x: +227% (DD -33%) · 3x: +440% (DD -46%, margin grid terendah 41%) · positif tiap tahun.

Aturan (sama persis dengan simulasi):
  GRID LONG  mulai : BTC > SMA 2400 jam (~100 hari) & koin > SMA 1200 jam (~50 hari)
                     & close 1H > EMA50 & EMA20 > EMA50 & USDT.D turun (skor dominance >= 1)
  GRID SHORT mulai : kebalikannya (BTC & koin di bawah SMA, 1H turun, USDT.D naik: skor <= -1)
  Range            : harga +- (range_atr_days x ATR harian), ATR harian = ATR14 1H x sqrt(24),
                     dibatasi min_range_pct..max_range_pct. Level geometrik, jarak step_pct.
  Tutup grid       : syarat tren besar (SMA BTC & koin) gagal · harga jebol batas rugi (stop-loss)
                     · harga tutup di luar batas untung (semua level sudah TP).
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

DEFAULTS = {
    "enabled": False,
    "coins": ["BTC", "ETH", "SOL", "BNB", "XRP"],
    "leverage": 3,
    "long": True,
    "short": True,
    "equity_use_pct": 90.0,
    "btc_sma_hours": 2400,
    "coin_sma_hours": 1200,
    "ema_fast": 20,
    "ema_slow": 50,
    "atr_hours": 14,
    "range_atr_days": 8.0,
    "min_range_pct": 5.0,
    "max_range_pct": 35.0,
    "step_pct": 1.2,
    "max_grids_per_coin": 200,
    "dominance_filter": True,
    "min_investment_usdt": 10.0,
    "history_days": 110,
    "liq_guard_pct": 5.0,
    "max_loss_pct": 85.0,
    "okx_lever": None,
    "max_active_grids": None,
}


def grid_params(cfg) -> dict:
    p = dict(DEFAULTS)
    p.update(dict(cfg.get("grid") or {}))
    for k in ("long", "short", "enabled", "dominance_filter"):
        p[k] = bool(p[k])
    return p


def grid_enabled(cfg) -> bool:
    return grid_params(cfg)["enabled"]


def swap_symbol(coin: str, quote: str = "USDT") -> str:
    return f"{coin.upper()}/{quote}:{quote}"


def indicators(df: pd.DataFrame, gp: dict) -> pd.DataFrame:
    """Kolom: close, ema_f, ema_s, atrp (ATR 1H / harga), sma (SMA coin_sma_hours)."""
    c = df["close"].astype(float)
    out = pd.DataFrame(index=df.index)
    out["close"] = c
    out["ema_f"] = c.ewm(span=int(gp["ema_fast"]), adjust=False, min_periods=int(gp["ema_fast"])).mean()
    out["ema_s"] = c.ewm(span=int(gp["ema_slow"]), adjust=False, min_periods=int(gp["ema_slow"])).mean()
    prev = c.shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1).max(axis=1)
    out["atrp"] = tr.rolling(int(gp["atr_hours"])).mean() / c
    n = int(gp["coin_sma_hours"])
    out["sma"] = c.rolling(n, min_periods=n).mean()
    return out


def btc_sma(btc: pd.DataFrame, gp: dict) -> pd.Series:
    n = int(gp["btc_sma_hours"])
    return btc["close"].astype(float).rolling(n, min_periods=n).mean()


def evaluate(row: dict, btc_close: float, btc_sma_v: float, dom_score: float | None, gp: dict) -> dict:
    """Status satu koin pada candle terakhir: gate_long/short (tren besar) & ent_long/short (boleh mulai)."""
    vals = [row.get(k) for k in ("close", "ema_f", "ema_s", "atrp", "sma")] + [btc_close, btc_sma_v]
    if any(v is None or (isinstance(v, float) and math.isnan(v)) for v in vals):
        return {"gate_long": False, "gate_short": False, "ent_long": False, "ent_short": False,
                "why": "data belum cukup (butuh ~100 hari)"}
    c, ef, es, sma = float(row["close"]), float(row["ema_f"]), float(row["ema_s"]), float(row["sma"])
    gate_l = c > sma and btc_close > btc_sma_v
    gate_s = c < sma and btc_close < btc_sma_v
    up1h, dn1h = c > es and ef > es, c < es and ef < es
    if gp["dominance_filter"]:
        dom_l = dom_score is not None and dom_score >= 1
        dom_s = dom_score is not None and dom_score <= -1
    else:
        dom_l = dom_s = True
    ent_l = bool(gp["long"] and gate_l and up1h and dom_l)
    ent_s = bool(gp["short"] and gate_s and dn1h and dom_s)
    if ent_l:
        why = "SINYAL GRID LONG"
    elif ent_s:
        why = "SINYAL GRID SHORT"
    elif gate_l:
        why = "tren besar naik, tunggu " + ("1H naik" if not up1h else "USDT.D turun")
    elif gate_s:
        why = "tren besar turun, tunggu " + ("1H turun" if not dn1h else "USDT.D naik")
    else:
        why = "tren campur (BTC & koin beda arah), tidak grid"
    return {"gate_long": bool(gate_l), "gate_short": bool(gate_s), "ent_long": ent_l, "ent_short": ent_s, "why": why}


def plan_range(price: float, atrp: float, gp: dict) -> tuple[float, float, int]:
    """(batas bawah, batas atas, jumlah grid) geometrik."""
    w = float(np.clip(float(gp["range_atr_days"]) * atrp * math.sqrt(24),
                      float(gp["min_range_pct"]) / 100, float(gp["max_range_pct"]) / 100))
    lo, hi = price * (1 - w), price * (1 + w)
    step = float(gp["step_pct"]) / 100
    n = int(np.clip(math.ceil(math.log(hi / lo) / math.log(1 + step)), 4, int(gp["max_grids_per_coin"])))
    return lo, hi, n


def liq_distance_pct(side: str, price: float, liq_px: float) -> float | None:
    """Jarak harga ke titik likuidasi (%) ke arah yang merugikan grid. None jika OKX belum memberi liqPx."""
    if not liq_px or liq_px <= 0 or not price or price <= 0:
        return None
    return ((price - liq_px) if side == "long" else (liq_px - price)) / price * 100


def exit_reason(grid: dict, close: float, low: float, high: float, st: dict) -> str | None:
    """Alasan menutup grid pada candle terakhir, atau None. grid: dict dengan side, lo, hi."""
    side, lo, hi = grid["side"], float(grid["lo"]), float(grid["hi"])
    if side == "long":
        if low <= lo:
            return "stop_loss"
        if close > hi:
            return "selesai"
        if not st.get("gate_long"):
            return "tren_berbalik"
    else:
        if high >= hi:
            return "stop_loss"
        if close < lo:
            return "selesai"
        if not st.get("gate_short"):
            return "tren_berbalik"
    return None


EXIT_TXT = {
    "stop_loss": "harga jebol batas rugi range (stop-loss)",
    "selesai": "harga keluar batas untung, semua level sudah TP",
    "tren_berbalik": "tren besar berbalik (SMA BTC / koin)",
    "okx_stop": "dihentikan di OKX (SL server / likuidasi / manual)",
    "manual": "dihentikan manual",
    "likuidasi_dekat": "pengaman likuidasi: harga terlalu dekat ke titik likuidasi",
}
