"""Strategi momentum 1H untuk altcoin spot.

ENTRY (semua dihitung di candle yang SUDAH tutup)
  Syarat wajib:
    - Ada TRIGGER momentum: MACD histogram cross ke atas 0, RSI cross ke atas 50,
      atau breakout high 20 bar dengan volume.
    - Tidak overextended: RSI < rsi_max_entry dan close - EMA20 < max_ext_atr x ATR.
    - BTC tidak sedang crash di candle terakhir.
    - Dominance tidak memblokir (USDT.D spike / ALT_BLEED).
  Skor (poin):
    trigger                        +2
    close > EMA50                  +1
    EMA20 > EMA50                  +1
    trend 4H (close > EMA21 4H)    +1
    volume > 1.5x avg              +1  (> 2.5x: +1 lagi)
    ADX > 20 dan +DI > -DI         +1
    relative strength vs BTC naik  +1
    BTC di atas EMA50 1H           +1
    dominance (regime + reversal)  -4 .. +5
  BUY jika skor >= entry_score_min.

PUNCAK / EXIT (skor puncak, makin tinggi makin dekat top)
    RSI sempat > 75 lalu turun ke bawah 70          +2
    Bearish divergence RSI                          +2
    Rejection upper Bollinger (wick atas panjang)   +2
    Volume climax + wick atas                       +2
    MACD hist turun 3 bar berturut (masih positif)  +1
    Close < EMA9 setelah rally > 3 ATR dari EMA50   +1
    Dominance (USDT.D mantul dari bawah / spike)    0 .. +4
  skor >= peak_tighten_score -> trailing stop dirapatkan
  skor >= peak_exit_score    -> jual semua
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import indicators as ta
from .dominance import neutral_features


def compute_signals(df: pd.DataFrame, btc: pd.DataFrame | None, domf: pd.DataFrame | None,
                    cfg) -> pd.DataFrame:
    s = cfg.strategy
    out = df.copy()
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"]

    out["ema9"] = ta.ema(c, s.ema_fast)
    out["ema20"] = ta.ema(c, s.ema_mid)
    out["ema50"] = ta.ema(c, s.ema_slow)
    out["rsi"] = ta.rsi(c, s.rsi_period)
    out["atr"] = ta.atr(df, 14)
    _, _, hist = ta.macd(c)
    out["macd_hist"] = hist
    bb_up, _, _ = ta.bollinger(c, 20, 2.0)
    out["bb_up"] = bb_up
    adx, pdi, mdi = ta.adx(df, 14)
    out["adx"] = adx
    vol_avg = ta.sma(v, 20)
    out["vol_ratio"] = v / vol_avg

    # ---- trend 4H (hanya bar 4H yang sudah tutup) ----
    h4 = ta.higher_tf(df, "4h")
    h4_up = (h4["close"] > ta.ema(h4["close"], s.ema_4h)).shift(1)
    # bar 4H berlabel T baru tutup di T+4h -> berlaku untuk bar 1H mulai T+4h
    h4_up.index = h4_up.index + pd.Timedelta(hours=4)
    out["trend_4h"] = h4_up.astype("boolean").reindex(out.index, method="ffill").fillna(False).astype(bool)

    # ---- trigger momentum ----
    macd_x = ta.crossed_above(hist, 0) | ta.crossed_above(hist, 0).shift(1, fill_value=False)
    rsi_x = ta.crossed_above(out["rsi"], 50)
    prior_high = h.shift(1).rolling(s.breakout_lookback).max()
    breakout = (c > prior_high) & (out["vol_ratio"] > s.vol_mult)
    enabled = set(s.get("triggers", ["macd", "rsi50", "breakout"]))
    out["trigger"] = (((macd_x & (out["rsi"] > 45)) if "macd" in enabled else False)
                      | (rsi_x if "rsi50" in enabled else False)
                      | (breakout if "breakout" in enabled else False))
    out["trigger"] = out["trigger"].astype(bool)
    out["trig_type"] = np.select([breakout, macd_x, rsi_x], ["breakout", "macd", "rsi50"], "")

    # ---- BTC & relative strength ----
    if btc is not None and len(btc):
        bc = btc["close"].reindex(out.index).ffill()
        btc_ema50 = ta.ema(bc, 50)
        out["btc_up"] = bc > btc_ema50
        out["btc_chg"] = bc.pct_change() * 100
        ratio = c / bc
        out["rs_up"] = (ratio > ta.ema(ratio, 20)) & (ratio.diff(3) > 0)
    else:
        out["btc_up"], out["btc_chg"], out["rs_up"] = True, 0.0, False

    # ---- dominance ----
    if domf is None or domf.empty:
        domf = neutral_features(out.index)
    dcols = ["regime", "regime_score", "dom_entry", "dom_peak", "dom_block", "usdt_d", "btc_d",
             "usdt_rsi"]
    dj = domf[dcols].reindex(out.index, method="ffill", limit=3)
    for col in dcols:
        out[col] = dj[col]
    out["regime"] = out["regime"].fillna("N/A")
    for col in ("regime_score", "dom_entry", "dom_peak"):
        out[col] = out[col].fillna(0).astype(int)
    out["dom_block"] = out["dom_block"].fillna(False).astype(bool)

    # ---- skor entry ----
    score = (2 * out["trigger"].astype(int)
             + (c > out["ema50"]).astype(int)
             + (out["ema20"] > out["ema50"]).astype(int)
             + out["trend_4h"].astype(int)
             + (out["vol_ratio"] > s.vol_mult).astype(int)
             + (out["vol_ratio"] > s.vol_mult_strong).astype(int)
             + ((adx > s.adx_min) & (pdi > mdi)).astype(int)
             + out["rs_up"].astype(int)
             + out["btc_up"].astype(int)
             + out["dom_entry"])
    out["entry_score"] = score
    not_extended = (out["rsi"] < s.rsi_max_entry) & ((c - out["ema20"]) < s.max_ext_atr * out["atr"])
    gate = out["trigger"] & not_extended & ~out["dom_block"] & (out["btc_chg"] > s.btc_crash_pct)
    # ---- filter wajib (opsional, lihat config) ----
    if s.get("require_trend", True):          # hanya beli momentum searah tren 1H & 4H
        gate &= (c > out["ema50"]) & (out["ema20"] > out["ema50"]) & out["trend_4h"]
    if s.get("trigger_min_vol", 0):           # trigger harus didukung volume
        gate &= out["vol_ratio"] > s.trigger_min_vol
    if s.get("require_btc_up", False):        # BTC harus di atas EMA50 1H
        gate &= out["btc_up"]
    if "min_regime_score" in s and domf is not None and "usdt_trend" in domf:
        gate &= out["regime_score"] >= s.min_regime_score
    out["buy"] = (gate & (score >= s.entry_score_min)
                  & out["atr"].notna() & out["ema50"].notna())

    # ---- skor puncak ----
    rsi_ = out["rsi"]
    rsi_rollover = (rsi_.rolling(5).max() > s.rsi_peak) & ta.crossed_below(rsi_, 70)

    recent_hh = h.rolling(3).max()
    prev_hh = h.shift(5).rolling(15).max()
    recent_rsi = rsi_.rolling(3).max()
    prev_rsi = rsi_.shift(5).rolling(15).max()
    bear_div = (recent_hh > prev_hh) & (recent_rsi < prev_rsi - 3) & (prev_rsi > 65)

    rng = (h - l).replace(0, np.nan)
    upper_wick = (h - np.maximum(c, df["open"])) / rng
    bb_reject = (h > bb_up) & (c < bb_up) & (upper_wick > 0.5)
    vol_climax = (out["vol_ratio"] > 3) & (upper_wick > 0.4)
    macd_fade = (hist > 0) & (hist < hist.shift(1)) & (hist.shift(1) < hist.shift(2)) & \
                (hist.shift(2) < hist.shift(3))
    stretched = ((h.rolling(10).max() - out["ema50"]) > 3 * out["atr"])
    ema9_break = stretched & ta.crossed_below(c, out["ema9"])

    out["peak_score"] = (2 * rsi_rollover.astype(int) + 2 * bear_div.astype(int)
                         + 2 * bb_reject.astype(int) + 2 * vol_climax.astype(int)
                         + macd_fade.astype(int) + ema9_break.astype(int) + out["dom_peak"])
    out["peak_flags"] = _flags({"rsi_roll": rsi_rollover, "bear_div": bear_div,
                                "bb_reject": bb_reject, "vol_climax": vol_climax,
                                "macd_fade": macd_fade, "ema9_break": ema9_break,
                                "dom": out["dom_peak"] > 0})
    return out


def explain(row, cfg) -> str:
    """Alasan singkat (bahasa awam) kenapa koin ini BELUM dibeli. '' jika sinyal BUY."""
    s = cfg.strategy
    if bool(row["buy"]):
        return ""
    if bool(row["dom_block"]):
        return "pasar risk-off (dominance)"
    if "min_regime_score" in s and row["regime"] != "N/A" and row["regime_score"] < s.min_regime_score:
        return "regime belum mendukung"
    if s.get("require_trend", True) and not (row["close"] > row["ema50"] and row["ema20"] > row["ema50"]
                                            and bool(row["trend_4h"])):
        return "tren belum naik"
    if not bool(row["trigger"]):
        return "belum ada momentum"
    if s.get("trigger_min_vol", 0) and row["vol_ratio"] <= s.trigger_min_vol:
        return "volume kurang"
    if row["rsi"] >= s.rsi_max_entry or (row["close"] - row["ema20"]) >= s.max_ext_atr * row["atr"]:
        return "sudah terlalu tinggi"
    if row["btc_chg"] <= s.btc_crash_pct:
        return "BTC sedang turun tajam"
    if row["entry_score"] < s.entry_score_min:
        return f"skor < {s.entry_score_min}"
    return "data belum cukup"


def _flags(d: dict[str, pd.Series]) -> pd.Series:
    parts = [np.where(s.fillna(False).astype(bool), name, "") for name, s in d.items()]
    joined = [",".join(p for p in row if p) for row in zip(*parts)]
    return pd.Series(joined, index=next(iter(d.values())).index)
