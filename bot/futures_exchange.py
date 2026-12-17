"""Akses data pasar OKX USDT Perpetual (SWAP) + broker LIVE Isolated Margin.

Diverifikasi terhadap dokumentasi OKX API v5 + ccxt:
  - Hanya linear USDT-margined SWAP crypto (instCategory=1, bukan saham tokenized / RWA).
  - Margin mode: ISOLATED (`tdMode=isolated`), leverage diset eksplisit per koin (default 2x).
  - Mendukung otomatis `long_short_mode` (hedge) dan `net_mode` (one-way).
  - Exit real-time di server OKX menggunakan 2 order OCO non-overlapping (sz1 + sz2 == total kontrak):
      * OCO #1 (50% kontrak): SL (mark price) + TP1 (last price)
      * OCO #2 (50% sisanya): SL (mark price) + TP2 (last price)
    Memakai `sz` eksplisit (bukan `closeFraction` yang ditolak di `long_short_mode`, error 51329)
    dan `cxlOnClosePos=True` sehingga semua algo otomatis batal saat posisi tertutup.
  - Geser SL (breakeven / trailing) memakai `POST /api/v5/trade/amend-algos` secara atomik
    tanpa jeda waktu tanpa proteksi.
"""
from __future__ import annotations

import logging
import secrets
import time
from decimal import Decimal

import ccxt
import pandas as pd

from .config import DATA_DIR, okx_demo, okx_keys, okx_proxy_opts
from .exchange import LEVERAGED, TF_MS, _ohlcv_df, looks_stable, retry

log = logging.getLogger(__name__)


def is_crypto_swap(market: dict | None) -> bool:
    """True HANYA untuk linear USDT-margined crypto perpetual SWAP."""
    if not market or not market.get("swap") or not market.get("linear"):
        return False
    return str((market.get("info") or {}).get("instCategory", "")) == "1"


def _reject_non_crypto_swap(symbol: str, market: dict | None):
    if not is_crypto_swap(market):
        raise ValueError(f"{symbol} bukan crypto USDT-SWAP -> order DITOLAK")


class FuturesMarketData:
    def __init__(self, exchange: ccxt.okx | None = None, cfg=None):
        self.ex = exchange or ccxt.okx({
            "enableRateLimit": True,
            "timeout": 20000,
            **okx_proxy_opts(cfg),
            "options": {"defaultType": "swap"},
        })
        retry(self.ex.load_markets)

    def allowed(self, symbol: str, cfg=None) -> bool:
        m = self.ex.markets.get(symbol)
        if not is_crypto_swap(m) or not m.get("active", True):
            return False
        if cfg is not None:
            if m.get("quote") != cfg.quote:
                return False
            base = m["base"].upper()
            excl = {x.upper() for x in cfg.futures.universe.exclude}
            if base in excl or LEVERAGED.search(base) or looks_stable(base):
                return False
        return True

    def filter_symbols(self, symbols: list[str], cfg) -> list[str]:
        norm = [s if ":" in s else f"{s}:{cfg.quote}" for s in symbols]
        ok = [s for s in norm if self.allowed(s, cfg)]
        dropped = sorted(set(norm) - set(ok))
        if dropped:
            log.warning("SWAP dikeluarkan (bukan crypto SWAP / excluded): %s", ", ".join(dropped))
        return ok

    def universe(self, cfg) -> list[str]:
        u = cfg.futures.universe
        if u.mode == "manual":
            syms = self.filter_symbols(list(u.manual), cfg)
            tk = retry(self.ex.fetch_tickers, syms) if syms else {}
            return [s for s in syms if not looks_stable(self.ex.markets[s]["base"], tk.get(s))]
        swaps = [s for s in self.ex.markets if self.allowed(s, cfg)]
        tickers = retry(self.ex.fetch_tickers, swaps) if swaps else {}
        rows = []
        for sym, t in tickers.items():
            if not self.allowed(sym, cfg):
                continue
            if looks_stable(self.ex.markets[sym]["base"], t):
                continue
            info = t.get("info") or {}
            last = float(t.get("last") or 0)
            vol_ccy = float(info.get("volCcy24h") or 0)
            qv = float(t.get("quoteVolume") or 0) or (vol_ccy * last)
            if qv >= float(u.min_quote_volume_24h):
                rows.append((sym, qv))
        rows.sort(key=lambda x: x[1], reverse=True)
        return [s for s, _ in rows[: int(u.top_n)]]

    def ohlcv(self, symbol: str, tf: str = "1h", limit: int = 300, closed_only: bool = True):
        if limit < 300:
            rows = retry(self.ex.fetch_ohlcv, symbol, tf, limit=limit + 1)
        else:
            rows, step = [], TF_MS[tf]
            cursor = self.ex.milliseconds() - (limit + 2) * step
            while True:
                batch = retry(self.ex.fetch_ohlcv, symbol, tf, since=cursor, limit=100)
                if not batch:
                    break
                rows += batch
                if batch[-1][0] + step <= cursor:
                    break
                cursor = batch[-1][0] + step
                if cursor > self.ex.milliseconds():
                    break
        df = _ohlcv_df(rows)
        if closed_only and len(df):
            now = pd.Timestamp.now(tz="UTC")
            df = df[df.index + pd.Timedelta(milliseconds=TF_MS[tf]) <= now]
        return df.tail(limit)

    def ohlcv_history(self, symbol: str, days: int, tf: str = "1h") -> pd.DataFrame:
        cache = DATA_DIR / "ohlcv_swap" / f"{symbol.replace('/', '_').replace(':', '_')}_{tf}.csv"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now_ms = self.ex.milliseconds()
        since = now_ms - days * 86_400_000
        old = None
        if cache.exists():
            old = pd.read_csv(cache, index_col=0, parse_dates=True)
            old.index = pd.to_datetime(old.index, utc=True)
            if len(old) and old.index[0] <= pd.Timestamp(since, unit="ms", tz="UTC") + pd.Timedelta(hours=4):
                since = int(old.index[-1].timestamp() * 1000) + 1
        rows, cursor = [], since
        while cursor < now_ms - TF_MS[tf]:
            batch = retry(self.ex.fetch_ohlcv, symbol, tf, since=cursor, limit=100)
            if not batch:
                cursor += 100 * TF_MS[tf]
                continue
            rows += batch
            nxt = batch[-1][0] + TF_MS[tf]
            if nxt <= cursor:
                break
            cursor = nxt
        df = _ohlcv_df(rows) if rows else pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        if old is not None and len(old):
            df = pd.concat([old, df]) if len(df) else old
            df = df[~df.index.duplicated(keep="last")].sort_index()
        df.index = pd.to_datetime(df.index, utc=True)
        now = pd.Timestamp.now(tz="UTC")
        # Candle yang masih berjalan JANGAN masuk cache: run berikutnya hanya mengambil bar yang lebih
        # baru, jadi bar setengah jadi itu akan tersimpan permanen dan merusak backtest.
        df = df[df.index + pd.Timedelta(milliseconds=TF_MS[tf]) <= now]
        df.to_csv(cache)
        start = pd.Timestamp(now_ms - days * 86_400_000, unit="ms", tz="UTC")
        return df[(df.index >= start) & (df.index + pd.Timedelta(milliseconds=TF_MS[tf]) <= now)]

    def last_prices(self, symbols: list[str], tries: int = 6) -> dict[str, float]:
        if not symbols:
            return {}
        t = retry(self.ex.fetch_tickers, symbols, tries=tries)
        return {s: float(t[s]["last"]) for s in symbols if s in t and t[s].get("last")}

    def oi_change_24h(self, symbol: str) -> float | None:
        """Perubahan Open Interest USD 24 jam terakhir (%) dari API publik OKX (gratis).
        Return float (% perubahan) atau None jika data gagal diambil (fail-safe).
        """
        cache = getattr(self, "_oi_cache", None)
        if cache is None:
            cache = self._oi_cache = {}
        bucket = int(time.time() // 3600)
        key = (symbol, bucket)
        if key in cache:
            return cache[key]
        m = self.ex.markets.get(symbol)
        inst_id = m["id"] if m else symbol.replace("/", "-").replace(":USDT", "-SWAP")
        try:
            res = retry(
                self.ex.publicGetRubikStatContractsOpenInterestHistory,
                {"instId": inst_id, "period": "1H", "limit": "30"},
                tries=3,
            )
            rows = (res or {}).get("data") or []
            # OKX mengembalikan terbaru dulu: [ts, oi, oiCcy, oiUsd]
            pts = sorted(((int(r[0]), float(r[3])) for r in rows if len(r) >= 4 and float(r[3]) > 0), key=lambda x: x[0])
            if len(pts) < 25:
                return None
            oi_now = pts[-1][1]
            oi_prev = pts[-25][1]
            chg_pct = (oi_now - oi_prev) / oi_prev * 100.0 if oi_prev > 0 else None
            if chg_pct is not None:
                cache[key] = chg_pct
            return chg_pct
        except Exception as e:  # noqa: BLE001
            log.warning("%s: gagal ambil Open Interest 24j OKX (%s) -> lanjut tanpa filter OI", symbol, e)
            return None


class OkxFuturesBroker:
    """Broker LIVE OKX USDT Perpetual SWAP (Isolated Margin + 2-OCO Server-side Exits)."""

    def __init__(self, cfg, require_futures_acct: bool = True):
        self.cfg = cfg
        self.fcfg = cfg.futures
        key, secret, pw = okx_keys(cfg)
        okx_cfg = cfg.get("okx", {}) or {}
        self.demo = okx_demo(cfg)
        self.ex = ccxt.okx({
            "apiKey": key, "secret": secret, "password": pw,
            "enableRateLimit": True, "timeout": 20000,
            "hostname": okx_cfg.get("hostname") or "www.okx.com",
            **okx_proxy_opts(cfg),
            "options": {
                "defaultType": "swap",
                "adjustForTimeDifference": True,
                "createOrder": "privatePostTradeOrder",
            },
        })
        if self.demo:
            # header x-simulated-trading: 1 -> order & saldo di OKX Demo Trading (uang virtual).
            # Data candle untuk sinyal tetap dari pasar asli (FuturesMarketData tanpa key).
            self.ex.set_sandbox_mode(True)
        retry(self.ex.load_markets)
        acc = retry(self.ex.private_get_account_config)["data"][0]
        self.acct_lv = str(acc.get("acctLv", "1"))
        self.pos_mode = str(acc.get("posMode", "net_mode"))
        if require_futures_acct and self.acct_lv == "1":
            raise SystemExit(
                "Akun OKX Anda masih dalam 'Spot mode' (acctLv=1) sehingga belum bisa trading Futures.\n"
                "Ubah dulu di aplikasi/web OKX: Trade -> Settings -> Account mode -> Futures mode "
                "(Single-currency margin), lalu jalankan `python main.py futures-check`."
            )
        self._lev_done: set[tuple[str, str]] = set()
        log.info("OKX FUTURES %s terhubung (%s | acctLv=%s | posMode=%s)",
                 "DEMO" if self.demo else "LIVE", self.ex.hostname, self.acct_lv, self.pos_mode)

    # ---------------- saldo & info ----------------
    def cash(self) -> float:
        data = retry(self.ex.private_get_account_balance, {"ccy": self.cfg.quote})["data"]
        details = data[0].get("details", []) if data else []
        for d in details:
            if d.get("ccy") == self.cfg.quote:
                return float(d.get("availBal") or 0.0)
        return 0.0

    def market_info(self, symbol: str) -> tuple[dict, float, float]:
        m = self.ex.market(symbol)
        ct_val = float(m.get("contractSize") or 1.0)
        min_ct = float((m.get("limits", {}).get("amount", {}) or {}).get("min") or 0.0)
        return m, ct_val, min_ct

    def fmt_contracts(self, symbol: str, qty: float) -> tuple[str, float]:
        """Format jumlah kontrak persis sesuai lotSz OKX (string & float).
        Di bawah 1 lot -> ("0", 0.0). ccxt melempar InvalidOrder untuk hasil 0, bukan mengembalikan 0."""
        if qty <= 0:
            return "0", 0.0
        try:
            s = str(self.ex.amount_to_precision(symbol, qty))
        except ccxt.InvalidOrder:
            return "0", 0.0
        return s, float(s)

    def ensure_leverage(self, symbol: str, side: str, leverage: float) -> float:
        m = self.ex.market(symbol)
        max_lev = float((m.get("limits", {}).get("leverage", {}) or {}).get("max") or leverage)
        lev = max(1, int(min(leverage, max_lev)))
        key = (symbol, side if self.pos_mode == "long_short_mode" else "net")
        if key in self._lev_done:
            return float(lev)
        body = {"instId": m["id"], "lever": str(lev), "mgnMode": "isolated"}
        if self.pos_mode == "long_short_mode":
            body["posSide"] = side
        retry(self.ex.private_post_account_set_leverage, body)
        self._lev_done.add(key)
        return float(lev)

    @staticmethod
    def _clid() -> str:
        return f"f{int(time.time() * 1000)}{secrets.token_hex(4)}"

    def _place(self, symbol: str, create, clid: str) -> str:
        try:
            return create()["id"]
        except ccxt.NetworkError as e:
            log.warning("%s: respons order Futures hilang (%s) -> cek clOrdId %s", symbol, type(e).__name__, clid)
            for _ in range(6):
                time.sleep(2)
                try:
                    return retry(self.ex.fetch_order, None, symbol, {"clOrdId": clid})["id"]
                except ccxt.OrderNotFound:
                    continue
            raise RuntimeError(f"{symbol}: order tidak ditemukan setelah gangguan jaringan") from e

    def _wait(self, oid: str, symbol: str, timeout_s: float = 15) -> dict:
        o, end = {}, time.time() + timeout_s
        while time.time() < end:
            o = retry(self.ex.fetch_order, oid, symbol)
            if o.get("status") in ("closed", "canceled"):
                return o
            time.sleep(0.5)
        return o

    @staticmethod
    def _fill_info(o: dict, fallback_px: float) -> tuple[float, float, float]:
        """Return (contracts_filled, avg_price, fee_cost_positive_usdt)."""
        info = o.get("info") or {}
        filled = float(info.get("accFillSz") or o.get("filled") or 0.0)
        avg = float(info.get("avgPx") or o.get("average") or fallback_px)
        raw_fee = float(info.get("fee") or 0.0)  # OKX: negatif = biaya, positif = rebate
        fee_cost = -raw_fee                      # positif = biaya
        return filled, avg, fee_cost

    # ---------------- open / close market ----------------
    def open_position(self, symbol: str, side: str, notional_usdt: float, price: float, leverage: float):
        """Buka posisi Futures isolated. Return (contracts, ct_val, avg_px, fee_cost, actual_lev)."""
        m, ct_val, min_ct = self.market_info(symbol)
        _reject_non_crypto_swap(symbol, m)
        actual_lev = self.ensure_leverage(symbol, side, leverage)

        raw_ct = notional_usdt / (price * ct_val)
        _, contracts = self.fmt_contracts(symbol, raw_ct)
        if contracts < min_ct or contracts <= 0:
            raise ValueError(
                f"{symbol}: ukuran {raw_ct:.4f} kontrak di bawah minimum OKX ({min_ct} kontrak ≈ "
                f"{min_ct * ct_val * price:.2f} USDT notional)"
            )
        order_side = "buy" if side == "long" else "sell"
        clid = self._clid()
        params = {"tdMode": "isolated", "clOrdId": clid}
        if self.pos_mode == "long_short_mode":
            params["posSide"] = side

        oid = self._place(
            symbol,
            lambda: self.ex.create_order(symbol, "market", order_side, contracts, None, params),
            clid,
        )
        # Order SUDAH diterima OKX. Error apa pun setelah titik ini = hasil tidak diketahui (bukan ditolak),
        # jadi dilempar sebagai NetworkError agar bot menyimpan pending_opens & mengadopsi posisinya.
        try:
            o = self._wait(oid, symbol)
        except ccxt.NetworkError:
            raise
        except Exception as e:  # noqa: BLE001  mis. OrderNotFound (51603) sesaat setelah order dibuat
            raise ccxt.NetworkError(f"{symbol}: status order {oid} belum terbaca: {e}") from e
        filled, avg, fee_cost = self._fill_info(o, price)
        if o.get("status") != "closed":
            log.warning("%s: market OPEN %s status=%s, terisi %.4f/%.4f kontrak",
                        symbol, side.upper(), o.get("status"), filled, contracts)
        return filled, ct_val, avg, fee_cost, actual_lev

    def close_position(self, symbol: str, side: str, contracts: float, price: float):
        """Tutup sebagian atau seluruh posisi Futures. Return (closed_contracts, avg_px, fee_cost)."""
        m, _, min_ct = self.market_info(symbol)
        _, amount = self.fmt_contracts(symbol, contracts)
        if amount <= 0 or amount < min_ct:
            log.warning("%s: kontrak %.6f di bawah min (%s) -> tidak bisa ditutup", symbol, contracts, min_ct)
            return 0.0, price, 0.0
        order_side = "sell" if side == "long" else "buy"
        clid = self._clid()
        params = {"tdMode": "isolated", "clOrdId": clid}
        if self.pos_mode == "long_short_mode":
            params["posSide"] = side
        else:
            params["reduceOnly"] = True

        oid = self._place(
            symbol,
            lambda: self.ex.create_order(symbol, "market", order_side, amount, None, params),
            clid,
        )
        o = self._wait(oid, symbol)
        filled, avg, fee_cost = self._fill_info(o, price)
        if o.get("status") != "closed":
            log.warning("%s: market CLOSE %s status=%s, terisi %.4f/%.4f kontrak",
                        symbol, side.upper(), o.get("status"), filled, amount)
        return filled, avg, fee_cost

    # ---------------- server-side 2-OCO Exit Protection (SL + TP1 & SL + TP2) ----------------
    @staticmethod
    def inst_id(symbol: str) -> str:
        """instId OKX tanpa butuh market aktif (koin yang sudah delisting hilang dari ex.markets)."""
        base, rest = symbol.split("/", 1)
        quote = rest.split(":", 1)[0]
        return f"{base}-{quote}-SWAP"

    def cancel_algo_orders(self, symbol: str, *algo_ids: str) -> bool:
        """Batalkan algo order. Return True jika OKX menerima pembatalan (atau tidak ada yang dibatalkan)."""
        ids = [str(a) for a in algo_ids if a]
        if not ids:
            return True
        try:
            iid = self.ex.market(symbol)["id"]
        except Exception:  # noqa: BLE001  (delisting -> BadSymbol: jangan sampai crash)
            iid = self.inst_id(symbol)
        payload = [{"algoId": aid, "instId": iid} for aid in ids]
        for attempt in range(2):
            try:
                self.ex.private_post_trade_cancel_algos(payload)
                return True
            except ccxt.NetworkError as e:
                log.info("%s: cancel algo %s gagal jaringan (%s), coba lagi", symbol, ids, e)
                time.sleep(1)
            except Exception as e:  # noqa: BLE001  (sudah tereksekusi / sudah batal)
                log.info("%s: cancel algo %s dilewati (%s)", symbol, ids, e)
                return True
        return False

    def pending_algo_ids(self, symbol: str | None = None) -> set[str]:
        """Ambil daftar algoId OCO & conditional yang benar-benar masih aktif di server OKX.
        Melempar exception jika salah satu query gagal: daftar sebagian TIDAK boleh dianggap lengkap,
        karena OCO yang sehat akan dikira hilang lalu dibatalkan/dipasang ganda."""
        ids: set[str] = set()
        inst_id = self.ex.market(symbol)["id"] if symbol else None
        for otype in ("oco", "conditional"):
            params = {"instType": "SWAP", "ordType": otype, "limit": "100"}
            if inst_id:
                params["instId"] = inst_id
            data = retry(self.ex.private_get_trade_orders_algo_pending, params).get("data") or []
            for row in data:
                if row.get("algoId"):
                    ids.add(str(row["algoId"]))
        return ids

    def _place_single_oco(self, symbol: str, side: str, sz_str: str, stop_price: float,
                          tp_price: float | None) -> str:
        """Pasang 1 order OCO (SL mark-price + TP last-price) dengan ukuran `sz_str` eksplisit.
        Kompatibel penuh dengan `long_short_mode` maupun `net_mode` (tanpa closeFraction).
        """
        m = self.ex.market(symbol)
        sl_px = str(self.ex.price_to_precision(symbol, stop_price))
        body = {
            "instId": m["id"],
            "tdMode": "isolated",
            "side": "sell" if side == "long" else "buy",
            "sz": sz_str,
            "slTriggerPx": sl_px,
            "slOrdPx": "-1",
            "slTriggerPxType": "mark",
            "cxlOnClosePos": True,
        }
        if tp_price is not None and tp_price > 0:
            tp_px = str(self.ex.price_to_precision(symbol, tp_price))
            body.update({
                "ordType": "oco",
                "tpTriggerPx": tp_px,
                "tpOrdPx": "-1",
                "tpTriggerPxType": "last",
            })
            label = f"OCO({sz_str}) SL={sl_px} / TP={tp_px}"
        else:
            body["ordType"] = "conditional"
            label = f"SL({sz_str})={sl_px}"
        if self.pos_mode == "long_short_mode":
            body["posSide"] = side
        else:
            body["reduceOnly"] = True

        try:
            res = self.ex.private_post_trade_order_algo(body)
            data = res.get("data") or []
            if data and str(data[0].get("sCode", "0")) == "0":
                aid = str(data[0].get("algoId") or "")
                log.info("%s: server %s terpasang (algoId=%s)", symbol, label, aid)
                return aid
            log.warning("%s: gagal pasang server %s: %s", symbol, label, data)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: error pasang server %s: %s", symbol, label, e)
        return ""

    def place_exit_bracket(self, symbol: str, side: str, total_contracts: float, stop_price: float,
                           tp1_price: float | None, tp2_price: float | None,
                           tp1_fraction: float = 0.5, tp1_done: bool = False) -> tuple[str, str]:
        """Pasang bracket exit non-overlapping langsung di server OKX (sum sz == total_contracts).
        Return (main_oco_id [SL+TP2], tp1_oco_id [SL+TP1]).
        - Sebelum TP1: pasang OCO#1 (50%: SL+TP1) & OCO#2 (50%: SL+TP2).
        - Setelah TP1 (atau ukuran terlalu kecil untuk dibagi 2): pasang 1 OCO (100% sisa: SL+TP2).
        """
        _, _, min_ct = self.market_info(symbol)
        tot_str, tot_val = self.fmt_contracts(symbol, total_contracts)
        if tot_val < min_ct or tot_val <= 0:
            return "", ""

        can_split = (not tp1_done) and (tp1_price is not None) and (0.0 < tp1_fraction < 1.0)
        if can_split:
            s1_str, s1_val = self.fmt_contracts(symbol, tot_val * tp1_fraction)
            # Sisa dihitung dengan Decimal dari string lot: float (0.21-0.1=0.10999..) memotong 1 lot
            # sehingga sebagian posisi tidak punya SL/TP di server.
            s2_dec = Decimal(tot_str) - Decimal(s1_str)
            s2_str, s2_val = format(s2_dec.normalize(), "f"), float(s2_dec)
            if s1_val >= min_ct and s2_val >= min_ct and Decimal(s1_str) + s2_dec == Decimal(tot_str):
                # Pasang OCO #2 (SL+TP2) dan OCO #1 (SL+TP1) sehingga sz1 + sz2 == tot_val
                tp1_id = self._place_single_oco(symbol, side, s1_str, stop_price, tp1_price)
                main_id = self._place_single_oco(symbol, side, s2_str, stop_price, tp2_price)
                if main_id and tp1_id:
                    return main_id, tp1_id
                # Jika salah satu gagal, batalkan yang sempat terpasang lalu fallback 1 OCO 100%
                self.cancel_algo_orders(symbol, main_id, tp1_id)

        main_id = self._place_single_oco(symbol, side, tot_str, stop_price, tp2_price)
        return main_id, ""

    def amend_algo_sl(self, symbol: str, algo_id: str, new_stop_price: float) -> bool:
        """Geser SL pada order OCO/conditional secara atomik (tanpa cancel -> 0 detik tanpa SL)."""
        if not algo_id:
            return False
        m = self.ex.market(symbol)
        sl_px = str(self.ex.price_to_precision(symbol, new_stop_price))
        body = {
            "instId": m["id"],
            "algoId": str(algo_id),
            "newSlTriggerPx": sl_px,
        }
        try:
            res = self.ex.private_post_trade_amend_algos(body)
            data = res.get("data") or []
            if data and str(data[0].get("sCode", "0")) == "0":
                log.info("%s: server SL algo %s digeser atomik -> %s", symbol, algo_id, sl_px)
                return True
            log.warning("%s: amend SL algo %s gagal -> %s", symbol, algo_id, data)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: error amend SL algo %s: %s", symbol, algo_id, e)
        return False

    # ---------------- posisi aktif & histori real OKX ----------------
    def exchange_positions(self, any_margin: bool = False) -> dict[tuple[str, str], dict]:
        """Return map {(symbol, side): {side, contracts, avg_px, margin, upl, liq_px, mark_px}}.
        Default hanya posisi ISOLATED (milik bot). any_margin=True juga menyertakan posisi cross."""
        raw = retry(self.ex.private_get_account_positions, {"instType": "SWAP"}).get("data") or []
        by_id = {m["id"]: sym for sym, m in self.ex.markets.items() if m.get("swap")}
        out = {}
        for r in raw:
            pos_sz = float(r.get("pos") or 0.0)
            if abs(pos_sz) <= 1e-12:
                continue
            if not any_margin and str(r.get("mgnMode") or "isolated") != "isolated":
                continue   # bot hanya trading isolated; posisi cross (manual) jangan sampai menimpa data bot
            sym = by_id.get(r.get("instId"))
            if not sym:
                continue
            pside = str(r.get("posSide") or "net")
            side = pside if pside in ("long", "short") else ("long" if pos_sz > 0 else "short")
            out[(sym, side)] = {
                "symbol": sym,
                "side": side,
                "contracts": abs(pos_sz),
                "avg_px": float(r.get("avgPx") or 0.0),
                "mark_px": float(r.get("markPx") or 0.0),
                "margin": float(r.get("margin") or r.get("imr") or 0.0),
                "upl": float(r.get("upl") or 0.0),
                "liq_px": float(r.get("liqPx") or 0.0),
                "leverage": float(r.get("lever") or 1.0),
            }
        return out

    def last_closed_position_summary(self, symbol: str, side: str, since_iso: str = "") -> dict | None:
        """Baca ringkasan posisi tertutup terakhir langsung dari OKX positions-history (PnL & fee paling akurat)."""
        try:
            m = self.ex.market(symbol)
            params = {"instType": "SWAP", "instId": m["id"], "limit": "5"}
            rows = retry(self.ex.private_get_account_positions_history, params).get("data") or []
            since_ms = int(pd.Timestamp(since_iso).timestamp() * 1000) - 60_000 if since_iso else 0
            for r in rows:
                r_dir = str(r.get("direction") or r.get("posSide") or "").lower()
                if r_dir and r_dir not in (side, "net"):
                    continue
                u_time = int(r.get("uTime") or 0)
                if since_ms and u_time and u_time < since_ms:
                    continue
                return {
                    "close_px": float(r.get("closeAvgPx") or 0.0),
                    "realized_pnl": float(r.get("realizedPnl") or 0.0),
                    "fee": -float(r.get("fee") or 0.0),
                    "funding": -float(r.get("fundingFee") or 0.0),
                    "close_type": str(r.get("type") or ""),
                }
        except Exception as e:  # noqa: BLE001
            log.info("%s: gagal baca positions-history: %s", symbol, e)
        return None

    def last_close_fill(self, symbol: str, side: str, since_iso: str = "") -> tuple[float | None, float]:
        """Cari harga rata-rata tertimbang & total fee dari order close terbaru (agregasi multi-fill per ordId)."""
        try:
            m = self.ex.market(symbol)
            fills = retry(self.ex.private_get_trade_fills,
                          {"instType": "SWAP", "instId": m["id"], "limit": "20"}).get("data") or []
            close_side = "sell" if side == "long" else "buy"
            since_ms = int(pd.Timestamp(since_iso).timestamp() * 1000) - 60_000 if since_iso else 0
            target_oid = None
            tot_sz = 0.0
            tot_val = 0.0
            tot_fee = 0.0
            for f in fills:
                if f.get("side") != close_side:
                    continue
                ts = int(f.get("ts") or 0)
                if since_ms and ts and ts < since_ms:
                    continue
                oid = f.get("ordId")
                if target_oid is None:
                    target_oid = oid
                elif oid != target_oid:
                    break
                sz = float(f.get("fillSz") or 0.0)
                px = float(f.get("fillPx") or 0.0)
                tot_sz += sz
                tot_val += sz * px
                tot_fee += -float(f.get("fee") or 0.0)
            if tot_sz > 0:
                return tot_val / tot_sz, tot_fee
        except Exception as e:  # noqa: BLE001
            log.info("%s: gagal baca fill terakhir: %s", symbol, e)
        return None, 0.0

    def reconcile(self, positions: dict) -> tuple[dict, list]:
        """Sinkronkan posisi DB dengan posisi nyata OKX SWAP.
        Return (keep_dict, closed_list) agar posisi yang sempat tertutup saat bot mati tetap tercatat di riwayat.
        """
        if not positions:
            return {}, []
        live = self.exchange_positions()
        if any(not live.get((s, p.side)) for s, p in positions.items()):
            time.sleep(2)   # konfirmasi ulang sebelum menganggap posisi sudah tertutup
            live = self.exchange_positions()
        keep, closed = {}, []
        for sym, p in positions.items():
            ep = live.get((sym, p.side))
            if not ep or ep["contracts"] <= 1e-12:
                log.warning("%s: posisi %s sudah tertutup di OKX saat bot offline -> dicatat ke riwayat",
                            sym, p.side.upper())
                self.cancel_algo_orders(sym, p.sl_algo_id, getattr(p, "tp1_algo_id", ""))
                closed.append(p)
                continue
            # Jumlah kontrak TIDAK dipotong di sini: jika TP1 terisi saat bot offline, selisihnya
            # dideteksi oleh FuturesBot._sync_exchange (SL digeser ke breakeven + PnL parsial dicatat).
            if ep["margin"] > 0:
                p.margin = ep["margin"]
            keep[sym] = p
        return keep, closed
