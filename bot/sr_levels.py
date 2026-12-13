"""Support/resistance horizontal dari pivot 1H (tanpa look-ahead).

Pivot high/low k candle (titik balik) baru DIKETAHUI k candle setelahnya. Pivot dalam `lookback` candle
terakhir dikelompokkan: dua pivot satu level jika selisihnya <= zone_atr x ATR. Kekuatan level =
jumlah pivot (sentuhan) di level itu; pivot high & low dihitung sama (support jebol jadi resistance).

Dipakai filter short (riset 2026-12): short di atas support kuat (>= 4 sentuhan) yang jaraknya
< 0.5x jarak SL lebih sering memantul kena SL -> sinyal short dilewati.
"""
from __future__ import annotations

import numpy as np


def pivots(h: np.ndarray, l: np.ndarray, k: int = 5):
    """(known_idx, value) semua pivot high & low; known_idx = candle saat pivot sudah terkonfirmasi."""
    n = len(h)
    ki, vals = [], []
    for j in range(k, n - k):
        if h[j] == h[j - k:j + k + 1].max():
            ki.append(j + k); vals.append(h[j])
        if l[j] == l[j - k:j + k + 1].min():
            ki.append(j + k); vals.append(l[j])
    return np.asarray(ki, dtype=int), np.asarray(vals, dtype=float)


def support_below(h, l, c, atr, idx, min_touches: int = 4, k: int = 5,
                  lookback: int = 480, zone_atr: float = 0.5) -> dict[int, tuple[float, int]]:
    """Untuk tiap candle i di idx: support terdekat di bawah close[i] dengan >= min_touches sentuhan,
    memakai pivot yang sudah diketahui s/d candle i. Return {i: (level, sentuhan)} (hanya yang ada)."""
    h, l, c, atr = (np.asarray(x, dtype=float) for x in (h, l, c, atr))
    ki, vals = pivots(h, l, k)
    out: dict[int, tuple[float, int]] = {}
    for i in idx:
        a = atr[i]
        if not np.isfinite(a):
            continue
        m = (ki <= i) & (ki > i - lookback)
        v = vals[m]
        if len(v) < min_touches:
            continue
        cnt = (np.abs(v[:, None] - v[None, :]) <= zone_atr * a).sum(1)
        ok = (cnt >= min_touches) & (v < c[i])
        if ok.any():
            j = int(np.argmax(np.where(ok, v, -np.inf)))
            out[int(i)] = (float(v[j]), int(cnt[j]))
    return out


def resistance_above(h, l, c, atr, idx, min_touches: int = 4, k: int = 5,
                     lookback: int = 480, zone_atr: float = 0.5) -> dict[int, tuple[float, int]]:
    """Cermin support_below: resistance terdekat di ATAS close[i] dengan >= min_touches sentuhan."""
    h, l, c, atr = (np.asarray(x, dtype=float) for x in (h, l, c, atr))
    ki, vals = pivots(h, l, k)
    out: dict[int, tuple[float, int]] = {}
    for i in idx:
        a = atr[i]
        if not np.isfinite(a):
            continue
        m = (ki <= i) & (ki > i - lookback)
        v = vals[m]
        if len(v) < min_touches:
            continue
        cnt = (np.abs(v[:, None] - v[None, :]) <= zone_atr * a).sum(1)
        ok = (cnt >= min_touches) & (v > c[i])
        if ok.any():
            j = int(np.argmin(np.where(ok, v, np.inf)))
            out[int(i)] = (float(v[j]), int(cnt[j]))
    return out
