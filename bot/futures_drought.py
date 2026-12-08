"""Slot "hari sepi" (drought slot) Futures - dipakai IDENTIK oleh backtest dan bot live.

Jika sampai jam `cut_hour_wib` (default 14:00 WIB) belum ada posisi yang dibuka pada hari WIB itu,
bot boleh membuka SATU trade "hampir lolos" berukuran `size_mult` (default 0.5x) di slot tersendiri
(tidak memakai jatah max_open_positions). Sinyal "hampir lolos" = sinyal dari aturan strategi yang sama
dengan beberapa syarat dilonggarkan, dicoba berurutan (tier pertama yang memberi sinyal dipakai):
  1. RSI(2) 15/85            2. tanpa syarat BTC 1H+4H     3. regime dominance 0 boleh
  4. tanpa syarat EMA200     5. RSI(2) 15/85 + tanpa BTC   6. (mulai `last_resort_hour_wib`, 20:00 WIB)
                                                             RSI(2) 25/75 + tanpa BTC + regime 0
Hanya untuk koin yang TIDAK punya sinyal normal di candle itu, tidak sedang ada posisi / cooldown.
Exit, SL/TP, cooldown dan batas rugi harian sama dengan trade normal.

Matikan kapan saja:  config.yaml -> futures.drought.enabled: false
Riset (IS 2026-01..08 / OOS 2026-08..12, dengan exit E2): hari ada trade 72% -> 97%, WR 54% -> 58%,
PnL OOS +56 -> +62 USDT. Trade "hampir lolos" sendiri hanya sedikit untung (OOS WR 56%, +9.8 USDT).
"""
from __future__ import annotations

import copy

import pandas as pd

WIB = pd.Timedelta(hours=7)

# (dipakai mulai jam: "cut" atau "last"), override kunci futures.strategy
TIERS = [
    ("cut", {"rsi_long": 15, "rsi_short": 85}),
    ("cut", {"require_btc_align": False}),
    ("cut", {"long_min_regime_score": 0, "short_max_regime_score": 0}),
    ("cut", {"require_ema200": False}),
    ("cut", {"rsi_long": 15, "rsi_short": 85, "require_btc_align": False}),
    ("last", {"rsi_long": 25, "rsi_short": 75, "require_btc_align": False,
              "long_min_regime_score": 0, "short_max_regime_score": 0}),
]
NEAR = "near"   # penanda di FuturesPosition.notes


def drought_cfg(fcfg) -> dict | None:
    d = fcfg.get("drought") or {}
    if not bool(d.get("enabled", False)):
        return None
    return {
        "cut": int(d.get("cut_hour_wib", 14)),
        "last": int(d.get("last_resort_hour_wib", 20)),
        "mult": float(d.get("size_mult", 0.5)),
        "slots": int(d.get("slots", 1)),
    }


def tier_hours(dc: dict) -> list[int]:
    return [dc["cut"] if when == "cut" else dc["last"] for when, _ in TIERS]


def relaxed_fcfg(fcfg, overrides: dict):
    """Salinan fcfg dengan kunci strategy dilonggarkan (fcfg asli tidak diubah)."""
    f = copy.deepcopy(fcfg)
    for k, v in overrides.items():
        f["strategy"][k] = v      # f.strategy (Cfg.__getattr__) mengembalikan salinan -> tulis via dict
    return f


def wib_date(bar: pd.Timestamp):
    """Tanggal WIB dari label candle 1H yang baru tutup (sama dengan cara riset menghitung hari)."""
    return (bar + WIB).date()


def in_drought(bar: pd.Timestamp, last_entry_wib_date, dc: dict | None) -> bool:
    if not dc:
        return False
    tw = bar + WIB
    return str(tw.date()) != str(last_entry_wib_date or "") and tw.hour >= dc["cut"]


def is_near(p) -> bool:
    return NEAR in (getattr(p, "notes", None) or [])


def near_candidate(rows_by_tier: list, bar: pd.Timestamp, dc: dict):
    """rows_by_tier: list (per tier) baris sinyal 1 koin pada candle `bar` (None jika tidak ada), atau
    fungsi get(j) -> baris (dihitung malas: tier berikutnya hanya dihitung jika tier sebelumnya kosong).
    Return (rank_score, vol_ratio, side, row, tier_index) dari tier pertama yang memberi sinyal, atau None."""
    hr = (bar + WIB).hour
    get = rows_by_tier if callable(rows_by_tier) else (lambda j: rows_by_tier[j])
    for j, hour in enumerate(tier_hours(dc)):
        if hr < hour:
            continue
        r = get(j)
        if r is None:
            continue
        if bool(r["long_sig"]):
            return int(r["long_score"]) - 100 - 10 * j, float(r["vol_ratio"]), "long", r, j
        if bool(r["short_sig"]):
            return int(r["short_score"]) - 100 - 10 * j, float(r["vol_ratio"]), "short", r, j
    return None


def scale_plan(plan: dict, dc: dict, fcfg) -> dict | None:
    """Ukuran trade hampir-lolos = size_mult x rencana normal; None jika margin < min_margin_usdt."""
    p = dict(plan)
    p["notional"] *= dc["mult"]
    p["margin"] *= dc["mult"]
    if p["margin"] < float(fcfg.risk.get("min_margin_usdt", 5.0)):
        return None
    return p
