"""Loop bot Futures 24/7 - mode LIVE (OKX USDT Perpetual SWAP, Isolated Margin Long & Short).

Terpisah penuh dari bot Spot:
  - State SQLite : data/state_futures.db
  - Pause file   : STOP_FUTURES
  - Dashboard    : http://127.0.0.1:8788
  - Proteksi     : 2-OCO langsung di server OKX (SL+TP1 50% & SL+TP2 50%) + amend atomik
                   + self-healing cek pending algo + backup monitor 60 detik.
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal
import traceback

import ccxt
import pandas as pd

from . import console
from .config import ROOT, futures_store_name, okx_demo, okx_mode_label
from .dominance import DominanceFeed, dominance_features
from .exchange import Connection, DataIncomplete, data_incomplete, retry
from .futures_exchange import FuturesMarketData, OkxFuturesBroker
from .futures_risk import (
    FuturesPosition,
    after_futures_tp1,
    check_futures_intrabar,
    entry_fcfg_for,
    futures_pnl_at,
    futures_unrealized_pnl,
    on_futures_candle_close,
    plan_futures_entry,
    regime_size_mult,
)
from .futures_strategy import (BTC_SWAP, btc_long_route_on, btc_wait_reason, compute_futures_signals,
                               explain_futures, is_btc_symbol, long_routes_on)
from . import futures_drought as fd
from . import futures_daily as fdl
from .news_filter import NewsFilter, fmt_wib
from .notifier import Notifier
from .state import Store

log = logging.getLogger("futures")
STOP_FUTURES_FILE = ROOT / "STOP_FUTURES"
EQUITY_EVERY_S = 300
ALGO_VERIFY_EVERY_S = 300
EXIT_TXT = {
    "stop_loss": "kena stop loss",
    "exchange_sl": "kena stop loss di server OKX",
    "trail_stop": "trailing stop (kunci profit)",
    "tp2": "take profit TP2 (server OKX)",
    "time_stop": "tidak bergerak 60 jam",
    "manual_close": "ditutup manual",
}


class FuturesBot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.fcfg = cfg.futures
        self._stop_reason = ""          # diisi oleh signal handler -> loop berhenti di titik aman
        self._err_streak = 0
        self._last_err_alert = 0.0
        self._alerted: set[str] = set()
        self._entry_skip_note = ""
        self._last_oi_skips: list = []
        self.store = Store(futures_store_name(cfg), pos_cls=FuturesPosition)
        # simbol yang SL server-nya belum sama dengan SL bot (disimpan -> tetap dicoba ulang setelah restart)
        self._stale_bracket: set[str] = set(self.store.get("stale_bracket", []) or [])
        self.md = FuturesMarketData()
        self.broker = OkxFuturesBroker(cfg, require_futures_acct=True)
        self.dom = DominanceFeed(cfg)
        self.notify = Notifier(cfg)
        self.news = NewsFilter(self.fcfg)   # jeda entry di sekitar rilis berita ekonomi AS
        self.positions, closed_offline = self.broker.reconcile(self.store.positions())
        for p_closed in closed_offline:
            self._record_external_close(p_closed)
        # TP1 yang terisi saat bot offline harus terdeteksi DULU (SL ke breakeven, ukuran OCO benar)
        # sebelum OCO yang hilang dipasang ulang.
        self._sync_exchange({})
        self._verify_and_heal_algos(force=True)
        self._capital_init()
        self._seed_last_entry_day()
        self.universe: list[str] = []
        self.universe_ts = 0.0
        self.last_bar: pd.Timestamp | None = None
        self.last_bar_for_print = pd.Timestamp.now(tz="UTC").floor("1h") - pd.Timedelta(hours=1)
        self.last_equity_ts = 0.0
        self.last_algo_check_ts = time.time()
        self.last_pos_print = time.time()
        self._last_pos_report_slot: int | None = None
        self.started = time.time()

    # ------------------------------------------------------------------
    def run(self):
        cash = self.cash()
        self._print_banner(cash)
        self.notify.send(
            f"Futures Bot start | {okx_mode_label(self.cfg)} ISOLATED {self.fcfg.risk.leverage}x | "
            f"cash={cash:.2f} {self.cfg.quote} | posisi={len(self.positions)}"
        )
        log.warning("MODE FUTURES %s (ISOLATED %sx) - %s. Ctrl+C untuk berhenti.", okx_mode_label(self.cfg),
                    self.fcfg.risk.leverage, "UANG VIRTUAL (OKX Demo)" if okx_demo(self.cfg) else "UANG ASLI")
        self._install_signal_handlers()
        try:
            self._loop()
        finally:
            why = self._stop_reason or "proses berhenti tidak normal"
            log.warning("Futures Bot berhenti: %s", why)
            if self._stop_reason:   # berhenti disengaja -> watchdog tidak mengirim alert "loop macet"
                try:
                    hb = self.store.get("heartbeat", {}) or {}
                    hb["stopped"] = {"ts": time.time(), "why": why}
                    self.store.set("heartbeat", hb)
                except Exception:  # noqa: BLE001
                    pass
            self.notify.send(f"⛔ Futures Bot BERHENTI ({why}) | posisi terbuka={len(self.positions)} "
                             f"(SL/TP tetap aktif di server OKX)")

    def _install_signal_handlers(self):
        """SIGTERM (systemctl stop/restart), SIGHUP (SSH putus) & Ctrl+C -> berhenti di titik aman,
        bukan di tengah order (mis. setelah fill tapi sebelum posisi disimpan / OCO dipasang)."""
        import signal

        def _handler(signum, _frame):
            if self._stop_reason:          # sinyal kedua -> paksa keluar
                raise KeyboardInterrupt
            self._stop_reason = f"sinyal {signal.Signals(signum).name}"
            log.warning("Menerima %s -> bot berhenti setelah langkah yang sedang berjalan selesai",
                        self._stop_reason)

        for name in ("SIGTERM", "SIGHUP", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handler)
                except (ValueError, OSError):   # bukan main thread / tidak didukung OS
                    pass

    def _on_loop_error(self, msg: str):
        """Error beruntun dikirim ke Telegram (maks 1x per 30 menit) agar tidak gagal diam-diam."""
        self._err_streak += 1
        try:
            self._heartbeat(error=msg)
        except Exception as e:  # noqa: BLE001  (mis. SQLite terkunci) jangan sampai mematikan loop
            log.error("heartbeat gagal: %s", e)
        if self._err_streak >= 3 and time.time() - self._last_err_alert > 1800:
            self._last_err_alert = time.time()
            self.notify.send(f"⚠ Futures Bot error {self._err_streak}x berturut-turut: {msg[:300]}")

    def _loop(self):
        while not self._stop_reason:
            try:
                try:
                    self._refresh_universe()
                except Exception as e:  # noqa: BLE001  (gagal refresh universe tidak boleh melewatkan monitor SL)
                    log.warning("Refresh universe gagal (%s: %s) -> pakai universe lama", type(e).__name__, e)
                now = pd.Timestamp.now(tz="UTC")
                bar = now.floor("1h") - pd.Timedelta(hours=1)
                ready = (now - now.floor("1h")).total_seconds() >= self.cfg.loop.candle_close_delay_s
                if ready and bar != self.last_bar:
                    self.monitor()
                    self.last_bar_for_print = bar
                    self.analyze()
                    self.last_bar = bar
                else:
                    self.monitor()
                self._err_streak = 0
            except KeyboardInterrupt:
                self._stop_reason = self._stop_reason or "Ctrl+C"
                raise
            except (ccxt.NetworkError, DataIncomplete) as e:
                log.info("Putaran ditunda (%s: %s) -> diulang", type(e).__name__, str(e)[-200:])
                if isinstance(e, DataIncomplete):
                    log.warning("%s → analisa diulang sebentar lagi", e)
                self._on_loop_error(f"{type(e).__name__}: {str(e)[-200:]}")
                self._sleep(10)
                continue
            except Exception as e:  # noqa: BLE001
                log.error("Error loop Futures: %s\n%s", e, traceback.format_exc())
                self._on_loop_error(f"{type(e).__name__}: {e}")
                self._sleep(10)
                continue
            now = pd.Timestamp.now(tz="UTC")
            due = now.floor("1h") + pd.Timedelta(seconds=self.cfg.loop.candle_close_delay_s)
            if now >= due:
                due += pd.Timedelta(hours=1)
            to_bar = (due - now).total_seconds()
            self._sleep(max(1.0, min(float(self.cfg.loop.monitor_seconds), to_bar)))

    def _sleep(self, seconds: float):
        """Tidur yang bisa dipotong oleh sinyal berhenti (cek tiap 1 detik)."""
        end = time.time() + seconds
        while not self._stop_reason and time.time() < end:
            time.sleep(min(1.0, max(0.0, end - time.time())))

    def _print_banner(self, cash: float):
        d = self.fcfg.get("dashboard", {})
        rk = self.fcfg.risk
        st = self.fcfg.strategy
        cap = float(self.fcfg.capital.get("max_usdt") or 0)
        oi_txt = (
            f" + OI 24j>{float(st.get('oi_min_change_24h_pct', -3.0)):g}%"
            if bool(st.get("oi_filter_enabled", False)) else ""
        )
        short_brk_txt = " / Breakdown" if bool(st.get("breakout_enabled", False)) and bool(st.get("breakout_short", False)) else ""
        long_brk_txt = " / Breakout" if bool(st.get("breakout_enabled", False)) and bool(st.get("breakout_long", True)) else ""
        lines = [
            console.c("═" * console.W, "d"),
            f" {console.c('OKX FUTURES BOT (LONG & SHORT)', 'b')}   mode {console.c(okx_mode_label(self.cfg), 'y' if okx_demo(self.cfg) else 'r', 'b')}   "
            f"ISOLATED {rk.leverage}x",
            f" Modal bot  : {cash:,.2f} {self.cfg.quote}"
            + (console.c(f"  (dibatasi max_usdt = {cap:,.0f})", "d") if cap else "")
            + f"   ·   posisi {len(self.positions)}/{rk.max_open_positions}",
            self._banner_sizing_line(rk),
            f" Strategi   : DUAL ENGINE — Connors RSI({int(st.get('rsi_period', 2))}) + Breakout{int(st.get('breakout_lookback', 20))} · Tren 4H + EMA{st.get('ema_trend', 200)} + BTC + Dom{oi_txt}",
            f" Entry      : Risk-On → {console.c('LONG', 'g', 'b')} (RSI<{int(st.rsi_long)} mantul{long_brk_txt}) · "
            f"Risk-Off → {console.c('SHORT', 'r', 'b')} (RSI>{int(st.rsi_short)} turun{short_brk_txt})",
            f" Exit cepat : {console.c('2-OCO (SL+TP1 & SL+TP2) real-time server OKX', 'c')} (0 dtk, tangkap wick) · "
            f"backup {self.cfg.loop.monitor_seconds} dtk · Trail {rk.trail_atr_mult} ATR/1H",
            self._banner_daily_line(),
            (f" Dashboard  : " + console.c(f"http://127.0.0.1:{d.get('port', 8788)}", "c"))
            if d.get("enabled", True) else " Dashboard  : nonaktif",
            " " + (console.c("UANG VIRTUAL (OKX DEMO) · FUTURES ISOLATED", "y", "b") if okx_demo(self.cfg)
               else console.c("UANG ASLI · FUTURES ISOLATED", "r", "b")) + f" · posMode: {self.broker.pos_mode}",
            console.c("═" * console.W, "d"),
        ]
        console.out.info("\n".join(lines))

    def _banner_daily_line(self) -> str:
        dc = fdl.daily_cfg(self.fcfg)
        if not dc:
            return " Long harian: nonaktif"
        return (f" Long harian: AKTIF · tembus tertinggi {dc['breakout_days']} hari (BTC > rata-rata "
                f"{dc['btc_sma_days']} hari) · risiko {dc['risk_pct']:g}%/trade · maks {dc['max_positions']} posisi · "
                f"tanpa TP, SL ikut naik")

    def _banner_sizing_line(self, rk) -> str:
        """Baris porsi di banner: risiko & margin maks dasar, lalu pengali per kondisi (regime_size_mult)."""
        q = self.cfg.quote
        risk, mmax = float(rk.risk_per_trade_pct), float(rk.get("max_margin_usdt") or 0)
        mpct, use = float(rk.get("max_margin_pct") or 0), float(rk.get("equity_use_pct") or 100)
        if mmax > 0:
            cap_of = lambda k: f"{mmax * k:,.0f}"                      # noqa: E731
            base = f" Porsi      : risiko {risk:g}%/trade · maks {mmax:,.0f} {q} margin/trade"
        else:
            cap_of = lambda k: f"{mpct * k:.0f}%"                      # noqa: E731
            base = f" Porsi      : {use:g}% modal dipakai · risiko {risk:g}%/trade · maks {mpct:g}% margin/trade"
        groups: dict[float, list[str]] = {}
        for reg, k in (rk.get("regime_size_mult") or {}).items():
            if float(k) != 1.0:
                groups.setdefault(float(k), []).append(str(reg))
        if not groups:
            return base
        parts = [f"{k:g}x {'/'.join(regs) if len(regs) <= 2 else 'kondisi langka'} ≤{cap_of(k)}"
                 for k, regs in sorted(groups.items(), reverse=True)]
        return base + " (dasar)\n" + " " * 14 + " · ".join(parts)

    def _refresh_universe(self):
        u = self.fcfg.universe
        if time.time() - self.universe_ts > float(u.refresh_hours) * 3600 or not self.universe:
            uni = self.md.universe(self.cfg)
            retry(self.broker.ex.load_markets, True)
            uni = [s for s in uni if (self.broker.ex.markets.get(s) or {}).get("info", {}).get("state") == "live"]
            self.universe = uni
            self.universe_ts = time.time()
            log.info("SWAP Universe (%d): %s", len(self.universe), ", ".join(self.universe))
            console.universe(self.universe)

    # ------------------------------------------------------------------
    def _capital_init(self):
        self.cap = float(self.fcfg.capital.get("max_usdt") or 0)
        if self.cap <= 0:
            if self.store.get("capital") is not None:
                self.store.set("capital", None)
            return
        st = self.store.get("capital")
        if not st or float(st["max_usdt"]) != self.cap:
            st = {"max_usdt": self.cap, "since": str(pd.Timestamp.now(tz="UTC"))}
            self.store.set("capital", st)

    def capital_base(self) -> float | None:
        if self.cap <= 0:
            return None
        return self.cap + self.store.realized_since(self.store.get("capital")["since"])

    def cash(self) -> float:
        free = self.broker.cash()
        base = self.capital_base()
        if base is None:
            return free
        locked = sum(p.margin for p in self.positions.values())
        return max(0.0, min(free, base - locked))

    def equity(self, prices: dict[str, float] | None = None, cash: float | None = None) -> float:
        if prices is None:
            prices = self.md.last_prices(list(self.positions))
        cash = self.cash() if cash is None else cash
        in_pos = sum(
            p.margin + futures_unrealized_pnl(p, prices.get(s, p.entry_price))
            for s, p in self.positions.items()
        )
        return cash + in_pos

    def _heartbeat(self, kind: str = "monitor", error: str | None = None, cash: float | None = None):
        hb = self.store.get("heartbeat", {})
        hb.update({
            "mode": "futures", "pid_started": self.started, f"last_{kind}": time.time(),
            "universe": self.universe, "paused": STOP_FUTURES_FILE.exists(),
            "order_type": f"isolated {self.fcfg.risk.leverage}x",
        })
        if cash is not None:
            hb["cash"] = cash
        hb["capital_cap"] = self.cap or None
        if error:
            hb["last_error"] = {"ts": time.time(), "msg": error[:300]}
        hb["err_streak"] = self._err_streak
        hb["net"] = Connection.snapshot()
        self.store.set("heartbeat", hb)

    # ------------------------------------------------------------------
    def _ensure_bracket(self, p: FuturesPosition) -> bool:
        """Pasang ulang bracket 2-OCO di server OKX untuk posisi aktif.
        Bracket BARU dipasang dulu; OCO lama baru dibatalkan setelah yang baru terkonfirmasi.
        Jika pemasangan gagal, OCO lama (SL lama yang masih valid) dibiarkan tetap melindungi posisi."""
        old_ids = [i for i in (p.sl_algo_id, p.tp1_algo_id) if i]
        main_id, tp1_id = self.broker.place_exit_bracket(
            p.symbol, p.side, p.contracts, p.stop,
            p.tp1, p.tp2, float(self.fcfg.risk.tp1_fraction), tp1_done=p.tp1_done,
        )
        if not main_id:
            log.error("%s: pasang bracket OCO gagal -> OCO lama %s dipertahankan", p.symbol, old_ids or "-")
            self._alert_once(f"bracket:{p.symbol}",
                             f"⚠ {p.symbol}: SL/TP di server OKX gagal dipasang ulang. Bot memakai backup monitor "
                             f"60 dtk (SL {p.stop:.6g}). Cek posisi di aplikasi OKX.")
            self._set_stale(p.symbol, True)
            self.store.save_position(p)
            return False
        if old_ids and not self.broker.cancel_algo_orders(p.symbol, *old_ids):
            # OCO lama masih hidup di OKX: catat id-nya & batalkan ulang tiap siklus monitor.
            # (Jika dibiarkan, 2 OCO TP1 bisa menutup seluruh posisi di TP1.)
            todo = self.store.get("algo_to_cancel", {}) or {}
            todo[p.symbol] = sorted(set(todo.get(p.symbol, [])) | set(old_ids))
            self.store.set("algo_to_cancel", todo)
            log.error("%s: OCO lama %s gagal dibatalkan -> dicoba ulang otomatis", p.symbol, old_ids)
            self._alert_once(f"cancel:{p.symbol}", f"⚠ {p.symbol}: OCO lama {old_ids} gagal dibatalkan di OKX, "
                                                   f"bot mencoba ulang otomatis tiap 60 dtk.")
        p.sl_algo_id, p.tp1_algo_id = main_id, tp1_id
        self.store.save_position(p)
        self._alerted.discard(f"bracket:{p.symbol}")
        self._set_stale(p.symbol, False)
        return True

    def _set_stale(self, sym: str, on: bool) -> None:
        before = sym in self._stale_bracket
        (self._stale_bracket.add if on else self._stale_bracket.discard)(sym)
        if before != on:
            self.store.set("stale_bracket", sorted(self._stale_bracket))

    def _retry_pending_cancels(self) -> None:
        todo = self.store.get("algo_to_cancel", {}) or {}
        if not todo:
            return
        for sym, ids in list(todo.items()):
            try:
                ok = self.broker.cancel_algo_orders(sym, *ids)
            except Exception as e:  # noqa: BLE001
                log.info("%s: batal ulang OCO lama gagal: %s", sym, e)
                ok = False
            if ok:
                todo.pop(sym, None)
                self._alerted.discard(f"cancel:{sym}")
                log.info("%s: OCO lama %s berhasil dibatalkan", sym, ids)
        self.store.set("algo_to_cancel", todo)

    def _alert_once(self, key: str, text: str):
        """Kirim peringatan Telegram sekali per masalah (bukan tiap 60 detik)."""
        if not hasattr(self, "_alerted"):
            self._alerted = set()
        if key not in self._alerted:
            self._alerted.add(key)
            self.notify.send(text)

    def _mark_price(self, p: FuturesPosition) -> float | None:
        try:
            ep = self.broker.exchange_positions().get((p.symbol, p.side))
            return float(ep["mark_px"]) if ep and ep.get("mark_px") else None
        except Exception:  # noqa: BLE001
            return None

    def _close_if_breached(self, p: FuturesPosition, current_px: float | None, mark_px: float | None) -> bool:
        """Jika harga (terburuk dari mark & last) sudah melewati SL bot -> close segera. Return True jika ditutup."""
        mark = mark_px if mark_px is not None else self._mark_price(p)
        pxs = [x for x in (current_px, mark) if x]
        if not pxs:
            return False
        worst = min(pxs) if p.side == "long" else max(pxs)
        if (p.side == "long" and worst <= p.stop) or (p.side == "short" and worst >= p.stop):
            log.warning("%s: harga %.6g sudah melewati SL baru %.6g -> tutup segera", p.symbol, worst, p.stop)
            self._close(p, worst, "trail_stop" if p.tp1_done else "stop_loss")
            return True
        return False

    def _move_sl_on_exchange(self, p: FuturesPosition, current_px: float | None = None,
                             mark_px: float | None = None) -> None:
        """Geser SL pada order OCO secara atomik (amend-algos). Jika harga sudah lewat SL -> close segera.
        SL di server dipicu oleh harga MARK, jadi pengecekan tembus memakai harga terburuk dari mark & last."""
        if self._close_if_breached(p, current_px, mark_px):
            return
        ok_main = self.broker.amend_algo_sl(p.symbol, p.sl_algo_id, p.stop) if p.sl_algo_id else False
        ok_tp1 = True
        if p.tp1_algo_id and not p.tp1_done:
            ok_tp1 = self.broker.amend_algo_sl(p.symbol, p.tp1_algo_id, p.stop)
        if ok_main and ok_tp1:
            self._set_stale(p.symbol, False)
            self.store.save_position(p)
            return
        # Amend ditolak: mungkin harga mark baru saja menembus SL baru -> cek lagi sebelum pasang ulang
        mark = self._mark_price(p)
        if mark and ((p.side == "long" and mark <= p.stop) or (p.side == "short" and mark >= p.stop)):
            log.warning("%s: amend SL ditolak & mark %.6g sudah lewat SL %.6g -> tutup segera", p.symbol, mark, p.stop)
            self._close(p, mark, "trail_stop" if p.tp1_done else "stop_loss")
            return
        # Fallback: pasang bracket baru (OCO lama tetap aktif sampai yang baru terpasang)
        self._ensure_bracket(p)

    def _verify_and_heal_algos(self, force: bool = False) -> None:
        """Self-healing: pastikan setiap posisi terbuka punya order OCO aktif di server OKX."""
        self._retry_pending_cancels()
        for sym in list(self._stale_bracket):
            if sym not in self.positions:
                self._set_stale(sym, False)
        if not self.positions:
            return
        if not force and (time.time() - self.last_algo_check_ts < ALGO_VERIFY_EVERY_S):
            # Cepat: tetap perbaiki jika ada posisi yang sl_algo_id-nya kosong
            missing = [p for p in self.positions.values() if not p.sl_algo_id]
            for p in missing:
                self._safe_ensure_bracket(p)
            return
        self.last_algo_check_ts = time.time()
        try:
            active_ids = self.broker.pending_algo_ids()
        except Exception as e:  # noqa: BLE001  daftar tidak lengkap -> JANGAN anggap OCO hilang
            log.info("cek pending algo dilewati (dicoba lagi nanti): %s", e)
            self.last_algo_check_ts = time.time() - ALGO_VERIFY_EVERY_S + 60
            return
        for p in list(self.positions.values()):
            if p.symbol in self._stale_bracket:
                # SL server masih SL lama (pasang ulang sebelumnya gagal) -> coba lagi
                self._safe_ensure_bracket(p)
                continue
            main_ok = bool(p.sl_algo_id) and (p.sl_algo_id in active_ids)
            tp1_needed = (not p.tp1_done) and bool(p.tp1_algo_id)
            tp1_ok = (not tp1_needed) or (p.tp1_algo_id in active_ids)
            if not main_ok or not tp1_ok:
                log.warning("%s: algo OCO tidak ditemukan di OKX (main=%s, tp1=%s) -> pasang ulang otomatis",
                            p.symbol, main_ok, tp1_ok)
                # id yang sudah tidak aktif jangan dibatalkan lagi / jangan dianggap "OCO lama"
                if not main_ok:
                    p.sl_algo_id = ""
                if not tp1_ok:
                    p.tp1_algo_id = ""
                self._safe_ensure_bracket(p)

    def _safe_ensure_bracket(self, p: FuturesPosition) -> None:
        """Error saat pasang OCO untuk 1 posisi tidak boleh menghentikan backup monitor / posisi lain."""
        try:
            self._ensure_bracket(p)
        except Exception as e:  # noqa: BLE001
            log.error("%s: pasang ulang OCO error: %s", p.symbol, e)

    # ------------------------------------------------------------------
    def monitor(self):
        self._process_commands()
        syms = list(self.positions)
        price_ok = True
        try:
            prices = self.md.last_prices(syms) if syms else {}
        except ccxt.NetworkError:
            prices, price_ok = {}, False

        # 1) Deteksi jika order server OKX (OCO SL/TP2 atau OCO TP1 parsial) sudah tereksekusi
        # 2) Self-healing algo order di server OKX
        # Error di langkah 1/2 TIDAK boleh membuat backup monitor (langkah 3) ikut terlewat.
        for step in (lambda: self._sync_exchange(prices), lambda: self._verify_and_heal_algos(force=False)):
            try:
                step()
            except ccxt.NetworkError as e:
                log.info("monitor: langkah sinkron dilewati (jaringan): %s", e)
            except Exception as e:  # noqa: BLE001
                log.error("monitor: langkah sinkron error: %s\n%s", e, traceback.format_exc())

        # 3) Backup monitor 60 dtk (aktif jika algo order server gagal terpasang)
        for sym, p in list(self.positions.items()):
            px = prices.get(sym)
            if px is None:
                continue
            for act in check_futures_intrabar(p, px, px, self.fcfg):
                if sym not in self.positions:
                    break
                if act[0] == "close_all":
                    # aktif jika tidak ada OCO di server, atau OCO server masih memakai SL lama
                    if not p.sl_algo_id or sym in self._stale_bracket:
                        self._close(p, px, act[2])
                else:
                    if not p.tp1_algo_id:
                        self._close(p, px, "tp1", fraction=act[2])

        cash = self.cash()
        self._heartbeat("monitor", cash=cash)
        if price_ok and time.time() - self.last_equity_ts >= EQUITY_EVERY_S:
            self.store.record_equity(self.equity(prices, cash), cash)
            self.last_equity_ts = time.time()
        if price_ok:
            try:
                self._maybe_position_report(prices)
            except Exception as e:  # noqa: BLE001  laporan Telegram tidak boleh mengganggu monitor SL/TP
                log.warning("Laporan posisi Telegram gagal: %s", e)

    def _maybe_position_report(self, prices: dict[str, float]) -> None:
        """Laporan singkat POSISI TERBUKA ke Telegram tiap N menit (telegram.position_report_min, default 10;
        0 = mati), hanya jika ada posisi terbuka. Jadwal mengikuti jam (:10, :20, ... :50); slot :00 dilewati
        karena laporan 1 jam sudah memuat posisi terbuka."""
        mins = int(float(self.cfg.telegram.get("position_report_min", 10) or 0))
        if mins <= 0 or not self.positions or not self.notify.enabled:
            return
        now = pd.Timestamp.now(tz="UTC")
        slot = int(now.timestamp() // (mins * 60))
        if self._last_pos_report_slot is None:
            self._last_pos_report_slot = slot      # baru start: tunggu slot berikutnya (tidak spam saat restart)
            return
        if slot == self._last_pos_report_slot:
            return
        self._last_pos_report_slot = slot
        if now.minute < mins and bool(self.cfg.telegram.get("hourly_summary", True)):
            return                                  # slot awal jam: sudah tercakup laporan 1 jam
        wib = (now + pd.Timedelta(hours=7)).strftime("%d %b %H:%M WIB")
        lines = [f"📌 POSISI TERBUKA | {wib}"]
        total = 0.0
        for sym, p in self.positions.items():
            px = prices.get(sym) or p.entry_price
            pnl = futures_pnl_at(p, px, self.fcfg)
            total += pnl
            pct = pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0
            sgn = 1.0 if p.side == "long" else -1.0
            move = (px / p.entry_price - 1.0) * 100.0 * sgn          # gerak harga searah posisi
            d_sl = (p.stop / px - 1.0) * 100.0 * sgn                 # jarak ke SL (negatif = rugi)
            daily = fdl.is_daily(p)
            tgt = ("tanpa TP (SL ikut naik)" if daily
                   else f"TP2 {console.px(p.tp2)} ({(p.tp2 / px - 1.0) * 100.0 * sgn:+.1f}%)" if p.tp1_done and p.tp2
                   else f"TP1 {console.px(p.tp1)} ({(p.tp1 / px - 1.0) * 100.0 * sgn:+.1f}%)")
            lines.append(
                f"• {p.side.upper()} {console.base(sym)}{' 🌙' if fd.is_near(p) else ''}"
                f"{' 📈harian' if daily else ' TP1✓' if p.tp1_done else ''}\n"
                f"  {console.px(p.entry_price)} → {console.px(px)} ({move:+.2f}%)\n"
                f"  PnL {pnl:+.2f} USDT ({pct:+.1f}% margin)\n"
                f"  SL {console.px(p.stop)} ({d_sl:+.1f}%) | {tgt}"
            )
        lines.append(f"Total PnL terbuka: {total:+.2f} USDT")
        self.notify.send("\n".join(lines))

    def _sync_exchange(self, prices: dict[str, float]) -> None:
        """Samakan posisi lokal dengan posisi nyata OKX: close penuh di server (SL/TP2/manual),
        TP1 parsial di server, sisa kontrak yang berkurang setelah TP1, dan posisi "yatim"
        (order OPEN terisi di OKX tapi responsnya hilang karena gangguan jaringan)."""
        pend = self.store.get("pending_opens", {}) or {}
        if not self.positions and not pend:
            return
        try:
            live_pos = self.broker.exchange_positions()
            gone = [p for s, p in self.positions.items()
                    if (live_pos.get((s, p.side)) or {}).get("contracts", 0.0) <= 1e-12]
            if gone:
                # Konfirmasi ulang: respons API kosong sesaat TIDAK boleh membuat bot membatalkan
                # OCO & melupakan posisi yang sebenarnya masih terbuka (posisi jadi tanpa SL).
                time.sleep(2)
                live_pos = self.broker.exchange_positions()
        except ccxt.NetworkError:
            return

        # ---- posisi yatim dari OPEN yang hasilnya tidak diketahui -> diadopsi & dilindungi OCO ----
        if pend:
            for sym, info in list(pend.items()):
                ep = live_pos.get((sym, info["side"]))
                if sym in self.positions:
                    pend.pop(sym, None)
                elif ep and ep["contracts"] > 1e-12:
                    self._adopt_orphan(sym, info, ep)
                    pend.pop(sym, None)
                elif time.time() - float(info.get("ts", 0)) > 600:
                    pend.pop(sym, None)      # 10 menit tanpa posisi di OKX -> order memang tidak terisi
            self.store.set("pending_opens", pend)

        for sym, p in list(self.positions.items()):
            ep = live_pos.get((sym, p.side))
            if not ep or ep["contracts"] <= 1e-12:
                self._record_external_close(p, fallback_px=prices.get(sym))
            elif not p.tp1_done and ep["contracts"] < p.contracts * 0.85:
                # OCO #1 (TP1 50%) terisi di server OKX -> geser SL OCO #2 ke breakeven secara atomik!
                fill_px, fee_cost = self.broker.last_close_fill(sym, p.side, p.entry_time)
                closed_ct = max(0.0, p.contracts - ep["contracts"])
                if fill_px:
                    q_closed = closed_ct * p.ct_val
                    gross = ((fill_px - p.entry_price) * q_closed if p.side == "long"
                             else (p.entry_price - fill_px) * q_closed)
                    p.realized_pnl += (gross - fee_cost)
                    p.fees_paid += fee_cost
                else:
                    # Tidak ada fill close yang cocok (ADL / likuidasi parsial / ditutup di luar bot):
                    # JANGAN bukukan profit palsu di harga TP1. PnL final diambil dari positions-history OKX.
                    log.warning("%s: kontrak berkurang %.6g -> %.6g tanpa fill close yang cocok "
                                "(bukan TP1?) -> PnL parsial tidak ditebak", sym, p.contracts, ep["contracts"])
                p.contracts = ep["contracts"]
                if ep["margin"] > 0:
                    p.margin = ep["margin"]
                after_futures_tp1(p, self.fcfg)
                if not self._close_if_breached(p, prices.get(sym), ep.get("mark_px") or None):
                    # Pasang 1 OCO baru seukuran SISA kontrak (bukan amend): pengurangan kontrak belum tentu
                    # dari OCO TP1, jadi ukuran OCO lama bisa tidak sama dengan sisa posisi. OCO baru dipasang
                    # dulu; OCO lama (termasuk TP1 jika ternyata masih hidup) dibatalkan setelahnya.
                    self._safe_ensure_bracket(p)
                if sym in self.positions:
                    console.event(
                        "TP1", sym,
                        f"server OKX tutup parsial {p.side.upper()} @ {console.px(fill_px or p.tp1)} · "
                        f"SL OCO digeser ke {console.px(p.stop)} (breakeven)",
                    )
            elif p.tp1_done and ep["contracts"] < p.contracts * (1.0 - 1e-6):
                # Sisa posisi berkurang di luar bot (mis. ditutup sebagian manual) -> ukuran OCO disesuaikan
                log.warning("%s: kontrak di OKX %.6g < catatan bot %.6g -> OCO dipasang ulang sesuai sisa",
                            sym, ep["contracts"], p.contracts)
                p.contracts = ep["contracts"]
                if ep["margin"] > 0:
                    p.margin = ep["margin"]
                self._safe_ensure_bracket(p)

    def _new_position(self, sym: str, side: str, contracts: float, ct_val: float, avg: float, lev: float,
                      r: float, fee_cost: float, score: int, regime: str, trigger: str,
                      margin: float | None = None) -> FuturesPosition:
        rk = self.fcfg.risk
        notional = contracts * ct_val * avg
        margin = margin if margin and margin > 0 else notional / lev
        stop = avg - r if side == "long" else avg + r
        tp1 = avg + float(rk.tp1_r) * r if side == "long" else avg - float(rk.tp1_r) * r
        tp2 = ((avg + float(rk.tp2_r) * r if side == "long" else avg - float(rk.tp2_r) * r)
               if rk.get("tp2_r") else None)
        return FuturesPosition(
            symbol=sym, side=side, entry_time=str(pd.Timestamp.now(tz="UTC")),
            entry_price=avg, contracts=contracts, initial_contracts=contracts,
            ct_val=ct_val, leverage=lev, margin=margin, initial_margin=margin,
            notional=notional, stop=stop, r=r, tp1=tp1, tp2=tp2,
            extreme_close=avg, realized_pnl=-fee_cost, fees_paid=fee_cost,
            entry_score=score, regime=regime, trigger=trigger,
        )

    def _adopt_orphan(self, sym: str, info: dict, ep: dict) -> None:
        """Posisi terisi di OKX tapi bot tidak menerima konfirmasi order -> ambil alih & pasang OCO."""
        _, ct_val, _ = self.broker.market_info(sym)
        avg = float(ep.get("avg_px") or 0.0) or float(info.get("price") or 0.0)
        p = self._new_position(sym, info["side"], float(ep["contracts"]), ct_val, avg,
                               float(ep.get("leverage") or info.get("lev") or self.fcfg.risk.leverage),
                               float(info["r"]), 0.0, int(info.get("score", 0)), str(info.get("regime", "")),
                               str(info.get("trigger", "")), margin=float(ep.get("margin") or 0.0))
        if info.get("near"):
            p.notes = [fd.NEAR]
        if info.get("daily"):
            fdl.mark_daily(p)       # long harian: hanya SL di server, tanpa TP
        self.positions[sym] = p
        self.store.save_position(p)
        ts = pd.Timestamp(float(info.get("ts") or time.time()), unit="s", tz="UTC")
        if str(fd.wib_date(ts.floor("1h") - pd.Timedelta(hours=1))) > str(self.store.get("last_entry_wib_date") or ""):
            self.store.set("last_entry_wib_date", str(fd.wib_date(ts.floor("1h") - pd.Timedelta(hours=1))))
        log.error("%s: posisi %s ditemukan di OKX tanpa konfirmasi order -> DIADOPSI bot (%.6g kontrak @ %.6g)",
                  sym, p.side.upper(), p.contracts, avg)
        self._safe_ensure_bracket(p)
        self.notify.send(f"⚠ {sym}: OPEN {p.side.upper()} terisi saat koneksi bermasalah -> diambil alih bot\n"
                         f"harga {avg:.6g} | SL {p.stop:.6g} | "
                         + ("long harian tanpa TP " if fdl.is_daily(p) else f"TP1 {p.tp1:.6g} ") +
                         f"{'(OCO server ✓)' if p.sl_algo_id else '(OCO GAGAL, backup monitor aktif)'}")

    def _process_commands(self):
        # Perintah dashboard yang lebih tua dari 10 menit (mis. diklik saat bot mati) dibuang.
        for action, payload in self.store.pop_commands(max_age_s=600):
            sym = payload.get("symbol")
            try:
                if action == "close" and sym in self.positions:
                    px = self.md.last_prices([sym]).get(sym) or self.positions[sym].entry_price
                    log.warning("Perintah dashboard: CLOSE %s", sym)
                    self._close(self.positions[sym], px, "manual_close")
                elif action == "scan_now":
                    log.warning("Perintah dashboard: SCAN FUTURES SEKARANG")
                    self.analyze()
            except Exception as e:  # noqa: BLE001
                log.error("Perintah dashboard %s %s gagal: %s", action, sym or "", e)
                self.notify.send(f"⚠ Perintah dashboard {action.upper()} {sym or ''} gagal: {str(e)[:200]}")

    # ------------------------------------------------------------------
    def analyze(self):
        cfg, fcfg = self.cfg, self.fcfg
        t0 = time.time()
        domf = None
        if cfg.dominance.enabled:
            dom = self.dom.history(n_bars=400)
            if len(dom) > cfg.dominance.ema_slow + 10:
                domf = dominance_features(dom, cfg)
            else:
                log.warning("Data dominance belum cukup (%d bar) -> skip entry", len(dom))

        bar = self.last_bar_for_print
        # 600 candle: EMA200 butuh histori panjang agar nilainya sama dengan backtest (bobot seed < 0.3%)
        n_candles = max(600, int(cfg.candles))
        btc = self.md.ohlcv(BTC_SWAP, cfg.timeframe, n_candles)
        if not len(btc) or btc.index[-1] < bar:
            raise DataIncomplete(f"candle BTC SWAP {bar:%H:%M} UTC belum tersedia dari OKX")

        # rute long BTC aktif -> BTC ikut dipindai (tetap di universe.exclude agar tidak masuk daftar alt)
        extra = [BTC_SWAP] if (btc_long_route_on(fcfg) or fdl.daily_cfg(fcfg)) else []
        symbols = list(dict.fromkeys(list(self.positions) + self.universe + extra))
        rows, failed, dfs = {}, [], {}
        for sym in symbols:
            try:
                df = btc if sym == BTC_SWAP else self.md.ohlcv(sym, cfg.timeframe, n_candles)
                if len(df) < 210:
                    continue
                if df.index[-1] < bar:
                    failed.append(sym)
                    continue
                rows[sym] = compute_futures_signals(df, btc, domf, fcfg, symbol=sym).iloc[-1]
                dfs[sym] = df
            except ccxt.NetworkError as e:
                failed.append(sym)
                log.info("%s: data SWAP gagal (koneksi): %s", sym, e)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: gagal analisa SWAP: %s", sym, e)

        if data_incomplete(failed, symbols, self.positions, bar, label="FUTURES "):
            raise DataIncomplete(f"data SWAP {len(failed)}/{len(symbols)} koin belum lengkap")

        dom_snap = None
        if domf is not None:
            d = domf.iloc[-1]
            dom_snap = {
                "ts": str(domf.index[-1]), "usdt_d": float(d.usdt_d), "btc_d": float(d.btc_d),
                "usdt_trend": int(d.usdt_trend), "btc_trend": int(d.btc_trend),
                "usdt_rsi": float(d.usdt_rsi), "regime": d.regime,
                "regime_score": int(d.regime_score), "dom_entry": int(d.dom_entry),
                "dom_peak": int(d.dom_peak), "block": bool(d.dom_block),
                "history": [[str(t), r] for t, r in domf.regime.tail(24).items()],
            }
            log.info("DOMINANCE | USDT.D=%.3f (%+d) | BTC.D=%.2f (%+d) | regime=%s (%+d)",
                     d.usdt_d, d.usdt_trend, d.btc_d, d.btc_trend, d.regime, d.regime_score)
        self.store.set("dominance", dom_snap)
        self._scan_ctx = {"btc": btc, "domf": domf, "dfs": dfs}   # untuk sinyal "hampir lolos" (slot hari sepi)

        # ---- update posisi terbuka (trailing & time stop + amend atomik server SL) ----
        # Hanya SEKALI per candle 1H: "scan sekarang" dari dashboard / restart bot di jam yang
        # sama tidak boleh menambah bars_held lagi (time stop jadi terlalu cepat).
        manage = self.store.get("last_managed_bar") != str(bar)
        for sym, p in list(self.positions.items()):
            row = rows.get(sym)
            if row is None or not manage:
                continue
            old_stop = p.stop
            res = on_futures_candle_close(p, row, fcfg)
            if res:
                self._close(p, float(row["close"]), res[1])
            else:
                if abs(p.stop - old_stop) / max(old_stop, 1e-12) > 1e-4:
                    self._move_sl_on_exchange(p, current_px=float(row["close"]))
                    tag_sl = "trailing" if p.tp1_done else f"pelindung SL {float(fcfg.risk.get('sl_protect_to_r', -0.3)):+g}R"
                    console.event("SL", sym, f"SL OCO digeser {console.px(old_stop)} → {console.px(p.stop)} ({tag_sl})")
                else:
                    self.store.save_position(p)
        if manage:
            self.store.set("last_managed_bar", str(bar))

        # ---- long harian: scan candle harian (sekali per hari UTC) + SL posisi harian ikut naik ----
        try:
            self._daily_step(rows, bar)
        except (ccxt.NetworkError, DataIncomplete) as e:
            log.info("Long harian ditunda (%s) -> dicoba lagi di scan berikutnya", str(e)[-200:])
        except Exception as e:  # noqa: BLE001  (long harian tidak boleh menghentikan scan 1H)
            log.error("Long harian error: %s\n%s", e, traceback.format_exc())

        # ---- snapshot scan untuk dashboard ----
        if rows:
            scan_rows = sorted(
                rows.items(),
                key=lambda x: (bool(x[1]["long_sig"]) or bool(x[1]["short_sig"]), float(x[1]["signal_score"])),
                reverse=True,
            )
            self.store.set("last_scan", {"ts": time.time(), "rows": [
                {
                    "symbol": s, "close": float(r["close"]), "score": int(r["signal_score"]),
                    "buy": bool(r["long_sig"]) or bool(r["short_sig"]),
                    "side": str(r["signal_side"]),
                    "trigger": str(r["trigger"]) or explain_futures(r, fcfg),
                    "rsi": float(r["rsi"]), "vol_ratio": float(r["vol_ratio"]),
                    "trend_4h": bool(r["trend_4h_up"]), "peak": 0, "peak_flags": "",
                }
                for s, r in scan_rows
            ]})

        self._print_analysis(dom_snap, rows)

        # ---- entry baru ----
        self._entry_skip_note, self._last_oi_skips = "", []   # jangan bawa catatan jam sebelumnya
        dom_stale_h = ((bar - domf.index[-1]).total_seconds() / 3600.0) if domf is not None else None
        gate_eq = self._entry_gate(rows)     # None = entry ditahan (pause / candle basi / batas rugi / berita)
        if gate_eq is not None:
            if cfg.dominance.enabled and domf is None:
                log.warning("Data dominance tidak tersedia -> entry Futures dilewati")
                self._entry_skip_note = "data dominance (USDT.D/BTC.D) tidak tersedia"
            elif cfg.dominance.enabled and dom_stale_h is not None and dom_stale_h > 2:
                # TradingView gagal & cache lama dipakai: regime basi -> jangan buka posisi berdasarkan itu
                log.warning("Data dominance basi (%.0f jam, terakhir %s) -> entry Futures dilewati",
                            dom_stale_h, domf.index[-1])
                self._entry_skip_note = f"data dominance basi {dom_stale_h:.0f} jam (TradingView bermasalah)"
            else:
                self._entries(rows, gate_eq)
            # long harian tidak memakai data dominance -> tetap jalan walau dominance bermasalah
            self._daily_entries(rows, gate_eq, bar)

        cash = self.cash()
        self._heartbeat("analyze", cash=cash)
        eq = self.equity(cash=cash)
        console.footer(len(self.positions), int(fcfg.risk.max_open_positions), 0, eq, cash,
                       cfg.quote, time.time() - t0)
        if self.notify.enabled and bool(cfg.telegram.get("hourly_summary", True)):
            self._send_hourly_telegram(dom_snap, rows, eq, cash, btc)

    def _market_mode(self, dom: dict, rows: dict) -> tuple[str, str, str]:
        """(kind, label, gate): mode dari regime dominance (persis sama dengan aturan strategi)
        + alasan jika entry arah itu masih tertahan syarat BTC 1H+4H."""
        st = self.fcfg.strategy
        sc = int(dom["regime_score"])
        routes = long_routes_on(self.fcfg)
        if routes and not dom["block"] and dom["regime"] in (st.get("long_btc_regimes") or []):
            kind, label = "long", "LONG BTC (BTC-led)"
        elif routes and not dom["block"] and dom["regime"] in (st.get("long_alt_regimes") or []):
            kind, label = "long", "LONG ALT (Altseason)"
        elif (not routes) and sc >= int(st.long_min_regime_score) and not dom["block"]:
            kind, label = "long", "LONG (Risk-On)"
        elif routes and sc > int(st.short_max_regime_score) and not dom["block"]:
            kind, label = "neutral", "TUNGGU (long hanya BTC_LED/ALTSEASON)"
        elif sc <= int(st.short_max_regime_score) or dom["block"]:
            kind, label = "short", "SHORT (Risk-Off)"
        elif bool(st.get("neutral_enabled", False)):
            kind, label = "neutral", f"NETRAL (Dual Strict {float(st.get('neutral_risk_pct', 1.5)):g}%)"
        else:
            kind, label = "neutral", "NETRAL (tunggu arah)"
        gate = ""
        if kind != "neutral" and rows and bool(st.get("require_btc_align", True)):
            r = next(iter(rows.values()))
            d = "up" if kind == "long" else "dn"
            if not (bool(r[f"btc_{d}"]) and bool(r[f"btc_4h_{d}"])):
                gate = btc_wait_reason(r, d)
        return kind, label, gate

    def _send_hourly_telegram(self, dom: dict | None, rows: dict, eq: float, cash: float, btc=None):
        """Kirim laporan lengkap analisa tiap 1 jam ke Telegram (waktu WIB / UTC+7)."""
        wib = (self.last_bar_for_print + pd.Timedelta(hours=8)).strftime("%d %b %H:%M WIB")
        lines = [f"⏱ FUTURES 1H | {wib}"]
        if dom:
            kind, mode, gate = self._market_mode(dom, rows)
            k_reg = regime_size_mult(dom["regime"], kind, self.fcfg) if kind != "neutral" else 1.0
            lines.append(f"Pasar: {dom['regime']} ({dom['regime_score']:+d}) -> {mode}"
                         + (f" | porsi {k_reg:g}x" if k_reg != 1.0 else ""))
            if gate:
                lines.append(f"⚠ Entry tertahan: {gate} (wajib searah BTC 1H+4H)")
            lines.append(f"USDT.D: {dom['usdt_d']:.2f}% | BTC.D: {dom['btc_d']:.2f}%")

        # Info BTC 1H & 4H
        if btc is not None and len(btc) and rows:
            btc_px = float(btc["close"].iloc[-1])
            sample = next(iter(rows.values()))
            b1 = "NAIK" if bool(sample.get("btc_up", False)) else "TURUN"
            b4 = "NAIK" if bool(sample.get("btc_4h_up", False)) else "TURUN"
            lines.append(f"BTC: {btc_px:,.1f} | Tren 1H: {b1} · 4H: {b4}")

        # Info Akun & Statistik
        ts = self.store.trade_summary(tz_hours=7)   # "Hari ini" = tanggal WIB (reset 00:00 WIB)
        n_dly = sum(1 for p in self.positions.values() if fdl.is_daily(p))
        dly = fdl.daily_cfg(self.fcfg)
        lines.append(f"Akun: {eq:,.2f} USDT (cash {cash:,.2f}) | Posisi {len(self.positions) - n_dly}/{self.fcfg.risk.max_open_positions}"
                     + (f" | Harian {n_dly}/{dly['max_positions']}" if dly else (f" | Harian {n_dly}" if n_dly else "")))
        lines.append(
            f"Stat: Hari ini {ts['today_pnl']:+.2f} | Total {ts['realized_pnl']:+.2f} USDT "
            f"| WR {ts['win_rate']:.1f}% ({ts['trades']} tr)"
        )

        # Posisi terbuka
        if self.positions:
            lines.append("\n📌 POSISI TERBUKA:")
            for sym, p in self.positions.items():
                px = float(rows[sym]["close"]) if sym in rows else p.entry_price
                pnl = futures_pnl_at(p, px, self.fcfg)
                pct = pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0
                tp1_tag = " 📈harian" if fdl.is_daily(p) else (" TP1✓" if p.tp1_done else "")
                lines.append(
                    f"• {p.side.upper()} {console.base(sym)} {console.px(p.entry_price)}→{console.px(px)} "
                    f"| {pnl:+.2f} ({pct:+.1f}%) | SL {console.px(p.stop)}{tp1_tag}"
                )

        skip_note = getattr(self, "_entry_skip_note", "")
        if skip_note:
            lines.append(f"\n⏳ ENTRY DILEWATI: {skip_note}")
        news_txt = self._news_lines()
        if news_txt:
            lines.append("\n📅 BERITA 24 JAM (no entry di jendela):")
            lines += [f"• {t}" for t in news_txt]

        if dly:
            ds = self.store.get("daily_scan") or {}
            if ds:
                sig_txt = ", ".join(ds.get("signals") or []) or "tidak ada"
                lines.append(f"📈 Long harian (candle {ds.get('day', '-')}): BTC "
                             f"{'di atas' if ds.get('btc_ok') else 'DI BAWAH'} rata-rata {dly['btc_sma_days']} hari"
                             + (f" | sinyal: {sig_txt}" if ds.get("btc_ok") else " -> tidak buka long harian"))

        dc = fd.drought_cfg(self.fcfg)
        if dc:
            near_open = [console.base(s) for s, p in self.positions.items() if fd.is_near(p)]
            if near_open:
                lines.append(f"🌙 Slot hari sepi terpakai: {', '.join(near_open)} (ukuran {dc['mult']:g}x)")
            elif fd.in_drought(self.last_bar_for_print, self.store.get("last_entry_wib_date"), dc):
                lines.append(f"🌙 Slot hari sepi AKTIF: belum ada trade hari ini -> cari sinyal hampir-lolos "
                             f"({dc['mult']:g}x)")

        # Koin yang di-SKIP oleh filter OI jam ini
        skips = getattr(self, "_last_oi_skips", [])
        if skips:
            lines.append("\n🛡 SKIP FILTER OI:")
            for sym, side, oi_chg in skips:
                lines.append(f"• {console.base(sym)} {side.upper()} dilewati (OI 24j {oi_chg:+.1f}%)")

        # Daftar lengkap semua koin hasil scan
        if rows:
            ordered = sorted(
                rows.items(),
                key=lambda x: (bool(x[1]["long_sig"]) or bool(x[1]["short_sig"]), int(x[1]["signal_score"])),
                reverse=True,
            )
            lines.append(f"\n📊 SCAN LENGKAP ({len(ordered)} KOIN):")
            for sym, r in ordered:
                if bool(r["long_sig"]):
                    st = "SINYAL LONG"
                elif bool(r["short_sig"]):
                    st = "SINYAL SHORT"
                else:
                    st = explain_futures(r, self.fcfg)
                lines.append(
                    f"{console.base(sym):<6} {console.px(float(r['close']))} | R2:{float(r['rsi']):.0f} | V:{float(r['vol_ratio']):.1f}x | {st}"
                )

        msg = "\n".join(lines)
        if len(msg) > 3950:
            msg = msg[:3940] + "\n..."
        self.notify.send(msg)

    def _news_lines(self, hours: float = 24.0) -> list[str]:
        """Berita penting <= `hours` jam ke depan + jendela larangan entry (WIB)."""
        try:
            if not self.news.enabled:
                return []
            out = []
            for t, e in self.news.upcoming(hours):
                a, b = self.news.window(t)
                out.append(f"{e['title']} {fmt_wib(t)} (stop entry {fmt_wib(a)[-9:-4]}–{fmt_wib(b)[-9:-4]})")
            return out[:6]
        except Exception as e:  # noqa: BLE001
            log.info("Daftar berita gagal: %s", e)
            return []

    def _print_analysis(self, dom: dict | None, rows: dict):
        start = self.last_bar_for_print.to_pydatetime().astimezone()
        end = (self.last_bar_for_print + pd.Timedelta(hours=1)).to_pydatetime().astimezone()
        title = f" FUTURES ANALISA {start:%H:%M}–{end:%H:%M} "
        L = ["", console.c(f"──{title}" + "─" * (console.W - len(title) - 2), "b")]
        if dom:
            col, txt = console.REGIME_TXT.get(dom["regime"], ("d", ""))
            sc = dom["regime_score"]
            kind, mode, gate = self._market_mode(dom, rows)
            mode_txt = (
                console.c(f"▲ MODE {mode}", "g", "b") if kind == "long"
                else console.c(f"▼ MODE {mode}", "r", "b") if kind == "short"
                else console.c(f"■ {mode}", "d")
            )
            L.append(f" Pasar   : {console.c(dom['regime'], col, 'b')} ({sc:+d}) — {txt}  →  {mode_txt}")
            if gate:
                L.append(console.c(f" Tertahan: {gate} (wajib searah BTC 1H+4H)", "y"))
        oi_tag = (
            f" + OI 24j>{float(self.fcfg.strategy.get('oi_min_change_24h_pct', -3.0)):g}%"
            if bool(self.fcfg.strategy.get("oi_filter_enabled", False)) else ""
        )
        L.append(console.c(
            (f" Strategi: SHORT RSI({int(self.fcfg.strategy.get('rsi_period', 2))}) · LONG BTC Donchian{int(self.fcfg.strategy.get('long_btc_donchian', 55))} / ALT Breakout{int(self.fcfg.strategy.get('breakout_lookback', 20))} per regime"
             if long_routes_on(self.fcfg) else
             f" Strategi: DUAL ENGINE (RSI({int(self.fcfg.strategy.get('rsi_period', 2))}) + Breakout{int(self.fcfg.strategy.get('breakout_lookback', 20))})")
            + f" + Tren 4H + EMA{self.fcfg.strategy.get('ema_trend', 200)}{oi_tag} · "
            f"Exit: 2-OCO server OKX", "d"
        ))
        for t in self._news_lines():
            L.append(console.c(f" Berita  : {t}", "y"))
        if self.positions:
            L.append("")
            for sym, p in self.positions.items():
                px = float(rows[sym]["close"]) if sym in rows else p.entry_price
                pnl = futures_pnl_at(p, px, self.fcfg)
                pct = pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0
                tag = console.c("LONG ", "g", "b") if p.side == "long" else console.c("SHORT", "r", "b")
                L.append(
                    f" {tag} {console.base(sym):<7} entry {console.px(p.entry_price)} → {console.px(px)} | "
                    f"PnL {console.pnl_c(pnl, f'{pnl:+.2f} ({pct:+.1f}%)')} | SL {console.px(p.stop)} | "
                    f"{'TP1✓ ' if p.tp1_done else ''}{p.bars_held}j"
                )
        cands = [(s, r) for s, r in rows.items() if s not in self.positions]
        cands.sort(key=lambda x: (bool(x[1]["long_sig"]) or bool(x[1]["short_sig"]), int(x[1]["signal_score"])), reverse=True)
        show = cands[:6]
        if show:
            L.append("")
            L.append(console.c(f" {'KOIN':<8}{'HARGA':>11}{'RSI':>5}{'VOL':>7}  STATUS", "d"))
            for sym, r in show:
                st = (console.c("SINYAL LONG", "g", "b") if bool(r["long_sig"])
                      else console.c("SINYAL SHORT", "r", "b") if bool(r["short_sig"])
                      else console.c(explain_futures(r, self.fcfg), "d"))
                L.append(f" {console.base(sym):<8}{console.px(float(r['close'])):>11}"
                         f"{float(r['rsi']):>5.0f}{float(r['vol_ratio']):>6.1f}x  {st}")
        console.out.info("\n".join(L))

    def _entry_gate(self, rows: dict) -> float | None:
        """Syarat umum sebelum membuka posisi baru apa pun (sinyal 1H maupun long harian): tidak di-pause,
        candle belum basi, batas rugi harian belum tercapai, tidak di jendela berita.
        Return equity jika entry boleh, None jika ditahan (alasan di self._entry_skip_note)."""
        rk = self.fcfg.risk
        if STOP_FUTURES_FILE.exists():
            log.warning("Entry Futures di-PAUSE (file STOP_FUTURES / tombol dashboard)")
            self._entry_skip_note = "bot di-PAUSE (file STOP_FUTURES / tombol dashboard)"
            return None
        if self._stop_reason:
            return None
        self._entry_skip_note = ""
        max_delay = float(self.fcfg.strategy.get("max_entry_delay_min", 10) or 0)
        bar_close = self.last_bar_for_print + pd.Timedelta(hours=1)
        late_min = (pd.Timestamp.now(tz="UTC") - bar_close).total_seconds() / 60.0
        if max_delay > 0 and late_min > max_delay:
            sigs = [s for s, r in rows.items() if bool(r["long_sig"]) or bool(r["short_sig"])]
            log.warning("Entry Futures dilewati: candle %s UTC sudah tutup %.0f menit lalu (> %g mnt)%s",
                        f"{self.last_bar_for_print:%H:%M}", late_min, max_delay,
                        f" | sinyal basi: {', '.join(sigs)}" if sigs else "")
            self._entry_skip_note = (f"candle sudah tutup {late_min:.0f} mnt lalu (> {max_delay:g} mnt)"
                                     + (f", sinyal basi: {', '.join(console.base(s) for s in sigs)}" if sigs else ""))
            return None
        prices = {s: float(r["close"]) for s, r in rows.items()}
        eq = self.equity(prices)
        # Hari trading = tanggal WIB (UTC+7), sama dengan statistik "Hari ini" di Telegram
        today = (pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=7)).strftime("%Y-%m-%d")
        if self.store.get("day") != today:
            self.store.set("day", today)
            self.store.set("day_start_equity", eq)
        start = self.store.get("day_start_equity") or eq
        if start > 0 and eq < start * (1.0 - float(rk.daily_loss_limit_pct) / 100.0):
            log.warning("Daily loss limit Futures tercapai (%.2f -> %.2f) -> stop entry hari ini", start, eq)
            self._entry_skip_note = (f"batas rugi harian {float(rk.daily_loss_limit_pct):g}% tercapai "
                                     f"({start:.2f} -> {eq:.2f} USDT), entry lanjut besok 00:00 WIB")
            return None
        # Filter berita: jangan buka posisi baru menjelang & sesaat setelah rilis CPI/PPI/FOMC/NFP/dll
        try:
            news_note = self.news.skip_note() if self.news.enabled else ""
        except Exception as e:  # noqa: BLE001  (kalender bermasalah tidak boleh menghentikan bot)
            log.warning("Filter berita error (%s) -> diabaikan", e)
            news_note = ""
        if news_note:
            log.warning("Entry Futures dilewati: %s", news_note)
            self._entry_skip_note = news_note
            return None
        return eq

    def _entries(self, rows: dict, eq: float):
        """Entry sinyal 1H (short altcoin, rute long, slot hari sepi). `eq` = equity dari _entry_gate."""
        rk = self.fcfg.risk
        cooldown = self.store.get("cooldown", {})
        now = pd.Timestamp.now(tz="UTC")
        # Slot "hari sepi": belum ada entry di hari WIB ini & sudah lewat jam cut -> 1 trade hampir-lolos 0.5x
        dc = fd.drought_cfg(self.fcfg)
        n_near_now = self._n_near_slots()
        near_ok = (fd.in_drought(self.last_bar_for_print, self.store.get("last_entry_wib_date"), dc)
                   and n_near_now < dc["slots"])
        cands = []
        for sym, r in rows.items():
            if sym in self.positions:
                continue
            if is_btc_symbol(sym):
                # BTC hanya lewat rute long BTC (tidak pernah short / slot sepi)
                if not (btc_long_route_on(self.fcfg) and self.md.allowed(sym)):
                    continue
            elif not self.md.allowed(sym, self.cfg):
                continue
            if pd.Timestamp(cooldown.get(sym, "1970-01-01T00:00:00Z")) > now:
                continue
            if bool(r["long_sig"]):
                cands.append((int(r["long_score"]), float(r["vol_ratio"]), "long", sym, r, False))
            elif bool(r["short_sig"]):
                cands.append((int(r["short_score"]), float(r["vol_ratio"]), "short", sym, r, False))
            elif near_ok and not is_btc_symbol(sym):
                nc = self._near_candidate(sym, dc)
                if nc:
                    cands.append((nc[0], nc[1], nc[2], sym, nc[3], True))
        cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
        if any(c[5] for c in cands):
            log.info("Slot hari sepi aktif: belum ada entry hari ini (WIB) -> kandidat hampir-lolos: %s",
                     ", ".join(f"{console.base(c[3])} {c[2].upper()}" for c in cands if c[5]))

        # Posisi yang sudah ada di OKX (manual / bot lain / sisa lama) -> simbol itu tidak disentuh.
        # Di net_mode, order baru di simbol yang sama akan mengurangi/membalik posisi tersebut.
        try:
            live_any = {s for (s, _side) in self.broker.exchange_positions(any_margin=True)}
        except Exception as e:  # noqa: BLE001
            log.warning("Cek posisi OKX sebelum entry gagal (%s) -> entry ditunda", e)
            self._entry_skip_note = "cek posisi OKX gagal (koneksi), entry ditunda"
            return

        for score, _, side, sym, row, near in cands:
            if self._stop_reason:
                break
            # OPEN yang hasilnya belum diketahui (pending_opens) ikut dihitung agar tidak melebihi batas.
            # Slot normal (max_open_positions) & slot hari sepi dihitung terpisah.
            pend = {s: v for s, v in (self.store.get("pending_opens", {}) or {}).items() if s not in self.positions}
            n_near = self._n_near_slots()
            # slot long harian (posisi & OPEN harian yang belum terkonfirmasi) tidak memakai max_open_positions
            n_strict = len(self.positions) + len(pend) - n_near - self._n_daily_slots()
            if near and n_near >= dc["slots"]:
                continue
            if not near and n_strict >= int(rk.max_open_positions):
                continue
            if sym in live_any:
                log.warning("%s: sinyal %s dilewati -> sudah ada posisi di OKX yang bukan milik bot",
                            sym, side.upper())
                console.event("SKIP", sym, f"{side.upper()} dilewati: ada posisi lain di simbol ini")
                continue
            if bool(self.fcfg.strategy.get("oi_filter_enabled", False)):
                oi_min = float(self.fcfg.strategy.get("oi_min_change_24h_pct", -3.0))
                oi_chg = self.md.oi_change_24h(sym)
                if oi_chg is not None and oi_chg < oi_min:
                    self._last_oi_skips.append((sym, side, oi_chg))
                    log.info("%s: sinyal %s diblokir filter OI (OI 24j %+.1f%% < %.1f%%)",
                             sym, side.upper(), oi_chg, oi_min)
                    console.event("SKIP", sym, f"{side.upper()} dilewati: OI 24j {oi_chg:+.1f}% (< {oi_min:.1f}%)")
                    continue
            cash = self.cash()
            price = float(row["close"])
            plan = plan_futures_entry(side, price, float(row["atr"]), eq, cash, entry_fcfg_for(row, self.fcfg, side))
            if plan and near:
                plan = fd.scale_plan(plan, dc, self.fcfg)     # ukuran 0.5x
            if not plan:
                log.info("%s: sinyal %s tapi margin tidak layak (cash=%.2f)", sym, side.upper(), cash)
                continue

            # Catat order yang akan dikirim: jika respons hilang (jaringan putus setelah order terkirim),
            # _sync_exchange akan menemukan posisinya di OKX lalu mengadopsi + memasang OCO.
            pend = self.store.get("pending_opens", {}) or {}
            pend[sym] = {"side": side, "ts": time.time(), "r": plan["r"], "price": price, "score": score,
                         "regime": str(row["regime"]), "trigger": ("near:" if near else "") + str(row["trigger"]),
                         "lev": plan["leverage"], "near": bool(near)}
            self.store.set("pending_opens", pend)
            try:
                filled_ct, ct_val, avg, fee_cost, lev = self.broker.open_position(
                    sym, side, plan["notional"], price, plan["leverage"]
                )
            except ccxt.NetworkError as e:
                log.error("%s: OPEN %s hasilnya tidak diketahui (jaringan): %s -> dicek ulang di monitor",
                          sym, side.upper(), e)
                console.event("GAGAL", sym, f"OPEN {side.upper()} belum terkonfirmasi (jaringan) -> dicek ulang")
                continue
            except Exception as e:  # noqa: BLE001
                log.error("%s: OPEN %s gagal: %s", sym, side.upper(), e)
                console.event("GAGAL", sym, f"OPEN {side.upper()} gagal: {e}")
                # order pasti tidak terkirim / ditolak. OrderNotFound adalah turunan InvalidOrder di ccxt,
                # tapi artinya "status belum terbaca" -> pending dipertahankan untuk adopsi.
                if (isinstance(e, (ValueError, ccxt.InvalidOrder, ccxt.InsufficientFunds))
                        and not isinstance(e, ccxt.OrderNotFound)):
                    self._clear_pending(sym)
                continue

            if filled_ct <= 0:
                self._clear_pending(sym)
                continue

            # SIMPAN POSISI DULU ke DB segera setelah fill (anti orphan jika algo order error!)
            p = self._new_position(sym, side, filled_ct, ct_val, avg, lev, plan["r"], fee_cost,
                                   score, str(row["regime"]), ("near:" if near else "") + str(row["trigger"]))
            if near:
                p.notes = [fd.NEAR]
            self.positions[sym] = p
            self._mark_entry_today()
            self.store.save_position(p)
            self._clear_pending(sym)

            # Pasang 2-OCO (SL+TP1 50% & SL+TP2 50%) di server OKX
            try:
                self._ensure_bracket(p)
            except Exception as e:  # noqa: BLE001
                log.error("%s: pasang 2-OCO gagal (akan dicoba ulang otomatis di monitor): %s", sym, e)

            k_reg = regime_size_mult(row["regime"], side, self.fcfg)
            console.event(
                "BUY" if side == "long" else "SELL", sym,
                f"OPEN {side.upper()} {lev:.0f}x @ {console.px(avg)} · margin {p.margin:.2f} USDT "
                f"(notional {p.notional:.2f}) · SL {console.px(p.stop)} · TP1 {console.px(p.tp1)} · "
                f"TP2 {console.px(p.tp2)} {'[2-OCO OKX ✓]' if p.sl_algo_id else '[backup monitor]'}",
            )
            self.notify.send(
                f"FUTURES {side.upper()} {sym} ({lev:.0f}x)"
                + (" [SLOT HARI SEPI, ukuran 0.5x]" if near else "")
                + (f"\nporsi kondisi {row['regime']}: {k_reg:g}x" if k_reg != 1.0 else "")
                + f"\nharga {avg:.6g} | margin {p.margin:.2f} USDT\n"
                f"SL {p.stop:.6g} | TP1 {p.tp1:.6g} | TP2 {(p.tp2 or 0):.6g}"
                + ("" if p.sl_algo_id else "\n⚠ OCO server GAGAL dipasang, backup monitor aktif")
            )

    # ------------------------------------------------------------------
    # LONG HARIAN (bot/futures_daily.py): scan candle harian sekali sehari, SL ikut naik, slot terpisah
    def _n_daily_slots(self) -> int:
        """Slot long harian yang terpakai: posisi bertanda daily + OPEN harian yang belum terkonfirmasi."""
        pend = self.store.get("pending_opens", {}) or {}
        return (sum(1 for p in self.positions.values() if fdl.is_daily(p))
                + sum(1 for s, v in pend.items() if s not in self.positions and v.get("daily")))

    def _daily_fetch(self, day: pd.Timestamp, dpar: dict, only_positions: bool) -> dict | None:
        """Ambil candle harian UTC sampai `day` dan hitung sinyal long harian tiap koin.
        Return {"day", "rows": {simbol: baris sinyal hari itu}, "complete"} atau None jika candle harian
        BTC untuk `day` belum tersedia."""
        n = fdl.bars_needed(dpar)
        btc_d = self.md.ohlcv(BTC_SWAP, "1d", n)
        btc_d = btc_d[btc_d.index <= day]
        if not len(btc_d) or btc_d.index[-1] != day:
            log.info("Long harian: candle harian BTC %s belum tersedia dari OKX", f"{day:%Y-%m-%d}")
            return None
        held = [s for s, p in self.positions.items() if fdl.is_daily(p)]
        syms = held if only_positions else list(dict.fromkeys(held + self.universe + [BTC_SWAP]))
        rows, failed = {}, []
        for sym in syms:
            try:
                dd = btc_d if sym == BTC_SWAP else self.md.ohlcv(sym, "1d", n)
                dd = dd[dd.index <= day]
                if not len(dd) or dd.index[-1] != day:
                    failed.append(sym)
                    continue
                rows[sym] = fdl.daily_signals(dd, btc_d, dpar).iloc[-1]
            except ccxt.NetworkError as e:
                failed.append(sym)
                log.info("%s: candle harian gagal (koneksi): %s", sym, e)
            except Exception as e:  # noqa: BLE001
                failed.append(sym)
                log.warning("%s: gagal hitung sinyal harian: %s", sym, e)
        if failed:
            log.warning("Long harian: candle harian %s belum lengkap untuk %s", f"{day:%Y-%m-%d}",
                        ", ".join(console.base(x) for x in failed))
        sigs = [console.base(sym) for _, sym, _ in fdl.rank_candidates(rows)]
        btc_ok = bool(next(iter(rows.values()))["btc_ok"]) if rows else False
        self.store.set("daily_scan", {"day": f"{day:%Y-%m-%d}", "ts": time.time(), "n": len(rows),
                                      "btc_ok": btc_ok, "signals": sigs})
        log.info("LONG HARIAN | candle %s | BTC di atas rata-rata %d hari: %s | sinyal: %s",
                 f"{day:%Y-%m-%d}", dpar["btc_sma_days"], "YA" if btc_ok else "TIDAK", ", ".join(sigs) or "-")
        # posisi harian yang datanya gagal -> scan diulang di jam berikutnya agar SL-nya tetap diperbarui
        return {"day": day, "rows": rows, "complete": not any(x in held for x in failed)}

    def _daily_step(self, rows: dict, bar: pd.Timestamp) -> None:
        """Sekali per hari UTC (setelah candle harian tutup): hitung sinyal harian & naikkan SL posisi harian.
        Posisi harian yang masih terbuka tetap dikelola walau fitur dimatikan di config."""
        dc = fdl.daily_cfg(self.fcfg)
        held = [s for s, p in self.positions.items() if fdl.is_daily(p)]
        if not dc and not held:
            return
        dpar = fdl.daily_params(self.fcfg)
        day = fdl.last_closed_day(bar)
        scan = getattr(self, "_daily_scan", None)
        if not scan or scan["day"] != day or not scan["complete"]:
            scan = self._daily_fetch(day, dpar, only_positions=dc is None)
            if scan is None:
                return
            self._daily_scan = scan
        managed = self.store.get("daily_managed", {}) or {}
        for sym in held:
            p = self.positions.get(sym)
            if p is None or managed.get(sym) == str(day):
                continue
            entry_ts = pd.Timestamp(p.entry_time)
            entry_ts = entry_ts.tz_localize("UTC") if entry_ts.tzinfo is None else entry_ts
            if entry_ts >= day + fdl.DAY:
                managed[sym] = str(day)      # dibuka setelah candle harian ini tutup -> mulai dihitung besok
                continue
            r = scan["rows"].get(sym)
            if r is None:
                continue
            old_stop = p.stop
            fdl.on_daily_close(p, float(r["close"]), float(r["atr"]), dpar)
            managed[sym] = str(day)
            if abs(p.stop - old_stop) / max(old_stop, 1e-12) > 1e-4:
                cur = float(rows[sym]["close"]) if sym in rows else None
                self._move_sl_on_exchange(p, current_px=cur)
                console.event("SL", sym, f"SL long harian naik {console.px(old_stop)} → {console.px(p.stop)}")
            else:
                self.store.save_position(p)
        self.store.set("daily_managed", {s: d for s, d in managed.items() if s in self.positions})

    def _daily_entries(self, rows: dict, eq: float, bar: pd.Timestamp) -> None:
        """Buka long harian (slot terpisah) untuk kandidat hari ini, maksimal `entry_window_hours` jam
        setelah candle harian tutup. Dipanggil hanya jika _entry_gate mengizinkan."""
        dc = fdl.daily_cfg(self.fcfg)
        scan = getattr(self, "_daily_scan", None)
        if not dc or not scan:
            return
        day = fdl.last_closed_day(bar)
        if scan["day"] != day:
            return
        hours_late = ((bar + pd.Timedelta(hours=1)) - (day + fdl.DAY)).total_seconds() / 3600.0
        if hours_late > dc["entry_window_hours"] or self._n_daily_slots() >= dc["max_positions"]:
            return
        cooldown = self.store.get("cooldown", {})
        now = pd.Timestamp.now(tz="UTC")
        pend0 = self.store.get("pending_opens", {}) or {}
        ok_rows = {}
        for sym, r in scan["rows"].items():
            if sym in self.positions or sym in pend0 or sym not in rows:
                continue
            if not (self.md.allowed(sym) if is_btc_symbol(sym) else self.md.allowed(sym, self.cfg)):
                continue
            if pd.Timestamp(cooldown.get(sym, "1970-01-01T00:00:00Z")) > now:
                continue
            ok_rows[sym] = r
        cands = fdl.rank_candidates(ok_rows)
        if not cands:
            return
        try:
            live_any = {s for (s, _side) in self.broker.exchange_positions(any_margin=True)}
        except Exception as e:  # noqa: BLE001
            log.warning("Cek posisi OKX sebelum entry long harian gagal (%s) -> ditunda", e)
            return
        for score, sym, dr in cands:
            if self._stop_reason or self._n_daily_slots() >= dc["max_positions"]:
                break
            if sym in live_any:
                console.event("SKIP", sym, "LONG harian dilewati: ada posisi lain di simbol ini")
                continue
            cash = self.cash()
            price = float(rows[sym]["close"])
            plan = fdl.plan_daily_entry(price, float(dr["atr"]), eq, cash, self.fcfg, dc)
            if not plan:
                log.info("%s: sinyal LONG harian tapi margin tidak layak (cash=%.2f)", sym, cash)
                continue
            regime = str(rows[sym]["regime"])
            pend = self.store.get("pending_opens", {}) or {}
            pend[sym] = {"side": "long", "ts": time.time(), "r": plan["r"], "price": price,
                         "score": int(round(score)), "regime": regime, "trigger": fdl.TRIGGER,
                         "lev": plan["leverage"], "near": False, "daily": True}
            self.store.set("pending_opens", pend)
            try:
                filled_ct, ct_val, avg, fee_cost, lev = self.broker.open_position(
                    sym, "long", plan["notional"], price, plan["leverage"]
                )
            except ccxt.NetworkError as e:
                log.error("%s: OPEN LONG harian hasilnya tidak diketahui (jaringan): %s -> dicek ulang di monitor",
                          sym, e)
                console.event("GAGAL", sym, "OPEN LONG harian belum terkonfirmasi (jaringan) -> dicek ulang")
                continue
            except Exception as e:  # noqa: BLE001
                log.error("%s: OPEN LONG harian gagal: %s", sym, e)
                console.event("GAGAL", sym, f"OPEN LONG harian gagal: {e}")
                if (isinstance(e, (ValueError, ccxt.InvalidOrder, ccxt.InsufficientFunds))
                        and not isinstance(e, ccxt.OrderNotFound)):
                    self._clear_pending(sym)
                continue
            if filled_ct <= 0:
                self._clear_pending(sym)
                continue

            # SIMPAN POSISI DULU ke DB segera setelah fill (anti orphan jika order SL error)
            p = self._new_position(sym, "long", filled_ct, ct_val, avg, lev, plan["r"], fee_cost,
                                   int(round(score)), regime, fdl.TRIGGER)
            fdl.mark_daily(p)
            self.positions[sym] = p
            self.store.save_position(p)
            self._clear_pending(sym)
            try:
                self._ensure_bracket(p)      # tp1_done & tanpa TP2 -> 1 order SL (conditional) di server OKX
            except Exception as e:  # noqa: BLE001
                log.error("%s: pasang SL server gagal (akan dicoba ulang otomatis di monitor): %s", sym, e)
            sl_pct = (p.stop / avg - 1.0) * 100.0
            console.event(
                "BUY", sym,
                f"OPEN LONG HARIAN {lev:.0f}x @ {console.px(avg)} · margin {p.margin:.2f} USDT "
                f"(notional {p.notional:.2f}) · SL {console.px(p.stop)} ({sl_pct:+.1f}%) · tanpa TP "
                f"{'[SL OKX ✓]' if p.sl_algo_id else '[backup monitor]'}",
            )
            self.notify.send(
                f"FUTURES LONG HARIAN {sym} ({lev:.0f}x)\n"
                f"harga {avg:.6g} | margin {p.margin:.2f} USDT (nilai posisi {p.notional:.2f})\n"
                f"SL {p.stop:.6g} ({sl_pct:+.1f}%) | tanpa TP, SL ikut naik tiap hari"
                + ("" if p.sl_algo_id else "\n⚠ SL server GAGAL dipasang, backup monitor aktif")
            )

    def _n_near_slots(self) -> int:
        """Slot hari sepi yang terpakai: posisi bertanda near + OPEN near yang belum terkonfirmasi."""
        pend = self.store.get("pending_opens", {}) or {}
        return (sum(1 for p in self.positions.values() if fd.is_near(p))
                + sum(1 for s, v in pend.items() if s not in self.positions and v.get("near")))

    def _seed_last_entry_day(self) -> None:
        """Pertama kali jalan / DB baru: isi last_entry_wib_date dari entry terakhir (posisi & riwayat trade),
        agar slot hari sepi tidak aktif di hari yang sebenarnya sudah ada entry."""
        if self.store.get("last_entry_wib_date"):
            return
        times = [p.entry_time for p in self.positions.values()]
        try:
            times += [t["entry_time"] for t in self.store.trades(limit=5)]
        except Exception:  # noqa: BLE001
            pass
        ts = [pd.Timestamp(t) for t in times if t]
        if ts:
            last = max(x.tz_localize("UTC") if x.tzinfo is None else x for x in ts)
            self.store.set("last_entry_wib_date", str(fd.wib_date(last.floor("1h") - pd.Timedelta(hours=1))))

    def _mark_entry_today(self) -> None:
        """Catat hari WIB (dari label candle, sama dengan backtest) saat ada entry apa pun."""
        self.store.set("last_entry_wib_date", str(fd.wib_date(self.last_bar_for_print)))

    def _near_candidate(self, sym: str, dc: dict):
        """Sinyal hampir-lolos 1 koin (tier dihitung malas, berhenti di tier pertama yang memberi sinyal)."""
        ctx = getattr(self, "_scan_ctx", None) or {}
        df = (ctx.get("dfs") or {}).get(sym)
        if df is None:
            return None

        def get(j):
            try:
                d = compute_futures_signals(df, ctx["btc"], ctx["domf"], fd.relaxed_fcfg(self.fcfg, fd.TIERS[j][1]),
                                            symbol=sym)
                r = d.iloc[-1]
                return r if d.index[-1] == self.last_bar_for_print else None
            except Exception as e:  # noqa: BLE001
                log.info("%s: sinyal hampir-lolos tier %d gagal: %s", sym, j + 1, e)
                return None
        return fd.near_candidate(get, self.last_bar_for_print, dc)

    def _clear_pending(self, sym: str) -> None:
        pend = self.store.get("pending_opens", {}) or {}
        if pend.pop(sym, None) is not None:
            self.store.set("pending_opens", pend)

    def _close(self, p: FuturesPosition, price: float, reason: str, fraction: float | None = None):
        ct_to_close = p.contracts * fraction if fraction else p.contracts
        if fraction is None:
            self.broker.cancel_algo_orders(p.symbol, p.sl_algo_id, p.tp1_algo_id)
            p.sl_algo_id, p.tp1_algo_id = "", ""
        else:
            self.broker.cancel_algo_orders(p.symbol, p.tp1_algo_id)
            p.tp1_algo_id = ""
        try:
            closed_ct, avg, fee_cost = self.broker.close_position(p.symbol, p.side, ct_to_close, price)
        except Exception as e:  # noqa: BLE001
            log.error("%s: CLOSE %s gagal -> pasang ulang proteksi OCO: %s", p.symbol, p.side.upper(), e)
            self._safe_ensure_bracket(p)
            return

        if closed_ct <= 0:
            if fraction is not None:
                after_futures_tp1(p, self.fcfg)
                self._safe_ensure_bracket(p)
                log.warning("%s: TP1 parsial di bawah min kontrak -> SL OCO dipindah ke breakeven", p.symbol)
            else:
                # Cek apakah posisi ternyata sudah nol di OKX
                try:
                    live = self.broker.exchange_positions()
                except Exception as e:  # noqa: BLE001
                    log.warning("%s: cek posisi gagal (%s) -> proteksi OCO dipasang ulang", p.symbol, e)
                    self._safe_ensure_bracket(p)
                    return
                if (p.symbol, p.side) not in live:
                    self._record_external_close(p, fallback_px=price)
                else:
                    self._safe_ensure_bracket(p)
            return

        q_closed = closed_ct * p.ct_val
        gross = (avg - p.entry_price) * q_closed if p.side == "long" else (p.entry_price - avg) * q_closed
        net = gross - fee_cost
        ratio_closed = min(1.0, closed_ct / p.contracts) if p.contracts > 0 else 1.0
        p.margin *= (1.0 - ratio_closed)
        # Decimal: 0.03-0.01 di float = 0.0199999.. lalu terpotong 1 lot saat dipasang OCO
        p.contracts = max(0.0, float(Decimal(repr(p.contracts)) - Decimal(repr(closed_ct))))
        p.realized_pnl += net
        p.fees_paid += fee_cost

        if fraction is not None and p.contracts > 1e-12:
            after_futures_tp1(p, self.fcfg)
            self._safe_ensure_bracket(p)
            console.event(
                "TP1", p.symbol,
                f"tutup {fraction * 100:.0f}% {p.side.upper()} @ {console.px(avg)} · "
                f"SL OCO pindah ke {console.px(p.stop)} (breakeven di server OKX)",
            )
            return

        if fraction is None:
            # Market close bisa terisi sebagian (proteksi price-band OKX / timeout). Posisi baru dianggap
            # selesai jika OKX benar-benar menunjukkan 0 kontrak; sisanya tetap dilindungi OCO.
            try:
                ep = self.broker.exchange_positions().get((p.symbol, p.side))
                remaining = ep["contracts"] if ep else 0.0
            except Exception as e:  # noqa: BLE001  tidak bisa dicek -> pakai sisa hitungan lokal (fail-safe)
                log.warning("%s: cek posisi setelah CLOSE gagal (%s) -> pakai sisa lokal %.6g",
                            p.symbol, e, p.contracts)
                ep, remaining = None, p.contracts
            if remaining > 1e-12:
                p.contracts = remaining
                if ep and ep["margin"] > 0:
                    p.margin = ep["margin"]
                log.error("%s: CLOSE hanya terisi sebagian, sisa %.6g kontrak -> OCO dipasang lagi, "
                          "close dicoba ulang", p.symbol, p.contracts)
                self._safe_ensure_bracket(p)
                self.notify.send(f"⚠ {p.symbol}: CLOSE {reason} baru terisi sebagian, sisa {p.contracts:g} "
                                 f"kontrak tetap dilindungi SL {p.stop:.6g}")
                return

        self._finalize_trade(p, avg, reason)

    def _record_external_close(self, p: FuturesPosition, fallback_px: float | None = None):
        """Catat posisi yang sudah ditutup di OKX (server OCO SL/TP2 atau manual) memakai data akurat OKX."""
        self.broker.cancel_algo_orders(p.symbol, p.sl_algo_id, p.tp1_algo_id)
        # Harga exit = fill close TERAKHIR (bukan closeAvgPx positions-history, yang merata-ratakan
        # TP1 + exit akhir sehingga TP2 terbaca sebagai trail_stop).
        last_px, last_fee = self.broker.last_close_fill(p.symbol, p.side, p.entry_time)
        hist = self.broker.last_closed_position_summary(p.symbol, p.side, p.entry_time)
        if hist and hist["close_px"] > 0:
            fill_px = last_px or hist["close_px"]
            p.realized_pnl = hist["realized_pnl"]
            p.fees_paid = max(p.fees_paid, hist["fee"] + hist["funding"])
        else:
            fill_px = last_px or fallback_px or p.stop
            gross = (fill_px - p.entry_price) * p.qty if p.side == "long" else (p.entry_price - fill_px) * p.qty
            p.realized_pnl += (gross - last_fee)
            p.fees_paid += last_fee

        p.contracts = 0.0
        p.margin = 0.0
        hit_tp2 = p.tp2 is not None and (
            (p.side == "long" and fill_px >= p.tp2 * 0.995)
            or (p.side == "short" and fill_px <= p.tp2 * 1.005)
        )
        in_profit_stop = (
            (p.side == "long" and p.stop >= p.entry_price)
            or (p.side == "short" and p.stop <= p.entry_price)
        )
        reason = "tp2" if hit_tp2 else ("trail_stop" if in_profit_stop else "exchange_sl")
        self._finalize_trade(p, fill_px, reason)

    def _finalize_trade(self, p: FuturesPosition, fill: float, reason: str):
        pnl = p.realized_pnl
        now = pd.Timestamp.now(tz="UTC")
        pct = pnl / p.initial_margin * 100.0 if p.initial_margin else 0.0
        self.store.record_trade({
            "symbol": p.symbol, "side": p.side, "leverage": p.leverage, "fees": p.fees_paid,
            "entry_time": p.entry_time, "exit_time": str(now),
            "entry_price": p.entry_price, "exit_price": fill,
            "qty": p.initial_qty, "cost": p.initial_margin, "proceeds": p.initial_margin + pnl,
            "pnl": pnl, "pnl_pct": pct,
            "r_multiple": pnl / (p.initial_qty * p.r) if p.r else 0.0,
            "bars": p.bars_held, "reason": reason, "regime": p.regime,
            "entry_score": p.entry_score, "trigger": p.trigger,
        })
        cd = self.store.get("cooldown", {})
        cd[p.symbol] = str(now + pd.Timedelta(hours=int(self.fcfg.risk.cooldown_bars)))
        self.store.set("cooldown", cd)
        self.store.delete_position(p.symbol)
        self.positions.pop(p.symbol, None)
        # status alert/bracket milik posisi ini direset -> masalah pada posisi berikutnya tetap dilaporkan
        self._alerted.discard(f"bracket:{p.symbol}")
        self._set_stale(p.symbol, False)
        why = EXIT_TXT.get(reason, reason)
        console.event(
            "SELL", p.symbol,
            f"CLOSE {p.side.upper()} @ {console.px(fill)} · {why} · "
            + console.pnl_c(pnl, f"PnL {pnl:+.2f} {self.cfg.quote} ({pct:+.2f}%)"),
        )
        self.notify.send(
            f"CLOSE {p.side.upper()} {p.symbol} @ {fill:.6g} | {reason}\n"
            f"PnL {pnl:+.2f} {self.cfg.quote} ({pct:+.2f}%)"
        )
