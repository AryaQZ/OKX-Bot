"""Minimal TradingView websocket client untuk mengambil OHLC historis.

Dipakai untuk index dominance (CRYPTOCAP:USDT.D, CRYPTOCAP:BTC.D) yang tidak
tersedia di OKX. Tanpa login (unauthorized_user_token) -> maks ~5000 bar.
Ini endpoint tidak resmi; kalau gagal, bot fallback ke CoinGecko (lihat dominance.py).
"""
from __future__ import annotations

import json
import random
import re
import string
import time

import pandas as pd
from websocket import create_connection

WS_URL = "wss://data.tradingview.com/socket.io/websocket"
HEADERS = {"Origin": "https://www.tradingview.com"}

INTERVALS = {"1m": "1", "5m": "5", "15m": "15", "30m": "30", "1h": "60",
             "2h": "120", "4h": "240", "1d": "1D"}


def _sid(prefix: str) -> str:
    return prefix + "".join(random.choices(string.ascii_lowercase, k=12))


def _frame(func: str, params: list) -> str:
    body = json.dumps({"m": func, "p": params}, separators=(",", ":"))
    return f"~m~{len(body)}~m~{body}"


def fetch_tv_ohlc(symbol: str, exchange: str = "CRYPTOCAP", interval: str = "1h",
                  n_bars: int = 500, timeout: float = 20.0) -> pd.DataFrame:
    """Return DataFrame index=UTC datetime, kolom open/high/low/close/volume."""
    ws = create_connection(WS_URL, header=HEADERS, timeout=timeout)
    try:
        chart = _sid("cs_")
        sym = json.dumps({"symbol": f"{exchange}:{symbol}", "adjustment": "splits"})
        for f, p in [
            ("set_auth_token", ["unauthorized_user_token"]),
            ("chart_create_session", [chart, ""]),
            ("resolve_symbol", [chart, "symbol_1", "=" + sym]),
            ("create_series", [chart, "s1", "s1", "symbol_1",
                               INTERVALS[interval], min(n_bars, 5000)]),
        ]:
            ws.send(_frame(f, p))

        rows: list = []
        prev_count = -1
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = ws.recv()
            # heartbeat harus dibalas agar koneksi tidak diputus
            for hb in re.findall(r"~m~\d+~m~(~h~\d+)", msg):
                ws.send(f"~m~{len(hb)}~m~{hb}")
            if "symbol_error" in msg or "critical_error" in msg:
                raise RuntimeError(f"TradingView error untuk {symbol}: {msg[:300]}")
            for part in re.split(r"~m~\d+~m~", msg):
                if '"timescale_update"' not in part:
                    continue
                for bar in json.loads(part)["p"][1].get("s1", {}).get("s", []):
                    v = bar["v"]
                    rows.append(v[:5] + [v[5] if len(v) > 5 else 0.0])
            if "series_completed" in msg:
                # data dikirim bertahap -> minta lagi sampai n_bars tercapai / tidak bertambah
                if len(rows) >= n_bars or len(rows) == prev_count:
                    break
                prev_count = len(rows)
                ws.send(_frame("request_more_data", [chart, "s1", n_bars - len(rows)]))
    finally:
        ws.close()

    if not rows:
        raise RuntimeError(f"TradingView tidak mengembalikan data untuk {symbol}")

    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="s", utc=True)
    return df.drop_duplicates("ts").set_index("ts").sort_index()


if __name__ == "__main__":
    for s in ("USDT.D", "BTC.D"):
        d = fetch_tv_ohlc(s, n_bars=100)
        print(s, len(d), d.index[0], "->", d.index[-1])
        print(d.tail(3))
