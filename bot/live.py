"""Loop bot 24/7 - mode LIVE (uang asli di OKX).

Satu proses melakukan semuanya:
  - tiap candle 1H tutup : scan universe -> sinyal -> order BUY (market / limit) + kelola exit
  - tiap monitor_seconds : cek SL / TP1 / trailing, cek limit order pending, proses perintah dashboard
  - dashboard web        : http://127.0.0.1:<port> (thread terpisah, hanya membaca state)
"""
from __future__ import annotations

import logging
import time
import traceback

import pandas as pd

from . import console
from .config import ROOT
from .dominance import DominanceFeed, dominance_features
import ccxt

from .exchange import Connection, DataIncomplete, MarketData, OkxBroker, data_incomplete, retry
from .notifier import Notifier
from .risk import Position, after_tp1, check_intrabar, on_candle_close, plan_entry
from .state import Store
from .strategy import compute_signals, explain

log = logging.getLogger("bot")
STOP_FILE = ROOT / "STOP"   # file STOP ada -> tidak ada entry baru (bisa di-toggle dari dashboard)
EQUITY_EVERY_S = 300
EXIT_TXT = {"stop_loss": "kena stop loss", "trail_stop": "trailing stop (kunci profit)",
            "peak": "sinyal puncak", "time_stop": "tidak bergerak 72 jam",
            "manual_close": "ditutup manual"}


class Bot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.mode = cfg.mode
        self.store = Store(self.mode)
        self.md = MarketData()
        if self.mode != "live":
            raise SystemExit("Paket ini hanya mode LIVE. Set `mode: live` di config.yaml.")
        self.broker = OkxBroker(cfg)
        self.dom = DominanceFeed(cfg)
        self.notify = Notifier(cfg)
        self.positions: dict[str, Position] = self.broker.reconcile(self.store.positions())
        for p in self.positions.values():
            self.store.save_position(p)
        self.pending: dict[str, dict] = self.store.get("pending_orders", {})
        self._capital_init()
        self.universe: list[str] = []
        self.universe_ts = 0.0
        self.last_bar: pd.Timestamp | None = None
        self.last_bar_for_print = pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=1)
        self.last_equity_ts = 0.0
        self.last_pos_print = time.time()
        self.started = time.time()

    # ------------------------------------------------------------------
    def run(self):
        ex = self.cfg.get("execution", {})
        cash = self.cash()
        console.banner(self.cfg, cash, len(self.positions))
        self.notify.send(f"Bot start | mode={self.mode.upper()} | order={ex.get('order_type', 'market')} "
                         f"| cash={cash:.2f} {self.cfg.quote} | posisi={len(self.positions)}")
        if self.mode == "live":
            log.warning("MODE LIVE - UANG ASLI. Ctrl+C untuk berhenti.")
        while True:
            try:
                self._refresh_universe()
                now = pd.Timestamp.now(tz="UTC")
                bar = now.floor("1h") - pd.Timedelta(hours=1)   # candle terakhir yang sudah tutup
                ready = (now - now.floor("1h")).total_seconds() >= self.cfg.loop.candle_close_delay_s
                if ready and bar != self.last_bar:
                    self.monitor()          # SL dulu, baru analisa
                    self.last_bar_for_print = bar
                    self.analyze()
                    self.last_bar = bar
                else:
                    self.monitor()
            except KeyboardInterrupt:
                raise
            except (ccxt.NetworkError, DataIncomplete) as e:
                # koneksi putus / data belum lengkap: BUKAN bug. Analisa candle ini belum ditandai
                # selesai -> otomatis diulang di putaran berikutnya. Detail cukup di file log.
                log.info("Putaran ditunda (%s: %s) -> diulang", type(e).__name__, str(e)[-200:])
                if isinstance(e, DataIncomplete):
                    log.warning("%s → analisa diulang sebentar lagi", e)
                self._heartbeat()
                time.sleep(10)
            except Exception as e:  # noqa: BLE001
                log.error("Error loop: %s\n%s", e, traceback.format_exc())
                self._heartbeat(error=f"{type(e).__name__}: {e}")
                time.sleep(10)
            # tidur sampai cek berikutnya ATAU sampai analisa candle berikutnya, mana yang lebih dulu
            now = pd.Timestamp.now(tz="UTC")
            due = now.floor("1h") + pd.Timedelta(seconds=self.cfg.loop.candle_close_delay_s)
            if now >= due:
                due += pd.Timedelta(hours=1)
            to_bar = (due - now).total_seconds()
            time.sleep(max(1.0, min(float(self.cfg.loop.monitor_seconds), to_bar)))

    def _refresh_universe(self):
        if time.time() - self.universe_ts > self.cfg.universe.refresh_hours * 3600 or not self.universe:
            uni = self.md.universe(self.cfg)
            bex = getattr(self.broker, "ex", None)
            if bex is not None:
                # hanya koin yang bisa ditradingkan di akun ini (pair yang di-suspend dibuang)
                retry(bex.load_markets, True)
                skip = [s for s in uni if (bex.markets.get(s) or {}).get("info", {}).get("state") != "live"]
                if skip:
                    log.warning("Tidak bisa ditradingkan di akun %s, dilewati: %s", self.mode, ", ".join(skip))
                uni = [s for s in uni if s not in skip]
            self.universe = uni
            self.universe_ts = time.time()
            log.info("Universe (%d): %s", len(self.universe), ", ".join(self.universe))
            console.universe(self.universe)

    # ------------------------------------------------------------------
    def _capital_init(self):
        """capital.max_usdt: bot bekerja seperti sub-akun dengan modal tetap + PnL trade bot sendiri."""
        self.cap = float(self.cfg.get("capital", {}).get("max_usdt") or 0)
        if self.cap <= 0:
            if self.store.get("capital") is not None:
                self.store.set("capital", None)
            return
        st = self.store.get("capital")
        if not st or float(st["max_usdt"]) != self.cap:
            st = {"max_usdt": self.cap, "since": str(pd.Timestamp.now(tz="UTC"))}
            self.store.set("capital", st)
            log.info("Batas modal bot di-set: %.2f %s (mulai %s)", self.cap, self.cfg.quote, st["since"])

    def capital_base(self) -> float | None:
        """Modal bot saat ini = batas modal + PnL trade bot sejak batas dipasang."""
        if self.cap <= 0:
            return None
        return self.cap + self.store.realized_since(self.store.get("capital")["since"])

    def cash(self) -> float:
        """USDT yang boleh dipakai bot = min(saldo bebas di exchange, sisa modal bot)."""
        free = self.broker.cash()
        base = self.capital_base()
        if base is None:
            return free
        locked = sum(p.cost - p.proceeds for p in self.positions.values())   # modal di posisi terbuka
        reserved = sum(o["value"] for o in self.pending.values())            # modal di limit order
        return max(0.0, min(free, base - locked - reserved))

    def equity(self, prices: dict[str, float] | None = None, cash: float | None = None) -> float:
        if prices is None:
            prices = self.md.last_prices(list(self.positions))
        cash = self.cash() if cash is None else cash
        reserved = sum(o["value"] for o in self.pending.values())   # dana terkunci di limit order
        return cash + reserved + sum(p.qty * prices.get(s, p.entry_price)
                                     for s, p in self.positions.items())

    def _heartbeat(self, kind: str = "monitor", error: str | None = None, cash: float | None = None):
        hb = self.store.get("heartbeat", {})
        hb.update({"mode": self.mode, "pid_started": self.started, f"last_{kind}": time.time(),
                   "universe": self.universe, "paused": STOP_FILE.exists(),
                   "order_type": self.cfg.get("execution", {}).get("order_type", "market")})
        if cash is not None:
            hb["cash"] = cash
        hb["capital_cap"] = self.cap or None
        if error:
            hb["last_error"] = {"ts": time.time(), "msg": error[:300]}
        hb["net"] = Connection.snapshot()
        self.store.set("heartbeat", hb)

    def monitor(self):
        """Tiap monitor_seconds: perintah dashboard, limit pending, SL/TP/trailing, snapshot."""
        self._process_commands()
        syms = list(dict.fromkeys(list(self.positions) + list(self.pending)))
        price_ok = True
        try:
            prices = self.md.last_prices(syms) if syms else {}
        except ccxt.NetworkError:
            prices, price_ok = {}, False   # koneksi putus: posisi dicek lagi di putaran berikutnya
        self._process_pending(prices)
        for sym, p in list(self.positions.items()):
            px = prices.get(sym)
            if px is None:
                continue
            for act in check_intrabar(p, px, px, self.cfg):
                if act[0] == "sell_all":
                    self._sell(p, px, act[2])
                else:
                    self._sell(p, px, "tp1", fraction=act[2])
        if prices or not self.positions:
            self._print_positions(prices)
        cash = self.cash()
        self._heartbeat("monitor", cash=cash)
        # tanpa harga live jangan catat equity (akan memakai harga entry -> kurva salah)
        if price_ok and time.time() - self.last_equity_ts >= EQUITY_EVERY_S:
            self.store.record_equity(self.equity(prices, cash), cash)
            self.last_equity_ts = time.time()

    def _print_positions(self, prices: dict):
        """Tiap loop.position_print_min menit: tabel posisi dengan harga live."""
        every = int(self.cfg.loop.get("position_print_min", 15) or 0)
        if not every or time.time() - self.last_pos_print < every * 60 or not self.positions:
            return
        self.last_pos_print = time.time()
        try:
            console.positions_update(console.spot_position_lines(self.positions, prices, self.cfg), every)
        except Exception as e:  # noqa: BLE001
            log.warning("tampilan posisi gagal: %s", e)

    # ------------------------------------------------------------------
    def _process_commands(self):
        for action, payload in self.store.pop_commands():
            sym = payload.get("symbol")
            if action == "close" and sym in self.positions:
                px = self.md.last_prices([sym]).get(sym)
                if px:
                    log.warning("Perintah dashboard: CLOSE %s", sym)
                    self._sell(self.positions[sym], px, "manual_close")
            elif action == "cancel" and sym in self.pending:
                log.warning("Perintah dashboard: CANCEL limit %s", sym)
                self._finish_pending(sym, cancel=True)
            elif action == "scan_now":
                log.warning("Perintah dashboard: SCAN SEKARANG")
                self.analyze()

    def _process_pending(self, prices: dict[str, float]):
        ex = self.cfg.execution
        for sym, o in list(self.pending.items()):
            try:
                qty, avg, cost, done = self.broker.check_limit(o, prices.get(sym))
            except Exception as e:  # noqa: BLE001
                log.warning("%s: cek limit gagal: %s", sym, e)
                continue
            if done:
                self.pending.pop(sym)
                self.store.set("pending_orders", self.pending)
                if qty > 0:
                    self._open_position(sym, qty, avg, cost, o["meta"])
                else:
                    log.info("%s: limit order ditutup tanpa terisi", sym)
            elif time.time() - o["created"] > ex.limit_timeout_min * 60:
                log.info("%s: limit %.6g tidak terisi dalam %d menit -> dibatalkan", sym, o["limit"],
                         ex.limit_timeout_min)
                console.event("BATAL", sym, f"limit {console.px(o['limit'])} tidak terisi "
                                            f"dalam {ex.limit_timeout_min} mnt")
                self._finish_pending(sym, cancel=True)

    def _finish_pending(self, sym: str, cancel: bool):
        o = self.pending[sym]
        try:
            qty, avg, cost = self.broker.cancel_limit(o)
        except Exception as e:  # noqa: BLE001
            # Order tetap dilacak: jika dilepas sekarang lalu terisi di OKX, koinnya tidak punya stop.
            log.error("%s: cancel limit gagal (dicoba lagi di loop berikutnya): %s", sym, e)
            return
        self.pending.pop(sym, None)
        self.store.set("pending_orders", self.pending)
        if qty > 0:   # terisi sebagian -> tetap dikelola sebagai posisi
            self._open_position(sym, qty, avg, cost, o["meta"])

    # ------------------------------------------------------------------
    def analyze(self):
        """Analisa penuh di setiap candle 1H tutup."""
        cfg = self.cfg
        t0 = time.time()
        domf = None
        if cfg.dominance.enabled:
            dom = self.dom.history(n_bars=400)
            if len(dom) > cfg.dominance.ema_slow + 10:
                domf = dominance_features(dom, cfg)
            else:
                log.warning("Data dominance belum cukup (%d bar) -> netral", len(dom))
        bar = self.last_bar_for_print
        btc = self.md.ohlcv("BTC/USDT", cfg.timeframe, cfg.candles)
        if not len(btc) or btc.index[-1] < bar:
            raise DataIncomplete(f"candle BTC {bar:%H:%M} UTC belum tersedia dari OKX")

        symbols = list(dict.fromkeys(list(self.positions) + self.universe))
        rows, failed = {}, []
        for sym in symbols:
            try:
                df = self.md.ohlcv(sym, cfg.timeframe, cfg.candles)
                if len(df) < 120:
                    continue
                if df.index[-1] < bar:          # candle terakhir belum ada -> jangan pakai data basi
                    failed.append(sym)
                    continue
                rows[sym] = compute_signals(df, btc, domf, cfg).iloc[-1]
            except ccxt.NetworkError as e:
                failed.append(sym)
                log.info("%s: data gagal (koneksi): %s", sym, e)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: gagal analisa: %s", sym, e)
        # data bolong (koneksi putus-sambung) -> ulang seluruh analisa; posisi belum disentuh
        if data_incomplete(failed, symbols, self.positions, bar):
            raise DataIncomplete(f"data {len(failed)}/{len(symbols)} koin belum lengkap "
                                 f"({', '.join(s.split('/')[0] for s in failed[:6])})")

        dom_snap = None
        if domf is not None:
            d = domf.iloc[-1]
            dom_snap = {"ts": str(domf.index[-1]), "usdt_d": float(d.usdt_d), "btc_d": float(d.btc_d),
                        "usdt_trend": int(d.usdt_trend), "btc_trend": int(d.btc_trend),
                        "usdt_rsi": float(d.usdt_rsi), "regime": d.regime,
                        "regime_score": int(d.regime_score), "dom_entry": int(d.dom_entry),
                        "dom_peak": int(d.dom_peak), "block": bool(d.dom_block),
                        "history": [[str(t), r] for t, r in domf.regime.tail(24).items()]}
            log.info("DOMINANCE | USDT.D=%.3f (trend %+d, RSI %.0f) | BTC.D=%.2f (trend %+d) | "
                     "regime=%s | entry_adj=%+d peak_adj=%+d%s", d.usdt_d, d.usdt_trend, d.usdt_rsi,
                     d.btc_d, d.btc_trend, d.regime, d.dom_entry, d.dom_peak,
                     " | BLOK ENTRY" if d.dom_block else "")
        self.store.set("dominance", dom_snap)

        # ---- exit / update posisi terbuka ----
        # Hanya SEKALI per candle: analisa yang diulang (gangguan jaringan, restart, scan dashboard)
        # tidak boleh menambah bars_held lagi (time stop jadi terlalu cepat).
        bar_key = str(self.last_bar_for_print)
        manage = self.store.get("last_managed_bar") != bar_key
        for sym, p in list(self.positions.items()):
            row = rows.get(sym)
            if row is None or not manage:
                continue
            res = on_candle_close(p, row, cfg)
            if res:
                self._sell(p, float(row["close"]), res[1])
            else:
                self.store.save_position(p)
                log.info("HOLD %s | close=%.6g stop=%.6g peak=%d %s | bars=%d%s", sym, row["close"],
                         p.stop, row["peak_score"], row["peak_flags"], p.bars_held,
                         " | TIGHT" if p.tight else "")
        if manage:
            self.store.set("last_managed_bar", bar_key)

        # ---- snapshot scan untuk dashboard ----
        if rows:
            scan = pd.DataFrame(rows).T
            scan = scan.sort_values("entry_score", ascending=False)
            log.info("Top skor:\n%s", scan[["close", "entry_score", "buy", "trig_type", "rsi",
                                            "vol_ratio", "peak_score"]].head(8).to_string())
            self.store.set("last_scan", {"ts": time.time(), "rows": [
                {"symbol": s, "close": float(r["close"]), "score": int(r["entry_score"]),
                 "buy": bool(r["buy"]), "trigger": r["trig_type"], "rsi": float(r["rsi"]),
                 "vol_ratio": float(r["vol_ratio"]), "trend_4h": bool(r["trend_4h"]),
                 "peak": int(r["peak_score"]), "peak_flags": r["peak_flags"]}
                for s, r in scan.iterrows()]})

        # ---- ringkasan di terminal ----
        slots = cfg.risk.max_open_positions - len(self.positions) - len(self.pending)
        note = "entry di-pause" if STOP_FILE.exists() else "slot posisi penuh" if slots <= 0 else ""
        console.analysis(self.last_bar_for_print, dom_snap, rows, self.positions, cfg, explain,
                         entry_allowed=not note, entry_note=note)

        # ---- entry baru ----
        if cfg.dominance.enabled and domf is None:
            # edge strategi bergantung pada filter dominance -> tanpa data, jangan buka posisi
            log.warning("Data dominance tidak tersedia -> entry baru dilewati (posisi lama tetap dikelola)")
        else:
            self._entries(rows)
        cash = self.cash()
        self._heartbeat("analyze", cash=cash)
        eq = self.equity(cash=cash)
        log.info("Analisa selesai %.1fs | equity=%.2f | posisi=%d | pending=%d", time.time() - t0,
                 eq, len(self.positions), len(self.pending))
        console.footer(len(self.positions), cfg.risk.max_open_positions, len(self.pending), eq, cash,
                       cfg.quote, time.time() - t0)
        self.last_pos_print = time.time()   # tabel posisi baru saja tampil di analisa

    def _entries(self, rows):
        cfg, rk = self.cfg, self.cfg.risk
        if STOP_FILE.exists():
            log.warning("Entry di-PAUSE (file STOP / tombol dashboard) -> tidak ada entry baru")
            return
        prices = {s: float(r["close"]) for s, r in rows.items()}
        eq = self.equity(prices)
        today = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%d")
        if self.store.get("day") != today:
            self.store.set("day", today)
            self.store.set("day_start_equity", eq)
        start = self.store.get("day_start_equity", eq)
        if eq < start * (1 - rk.daily_loss_limit_pct / 100):
            log.warning("Daily loss limit tercapai (%.2f -> %.2f) -> stop entry hari ini", start, eq)
            return
        cooldown = self.store.get("cooldown", {})
        now = pd.Timestamp.now(tz="UTC")
        cands = [(r["entry_score"], r["vol_ratio"], s, r) for s, r in rows.items()
                 if r["buy"] and s not in self.positions and s not in self.pending
                 and s != "BTC/USDT"
                 and self.md.allowed(s, cfg)          # tidak pernah entry saham tokenized
                 and pd.Timestamp(cooldown.get(s, "1970-01-01T00:00:00Z")) <= now]
        cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
        ex = cfg.execution
        for score, _, sym, row in cands:
            if len(self.positions) + len(self.pending) >= rk.max_open_positions:
                break
            cash = self.cash()
            price = float(row["close"])
            plan = plan_entry(price, float(row["atr"]), eq, cash, cfg)
            if not plan:
                log.info("%s: sinyal BUY tapi sizing tidak layak (cash=%.2f)", sym, cash)
                console.event("SKIP", sym, f"sinyal BUY dilewati: dana bebas {cash:.2f} {cfg.quote} "
                                           f"tidak cukup untuk order min {rk.min_order_usdt} {cfg.quote}")
                continue
            value, _, r = plan
            meta = {"r": r, "score": int(score), "regime": str(row["regime"]),
                    "trigger": str(row["trig_type"])}
            try:
                if ex.order_type == "limit":
                    limit = price * (1 - ex.limit_offset_pct / 100)
                    o = self.broker.limit_buy(sym, value, limit)
                    o.update({"created": time.time(), "meta": meta, "signal_price": price})
                    self.pending[sym] = o
                    self.store.set("pending_orders", self.pending)
                    self.notify.send(f"LIMIT BUY {sym} [{self.mode}] @ {o['limit']:.6g} "
                                     f"({o['value']:.2f} {cfg.quote}) | skor {score} | "
                                     f"batal otomatis {ex.limit_timeout_min} menit")
                    console.event("LIMIT", sym, f"pasang beli @ {console.px(o['limit'])} · "
                                                f"{o['value']:.2f} {cfg.quote} · batal otomatis "
                                                f"{ex.limit_timeout_min} mnt")
                else:
                    qty, fill, cost = self.broker.buy(sym, value, price)
                    if qty > 0:
                        self._open_position(sym, qty, fill, cost, meta)
            except Exception as e:  # noqa: BLE001
                log.error("%s: BUY gagal: %s", sym, e)
                console.event("GAGAL", sym, f"BUY gagal: {e}")

    def _open_position(self, sym: str, qty: float, fill: float, cost: float, meta: dict):
        r = meta["r"]
        stop = fill - r          # stop disesuaikan dengan harga fill sebenarnya
        p = Position(symbol=sym, entry_time=str(pd.Timestamp.now(tz="UTC")), entry_price=fill,
                     qty=qty, initial_qty=qty, stop=stop, r=r, cost=cost,
                     entry_score=meta["score"], regime=meta["regime"], trigger=meta["trigger"],
                     highest_close=fill)
        self.positions[sym] = p
        self.store.save_position(p)
        console.event("BUY", sym, f"@ {console.px(fill)} · {cost:.2f} {self.cfg.quote} · "
                                  f"SL {console.px(stop)} ({(stop / fill - 1) * 100:.1f}%) · "
                                  f"TP1 {console.px(fill + self.cfg.risk.tp1_r * r)}")
        self.notify.send(
            f"BUY {sym} [{self.mode}]\nharga {fill:.6g} | nilai {cost:.2f} {self.cfg.quote}\n"
            f"skor {meta['score']} | trigger {meta['trigger']} | regime {meta['regime']}\n"
            f"SL {stop:.6g} ({(stop / fill - 1) * 100:.1f}%) | TP1 {fill + self.cfg.risk.tp1_r * r:.6g}")

    def _sell(self, p: Position, price: float, reason: str, fraction: float | None = None):
        qty = p.qty * fraction if fraction else p.qty
        try:
            sold, fill, proceeds = self.broker.sell(p.symbol, qty, price)
        except Exception as e:  # noqa: BLE001
            log.error("%s: SELL gagal: %s", p.symbol, e)
            return
        if sold <= 0:
            if fraction is None and p.qty * price >= max(float(self.cfg.risk.min_order_usdt), 1.0):
                # Bukan debu: saldo koin belum bebas (terkunci order lain / respons saldo kosong).
                # Posisi TETAP dikelola (stop tetap aktif) dan dicoba jual lagi di loop berikutnya.
                log.error("%s: SELL %s tidak terisi (saldo koin tidak bebas?) -> posisi tetap dikelola, "
                          "dicoba lagi", p.symbol, reason)
                console.event("GAGAL", p.symbol, f"SELL {reason} tidak terisi -> dicoba lagi")
                self.store.save_position(p)
                return
            if fraction is None:   # sisa debu di bawah min order -> anggap selesai
                log.warning("%s: sisa %.8f di bawah minimum order -> posisi ditutup (debu tertinggal)",
                            p.symbol, p.qty)
                sold = p.qty
            else:                  # separuh posisi terlalu kecil untuk dijual -> cukup kunci impas
                after_tp1(p, self.cfg)
                self.store.save_position(p)
                log.warning("%s: TP1 terlalu kecil untuk dijual parsial -> stop dipindah ke impas", p.symbol)
                return
        p.qty -= sold
        p.proceeds += proceeds
        if fraction is None and p.qty * fill >= max(self.cfg.risk.min_order_usdt, 1.0):
            # SELL hanya terisi sebagian -> sisa koin tetap dikelola, dicoba jual lagi di loop berikutnya
            self.store.save_position(p)
            log.warning("%s: SELL baru terisi %.8f, sisa %.8f tetap dikelola", p.symbol, sold, p.qty)
            return
        if fraction and p.qty > 1e-12:
            after_tp1(p, self.cfg)
            self.store.save_position(p)
            console.event("TP1", p.symbol, f"jual {fraction * 100:.0f}% @ {console.px(fill)} · "
                                           f"stop naik ke {console.px(p.stop)} "
                                           + ("(sisa posisi tidak bisa rugi)" if p.stop >= p.entry_price else ""))
            self.notify.send(f"TP1 {p.symbol} [{self.mode}] jual {fraction * 100:.0f}% @ {fill:.6g} "
                             f"| SL -> {p.stop:.6g}")
            return
        pnl = p.proceeds - p.cost
        now = pd.Timestamp.now(tz="UTC")
        self.store.record_trade({
            "symbol": p.symbol, "entry_time": p.entry_time, "exit_time": str(now),
            "entry_price": p.entry_price, "exit_price": fill, "qty": p.initial_qty, "cost": p.cost,
            "proceeds": p.proceeds, "pnl": pnl, "pnl_pct": pnl / p.cost * 100,
            "r_multiple": pnl / (p.initial_qty * p.r) if p.r else 0, "bars": p.bars_held,
            "reason": reason, "regime": p.regime, "entry_score": p.entry_score, "trigger": p.trigger})
        cd = self.store.get("cooldown", {})
        cd[p.symbol] = str(now + pd.Timedelta(hours=self.cfg.risk.cooldown_bars))
        self.store.set("cooldown", cd)
        self.store.delete_position(p.symbol)
        self.positions.pop(p.symbol, None)
        pct = pnl / p.cost * 100
        why = EXIT_TXT.get(reason.split("(")[0], reason)
        if reason in ("stop_loss", "trail_stop") and fill < p.stop * 0.997:
            why += f" · harga sudah {(fill / p.stop - 1) * 100:.1f}% lewat SL (gap / koneksi sempat putus)"
        console.event("SELL", p.symbol, f"@ {console.px(fill)} · {why} · "
                      + console.pnl_c(pnl, f"PnL {pnl:+.2f} {self.cfg.quote} ({pct:+.2f}%)"))
        self.notify.send(f"SELL {p.symbol} [{self.mode}] @ {fill:.6g} | {reason}\n"
                         f"PnL {pnl:+.2f} {self.cfg.quote} ({pnl / p.cost * 100:+.2f}%)")
