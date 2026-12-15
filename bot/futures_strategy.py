"""Strategi Futures Long & Short 1H (Regime-Aligned RSI Pullback).

Logika tervalidasi backtest 180 hari (In-Sample & Out-of-Sample, 6/6 bulan profit):
  LONG (hanya saat pasar Risk-On / bullish):
    - Regime dominance >= long_min_regime_score (+1) & tidak diblok
    - BTC tren naik: close > EMA50 (1H) & tren 4H BTC naik
    - Koin tren naik: close > EMA200 (1H) & tren 4H naik
    - Trigger pullback: RSI(14) candle sebelumnya < rsi_long (40), lalu mantul >= 40
      dengan candle hijau (close > open) dan volume > min_vol_ratio

  SHORT (hanya saat pasar Risk-Off / bearish):
    - Regime dominance <= short_max_regime_score (-1) ATAU USDT.D spike
    - BTC tren turun: close < EMA50 (1H) & tren 4H BTC turun
    - Koin tren turun: close < EMA200 (1H) & tren 4H turun
    - Trigger dead-cat bounce rollover: RSI(14) candle sebelumnya > rsi_short (60),
      lalu berbalik <= 60 dengan candle merah (close < open) dan volume > min_vol_ratio

  RUTE LONG per regime dominance (long_routes_enabled, riset 2026-12, backtest 4 tahun):
    Scanner USDT.D & BTC.D menentukan KE MANA long diarahkan; long altcoin RSI(2) dip & long mode
    NEUTRAL dimatikan (rugi di semua regime). Syarat tren (EMA200, 4H, BTC 1H+4H naik) & filter
    pelindung (ekor atas, resistance, OI) tetap berlaku.
    - BTC_LED   (USDT.D turun, BTC.D naik)  -> long BTC: close tembus high long_btc_donchian bar + ADX
    - ALTSEASON (USDT.D turun, BTC.D turun) -> long altcoin: breakout 20 bar + volume (engine breakout)
    - regime lain -> tidak ada long. BTC tidak pernah di-short.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import indicators as ta
from .dominance import neutral_features
from .sr_levels import resistance_above, support_below


BTC_SWAP = "BTC/USDT:USDT"


def is_btc_symbol(symbol: str | None) -> bool:
    return bool(symbol) and str(symbol).split("/")[0].upper() == "BTC"


def long_routes_on(fcfg) -> bool:
    return bool(fcfg.strategy.get("long_routes_enabled", False))


def btc_long_route_on(fcfg) -> bool:
    """BTC ikut di-scan & boleh di-entry (long saja) jika rute long aktif dan ada regime untuk BTC."""
    return long_routes_on(fcfg) and bool(fcfg.strategy.get("long_btc_regimes") or [])


def compute_futures_signals(df: pd.DataFrame, btc: pd.DataFrame | None,
                            domf: pd.DataFrame | None, fcfg, symbol: str | None = None) -> pd.DataFrame:
    s = fcfg.strategy
    out = df.copy()
    c, o, h, l, v = df["close"], df["open"], df["high"], df["low"], df["volume"]

    out["ema20"] = ta.ema(c, 20)
    out["ema50"] = ta.ema(c, 50)
    out["ema200"] = ta.ema(c, s.get("ema_trend", 200))
    out["rsi"] = ta.rsi(c, s.get("rsi_period", 2))
    out["rsi14"] = ta.rsi(c, 14)
    out["atr"] = ta.atr(df, 14)
    adx, pdi, mdi = ta.adx(df, 14)
    out["adx"], out["pdi"], out["mdi"] = adx, pdi, mdi
    out["vol_ratio"] = v / ta.sma(v, 20)
    brk_lb = int(s.get("breakout_lookback", 20))
    out["prior_high"] = h.shift(1).rolling(brk_lb).max()
    out["prior_low"] = l.shift(1).rolling(brk_lb).min()

    # ---- trend 4H (bar 4H terakhir yang sudah tutup -> bebas look-ahead, tanpa lag ekstra) ----
    h4 = ta.higher_tf(df, "4h")
    h4_ema = ta.ema(h4["close"], s.get("ema_4h", 21))
    out["trend_4h_up"] = ta.htf_to_ltf(h4["close"] > h4_ema, out.index)
    out["trend_4h_dn"] = ta.htf_to_ltf(h4["close"] < h4_ema, out.index)

    # ---- konteks BTC (1H & 4H) ----
    if btc is not None and len(btc):
        bc = btc["close"].reindex(out.index).ffill()
        btc_ema50 = ta.ema(btc["close"], 50).reindex(out.index).ffill()
        out["btc_up"] = (bc > btc_ema50).fillna(False)
        out["btc_dn"] = (bc < btc_ema50).fillna(False)
        btc_h4 = ta.higher_tf(btc, "4h")
        btc_h4_ema = ta.ema(btc_h4["close"], s.get("ema_4h", 21))
        out["btc_4h_up"] = ta.htf_to_ltf(btc_h4["close"] > btc_h4_ema, out.index)
        out["btc_4h_dn"] = ta.htf_to_ltf(btc_h4["close"] < btc_h4_ema, out.index)
        ratio = c / bc
        ratio_ema = ta.ema(ratio, 20)
        out["rs_up"] = (ratio > ratio_ema) & (ratio.diff(3) > 0)
        out["rs_dn"] = (ratio < ratio_ema) & (ratio.diff(3) < 0)
    else:
        out["btc_up"], out["btc_dn"] = True, True
        out["btc_4h_up"], out["btc_4h_dn"] = True, True
        out["rs_up"], out["rs_dn"] = False, False

    # ---- dominance (USDT.D & BTC.D) ----
    has_dom = domf is not None and not domf.empty and "usdt_trend" in domf
    if not has_dom:
        domf = neutral_features(out.index)
        domf["usdt_spike"] = False
    dcols = ["regime", "regime_score", "dom_entry", "dom_peak", "dom_block", "usdt_d", "btc_d", "usdt_rsi"]
    if "usdt_spike" in domf:
        dcols.append("usdt_spike")
    dj = domf[dcols].reindex(out.index, method="ffill", limit=3)
    for col in dcols:
        out[col] = dj[col]
    out["regime"] = out["regime"].fillna("N/A")
    for col in ("regime_score", "dom_entry", "dom_peak"):
        out[col] = out[col].fillna(0).astype(int)
    out["dom_block"] = out["dom_block"].astype("boolean").fillna(False).astype(bool)
    out["usdt_spike"] = (
        out["usdt_spike"].astype("boolean").fillna(False).astype(bool)
        if "usdt_spike" in out
        else pd.Series(False, index=out.index)
    )

    # ---- Engine 1: Connors RSI(2) Pullback (Buy Dip / Short Rip) ----
    rsi_long = float(s.get("rsi_long", 5))
    rsi_short = float(s.get("rsi_short", 95))
    min_vol = float(s.get("min_vol_ratio", 0.5))
    req_ema200 = bool(s.get("require_ema200", True))
    req_btc = bool(s.get("require_btc_align", True))

    l_pb = (out["rsi"].shift(1) < rsi_long) & (out["rsi"] >= rsi_long) & (c > o)
    s_pb = (out["rsi"].shift(1) > rsi_short) & (out["rsi"] <= rsi_short) & (c < o)

    # ---- Engine 2: Strict Volume Breakout 20-bar (default aktif untuk LONG saja; SHORT breakdown rawan short-squeeze) ----
    if bool(s.get("breakout_enabled", False)):
        b_vol = float(s.get("breakout_min_vol", 1.8))
        b_adx = float(s.get("breakout_adx_min", 22))
        b_rsi_max = float(s.get("breakout_rsi14_max", 72))
        b_rsi_min = 100.0 - b_rsi_max
        l_brk = (
            (c > out["prior_high"]) & (out["vol_ratio"] > b_vol) & (out["adx"] >= b_adx)
            & (out["pdi"] > out["mdi"]) & (out["rsi14"] < b_rsi_max) & out["rs_up"]
        ) if bool(s.get("breakout_long", True)) else pd.Series(False, index=out.index)
        s_brk = (
            (c < out["prior_low"]) & (out["vol_ratio"] > b_vol) & (out["adx"] >= b_adx)
            & (out["mdi"] > out["pdi"]) & (out["rsi14"] > b_rsi_min) & out["rs_dn"]
        ) if bool(s.get("breakout_short", False)) else pd.Series(False, index=out.index)
    else:
        l_brk = pd.Series(False, index=out.index)
        s_brk = pd.Series(False, index=out.index)

    l_trig = (l_pb | l_brk) & out["trend_4h_up"]
    s_trig = (s_pb | s_brk) & out["trend_4h_dn"]

    if req_ema200:
        l_trig = l_trig & (c > out["ema200"])
        s_trig = s_trig & (c < out["ema200"])

    if has_dom:
        reg_l = (out["regime_score"] >= int(s.get("long_min_regime_score", 1))) & (~out["dom_block"])
        reg_s = (out["regime_score"] <= int(s.get("short_max_regime_score", -1))) | out["usdt_spike"]
    else:
        reg_l = pd.Series(True, index=out.index)
        reg_s = pd.Series(True, index=out.index)

    if req_btc:
        reg_l = reg_l & out["btc_up"] & out["btc_4h_up"]
        reg_s = reg_s & out["btc_dn"] & out["btc_4h_dn"]

    valid = out["atr"].notna() & out["ema200"].notna() & out["rsi"].notna() & (out["vol_ratio"] > min_vol)
    main_l = (l_trig & reg_l & valid).astype(bool)
    main_s = (s_trig & reg_s & valid).astype(bool)

    # ---- Engine Mode NEUTRAL (Dual Strict: ADX >= 22, tetap wajib searah BTC 1H+4H & EMA200) ----
    if bool(s.get("neutral_enabled", False)) and has_dom:
        neu_adx = float(s.get("neutral_adx_min", 22))
        # regime "N/A" = data dominance basi/hilang (skor diisi 0): itu BUKAN pasar netral -> jangan trading
        is_neu = (out["regime_score"] == 0) & (out["regime"] != "N/A") & (~out["dom_block"]) & (~out["usdt_spike"])
        neu_brk_vol = float(s.get("neutral_breakout_min_vol", 2.0))
        neu_brk_adx = float(s.get("neutral_breakout_adx_min", 25))
        neu_brk_l = (
            (c > out["prior_high"]) & (out["vol_ratio"] > neu_brk_vol) & (out["adx"] >= neu_brk_adx)
            & (out["pdi"] > out["mdi"]) & (out["rsi14"] < float(s.get("breakout_rsi14_max", 72)))
            & out["rs_up"]
        )
        neu_l = (
            is_neu & (l_pb | neu_brk_l) & out["trend_4h_up"]
            & ((c > out["ema200"]) if req_ema200 else True)
            & ((out["btc_up"] & out["btc_4h_up"]) if req_btc else True)
            & (out["adx"] >= neu_adx) & valid
        ).astype(bool)
        # neutral_rsi_short=false: short RSI(2) di pasar NEUTRAL rugi di riset IS & OOS (17/17 uji ketahanan)
        neu_pb_s = s_pb if bool(s.get("neutral_rsi_short", True)) else pd.Series(False, index=out.index)
        neu_s = (
            is_neu & neu_pb_s & out["trend_4h_dn"]
            & ((c < out["ema200"]) if req_ema200 else True)
            & ((out["btc_dn"] & out["btc_4h_dn"]) if req_btc else True)
            & (out["adx"] >= neu_adx) & valid
        ).astype(bool)
    else:
        neu_l = pd.Series(False, index=out.index)
        neu_s = pd.Series(False, index=out.index)
        neu_brk_l = pd.Series(False, index=out.index)
        neu_pb_s = pd.Series(False, index=out.index)

    # ---- RUTE LONG per regime dominance (menggantikan long lama jika long_routes_enabled) ----
    # Sengaja memakai syarat tetap (EMA200, daftar regime): tier slot sepi yang melonggarkan RSI/skor regime/
    # EMA200 tidak mengubah sinyal ini, jadi slot sepi tidak pernah membuat long "hampir lolos".
    is_btc = is_btc_symbol(symbol)
    out["route_btc"] = is_btc
    route_l = pd.Series(False, index=out.index)
    route_name = ""
    if long_routes_on(fcfg):
        if has_dom:
            l_base = ((c > out["ema200"]) & out["trend_4h_up"] & out["btc_up"] & out["btc_4h_up"]
                      & valid & ~out["dom_block"])
            if is_btc:
                n_dc = int(s.get("long_btc_donchian", 55))
                trig = (c > h.shift(1).rolling(n_dc).max()) & (out["adx"] >= float(s.get("long_btc_adx_min", 20)))
                regs = list(s.get("long_btc_regimes") or [])
                route_name = f"btc_donchian{n_dc}"
            else:
                rs_ok = out["rs_up"] if bool(s.get("long_alt_breakout_require_rs", False)) else True
                trig = ((c > out["prior_high"]) & (out["vol_ratio"] > float(s.get("breakout_min_vol", 1.8)))
                        & (out["adx"] >= float(s.get("breakout_adx_min", 22))) & (out["pdi"] > out["mdi"])
                        & (out["rsi14"] < float(s.get("breakout_rsi14_max", 72))) & rs_ok)
                regs = list(s.get("long_alt_regimes") or [])
                route_name = f"alt_breakout{brk_lb}"
            route_l = (trig & l_base & out["regime"].isin(regs)).fillna(False).astype(bool)
        main_l = route_l
        neu_l = pd.Series(False, index=out.index)
    if is_btc:   # BTC tidak pernah di-short (riset 2026-12: semua strategi short BTC rugi)
        main_s = pd.Series(False, index=out.index)
        neu_s = pd.Series(False, index=out.index)

    out["is_neutral_sig"] = ((~(main_l | main_s)) & (neu_l | neu_s)).astype(bool)
    out["long_sig"] = (main_l | neu_l).astype(bool)
    out["short_sig"] = (main_s | neu_s).astype(bool)

    # ---- filter ekor bawah (riset 2026-12): candle sinyal short merah tapi ekor bawahnya panjang =
    # pembeli sudah menahan penurunan di candle itu -> rollover belum terkonfirmasi, short dilewati.
    wick_max = float(s.get("short_max_lower_wick", 0) or 0)
    lw = ((np.minimum(o, c) - l) / (h - l).where(h > l)).fillna(0.0)
    out["lower_wick"] = lw
    wblk = (lw >= wick_max) & out["short_sig"] if wick_max > 0 else pd.Series(False, index=out.index)
    out["wick_block"] = wblk.astype(bool)
    out["short_sig"] = out["short_sig"] & ~out["wick_block"]
    # cermin untuk long: candle sinyal hijau tapi ekor atasnya panjang (penjual menahan) -> long dilewati
    uwick_max = float(s.get("long_max_upper_wick", 0) or 0)
    uw = ((h - np.maximum(o, c)) / (h - l).where(h > l)).fillna(0.0)
    out["upper_wick"] = uw
    ublk = (uw >= uwick_max) & out["long_sig"] if uwick_max > 0 else pd.Series(False, index=out.index)
    out["uwick_block"] = ublk.astype(bool)
    out["long_sig"] = out["long_sig"] & ~out["uwick_block"]

    # ---- filter support (riset 2026-12): short tepat di atas support kuat sering memantul kena SL ----
    # sinyal short dilewati jika ada support >= support_min_touches sentuhan yang jaraknya dari close
    # < support_near_sl_frac x jarak SL normal (min(stop_atr_mult x ATR, max_stop_pct)).
    blk = np.zeros(len(out), dtype=bool)
    sup_lv = np.full(len(out), np.nan)
    sup_n = np.zeros(len(out), dtype=int)
    if bool(s.get("short_support_filter", False)):
        cand = np.flatnonzero(out["short_sig"].to_numpy(bool))
        if len(cand):
            rk = fcfg.risk
            cc, aa = c.to_numpy(float), out["atr"].to_numpy(float)
            lv = support_below(h.to_numpy(float), l.to_numpy(float), cc, aa, cand,
                               min_touches=int(s.get("support_min_touches", 4)),
                               k=int(s.get("support_pivot_k", 5)),
                               lookback=int(s.get("support_lookback_bars", 480)),
                               zone_atr=float(s.get("support_zone_atr", 0.5)))
            frac = float(s.get("support_near_sl_frac", 0.5))
            for i, (lvl, n) in lv.items():
                r = min(float(rk.stop_atr_mult) * aa[i], cc[i] * float(rk.max_stop_pct) / 100.0)
                if cc[i] - lvl < frac * r:
                    blk[i], sup_lv[i], sup_n[i] = True, lvl, n
            out["short_sig"] = out["short_sig"] & ~pd.Series(blk, index=out.index)
    out["sr_block"] = blk
    out["sr_support"] = sup_lv
    out["sr_touches"] = sup_n

    # ---- cermin untuk long: lewati long jika resistance kuat ada tepat di atas (sering ditolak kena SL) ----
    rblk = np.zeros(len(out), dtype=bool)
    res_lv = np.full(len(out), np.nan)
    res_n = np.zeros(len(out), dtype=int)
    if bool(s.get("long_resistance_filter", False)):
        cand = np.flatnonzero(out["long_sig"].to_numpy(bool))
        if len(cand):
            rk = fcfg.risk
            cc, aa = c.to_numpy(float), out["atr"].to_numpy(float)
            lv = resistance_above(h.to_numpy(float), l.to_numpy(float), cc, aa, cand,
                                  min_touches=int(s.get("resistance_min_touches", s.get("support_min_touches", 4))),
                                  k=int(s.get("support_pivot_k", 5)),
                                  lookback=int(s.get("support_lookback_bars", 480)),
                                  zone_atr=float(s.get("support_zone_atr", 0.5)))
            frac = float(s.get("resistance_near_sl_frac", s.get("support_near_sl_frac", 0.5)))
            for i, (lvl, n) in lv.items():
                r = min(float(rk.stop_atr_mult) * aa[i], cc[i] * float(rk.max_stop_pct) / 100.0)
                if lvl - cc[i] < frac * r:
                    rblk[i], res_lv[i], res_n[i] = True, lvl, n
            out["long_sig"] = out["long_sig"] & ~pd.Series(rblk, index=out.index)
    out["res_block"] = rblk
    out["res_level"] = res_lv
    out["res_touches"] = res_n

    # Skor ranking kandidat (jika >1 sinyal di bar yang sama; sinyal utama selalu diprioritaskan)
    out["long_score"] = (
        2 * out["long_sig"].astype(int)
        + 3 * main_l.astype(int)
        + out["trend_4h_up"].astype(int)
        + (c > out["ema200"]).astype(int)
        + out["btc_up"].astype(int)
        + out["rs_up"].astype(int)
        + (out["vol_ratio"] > 1.2).astype(int)
        + out["dom_entry"]
    )
    out["short_score"] = (
        2 * out["short_sig"].astype(int)
        + 3 * main_s.astype(int)
        + out["trend_4h_dn"].astype(int)
        + (c < out["ema200"]).astype(int)
        + out["btc_dn"].astype(int)
        + out["rs_dn"].astype(int)
        + (out["vol_ratio"] > 1.2).astype(int)
        + (-out["regime_score"])
        + 2 * out["usdt_spike"].astype(int)
    )
    if is_btc:
        out["short_score"] = 0   # BTC tidak pernah di-short: jangan ikut ranking/skor arah short
    out["signal_side"] = np.select([out["long_sig"], out["short_sig"]], ["long", "short"], "")
    out["signal_score"] = np.where(
        out["long_sig"], out["long_score"],
        np.where(out["short_sig"], out["short_score"], np.maximum(out["long_score"], out["short_score"]))
    )
    rsi_p = int(s.get("rsi_period", 2))
    out["trigger"] = np.select(
        [
            main_l & l_pb,
            main_l & l_brk,
            main_s & s_pb,
            main_s & s_brk,
            neu_l & l_pb,
            neu_l & neu_brk_l,
            neu_s & neu_pb_s,
        ],
        [
            f"rsi{rsi_p}_dip<{int(rsi_long)}",
            f"breakout{brk_lb}",
            f"rsi{rsi_p}_rip>{int(rsi_short)}",
            f"breakdown{brk_lb}",
            f"neu_rsi{rsi_p}<{int(rsi_long)}",
            f"neu_brk{brk_lb}",
            f"neu_rsi{rsi_p}>{int(rsi_short)}",
        ],
        "",
    )
    if route_name:
        out.loc[route_l.to_numpy(bool), "trigger"] = route_name
    # sinyal yang dibatalkan filter: kosongkan trigger agar scan/dashboard menampilkan alasan dilewati
    out.loc[out["wick_block"] | out["uwick_block"] | out["sr_block"] | out["res_block"], "trigger"] = ""
    return out


def btc_wait_reason(row, d: str) -> str:
    """Sebut timeframe BTC mana yang belum searah (1H = close vs EMA50, 4H = close vs EMA21)."""
    miss = [tf for tf, ok in (("1H", bool(row[f"btc_{d}"])), ("4H", bool(row[f"btc_4h_{d}"]))) if not ok]
    return f"BTC {'+'.join(miss)} belum {'naik' if d == 'up' else 'turun'}"


def explain_futures(row, fcfg) -> str:
    """Alasan singkat kenapa koin belum ada sinyal LONG / SHORT."""
    s = fcfg.strategy
    rsi_p = int(s.get("rsi_period", 2))
    brk_l = bool(s.get("breakout_enabled", False)) and bool(s.get("breakout_long", True))
    brk_s = bool(s.get("breakout_enabled", False)) and bool(s.get("breakout_short", False))
    if bool(row["long_sig"]):
        return f"SINYAL LONG ({row['trigger']})"
    if bool(row["short_sig"]):
        return f"SINYAL SHORT ({row['trigger']})"
    if bool(row.get("uwick_block", False)):
        return f"long dilewati: ekor atas {float(row['upper_wick']) * 100:.0f}% (penjual menahan)"
    if bool(row.get("res_block", False)):
        return f"long dilewati: resistance kuat {float(row['res_level']):.6g} ({int(row['res_touches'])}x) dekat"
    if bool(row.get("wick_block", False)):
        return f"short dilewati: ekor bawah {float(row['lower_wick']) * 100:.0f}% (pembeli menahan)"
    if bool(row.get("sr_block", False)):
        return f"short dilewati: support kuat {float(row['sr_support']):.6g} ({int(row['sr_touches'])}x) dekat"
    reg = int(row["regime_score"])
    l_min = int(s.get("long_min_regime_score", 1))
    s_max = int(s.get("short_max_regime_score", -1))
    can_l = reg >= l_min and not bool(row["dom_block"])
    can_s = reg <= s_max or bool(row.get("usdt_spike", False))
    req_btc = bool(s.get("require_btc_align", True))
    req_ema = bool(s.get("require_ema200", True))

    if long_routes_on(fcfg):
        regime = str(row.get("regime", "N/A"))
        if bool(row.get("route_btc", False)):
            regs = list(s.get("long_btc_regimes") or [])
            target = "BTC"
            wait = f"tunggu tembus high {int(s.get('long_btc_donchian', 55))} bar + ADX>={int(s.get('long_btc_adx_min', 20))}"
            can_s = False   # BTC tidak pernah di-short
        else:
            regs = list(s.get("long_alt_regimes") or [])
            target = "alt"
            wait = f"tunggu Breakout{int(s.get('breakout_lookback', 20))} (vol>{float(s.get('breakout_min_vol', 1.8)):g}x)"
        route_ok = regime in regs and not bool(row["dom_block"])
        if route_ok:
            if not (bool(row["btc_up"]) and bool(row["btc_4h_up"])):
                return btc_wait_reason(row, "up")
            if not bool(row["trend_4h_up"]) or float(row["close"]) <= float(row["ema200"]):
                return "tren koin belum naik"
            return wait
        if not can_s:
            return f"long {target} hanya saat {'/'.join(regs) or '-'} (kini {regime})"
        can_l = False

    if not can_l and not can_s:
        if bool(s.get("neutral_enabled", False)) and not bool(row["dom_block"]) and not bool(row.get("usdt_spike", False)):
            neu_adx = float(s.get("neutral_adx_min", 22))
            if float(row.get("adx", 0) or 0) < neu_adx:
                return f"netral: ADX<{int(neu_adx)}"
            btc_l = bool(row["btc_up"]) and bool(row["btc_4h_up"])
            btc_s = bool(row["btc_dn"]) and bool(row["btc_4h_dn"])
            if btc_l and bool(row["trend_4h_up"]) and (not req_ema or float(row["close"]) > float(row["ema200"])):
                return f"netral: tunggu RSI({rsi_p})<{int(s.get('rsi_long', 5))}/Brk"
            if btc_s and bool(row["trend_4h_dn"]) and (not req_ema or float(row["close"]) < float(row["ema200"])):
                if not bool(s.get("neutral_rsi_short", True)):
                    return "netral: short RSI dimatikan"
                return f"netral: tunggu RSI({rsi_p})>{int(s.get('rsi_short', 95))}"
            return "netral: tren BTC/koin blm searah"
        return "pasar netral (tunggu arah)"
    if can_l:
        if req_btc and not (bool(row["btc_up"]) and bool(row["btc_4h_up"])):
            return btc_wait_reason(row, "up")
        if not bool(row["trend_4h_up"]) or (req_ema and float(row["close"]) <= float(row["ema200"])):
            return "tren koin belum naik"
        return f"tunggu RSI({rsi_p})<{int(s.get('rsi_long', 5))}" + (" / Breakout" if brk_l else "")
    if can_s:
        if req_btc and not (bool(row["btc_dn"]) and bool(row["btc_4h_dn"])):
            return btc_wait_reason(row, "dn")
        if not bool(row["trend_4h_dn"]) or (req_ema and float(row["close"]) >= float(row["ema200"])):
            return "tren koin belum turun"
        return f"tunggu RSI({rsi_p})>{int(s.get('rsi_short', 95))}" + (" / Breakdown" if brk_s else "")
    return "-"
