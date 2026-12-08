"""USDT.D & BTC.D -> rezim pasar untuk altcoin.

Logika korelasi (altcoin spot):
  USDT.D turun  = uang keluar dari stablecoin masuk ke crypto  -> bullish
  USDT.D naik   = orang pindah ke stablecoin (risk-off)        -> bearish
  BTC.D turun   = altcoin outperform BTC                       -> bullish alt
  BTC.D naik    = uang terkonsentrasi di BTC, alt tertinggal    -> bearish alt

  +--------------+----------------+---------------+-----------------+
  |              | BTC.D turun    | BTC.D flat    | BTC.D naik      |
  +--------------+----------------+---------------+-----------------+
  | USDT.D turun | ALTSEASON  +3  | RISK_ON   +2  | BTC_LED     +1  |
  | USDT.D flat  | ALT_ROTATE +1  | NEUTRAL    0  | BTC_DOMINANT -1 |
  | USDT.D naik  | RISK_OFF   -2  | RISK_OFF  -2  | ALT_BLEED   -4  |
  +--------------+----------------+---------------+-----------------+

Sinyal pembalikan (USDT.D bergerak berlawanan dengan harga alt):
  USDT.D RSI keluar dari overbought  -> sering = BOTTOM alt  (bonus entry)
  USDT.D RSI keluar dari oversold    -> sering = PUNCAK alt  (sinyal jual)
  USDT.D spike naik cepat            -> risk-off mendadak     (blok entry + sinyal jual)
"""
from __future__ import annotations

import logging
import os
import time

import pandas as pd
import requests

from . import indicators as ta
from .config import DATA_DIR
from .tvfeed import fetch_tv_ohlc

log = logging.getLogger(__name__)

REGIMES = {
    (-1, -1): ("ALTSEASON", 3), (-1, 0): ("RISK_ON", 2), (-1, 1): ("BTC_LED", 1),
    (0, -1): ("ALT_ROTATE", 1), (0, 0): ("NEUTRAL", 0), (0, 1): ("BTC_DOMINANT", -1),
    (1, -1): ("RISK_OFF", -2), (1, 0): ("RISK_OFF", -2), (1, 1): ("ALT_BLEED", -4),
}


class DominanceFeed:
    """Mengambil histori USDT.D & BTC.D per jam. Hasil: DataFrame kolom usdt_d, btc_d."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.source = cfg.dominance.source
        self.cache = DATA_DIR / "dominance_1h.csv"
        self.cg_file = DATA_DIR / "dominance_coingecko.csv"

    # ---------------- TradingView ----------------
    @staticmethod
    def _tv_pair(interval: str, n_bars: int) -> pd.DataFrame:
        u = fetch_tv_ohlc("USDT.D", "CRYPTOCAP", interval, n_bars, timeout=40)["close"].rename("usdt_d")
        b = fetch_tv_ohlc("BTC.D", "CRYPTOCAP", interval, n_bars, timeout=40)["close"].rename("btc_d")
        return pd.concat([u, b], axis=1).dropna()

    def _from_tradingview(self, n_bars: int) -> pd.DataFrame:
        df = self._tv_pair("1h", n_bars)
        df = df[df.index + pd.Timedelta(hours=1) <= pd.Timestamp.now(tz="UTC")]  # buang candle berjalan
        if n_bars > len(df) + 24:
            # TradingView (tanpa login) membatasi histori 1H (~55 hari). Untuk backtest,
            # periode sebelumnya diisi dari bar 2H: bar 2H [T, T+2) tutup bersamaan dengan
            # bar 1H berlabel T+1, jadi nilainya baru dipakai mulai T+1 (tanpa look-ahead).
            h2 = self._tv_pair("2h", 5000)
            h2 = h2[h2.index + pd.Timedelta(hours=2) <= pd.Timestamp.now(tz="UTC")]
            h2.index = h2.index + pd.Timedelta(hours=1)
            grid = pd.date_range(h2.index[0], df.index[0] - pd.Timedelta(hours=1), freq="1h")
            older = h2.reindex(grid, method="ffill")
            df = pd.concat([older, df]).sort_index()
            df = df[~df.index.duplicated(keep="last")]
        return df.tail(n_bars)

    # ---------------- CoinGecko (fallback) ----------------
    def snapshot_coingecko(self) -> None:
        """Simpan snapshot dominance saat ini. Free API hanya memberi nilai 'sekarang',
        jadi histori terbentuk seiring bot berjalan (butuh ~48 jam sebelum akurat)."""
        r = requests.get("https://api.coingecko.com/api/v3/global", timeout=15)
        r.raise_for_status()
        pct = r.json()["data"]["market_cap_percentage"]
        row = pd.DataFrame({"usdt_d": [pct.get("usdt")], "btc_d": [pct.get("btc")]},
                           index=pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")], name="ts"))
        row.to_csv(self.cg_file, mode="a", header=not self.cg_file.exists())

    def _from_coingecko(self) -> pd.DataFrame:
        try:
            self.snapshot_coingecko()
        except Exception as e:  # noqa: BLE001
            log.warning("CoinGecko snapshot gagal: %s", e)
        if not self.cg_file.exists():
            return pd.DataFrame(columns=["usdt_d", "btc_d"])
        df = pd.read_csv(self.cg_file, index_col=0, parse_dates=True)
        df.index = pd.to_datetime(df.index, utc=True)
        return df.resample("1h").last().ffill().dropna()

    # ---------------- public ----------------
    def history(self, n_bars: int = 500) -> pd.DataFrame:
        if self.source == "tradingview":
            for attempt in range(3):
                try:
                    df = self._from_tradingview(n_bars)
                    self._update_cache(df)
                    return df
                except Exception as e:  # noqa: BLE001
                    log.warning("TradingView dominance gagal (percobaan %d): %s", attempt + 1, e)
                    time.sleep(3)
            cached = self._read_cache()
            if cached is not None and len(cached) > 60:
                log.warning("Memakai cache dominance (terakhir %s)", cached.index[-1])
                return cached.tail(n_bars)
            log.warning("Fallback ke CoinGecko snapshot")
        return self._from_coingecko().tail(n_bars)

    def _read_cache(self) -> pd.DataFrame | None:
        if not self.cache.exists():
            return None
        try:
            df = pd.read_csv(self.cache, index_col=0, parse_dates=True)
            df.index = pd.to_datetime(df.index, utc=True)
            return df[["usdt_d", "btc_d"]].dropna()
        except Exception as e:  # noqa: BLE001  (file rusak/terpotong: abaikan, akan ditulis ulang)
            log.warning("Cache dominance rusak (%s) -> diabaikan", e)
            return None

    def _update_cache(self, df: pd.DataFrame) -> None:
        old = self._read_cache()
        if old is not None:
            df = pd.concat([old, df])
            df = df[~df.index.duplicated(keep="last")].sort_index()
        # Tulis atomik (file sementara + replace): bot Spot & Futures bisa menulis bersamaan,
        # dan proses yang mati di tengah penulisan tidak boleh meninggalkan CSV terpotong.
        tmp = self.cache.with_name(f"{self.cache.stem}.{os.getpid()}.tmp")
        df.to_csv(tmp)
        os.replace(tmp, self.cache)


def _trend(s: pd.Series, d) -> pd.Series:
    fast, slow = ta.ema(s, d.ema_fast), ta.ema(s, d.ema_slow)
    diff_pct = (fast - slow) / slow * 100
    slope = fast.diff(d.slope_bars)
    up = (diff_pct > d.flat_threshold_pct) & (slope > 0)
    dn = (diff_pct < -d.flat_threshold_pct) & (slope < 0)
    return pd.Series(0, index=s.index).mask(up, 1).mask(dn, -1)


def dominance_features(dom: pd.DataFrame, cfg) -> pd.DataFrame:
    """Fitur per jam: regime, dom_entry (bonus/penalti skor entry), dom_peak (skor puncak)."""
    d = cfg.dominance
    out = pd.DataFrame(index=dom.index)
    out["usdt_d"], out["btc_d"] = dom["usdt_d"], dom["btc_d"]
    out["usdt_trend"] = _trend(dom["usdt_d"], d)
    out["btc_trend"] = _trend(dom["btc_d"], d)

    regime = [REGIMES[(u, b)] for u, b in zip(out["usdt_trend"], out["btc_trend"])]
    out["regime"] = [r[0] for r in regime]
    out["regime_score"] = [r[1] for r in regime]

    ursi = ta.rsi(dom["usdt_d"], d.rsi_period)
    out["usdt_rsi"] = ursi
    # USDT.D baru saja turun dari overbought (dalam 6 bar terakhir sempat > high)
    was_high = (ursi.rolling(6).max() > d.usdt_rsi_high)
    out["usdt_top_rev"] = was_high & ta.crossed_below(ursi, d.usdt_rsi_high - 8)
    # USDT.D baru saja naik dari oversold -> potensi puncak alt
    was_low = (ursi.rolling(6).min() < d.usdt_rsi_low)
    out["usdt_bottom_rev"] = was_low & ta.crossed_above(ursi, d.usdt_rsi_low + 8)
    out["usdt_spike"] = dom["usdt_d"].pct_change(3) * 100 > d.usdt_spike_pct

    out["dom_entry"] = (out["regime_score"] + 2 * out["usdt_top_rev"].astype(int)
                        - 3 * out["usdt_spike"].astype(int))
    out["dom_peak"] = (2 * out["usdt_bottom_rev"].astype(int) + 2 * out["usdt_spike"].astype(int)
                       + 2 * (out["regime"] == "ALT_BLEED").astype(int)
                       + 1 * (out["regime"] == "RISK_OFF").astype(int))
    out["dom_block"] = out["usdt_spike"] | (
        (out["regime"] == "ALT_BLEED") & bool(d.block_on_alt_bleed))
    return out


def neutral_features(index: pd.DatetimeIndex) -> pd.DataFrame:
    """Dipakai jika dominance dimatikan / datanya belum cukup."""
    return pd.DataFrame({"regime": "N/A", "regime_score": 0, "dom_entry": 0, "dom_peak": 0,
                         "dom_block": False, "usdt_d": float("nan"), "btc_d": float("nan"),
                         "usdt_rsi": float("nan")}, index=index)
