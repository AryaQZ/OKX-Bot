"""Dashboard web lokal untuk memantau bot: equity, PnL, posisi, order pending, trade, dominance.

Hanya MEMBACA state SQLite + harga publik OKX. Aksi (close / cancel / pause / scan) dikirim
sebagai perintah ke antrian dan dieksekusi oleh loop bot -> eksekusi tetap satu pintu.
"""
from __future__ import annotations

import base64
import json
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import ROOT, futures_store_name, okx_demo
from .state import Store

log = logging.getLogger("dashboard")
STOP_FILE = ROOT / "STOP"
STOP_FUTURES_FILE = ROOT / "STOP_FUTURES"
HTML_FILE = Path(__file__).with_name("dashboard.html")


class _Prices:
    """Harga terakhir dengan cache 5 detik (ccxt publik terpisah dari bot)."""

    TTL = 5   # detik; sama dengan interval refresh halaman

    def __init__(self, is_futures: bool = False):
        # cap waktu PER SIMBOL: tiap koin diperbarui sendiri-sendiri
        self.is_futures = is_futures
        self.md, self.cache, self.ts, self.lock = None, {}, {}, threading.Lock()

    def get(self, symbols: list[str]) -> dict[str, float]:
        if not symbols:
            return {}
        with self.lock:
            now = time.time()
            stale = [s for s in symbols if now - self.ts.get(s, 0.0) > self.TTL]
            if stale:
                try:
                    if self.md is None:
                        if self.is_futures:
                            from .futures_exchange import FuturesMarketData
                            self.md = FuturesMarketData()
                        else:
                            from .exchange import MarketData
                            self.md = MarketData()
                    fresh = self.md.last_prices(stale, tries=1)   # halaman tidak boleh menunggu retry
                    self.cache.update(fresh)
                    for s in fresh:
                        self.ts[s] = now
                except Exception as e:  # noqa: BLE001
                    log.info("harga dashboard gagal (pakai harga terakhir): %s", e)
            return {s: self.cache[s] for s in symbols if s in self.cache}


def build_state(cfg, store: Store, prices: _Prices) -> dict:
    from .risk import pnl_at
    now = time.time()
    pos = store.positions()
    pending = store.get("pending_orders", {}) or {}
    px = prices.get(list(dict.fromkeys(list(pos) + list(pending))))
    hb = store.get("heartbeat", {}) or {}
    cash = float(hb.get("cash") or 0.0)

    positions, mkt_value, upnl_total = [], 0.0, 0.0
    for s, p in pos.items():
        last = px.get(s, p.entry_price)
        value = p.qty * last
        pnl = value + p.proceeds - p.cost                 # termasuk hasil TP1 parsial
        mkt_value += value
        upnl_total += pnl
        positions.append({
            "symbol": s, "entry_time": p.entry_time, "entry_price": p.entry_price, "last": last,
            "qty": p.qty, "value": value, "cost": p.cost, "pnl": pnl, "pnl_pct": pnl / p.cost * 100,
            "r_now": pnl / (p.initial_qty * p.r) if p.r else 0, "stop": p.stop,
            "stop_dist_pct": (p.stop / last - 1) * 100,
            "tp1": p.entry_price + cfg.risk.tp1_r * p.r, "tp1_done": p.tp1_done, "tight": p.tight,
            "bars": p.bars_held, "regime": p.regime, "trigger": p.trigger, "score": p.entry_score,
            "r": p.r, "pnl_sl": pnl_at(p, p.stop, cfg),
            "pnl_tp1": pnl_at(p, p.entry_price + cfg.risk.tp1_r * p.r, cfg)})
    reserved = sum(o["value"] for o in pending.values())
    pend = [{"symbol": s, "limit": o["limit"], "value": o["value"], "last": px.get(s),
             "age_min": (now - o["created"]) / 60,
             "timeout_min": cfg.get("execution", {}).get("limit_timeout_min", 0)}
            for s, o in pending.items()]

    summ = store.trade_summary()
    equity = cash + reserved + mkt_value
    cap = store.get("capital")
    if cap:                                   # batas modal aktif -> return dihitung dari batas itu
        start = float(cap["max_usdt"])
    else:
        start = None
    curve = store.equity_history()
    if not start and curve:
        start = curve[0][1]
    last_mon = hb.get("last_monitor", 0)
    return {
        "mode": cfg.mode, "quote": cfg.quote, "now": now,
        "bot": {"alive": now - last_mon < max(180, 3 * cfg.loop.monitor_seconds),
                "last_monitor": last_mon, "last_analyze": hb.get("last_analyze"),
                "started": hb.get("pid_started"), "last_error": hb.get("last_error"),
                "order_type": hb.get("order_type", cfg.get("execution", {}).get("order_type")),
                "universe": hb.get("universe", [])},
        "paused": STOP_FILE.exists(),
        "net": hb.get("net") or {},
        "account": {"equity": equity, "cash": cash, "reserved": reserved, "in_positions": mkt_value,
                    "open_pnl": upnl_total, "start": start,
                    "total_return_pct": (equity / start - 1) * 100 if start else None, **summ},
        "limits": {"max_positions": cfg.risk.max_open_positions,
                   "max_position_usdt": float(cfg.risk.get("max_position_usdt") or 0),
                   "daily_loss_limit_pct": cfg.risk.daily_loss_limit_pct,
                   "day_start_equity": store.get("day_start_equity")},
        "positions": sorted(positions, key=lambda x: x["pnl_pct"], reverse=True),
        "pending": pend,
        "trades": store.trades(100),
        "equity_curve": curve,
        "dominance": store.get("dominance"),
        "scan": store.get("last_scan"),
    }


def build_futures_state(cfg, store: Store, prices: _Prices) -> dict:
    from .futures_risk import futures_pnl_at, futures_unrealized_pnl
    from .futures_daily import is_daily
    fcfg = cfg.futures
    now = time.time()
    pos = store.positions()
    px = prices.get(list(pos))
    hb = store.get("heartbeat", {}) or {}
    cash = float(hb.get("cash") or 0.0)

    positions, margin_total, upnl_total = [], 0.0, 0.0
    for s, p in pos.items():
        last = px.get(s, p.entry_price)
        upnl = futures_unrealized_pnl(p, last)
        pnl = p.realized_pnl + upnl
        margin_total += p.margin
        upnl_total += upnl
        sgn_dir = 1.0 if p.side == "long" else -1.0
        positions.append({
            "symbol": s, "side": p.side, "leverage": p.leverage,
            "sl_on_exchange": bool(p.sl_algo_id), "tp1_on_exchange": bool(getattr(p, "tp1_algo_id", "")),
            "entry_time": p.entry_time, "entry_price": p.entry_price, "last": last,
            "qty": p.qty, "value": p.qty * last, "cost": p.initial_margin, "margin": p.margin,
            "pnl": pnl, "pnl_pct": pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0,
            "r_now": pnl / (p.initial_qty * p.r) if p.r else 0.0,
            "stop": p.stop, "stop_dist_pct": sgn_dir * (p.stop / last - 1) * 100.0,
            "tp1": p.tp1, "tp2": p.tp2, "tp1_done": p.tp1_done, "tight": False,
            "daily": is_daily(p),     # long harian: tanpa TP, SL ikut naik tiap hari
            "bars": p.bars_held, "regime": p.regime, "trigger": p.trigger, "score": p.entry_score,
            "r": p.r, "pnl_sl": futures_pnl_at(p, p.stop, fcfg),
            "pnl_tp1": 0.0 if is_daily(p) else futures_pnl_at(p, p.tp1, fcfg),
        })

    summ = store.trade_summary()
    equity = cash + margin_total + upnl_total
    cap = store.get("capital")
    start = float(cap["max_usdt"]) if cap else None
    curve = store.equity_history()
    if not start and curve:
        start = curve[0][1]
    last_mon = hb.get("last_monitor", 0)
    return {
        "mode": "futures", "is_futures": True, "demo": okx_demo(cfg), "quote": cfg.quote, "now": now,
        "bot": {"alive": now - last_mon < max(180, 3 * cfg.loop.monitor_seconds),
                "last_monitor": last_mon, "last_analyze": hb.get("last_analyze"),
                "started": hb.get("pid_started"), "last_error": hb.get("last_error"),
                "order_type": hb.get("order_type", f"isolated {fcfg.risk.leverage}x"),
                "universe": hb.get("universe", [])},
        "paused": STOP_FUTURES_FILE.exists(),
        "net": hb.get("net") or {},
        "account": {"equity": equity, "cash": cash, "reserved": 0.0, "in_positions": margin_total,
                    "open_pnl": upnl_total, "start": start,
                    "total_return_pct": (equity / start - 1) * 100 if start else None, **summ},
        "limits": {"max_positions": int(fcfg.risk.max_open_positions),
                   "max_position_usdt": float(fcfg.risk.get("max_margin_usdt") or 0),
                   "max_margin_pct": float(fcfg.risk.get("max_margin_pct") or 0),
                   "equity_use_pct": float(fcfg.risk.get("equity_use_pct") or 100),
                   "leverage": float(fcfg.risk.leverage),
                   "daily_loss_limit_pct": float(fcfg.risk.daily_loss_limit_pct),
                   "day_start_equity": store.get("day_start_equity")},
        "strategy_info": {
            "name": f"DUAL ENGINE: Connors RSI({int(fcfg.strategy.get('rsi_period', 2))}) + Breakout{int(fcfg.strategy.get('breakout_lookback', 20))} · Tren 4H + EMA{int(fcfg.strategy.get('ema_trend', 200))} + BTC + Dom",
            "ema_trend": int(fcfg.strategy.get("ema_trend", 200)),
            "rsi_period": int(fcfg.strategy.get("rsi_period", 2)),
            "rsi_long": int(fcfg.strategy.get("rsi_long", 5)),
            "rsi_short": int(fcfg.strategy.get("rsi_short", 95)),
            "breakout_enabled": bool(fcfg.strategy.get("breakout_enabled", False)),
            "breakout_long": bool(fcfg.strategy.get("breakout_long", True)),
            "breakout_short": bool(fcfg.strategy.get("breakout_short", False)),
            "breakout_lookback": int(fcfg.strategy.get("breakout_lookback", 20)),
            "breakout_min_vol": float(fcfg.strategy.get("breakout_min_vol", 1.8)),
            "breakout_adx_min": int(fcfg.strategy.get("breakout_adx_min", 22)),
            "long_min_regime": int(fcfg.strategy.get("long_min_regime_score", 1)),
            "short_max_regime": int(fcfg.strategy.get("short_max_regime_score", -1)),
            "leverage": float(fcfg.risk.leverage),
            "max_margin_usdt": float(fcfg.risk.get("max_margin_usdt") or 0),
            "max_margin_pct": float(fcfg.risk.get("max_margin_pct") or 0),
            "equity_use_pct": float(fcfg.risk.get("equity_use_pct") or 100),
            "risk_pct": float(fcfg.risk.risk_per_trade_pct),
            "stop_atr": float(fcfg.risk.stop_atr_mult),
            "max_stop_pct": float(fcfg.risk.max_stop_pct),
            "min_stop_pct": float(fcfg.risk.get("min_stop_pct") or 0),
            "tp1_r": float(fcfg.risk.tp1_r),
            "tp1_pct": int(round(float(fcfg.risk.tp1_fraction) * 100)),
            "tp2_r": float(fcfg.risk.tp2_r) if fcfg.risk.get("tp2_r") else None,
            "trail_atr": float(fcfg.risk.trail_atr_mult),
            "max_hold_bars": int(fcfg.risk.max_hold_bars),
            "monitor_seconds": int(cfg.loop.monitor_seconds),
        },
        "positions": sorted(positions, key=lambda x: x["pnl_pct"], reverse=True),
        "pending": [],
        "trades": store.trades(100),
        "equity_curve": curve,
        "dominance": store.get("dominance"),
        "scan": store.get("last_scan"),
    }


def make_handler(cfg, token: str, prices: _Prices, futures: bool = False):
    dcfg = (cfg.futures.get("dashboard", {}) if futures else cfg.get("dashboard", {})) or {}
    password = str(dcfg.get("password") or "")
    stop_path = STOP_FUTURES_FILE if futures else STOP_FILE

    def _open_store():
        if futures:
            from .futures_risk import FuturesPosition
            return Store(futures_store_name(cfg), pos_cls=FuturesPosition)
        return Store(cfg.mode)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # senyapkan log akses
            pass

        def _auth_ok(self) -> bool:
            if not password:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    _, pw = base64.b64decode(h[6:]).decode().split(":", 1)
                    return secrets.compare_digest(pw, password)
                except Exception:  # noqa: BLE001
                    return False
            return False

        def _send(self, code: int, body: bytes, ctype: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            if code == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="bot"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self._auth_ok():
                return self._send(401, b"auth required", "text/plain")
            if self.path in ("/", "/index.html"):
                html = HTML_FILE.read_text(encoding="utf-8").replace("__TOKEN__", token)
                return self._send(200, html.encode(), "text/html; charset=utf-8")
            if self.path.startswith("/api/state"):
                st = _open_store()
                try:
                    state = build_futures_state(cfg, st, prices) if futures else build_state(cfg, st, prices)
                finally:
                    st.db.close()
                body = json.dumps(state, default=str).encode()
                return self._send(200, body)
            self._send(404, b"{}")

        def do_POST(self):
            if not self._auth_ok():
                return self._send(401, b"auth required", "text/plain")
            if not secrets.compare_digest(self.headers.get("X-Bot-Token", ""), token):
                return self._send(403, b'{"error":"token"}')
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}")
            st = _open_store()
            try:
                if self.path == "/api/close":
                    st.add_command("close", {"symbol": data["symbol"]})
                elif self.path == "/api/cancel":
                    st.add_command("cancel", {"symbol": data["symbol"]})
                elif self.path == "/api/scan":
                    st.add_command("scan_now", {})
                elif self.path == "/api/pause":
                    if data.get("paused"):
                        stop_path.write_text("paused from dashboard\n", encoding="utf-8")
                    elif stop_path.exists():
                        stop_path.unlink()
                else:
                    return self._send(404, b"{}")
            finally:
                st.db.close()
            self._send(200, b'{"ok":true}')

    return H


def start_dashboard(cfg, background: bool = True, futures: bool = False):
    d = (cfg.futures.get("dashboard", {}) if futures else cfg.get("dashboard", {})) or {}
    host = d.get("host", "127.0.0.1")
    port = int(d.get("port", 8788 if futures else 8787))
    if host not in ("127.0.0.1", "localhost") and not d.get("password"):
        log.warning("Dashboard dibuka ke jaringan (%s) TANPA password - isi dashboard.password!", host)
    srv = ThreadingHTTPServer((host, port), make_handler(cfg, secrets.token_urlsafe(24), _Prices(futures), futures))
    log.info("Dashboard%s: http://%s:%d", " Futures" if futures else "", "127.0.0.1" if host == "0.0.0.0" else host, port)
    if background:
        threading.Thread(target=srv.serve_forever, daemon=True, name="dashboard").start()
        return srv
    srv.serve_forever()
