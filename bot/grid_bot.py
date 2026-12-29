"""Bot GRID FUTURES ikut tren (OKX contract grid bawaan) - menggantikan bot futures tren saat grid.enabled.

Bot ini TIDAK menaruh order grid sendiri: grid dijalankan oleh fitur "Contract Grid" di server OKX
(sama seperti grid di aplikasi). Bot hanya memutuskan, tiap candle 1H tutup:
  - kapan grid LONG / SHORT dibuka di tiap koin, dengan range & jumlah grid otomatis,
  - kapan grid ditutup (tren besar berbalik, harga keluar range).
Aturan lengkap: bot/grid_strategy.py. Stop-loss range juga dipasang di server OKX (slTriggerPx),
jadi tetap terlindungi saat bot mati.

State (terpisah dari bot futures tren): data/state_grid.db (live) atau data/state_grid_demo.db (demo).
"""
from __future__ import annotations

import logging
import math
import time
import traceback

import ccxt
import pandas as pd

from . import console
from .config import ROOT, grid_store_name, okx_demo, okx_mode_label
from .dominance import DominanceFeed, dominance_features
from .exchange import Connection, DataIncomplete, retry
from .futures_exchange import FuturesMarketData, OkxFuturesBroker
from . import grid_strategy as gs
from .notifier import Notifier
from .state import Store

log = logging.getLogger("grid")
STOP_FILE = ROOT / "STOP_FUTURES"     # file pause yang sama dengan bot futures: tidak membuka grid baru
ALGO = "contract_grid"
EQUITY_EVERY_S = 300
INCOMPLETE_GRACE_MIN = 10
MISSING_CHECKS = 30          # grid hilang dari daftar aktif & tidak ada di riwayat: tunggu 30x cek (~30 menit)
MAX_LOSS_RETRY_S = 1800      # stop-loss rugi maksimal gagal dipasang -> coba lagi tiap 30 menit
STALE_PNL_MIN = 15           # data PnL OKX lebih tua dari ini -> laporan diberi tanda
WIB = pd.Timedelta(hours=7)


def _f(x, default=0.0) -> float:
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _wib(ts: float | pd.Timestamp) -> str:
    t = pd.Timestamp(ts, unit="s", tz="UTC") if isinstance(ts, (int, float)) else ts
    return (t + WIB).strftime("%d %b %H:%M WIB")


# ---- format pesan Telegram (teks biasa, baris pendek supaya rapi di HP)
LINE = "──────────────"


def _px(x: float) -> str:
    """Harga ringkas: 45,387 · 58.07 · 0.7615"""
    x = float(x or 0)
    if abs(x) >= 1000:
        return f"{x:,.0f}"
    if abs(x) >= 1:
        return f"{x:,.2f}"
    return f"{x:.4g}"


def _m(v: float) -> str:
    """Uang bertanda: +1,234.56 / -12.30"""
    return f"{float(v or 0):+,.2f}"


def _dot(v: float) -> str:
    return "🟢" if float(v or 0) >= 0 else "🔴"


def _side_icon(side: str) -> str:
    return "📈" if side == "long" else "📉"


class GridApi:
    """Pembungkus endpoint OKX /api/v5/tradingBot/grid/* untuk contract grid."""

    def __init__(self, ex: ccxt.okx):
        self.ex = ex

    @staticmethod
    def _first(res: dict) -> dict:
        data = (res or {}).get("data") or []
        d = data[0] if data else {}
        if str(d.get("sCode", "0")) not in ("0", ""):
            raise ccxt.ExchangeError(f"OKX grid ditolak: sCode={d.get('sCode')} {d.get('sMsg')}")
        return d

    def max_grid_qty(self, inst_id: str, lo: str, hi: str, lev: int) -> int | None:
        try:
            r = retry(self.ex.public_get_tradingbot_grid_grid_quantity,
                      {"instId": inst_id, "runType": "2", "algoOrdType": ALGO, "maxPx": hi, "minPx": lo,
                       "lever": str(lev)}, tries=3)
            return int(_f(((r.get("data") or [{}])[0]).get("maxGridQty"), 0)) or None
        except Exception as e:  # noqa: BLE001
            log.info("max grid quantity %s tidak didapat (%s)", inst_id, e)
            return None

    def place(self, inst_id: str, side: str, lo: str, hi: str, n: int, sz: str, lev: int, sl: str) -> str:
        """Buka contract grid. TIDAK di-retry (cegah grid ganda); timeout dicek lewat daftar grid aktif."""
        params = {"instId": inst_id, "algoOrdType": ALGO, "maxPx": hi, "minPx": lo, "gridNum": str(n),
                  "runType": "2", "sz": sz, "direction": side, "lever": str(lev), "basePos": True,
                  "slTriggerPx": sl}
        d = self._first(self.ex.private_post_tradingbot_grid_order_algo(params))
        if not d.get("algoId"):
            raise ccxt.ExchangeError(f"OKX grid tanpa algoId: {d}")
        return str(d["algoId"])

    def stop(self, algo_id: str, inst_id: str) -> None:
        """Hentikan grid & tutup semua posisinya dengan market (stopType 1)."""
        self._first(self.ex.private_post_tradingbot_grid_stop_order_algo(
            [{"algoId": algo_id, "instId": inst_id, "algoOrdType": ALGO, "stopType": "1"}]))

    def details(self, algo_id: str) -> dict:
        r = retry(self.ex.private_get_tradingbot_grid_orders_algo_details, {"algoOrdType": ALGO, "algoId": algo_id})
        return (r.get("data") or [{}])[0]

    def amend_sl(self, algo_id: str, inst_id: str, **sl) -> None:
        """Ubah stop-loss grid yang sedang jalan: slTriggerPx (harga) atau slRatio (% rugi). "" = hapus."""
        self._first(self.ex.private_post_tradingbot_grid_amend_order_algo(
            {"algoId": algo_id, "instId": inst_id, **sl}))

    def set_max_loss(self, algo_id: str, inst_id: str, ratio: str, sl_px: str) -> dict:
        """Ganti stop-loss harga dengan stop-loss % rugi; kembalikan detail grid jika OKX terbukti menerimanya.
        OKX menolak keduanya sekaligus (50024). Urutan: ganti langsung -> hapus & pasang dalam 1 perintah ->
        2 perintah. Jika semua gagal, stop-loss harga dipasang lagi supaya grid tidak pernah tanpa stop-loss."""
        err, px_ok = "", True
        for steps in ([{"slRatio": ratio}], [{"slTriggerPx": "", "slRatio": ratio}],
                      [{"slTriggerPx": ""}, {"slRatio": ratio}]):
            try:
                for kw in steps:
                    self.amend_sl(algo_id, inst_id, **kw)
            except Exception as e:  # noqa: BLE001  (hasil akhir ditentukan dari pembacaan ulang)
                err = str(e)[-200:]
            time.sleep(1)
            try:
                d = self.details(algo_id)
            except Exception as e:  # noqa: BLE001  (tidak tahu keadaan terakhir -> anggap stop-loss harga hilang)
                err, px_ok = str(e)[-200:], False
                break
            if abs(abs(_f(d.get("slRatio"))) - float(ratio)) < 1e-6:
                return d
            px_ok = _f(d.get("slTriggerPx")) > 0
            err = err or f"OKX membaca slRatio={d.get('slRatio')!r}"
            log.info("Stop-loss %% rugi lewat %s belum berhasil: %s", steps, err)
        if not px_ok:
            self.amend_sl(algo_id, inst_id, slTriggerPx=sl_px)
        raise ccxt.ExchangeError(err)

    def pending(self) -> list[dict]:
        return list(retry(self.ex.private_get_tradingbot_grid_orders_algo_pending,
                          {"algoOrdType": ALGO}).get("data") or [])

    def history(self, algo_id: str) -> dict | None:
        r = retry(self.ex.private_get_tradingbot_grid_orders_algo_history, {"algoOrdType": ALGO, "algoId": algo_id})
        data = r.get("data") or []
        return data[0] if data else None

    def min_investment(self, inst_id: str, side: str, lo: str, hi: str, n: int, lev: int) -> float | None:
        """Modal minimum OKX untuk grid ini (USDT); None jika tidak bisa dihitung."""
        r = retry(self.ex.private_post_tradingbot_grid_min_investment, {
            "instId": inst_id, "algoOrdType": ALGO, "maxPx": hi, "minPx": lo, "gridNum": str(n), "runType": "2",
            "direction": side, "lever": str(lev), "basePos": True})
        data = r.get("data") or []
        try:
            return float(data[0]["minInvestmentData"][0]["amt"])
        except (IndexError, KeyError, TypeError, ValueError):
            return None

    def live_orders(self, algo_id: str) -> list[dict]:
        """Order grid yang masih antri (belum terisi), maks 100 per halaman."""
        out, after = [], ""
        for _ in range(3):
            p = {"algoOrdType": ALGO, "algoId": algo_id, "type": "live", "limit": "100"}
            if after:
                p["after"] = after
            data = list(retry(self.ex.private_get_tradingbot_grid_sub_orders, p).get("data") or [])
            out += data
            if len(data) < 100:
                break
            after = str(data[-1].get("ordId") or "")
            if not after:
                break
        return out


class GridBot:
    def __init__(self, cfg):
        self.cfg = cfg
        self.gp = gs.grid_params(cfg)
        self.lev = int(self.gp["leverage"])
        # OKX contract grid hanya memasang ~71% posisi dari lever yang dikirim (cek VPS: 1.77x modal pada lever 5,
        # backtest 2.5x). okx_lever dinaikkan supaya ukuran posisi sama dengan backtest `leverage`.
        self.okx_lever = int(self.gp.get("okx_lever") or self.lev)
        self.coins = [c.upper() for c in self.gp["coins"]]
        # scanner: maks grid aktif sekaligus; urutan grid.coins = prioritas (koin besar dulu). None = 1 grid per koin.
        self.max_active = int(self.gp.get("max_active_grids") or 0) or len(self.coins)
        self.syms = {c: gs.swap_symbol(c, cfg.quote) for c in self.coins}
        self._stop_reason = ""
        self._err_streak = 0
        self._last_err_alert = 0.0
        self.store = Store(grid_store_name(cfg))
        self.md = FuturesMarketData()
        self.broker = OkxFuturesBroker(cfg, require_futures_acct=True)
        self.api = GridApi(self.broker.ex)
        self.dom = DominanceFeed(cfg)
        self.notify = Notifier(cfg)
        self.grids: dict[str, dict] = dict(self.store.get("grids", {}) or {})   # coin -> info grid bot
        self.foreign: set[str] = set()          # koin yang punya grid lain (dibuat manual) -> tidak disentuh
        self.live: dict[str, dict] = {}         # algoId -> data pending terbaru dari OKX
        self.status: dict[str, dict] = {}       # coin -> hasil evaluasi candle terakhir
        self.last_bar: pd.Timestamp | None = None
        self.last_equity_ts = 0.0
        self._last_report_slot: int | None = None
        self.started = time.time()
        self.inst = {c: self.broker.ex.market(s)["id"] for c, s in self.syms.items()
                     if s in self.broker.ex.markets}
        missing = [c for c in self.coins if c not in self.inst]
        if missing:
            log.warning("Koin tidak tersedia di akun %s, dilewati: %s", okx_mode_label(cfg), ", ".join(missing))
            self.coins = [c for c in self.coins if c in self.inst]
        self._reconcile()

    # ------------------------------------------------------------------ state
    def _save(self):
        self.store.set("grids", self.grids)

    def _reconcile(self):
        """Samakan catatan bot dengan grid yang benar-benar aktif di OKX (setelah restart)."""
        self._refresh_live()
        ours = {g["algo_id"] for g in self.grids.values()}
        for coin, g in list(self.grids.items()):
            g.pop("max_loss_try", None); g.pop("max_loss_warned", None)     # setelah update bot: langsung coba lagi
            g.pop("missing", None)                     # hitungan dari sebelum restart tidak berurutan lagi
            if g["algo_id"] not in self.live:
                self._finalize(coin, g.get("stop_reason") or "okx_stop")
        inst2coin = {v: k for k, v in self.inst.items()}
        for aid, d in self.live.items():
            coin = inst2coin.get(str(d.get("instId")))
            if coin and aid not in ours:
                self.foreign.add(coin)
                log.warning("%s: ada contract grid lain di OKX (algoId %s, bukan buatan bot) -> koin ini tidak "
                            "disentuh bot sampai grid itu dihentikan", coin, aid)

    def _refresh_live(self):
        self.live = {str(d.get("algoId")): d for d in self.api.pending()}

    # ------------------------------------------------------------------ akun
    def balance(self) -> tuple[float, float]:
        """(saldo USDT bebas, total ekuitas = bebas + margin & PnL semua grid aktif bot)."""
        data = retry(self.broker.ex.private_get_account_balance, {"ccy": self.cfg.quote})["data"]
        free = 0.0
        for d in (data[0].get("details", []) if data else []):
            if d.get("ccy") == self.cfg.quote:
                free = _f(d.get("availBal"))
        in_grids = sum(_f(g.get("sz")) + _f((self.live.get(g["algo_id"]) or g.get("last") or {}).get("totalPnl"))
                       for g in self.grids.values() if g.get("state") == "running")
        return free, free + in_grids

    # ------------------------------------------------------------------ loop
    def run(self):
        free, eq = self.balance()
        self._banner(free, eq)
        self.notify.send(
            f"▶️ GRID BOT START · {okx_mode_label(self.cfg)}\n"
            f"Leverage {self.lev}x{self._lever_note()}\n"
            f"Saldo {eq:,.2f} {self.cfg.quote}\n"
            f"Bebas {free:,.2f} {self.cfg.quote}\n"
            f"Grid aktif {len(self.grids)}/{self.max_active} · {self._coins_txt()}")
        log.warning("MODE GRID FUTURES %s (%sx) - %s. Ctrl+C untuk berhenti.", okx_mode_label(self.cfg), self.lev,
                    "UANG VIRTUAL (OKX Demo)" if okx_demo(self.cfg) else "UANG ASLI")
        self._install_signal_handlers()
        try:
            self._loop()
        finally:
            why = self._stop_reason or "proses berhenti tidak normal"
            log.warning("Grid Bot berhenti: %s", why)
            if self._stop_reason:
                try:
                    hb = self.store.get("heartbeat", {}) or {}
                    hb["stopped"] = {"ts": time.time(), "why": why}
                    self.store.set("heartbeat", hb)
                except Exception:  # noqa: BLE001
                    pass
            self.notify.send(f"⛔ Grid Bot BERHENTI ({why}) | grid aktif={len(self.grids)} "
                             f"(grid & stop-loss tetap jalan di server OKX)")

    def _install_signal_handlers(self):
        import signal

        def _handler(signum, _frame):
            if self._stop_reason:
                raise KeyboardInterrupt
            self._stop_reason = f"sinyal {signal.Signals(signum).name}"
            log.warning("Menerima %s -> bot berhenti setelah langkah yang sedang berjalan selesai", self._stop_reason)

        for name in ("SIGTERM", "SIGHUP", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _handler)
                except (ValueError, OSError):
                    pass

    def _loop(self):
        delay = float(self.cfg.loop.candle_close_delay_s)
        while not self._stop_reason:
            try:
                now = pd.Timestamp.now(tz="UTC")
                bar = now.floor("1h") - pd.Timedelta(hours=1)
                self.monitor()
                if (now - now.floor("1h")).total_seconds() >= delay and bar != self.last_bar:
                    self.analyze(bar)
                    self.last_bar = bar
                self._err_streak = 0
            except KeyboardInterrupt:
                self._stop_reason = self._stop_reason or "Ctrl+C"
                raise
            except (ccxt.NetworkError, DataIncomplete) as e:
                log.warning("Putaran ditunda (%s: %s) -> diulang", type(e).__name__, str(e)[-200:])
                self._on_loop_error(f"{type(e).__name__}: {str(e)[-200:]}")
                self._sleep(15)
                continue
            except Exception as e:  # noqa: BLE001
                log.error("Error loop Grid: %s\n%s", e, traceback.format_exc())
                self._on_loop_error(f"{type(e).__name__}: {e}")
                self._sleep(15)
                continue
            now = pd.Timestamp.now(tz="UTC")
            due = now.floor("1h") + pd.Timedelta(seconds=delay)
            if now >= due:
                due += pd.Timedelta(hours=1)
            self._sleep(max(1.0, min(float(self.cfg.loop.monitor_seconds), (due - now).total_seconds())))

    def _sleep(self, seconds: float):
        end = time.time() + seconds
        while not self._stop_reason and time.time() < end:
            time.sleep(min(1.0, max(0.0, end - time.time())))

    def _on_loop_error(self, msg: str):
        self._err_streak += 1
        try:
            self._heartbeat(error=msg)
        except Exception as e:  # noqa: BLE001
            log.error("heartbeat gagal: %s", e)
        if self._err_streak >= 3 and time.time() - self._last_err_alert > 1800:
            self._last_err_alert = time.time()
            self.notify.send(f"⚠ Grid Bot error {self._err_streak}x berturut-turut: {msg[:300]}")

    def _heartbeat(self, kind: str = "monitor", error: str | None = None):
        hb = self.store.get("heartbeat", {}) or {}
        hb.update({"mode": "grid", "pid_started": self.started, f"last_{kind}": time.time(),
                   "universe": self.coins, "paused": STOP_FILE.exists(),
                   "order_type": f"contract grid {self.lev}x", "err_streak": self._err_streak,
                   "net": Connection.snapshot()})
        if error:
            hb["last_error"] = {"ts": time.time(), "msg": error[:300]}
        self.store.set("heartbeat", hb)

    # ------------------------------------------------------------------ monitor (tiap ~60 detik)
    def monitor(self):
        self._refresh_live()
        for coin, g in list(self.grids.items()):
            d = self.live.get(g["algo_id"])
            if d is None:                              # grid sudah berhenti (SL server / likuidasi / manual / bot)
                self._finalize(coin, g.get("stop_reason") or "okx_stop")
                continue
            if g.pop("missing", None):
                log.info("%s: grid muncul lagi di daftar aktif OKX -> tetap dipantau", coin)
            g["last"] = {k: d.get(k) for k in ("totalPnl", "gridProfit", "floatProfit", "pnlRatio", "arbitrageNum",
                                               "liqPx", "state", "investment", "fee", "fundingFee", "actualLever",
                                               "uTime")}
            if g.get("state") == "stopping" and time.time() - g.get("stop_ts", 0) > 600:
                log.warning("%s: grid belum berhenti 10 menit setelah perintah stop -> kirim ulang", coin)
                self._stop(coin, g.get("stop_reason") or "manual")
        self._liq_guard()
        self._ensure_max_loss()
        self._save()
        if time.time() - self.last_equity_ts >= EQUITY_EVERY_S:
            free, eq = self.balance()
            self.store.record_equity(eq, free)
            self.last_equity_ts = time.time()
        try:
            self._maybe_grid_report()
        except Exception as e:  # noqa: BLE001  (laporan gagal tidak boleh mengganggu monitor)
            log.warning("Laporan grid 10 menit gagal: %s", e)
        self._heartbeat("monitor")

    def _liq_guard(self):
        """Pengaman likuidasi: grid bertambah posisi saat harga melawan arahnya, sehingga titik likuidasi
        bergeser mendekati harga dan bisa melewati stop-loss server. Jika jarak harga ke likuidasi
        < grid.liq_guard_pct (default 5%, 0 = mati), grid ditutup bot sebelum OKX melikuidasi."""
        lim = float(self.gp.get("liq_guard_pct") or 0)
        if lim <= 0:
            return
        run = {c: g for c, g in self.grids.items()
               if g.get("state") == "running" and _f((g.get("last") or {}).get("liqPx")) > 0}
        if not run:
            return
        try:
            prices = self.md.last_prices([self.syms[c] for c in run])
        except Exception as e:  # noqa: BLE001
            log.warning("Pengaman likuidasi: harga belum bisa diambil (%s) -> cek lagi putaran berikut", e)
            return
        for c, g in run.items():
            px = prices.get(self.syms[c])
            liq = _f(g["last"].get("liqPx"))
            dist = gs.liq_distance_pct(g["side"], px, liq)
            if dist is None or dist >= lim:
                continue
            log.warning("%s: harga %.6g tinggal %.2f%% dari likuidasi %.6g -> tutup grid", c, px, dist, liq)
            pnl_now = _f(g["last"].get("totalPnl"))
            self.notify.send(
                f"🛡 PENGAMAN LIKUIDASI · {c}\n"
                f"{LINE}\n"
                f"Harga {_px(px)}\n"
                f"Likuidasi {_px(liq)}\n"
                f"Jarak {dist:.1f}% (batas {lim:g}%)\n"
                f"{LINE}\n"
                f"Grid {g['side'].upper()} ditutup sekarang\n"
                f"supaya modal tidak habis.\n"
                f"PnL saat ini {_dot(pnl_now)} {_m(pnl_now)} {self.cfg.quote}")
            self._stop(c, "likuidasi_dekat")

    def _needs_max_loss(self, g: dict) -> bool:
        """True jika likuidasi lebih dekat (atau hampir sama) dengan stop-loss harga di batas range, sehingga
        stop-loss harga tidak cukup melindungi. Di leverage kecil stop-loss harga kena duluan -> tetap dipakai."""
        liq = _f((g.get("last") or {}).get("liqPx"))
        if float(self.gp.get("max_loss_pct") or 0) <= 0 or liq <= 0:
            return False
        return liq < g["sl"] * 1.06 if g["side"] == "short" else liq > g["sl"] * 0.94

    def _ensure_max_loss(self):
        """Stop-loss rugi maksimal di server OKX (grid.max_loss_pct, % modal grid), menggantikan stop-loss harga
        kalau likuidasi lebih dekat. Tanpa ini grid leverage tinggi bisa dilikuidasi saat bot mati."""
        want = float(self.gp.get("max_loss_pct") or 0)
        for c, g in self.grids.items():
            if g.get("state") != "running" or g["algo_id"] not in self.live or g.get("max_loss") == want \
                    or not self._needs_max_loss(g) or time.time() - g.get("max_loss_try", 0) < MAX_LOSS_RETRY_S:
                continue
            g["max_loss_try"] = time.time()
            try:
                d = self.api.set_max_loss(g["algo_id"], g["inst_id"], f"{want / 100:g}",
                                          self.broker.ex.price_to_precision(self.syms[c], g["sl"]))
            except Exception as e:  # noqa: BLE001  (gagal pasang tidak boleh mengganggu monitor)
                g.pop("max_loss", None)
                log.warning("%s: stop-loss rugi maksimal belum terpasang (%s) -> coba lagi 30 menit lagi", c, e)
                if not g.get("max_loss_warned"):
                    g["max_loss_warned"] = True
                    self.notify.send(f"⚠️ {c}: batas rugi {want:g}% BELUM terpasang di OKX\n{str(e)[-200:]}\n"
                                     f"Dicoba lagi tiap 30 menit. Pengaman likuidasi bot tetap aktif.")
                continue
            g["max_loss"] = want
            log.info("%s: stop-loss rugi maksimal %g%% terpasang di OKX (slRatio %s, slTriggerPx %s)", c, want,
                     d.get("slRatio"), d.get("slTriggerPx"))
            self.notify.send(f"🛑 BATAS RUGI TERPASANG · {c}\n{LINE}\n"
                             f"Grid ditutup OKX kalau rugi {want:g}% modal\n"
                             f"= {_f(g.get('sz')) * want / 100:,.2f} {self.cfg.quote}\n"
                             f"Tetap jalan walau bot mati.\n"
                             f"Menggantikan stop-loss harga {_px(g['sl'])}\n"
                             f"karena likuidasi {_px(_f(g['last'].get('liqPx')))} lebih dekat.")

    def _max_loss_txt(self, g: dict) -> list[str]:
        want = float(self.gp.get("max_loss_pct") or 0)
        if g.get("max_loss"):
            return [f"Batas rugi -{g['max_loss']:g}% modal ✅"]
        return [f"Batas rugi -{want:g}% modal ⚠️ belum terpasang"] if self._needs_max_loss(g) else []

    def _maybe_grid_report(self):
        """Laporan singkat GRID AKTIF ke Telegram tiap N menit (telegram.position_report_min, default 10;
        0 = mati), hanya jika ada grid aktif. Slot awal jam dilewati (sudah ada laporan 1 jam)."""
        mins = int(float(self.cfg.telegram.get("position_report_min", 10) or 0))
        if mins <= 0 or not self.grids or not self.notify.enabled:
            return
        now = pd.Timestamp.now(tz="UTC")
        slot = int(now.timestamp() // (mins * 60))
        if self._last_report_slot is None:
            self._last_report_slot = slot          # baru start: tunggu slot berikutnya
            return
        if slot == self._last_report_slot:
            return
        self._last_report_slot = slot
        if now.minute < mins:
            return
        prices = self.md.last_prices([self.syms[c] for c in self.grids])
        q = self.cfg.quote
        lines = [f"📌 GRID AKTIF · {_wib(now)}", LINE, *self._stale_lines(now)]
        for c, g in self.grids.items():
            d = g.get("last") or {}
            px = prices.get(self.syms[c]) or g["start_px"]
            pnl = _f(d.get("totalPnl"))
            sz = _f(g.get("sz"))
            pos = (px - g["lo"]) / (g["hi"] - g["lo"]) * 100 if g["hi"] > g["lo"] else 0.0
            sgn = 1.0 if g["side"] == "long" else -1.0
            move = (px / g["start_px"] - 1) * 100 * sgn
            d_sl = (g["sl"] / px - 1) * 100
            liq = _f(d.get("liqPx"))
            stop_tag = " ⏳menutup" if g.get("state") == "stopping" else ""
            lines += [
                f"{_side_icon(g['side'])} {c} {g['side'].upper()}{stop_tag}",
                self._modal_txt(g),
                f"{_dot(pnl)} PnL {_m(pnl)} {q} ({pnl / sz * 100 if sz else 0:+.1f}%)",
                f"TP {int(_f(d.get('arbitrageNum')))}x = {_m(d.get('gridProfit'))} {q}",
                f"Ngambang {_m(d.get('floatProfit'))} {q}",
                f"Biaya order {_m(d.get('fee'))} · funding {_m(d.get('fundingFee'))}",
                *self._queue_lines(g, self._queue(c, g)),
                f"Harga {_px(g['start_px'])} → {_px(px)} ({move:+.2f}% {'✅' if move >= 0 else '⚠️'})",
                f"Range {pos:.0f}%" + ("" if g.get("max_loss") else f" · SL {d_sl:+.1f}%")
                + (f" · Liq {(liq / px - 1) * 100:+.1f}%" if liq else ""),
                *self._max_loss_txt(g),
                ""]
        a = self._active_sum()
        lines += [LINE,
                  f"💰 Total {_dot(a['pnl'])} {_m(a['pnl'])} {q}",
                  f"Modal dipakai {a['modal']:,.2f} {q}",
                  f"TP {a['tp']}x = {_m(a['grid'])} {q}",
                  f"Ngambang {_m(a['float'])} {q}",
                  f"Biaya order {_m(a['fee'])} {q}",
                  f"Funding {_m(a['funding'])} {q} ({'diterima' if a['funding'] >= 0 else 'dibayar'})"]
        self.notify.send("\n".join(lines))

    def _finalize(self, coin: str, reason: str):
        """Grid sudah tidak aktif di OKX: ambil hasil akhir, catat trade, kabari Telegram."""
        g = self.grids.get(coin)
        if not g:
            return
        try:
            h = self.api.history(g["algo_id"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: riwayat grid %s belum bisa diambil (%s) -> coba lagi nanti", coin, g["algo_id"], e)
            return
        if h is None:
            # Hilang dari daftar aktif tapi belum ada di riwayat: bisa jadi OKX hanya salah kirim daftar kosong.
            # Jangan langsung dianggap selesai, nanti grid yang masih jalan tidak dipantau lagi.
            g["missing"] = int(g.get("missing") or 0) + 1
            if g["missing"] == 1:
                log.warning("%s: grid %s tidak ada di daftar aktif maupun riwayat OKX -> tunggu, belum dianggap "
                            "selesai", coin, g["algo_id"])
            if g["missing"] < MISSING_CHECKS:
                return
        last = g.get("last") or {}
        pnl = _f((h or {}).get("totalPnl"), _f(last.get("totalPnl")))
        sz = _f(g.get("sz"))
        end_ts = _f((h or {}).get("uTime"), time.time() * 1000) / 1000
        px = None
        try:
            px = self.md.last_prices([self.syms[coin]]).get(self.syms[coin])
        except Exception:  # noqa: BLE001
            pass
        self.store.record_trade({
            "symbol": self.syms[coin], "side": g["side"],
            "entry_time": str(pd.Timestamp(g["start_ts"], unit="s", tz="UTC")),
            "exit_time": str(pd.Timestamp(end_ts, unit="s", tz="UTC")),
            "entry_price": g["start_px"], "exit_price": px or 0.0, "qty": 0.0, "cost": sz,
            "proceeds": sz + pnl, "pnl": pnl, "pnl_pct": pnl / sz * 100 if sz else 0.0, "r_multiple": 0.0,
            "bars": int((end_ts - g["start_ts"]) / 3600), "reason": reason, "regime": g.get("regime", ""),
            "entry_score": int(_f((h or last).get("arbitrageNum"), 0)), "trigger": "contract_grid",
            "leverage": float(self.lev), "fees": 0.0,
        })
        del self.grids[coin]
        self._save()
        self.notify.send(
            f"🏁 GRID {g['side'].upper()} {coin} SELESAI\n"
            f"{LINE}\n"
            f"Alasan: {gs.EXIT_TXT.get(reason, reason)}\n"
            f"Modal {sz:,.2f} {self.cfg.quote}\n"
            f"Hasil {_dot(pnl)} {_m(pnl)} {self.cfg.quote} ({pnl / sz * 100 if sz else 0:+.2f}%)\n"
            f"TP {int(_f((h or last).get('arbitrageNum'), 0))}x · umur {max(0.0, end_ts - g['start_ts']) / 3600:.0f} jam"
            + ("" if h else "\n⚠️ Belum ada di riwayat OKX, hasil dari data terakhir.\nCek di aplikasi OKX grid ini "
                            "benar sudah berhenti."))

    def _stop(self, coin: str, reason: str):
        g = self.grids[coin]
        try:
            self.api.stop(g["algo_id"], g["inst_id"])
        except Exception as e:  # noqa: BLE001
            log.error("%s: perintah stop grid gagal (%s) -> dicoba lagi di putaran berikut", coin, e)
            self.notify.send(f"⚠ {coin}: stop grid gagal ({str(e)[:200]}) -> dicoba lagi")
        g["state"], g["stop_reason"], g["stop_ts"] = "stopping", reason, time.time()
        self._save()

    # ------------------------------------------------------------------ analisa (tiap candle 1H tutup)
    def _data(self, bar: pd.Timestamp) -> tuple[dict, pd.DataFrame]:
        days = int(self.gp["history_days"])
        btc_sym = gs.swap_symbol("BTC", self.cfg.quote)
        dfs = {"BTC": self.md.ohlcv_history(btc_sym, days)}
        for c in self.coins:
            if c != "BTC":
                dfs[c] = self.md.ohlcv_history(self.syms[c], days)
        late = (pd.Timestamp.now(tz="UTC") - (bar + pd.Timedelta(hours=1))).total_seconds() / 60
        stale = [c for c, d in dfs.items() if not len(d) or d.index[-1] < bar]
        if stale and late < INCOMPLETE_GRACE_MIN:
            raise DataIncomplete(f"candle {bar:%H:%M} UTC belum tersedia untuk {', '.join(stale)}")
        return dfs, stale

    def _dom_score(self, bar: pd.Timestamp) -> tuple[float | None, str]:
        if not self.gp["dominance_filter"]:
            return None, "-"
        try:
            dom = self.dom.history(n_bars=400)
            if len(dom) <= self.cfg.dominance.ema_slow + 10 or dom.index[-1] < bar - pd.Timedelta(hours=2):
                log.warning("Data dominance kosong/basi -> grid baru ditahan")
                return None, "data USDT.D basi"
            f = dominance_features(dom, self.cfg).iloc[-1]
            return float(f["regime_score"]), str(f["regime"])
        except Exception as e:  # noqa: BLE001
            log.warning("Dominance gagal (%s) -> grid baru ditahan", e)
            return None, "dominance gagal"

    def analyze(self, bar: pd.Timestamp):
        t0 = time.time()
        dfs, stale = self._data(bar)
        score, regime = self._dom_score(bar)
        btc_ind = dfs["BTC"]
        bsma = gs.btc_sma(btc_ind, self.gp)
        btc_close, btc_sma_v = float(btc_ind["close"].iloc[-1]), float(bsma.iloc[-1]) if len(bsma) else float("nan")
        rows = {}
        for c in self.coins:
            if c in stale:
                self.status[c] = {"why": "candle terbaru belum ada"}
                continue
            ind = gs.indicators(dfs[c], self.gp)
            r = ind.iloc[-1].to_dict()
            last = dfs[c].iloc[-1]
            st = gs.evaluate(r, btc_close, btc_sma_v, score, self.gp)
            st.update({"close": float(last["close"]), "low": float(last["low"]), "high": float(last["high"]),
                       "atrp": _f(r.get("atrp"), float("nan"))})
            self.status[c] = st
            rows[c] = st
        # 1) tutup grid yang syaratnya gagal
        for c, g in list(self.grids.items()):
            st = rows.get(c)
            if not st or g.get("state") != "running":
                continue
            why = gs.exit_reason(g, st["close"], st["low"], st["high"], st)
            if why:
                log.info("%s: tutup grid %s (%s)", c, g["side"], why)
                self._stop(c, why)
        # 2) buka grid baru
        opened = []
        if STOP_FILE.exists():
            log.info("File STOP_FUTURES ada -> tidak membuka grid baru")
        else:
            cands = [(c, "long" if rows[c]["ent_long"] else "short") for c in self.coins
                     if c in rows and c not in self.grids and c not in self.foreign
                     and (rows[c]["ent_long"] or rows[c]["ent_short"])]
            for c, side in cands:
                if len(self.grids) >= self.max_active:      # slot penuh (grid yang sedang ditutup ikut dihitung)
                    self.status[c]["why"] = f"{rows[c]['why']} · slot penuh"
                    continue
                ok = self._open(c, side, rows[c], regime)
                if ok:
                    opened.append(c)
        self._heartbeat("analyze")
        self._report(bar, score, regime, btc_close, btc_sma_v, opened)
        log.info("Analisa grid selesai %.1f dtk", time.time() - t0)

    def _alloc(self) -> float:
        """Modal (margin) grid baru: dibagi rata ke koin yang belum punya grid, dari saldo bebas
        dikurangi cadangan (100 - equity_use_pct)% ekuitas. Semua dalam persen saldo, tidak ada angka tetap."""
        free, eq = self.balance()
        reserve = eq * (1 - float(self.gp["equity_use_pct"]) / 100)
        if self.max_active < len(self.coins):
            slots = max(1, self.max_active - len(self.grids))
        else:
            slots = max(1, len([c for c in self.coins if c not in self.grids and c not in self.foreign]))
        return max(0.0, (free - reserve) / slots)

    def _open(self, coin: str, side: str, st: dict, regime: str) -> bool:
        sym, inst = self.syms[coin], self.inst[coin]
        alloc = self._alloc()
        if alloc < float(self.gp["min_investment_usdt"]):
            log.info("%s: modal grid %.2f < minimum %.2f -> lewati", coin, alloc, self.gp["min_investment_usdt"])
            return False
        try:
            price = float(self.md.last_prices([sym]).get(sym) or st["close"])
        except Exception:  # noqa: BLE001
            price = st["close"]
        lo, hi, n = gs.plan_range(price, st["atrp"], self.gp)
        ex = self.broker.ex
        lo_s, hi_s = ex.price_to_precision(sym, lo), ex.price_to_precision(sym, hi)
        mx = self.api.max_grid_qty(inst, lo_s, hi_s, self.okx_lever)
        if mx:
            n = min(n, mx)
        sl = lo * 0.998 if side == "long" else hi * 1.002
        sl_s = ex.price_to_precision(sym, sl)
        sz_s = f"{math.floor(alloc * 100) / 100:.2f}"
        try:
            need = self.api.min_investment(inst, side, lo_s, hi_s, n, self.okx_lever)
        except Exception as e:  # noqa: BLE001  (gagal hitung -> biarkan OKX yang memutuskan)
            log.warning("%s: modal minimum OKX belum bisa dicek (%s)", coin, e)
            need = None
        if need and float(sz_s) < need:
            log.info("%s: modal %.2f < minimum OKX %.2f -> lewati, coba koin berikutnya", coin, float(sz_s), need)
            self.status.setdefault(coin, {})["why"] = f"modal kurang (min {need:,.0f} {self.cfg.quote})"
            return False
        try:
            aid = self.api.place(inst, side, lo_s, hi_s, n, sz_s, self.okx_lever, sl_s)
        except ccxt.NetworkError as e:
            # respons hilang: cek apakah grid ternyata sudah dibuat (jangan sampai dobel)
            log.warning("%s: koneksi putus saat membuka grid (%s) -> cek daftar grid aktif", coin, e)
            time.sleep(3)
            self._refresh_live()
            ours = {g["algo_id"] for g in self.grids.values()}
            new = [a for a, d in self.live.items() if str(d.get("instId")) == inst and a not in ours]
            if not new:
                return False
            aid = new[0]
        except Exception as e:  # noqa: BLE001
            log.error("%s: buka grid %s DITOLAK OKX: %s", coin, side, e)
            self.notify.send(f"⚠ {coin}: buka GRID {side.upper()} ditolak OKX: {str(e)[:250]}")
            return False
        self.grids[coin] = {"algo_id": aid, "inst_id": inst, "side": side, "lo": float(lo_s), "hi": float(hi_s),
                            "n": n, "sz": float(sz_s), "sl": float(sl_s), "start_px": price,
                            "start_ts": time.time(), "regime": regime, "state": "running"}
        self._save()
        w = (float(hi_s) / price - 1) * 100
        self.notify.send(
            f"🚀 GRID {side.upper()} {coin} DIBUKA\n"
            f"{LINE}\n"
            f"Leverage {self.lev}x{self._lever_note()}\n"
            f"Modal {float(sz_s):,.2f} {self.cfg.quote}\n"
            f"Harga {_px(price)}\n"
            f"Range {_px(float(lo_s))} – {_px(float(hi_s))} (±{w:.1f}%)\n"
            f"{n} grid · jarak {self.gp['step_pct']}%\n"
            f"Stop-loss {_px(float(sl_s))}\n"
            f"Kondisi {regime}")
        console.event("BUY" if side == "long" else "SELL", sym,
                      f"GRID {side.upper()} {self.lev}x · {lo_s}–{hi_s} · {n} grid · modal {float(sz_s):,.2f}")
        return True

    # ------------------------------------------------------------------ laporan
    def _report(self, bar, score, regime, btc_close, btc_sma_v, opened):
        free, eq = self.balance()
        summ = self.store.trade_summary()
        q = self.cfg.quote
        up = btc_close > btc_sma_v
        lines = [f"⏱ GRID FUTURES {self.lev}x · {_wib(bar + pd.Timedelta(hours=1))}",
                 LINE,
                 *self._stale_lines(pd.Timestamp.now(tz="UTC")),
                 f"💼 Saldo {eq:,.2f} {q}",
                 f"Bebas {free:,.2f} {q}",
                 f"Grid aktif {len(self.grids)}/{self.max_active}",
                 "",
                 "🧭 Pasar",
                 f"BTC {_px(btc_close)} · rata² 100hr {_px(btc_sma_v)}",
                 f"→ {'di ATAS: boleh grid LONG' if up else 'di BAWAH: boleh grid SHORT'}",
                 f"Dominance {regime}" + (f" ({score:+.0f})" if score is not None else ""),
                 "",
                 "📊 Per koin"]
        for c in self.coins:
            g = self.grids.get(c)
            if g:
                d = g.get("last") or {}
                pnl = _f(d.get("totalPnl"))
                tag = " 🆕" if c in opened else (" ⏳" if g.get("state") == "stopping" else "")
                lines += [f"{_side_icon(g['side'])} {c} {g['side'].upper()}{tag}",
                          f"   {self._modal_txt(g)}",
                          f"   {_dot(pnl)} {_m(pnl)} {q} · TP {int(_f(d.get('arbitrageNum')))}x",
                          *self._queue_lines(g, self._queue(c, g), "   ")]
            elif c in self.foreign:
                lines.append(f"✋ {c} grid manual (tidak disentuh)")
            else:
                lines.append(f"⏸ {c} {self.status.get(c, {}).get('why', '-')}")
        a = self._active_sum()
        lines += ["", LINE]
        if self.grids:
            lines += [f"💰 Grid aktif {_dot(a['pnl'])} {_m(a['pnl'])} {q}",
                      f"Modal dipakai {a['modal']:,.2f} {q}" + (f" · posisi ~{a['pos']:,.0f} {q}" if a['pos'] else ""),
                      f"TP {a['tp']}x = {_m(a['grid'])} {q}",
                      f"Ngambang {_m(a['float'])} {q}",
                      f"Biaya order {_m(a['fee'])} {q}",
                      f"Funding {_m(a['funding'])} {q} ({'diterima' if a['funding'] >= 0 else 'dibayar'})",
                      ""]
        lines += [f"🏁 Grid ditutup: {summ['trades']}",
                  f"Hari ini {_m(summ['today_pnl'])} {q}",
                  f"Total {_m(summ['realized_pnl'])} {q}"]
        self.notify.send("\n".join(lines))

    def _coins_txt(self) -> str:
        if self.max_active < len(self.coins):
            return "prioritas " + " → ".join(self.coins)
        return ", ".join(self.coins)

    def _lever_note(self) -> str:
        return f", lever OKX {self.okx_lever}" if self.okx_lever != self.lev else ""

    def _queue(self, coin: str, g: dict) -> dict | None:
        """Ringkas order antri: TP (beli utk short / jual utk long) & tambah posisi (sebaliknya)."""
        try:
            orders = self.api.live_orders(g["algo_id"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s: order antri grid belum bisa diambil (%s)", coin, e)
            return None
        try:
            cv = float(self.broker.ex.market(self.syms[coin]).get("contractSize") or 1.0)
        except Exception:  # noqa: BLE001
            cv = 1.0
        side_tp = "buy" if g["side"] == "short" else "sell"
        out = {"tp_n": 0, "tp_usd": 0.0, "add_n": 0, "add_usd": 0.0}
        for o in orders:
            usd = _f(o.get("sz")) * _f(o.get("ctVal"), cv) * _f(o.get("px"))
            k = "tp" if str(o.get("side")).lower() == side_tp else "add"
            out[f"{k}_n"] += 1; out[f"{k}_usd"] += usd
        return out

    def _queue_lines(self, g: dict, qd: dict | None, indent: str = "") -> list[str]:
        if not qd:
            return []
        q = self.cfg.quote
        tp_w, add_w = ("beli", "jual") if g["side"] == "short" else ("jual", "beli")
        return [f"{indent}⏳ Antri TP {qd['tp_n']} {tp_w} · ~{qd['tp_usd']:,.0f} {q}",
                f"{indent}➕ Antri tambah {qd['add_n']} {add_w} · ~{qd['add_usd']:,.0f} {q}"]

    @staticmethod
    def _pos_usd(g: dict) -> float:
        """Nilai posisi (USDT). actualLever OKX = posisi / nilai grid SEKARANG (modal + PnL), bukan / modal awal."""
        d = g.get("last") or {}
        return max(0.0, _f(g.get("sz")) + _f(d.get("totalPnl"))) * _f(d.get("actualLever"))

    def _modal_txt(self, g: dict) -> str:
        """'Modal 9,732.91 USDT · posisi ~17,290 USDT'."""
        pos = self._pos_usd(g)
        return f"Modal {_f(g.get('sz')):,.2f} {self.cfg.quote}" + (f" · posisi ~{pos:,.0f} {self.cfg.quote}" if pos else "")

    def _stale_lines(self, now: pd.Timestamp) -> list[str]:
        """Peringatan jika angka PnL dari OKX sudah lama tidak diperbarui (server OKX macet)."""
        upd = {c: _f((g.get("last") or {}).get("uTime")) / 1000 for c, g in self.grids.items()}
        old = {c: t for c, t in upd.items() if t > 0 and now.timestamp() - t > STALE_PNL_MIN * 60}
        if not old:
            return []
        t = min(old.values())
        who = "" if len(old) == len(self.grids) else f" ({', '.join(old)})"
        return [f"⚠️ Data PnL OKX telat{who}",
                f"Terakhir update {_wib(t)}",
                "Angka PnL di bawah belum terbaru.",
                LINE]

    def _active_sum(self) -> dict:
        """Jumlah PnL / TP / biaya / funding semua grid yang masih jalan (data OKX terakhir)."""
        out = {"pnl": 0.0, "grid": 0.0, "float": 0.0, "fee": 0.0, "funding": 0.0, "tp": 0, "modal": 0.0, "pos": 0.0}
        for g in self.grids.values():
            d = g.get("last") or {}
            out["modal"] += _f(g.get("sz")); out["pos"] += self._pos_usd(g)
            out["pnl"] += _f(d.get("totalPnl")); out["grid"] += _f(d.get("gridProfit"))
            out["float"] += _f(d.get("floatProfit")); out["fee"] += _f(d.get("fee"))
            out["funding"] += _f(d.get("fundingFee")); out["tp"] += int(_f(d.get("arbitrageNum")))
        return out

    def _banner(self, free: float, eq: float):
        gp = self.gp
        mode = okx_mode_label(self.cfg)
        print("\n".join([
            console.c("═" * console.W, "d"),
            f" {console.c('OKX GRID FUTURES BOT (LONG & SHORT IKUT TREN)', 'b')}   mode "
            f"{console.c(mode, 'y' if okx_demo(self.cfg) else 'r', 'b')}   leverage {self.lev}x{self._lever_note()}",
            f" Ekuitas    : {eq:,.2f} {self.cfg.quote} (bebas {free:,.2f}) · dipakai {gp['equity_use_pct']:g}% · "
            + ("1 grid penuh (scanner)" if self.max_active == 1 else
               f"dibagi ke {self.max_active} grid" if self.max_active < len(self.coins) else "dibagi rata ke koin kosong"),
            f" Koin       : {self._coins_txt()} · grid aktif {len(self.grids)}/{self.max_active}"
            + (f" · grid manual (tidak disentuh): {', '.join(sorted(self.foreign))}" if self.foreign else ""),
            f" Long       : {'AKTIF' if gp['long'] else 'mati'} · Short: {'AKTIF' if gp['short'] else 'mati'} · "
            f"filter USDT.D: {'AKTIF' if gp['dominance_filter'] else 'mati'}",
            f" Range      : ±{gp['range_atr_days']:g}x ATR harian ({gp['min_range_pct']:g}–{gp['max_range_pct']:g}%) · "
            f"jarak {gp['step_pct']:g}%/grid geometrik · stop-loss di batas range (server OKX)",
            " " + (console.c("UANG VIRTUAL (OKX DEMO)", "y", "b") if okx_demo(self.cfg)
                   else console.c("UANG ASLI · CONTRACT GRID", "r", "b")),
            console.c("═" * console.W, "d"),
        ]))
