"""Filter berita ekonomi terjadwal AS yang efeknya BESAR ke crypto (FOMC, CPI, NFP, PCE).

Rilis data besar AS sering membuat harga melonjak tiba-tiba, bahkan SEBELUM jam rilis (posisi ditutup /
dipasang menjelang berita). Kejadian 2026-12-15: short dibuka 18:00 WIB, PPI rilis 20:30 WIB, lonjakan
19:00-20:00 WIB membuat satu posisi kena SL.

Aturan: tidak membuka posisi BARU mulai `pre_hours` jam sebelum rilis s/d `post_minutes` menit sesudahnya.
Posisi yang sudah terbuka tetap dikelola seperti biasa (SL/TP di server OKX).

Sumber jadwal: kalender Forex Factory (JSON publik, minggu ini + minggu depan), disimpan di
data/news_calendar.json dan disegarkan tiap `refresh_hours` jam. Jika sumber gagal, cache lama dipakai.
Jika tidak ada data sama sekali, entry TIDAK diblokir (dicatat di log) supaya bot tidak berhenti total.
"""
from __future__ import annotations

import json
import logging
import time

import pandas as pd
import requests

from .config import DATA_DIR

log = logging.getLogger(__name__)

URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",
]
CACHE = DATA_DIR / "news_calendar.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; trading-bot news filter)"}
WIB = pd.Timedelta(hours=7)

DEFAULTS = {
    "enabled": False,
    "pre_hours": 3.0,
    "post_minutes": 30.0,
    "currencies": ["USD"],
    # label impact Forex Factory yang SEMUA beritanya dihindari ([] = hanya pakai daftar kata di bawah)
    "impacts": [],
    # berita yang dihindari jika judulnya mengandung kata ini (apa pun label impact-nya)
    "include_keywords": ["Federal Funds Rate", "FOMC Statement", "FOMC Press Conference",
                         "CPI", "Non-Farm Employment Change", "Unemployment Rate", "Average Hourly Earnings",
                         "PCE Price Index"],
    # ... kecuali judulnya mengandung kata ini (ADP = data tenaga kerja swasta, efek kecil)
    "exclude_keywords": ["ADP"],
    "refresh_hours": 6.0,
}


def news_cfg(fcfg) -> dict:
    c = dict(DEFAULTS)
    c.update(dict(fcfg.get("news_filter") or {}))
    return c


class NewsFilter:
    def __init__(self, fcfg):
        self.cfg = news_cfg(fcfg)
        self.events: list[dict] = []
        self.fetched_at = 0.0
        self._load_cache()

    @property
    def enabled(self) -> bool:
        return bool(self.cfg["enabled"])

    # ---------- data ----------
    def _load_cache(self) -> None:
        try:
            if CACHE.exists():
                d = json.loads(CACHE.read_text(encoding="utf-8"))
                self.events = d.get("events", [])
                self.fetched_at = float(d.get("fetched_at", 0))
        except Exception as e:  # noqa: BLE001
            log.warning("Cache kalender berita rusak (%s), diabaikan", e)

    def refresh(self, force: bool = False) -> None:
        if not force and self.events and time.time() - self.fetched_at < float(self.cfg["refresh_hours"]) * 3600:
            return
        got, ok = [], False
        for url in URLS:
            try:
                r = requests.get(url, headers=UA, timeout=15)
                if r.status_code == 200:
                    got += r.json()
                    ok = True
                else:
                    log.info("Kalender berita %s: HTTP %s", url.rsplit("/", 1)[-1], r.status_code)
            except Exception as e:  # noqa: BLE001
                log.info("Kalender berita %s gagal: %s", url.rsplit("/", 1)[-1], e)
        if not ok:
            log.warning("Kalender berita tidak bisa diambil -> pakai cache (%d event)", len(self.events))
            return
        seen, events = set(), []
        for e in got:
            key = (e.get("title"), e.get("country"), e.get("date"))
            if key in seen:
                continue
            seen.add(key)
            events.append({k: e.get(k) for k in ("title", "country", "date", "impact", "forecast", "previous")})
        self.events, self.fetched_at = events, time.time()
        try:
            CACHE.parent.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps({"fetched_at": self.fetched_at, "events": events}), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            log.info("Simpan cache kalender berita gagal: %s", e)

    # ---------- aturan ----------
    def relevant(self) -> list[tuple[pd.Timestamp, dict]]:
        """Event yang dihindari, (waktu UTC, event) urut waktu."""
        c = self.cfg
        cur = {x.upper() for x in c["currencies"]}
        imp = {x.lower() for x in c["impacts"]}
        kws = [k.lower() for k in c["include_keywords"]]
        excl = [k.lower() for k in (c.get("exclude_keywords") or [])]
        out = []
        for e in self.events:
            if str(e.get("country", "")).upper() not in cur:
                continue
            title = str(e.get("title", ""))
            tl = title.lower()
            if any(k in tl for k in excl):
                continue
            if str(e.get("impact", "")).lower() not in imp and not any(k in tl for k in kws):
                continue
            try:
                t = pd.Timestamp(e["date"]).tz_convert("UTC")
            except Exception:  # noqa: BLE001
                continue
            out.append((t, e))
        out.sort(key=lambda x: x[0])
        return out

    def window(self, t: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
        return (t - pd.Timedelta(hours=float(self.cfg["pre_hours"])),
                t + pd.Timedelta(minutes=float(self.cfg["post_minutes"])))

    def blocking(self, now: pd.Timestamp | None = None) -> list[tuple[pd.Timestamp, dict]]:
        """Event yang jendela larangannya sedang aktif sekarang."""
        if not self.enabled:
            return []
        self.refresh()
        now = now or pd.Timestamp.now(tz="UTC")
        return [(t, e) for t, e in self.relevant() if self.window(t)[0] <= now < self.window(t)[1]]

    def upcoming(self, hours: float = 24.0, now: pd.Timestamp | None = None) -> list[tuple[pd.Timestamp, dict]]:
        if not self.enabled:
            return []
        self.refresh()
        now = now or pd.Timestamp.now(tz="UTC")
        return [(t, e) for t, e in self.relevant() if now <= self.window(t)[1] and t <= now + pd.Timedelta(hours=hours)]

    def skip_note(self, now: pd.Timestamp | None = None) -> str:
        """'' jika boleh entry; selain itu alasan singkat (WIB) untuk log & Telegram."""
        blk = self.blocking(now)
        if not blk:
            return ""
        names = ", ".join(sorted({str(e["title"]) for _, e in blk}))
        t_last = max(t for t, _ in blk)
        until = self.window(t_last)[1]
        return f"berita {names} rilis {fmt_wib(t_last)} -> entry baru ditunda s/d {fmt_wib(until)}"


def fmt_wib(t: pd.Timestamp) -> str:
    return (t.tz_convert("UTC") + WIB).strftime("%d %b %H:%M WIB")
