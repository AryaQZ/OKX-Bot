"""Akses data pasar OKX + broker LIVE (order sungguhan)."""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time

import ccxt
import pandas as pd

from .config import DATA_DIR, env, okx_proxy_opts

log = logging.getLogger(__name__)
TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "15m": 900_000, "1d": 86_400_000}
LEVERAGED = re.compile(r"(\d+[LS]|UP|DOWN|BULL|BEAR)$")
STABLE_NAME = re.compile(r"USD|EUR")          # USDC, USDG, USD1, RLUSD, PYUSD, USDS, EURC, ...


def looks_stable(base: str, ticker: dict | None = None) -> bool:
    """Stablecoin = namanya mengandung USD/EUR, ATAU harganya menempel di ~1.00 dengan range 24 jam
    < 1.5% (menangkap stablecoin baru yang namanya tidak mengandung USD, mis. USAT)."""
    if STABLE_NAME.search(base.upper()):
        return True
    if ticker:
        last, hi, lo = ticker.get("last") or 0, ticker.get("high") or 0, ticker.get("low") or 0
        if last and 0.97 <= last <= 1.03 and hi and lo and (hi - lo) / last < 0.015:
            return True
    return False


def _ohlcv_df(rows) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df.drop_duplicates("ts").set_index("ts").sort_index().astype(float)


class DataIncomplete(Exception):
    """Data candle belum lengkap / basi (mis. baru tersambung lagi) -> analisa diulang, bukan dipakai."""


INCOMPLETE_GRACE_MIN = 10   # lewat dari ini setelah candle tutup -> analisa jalan dengan data yang ada


def data_incomplete(failed: list[str], symbols: list[str], held, bar, label: str = "") -> bool:
    """True = data terlalu bolong untuk dipakai (ulang analisa). Setelah INCOMPLETE_GRACE_MIN menit
    tetap lanjut dengan data yang ada, supaya 1 koin bermasalah (mis. di-suspend) tidak memblok bot."""
    if not failed:
        return False
    too_many = len(failed) > max(2, 0.2 * len(symbols)) or any(s in held for s in failed)
    if not too_many:
        return False
    age = pd.Timestamp.now(tz="UTC") - (bar + pd.Timedelta(hours=1))
    if age > pd.Timedelta(minutes=INCOMPLETE_GRACE_MIN):
        log.warning("%sdata %d/%d koin tetap belum lengkap setelah %d mnt -> lanjut dengan data yang ada (%s)",
                    label, len(failed), len(symbols), INCOMPLETE_GRACE_MIN, ", ".join(failed[:6]))
        return False
    return True


class Connection:
    """Status koneksi ke OKX, dibagi semua thread (bot + dashboard).
    Terminal cukup menampilkan 2 baris: 'terputus' sekali, lalu 'pulih setelah X dtk'."""
    lock = threading.Lock()
    down_since: float | None = None
    last_error = ""
    fails = 0

    @classmethod
    def failed(cls, e: Exception):
        with cls.lock:
            cls.fails += 1
            cls.last_error = f"{type(e).__name__}: {str(e)[-160:]}"
            if cls.down_since is None:
                cls.down_since = time.time()
                logging.getLogger("console").warning(
                    _netmsg("✖ Koneksi ke OKX terputus", "r")
                    + " → bot terus mencoba lagi otomatis. Posisi tersimpan aman; "
                      "stop loss dicek lagi begitu tersambung.")
            log.info("koneksi OKX gagal (%s)", cls.last_error)

    @classmethod
    def ok(cls):
        if cls.down_since is None:       # jalur cepat tanpa lock saat normal
            return
        with cls.lock:
            if cls.down_since is None:
                return
            dur = time.time() - cls.down_since
            cls.down_since, cls.fails = None, 0
            logging.getLogger("console").warning(
                _netmsg(f"✔ Koneksi ke OKX pulih setelah {dur:.0f} dtk", "g")
                + " → semua posisi langsung dicek ulang.")
            log.info("koneksi OKX pulih setelah %.0f dtk", dur)

    @classmethod
    def is_down(cls) -> bool:
        return cls.down_since is not None

    @classmethod
    def snapshot(cls) -> dict:
        return {"down_since": cls.down_since, "error": cls.last_error, "fails": cls.fails}


def _netmsg(text: str, color: str) -> str:
    try:
        from .console import c
        return c(text, color, "b")
    except Exception:  # noqa: BLE001
        return text


def retry(fn, *args, tries: int = 6, **kwargs):
    """Ulangi request BACA (candle/ticker/balance) saat gangguan jaringan / rate-limit.
    JANGAN dipakai untuk create_order (risiko order ganda)."""
    for i in range(tries):
        try:
            out = fn(*args, **kwargs)
            Connection.ok()
            return out
        except ccxt.RateLimitExceeded as e:
            if i == tries - 1:
                raise
            wait = min(2 ** i, 30)
            log.warning("rate limit OKX (%s) -> ulang dalam %ds", getattr(fn, "__name__", "request"), wait)
            time.sleep(wait)
        except ccxt.NetworkError as e:   # termasuk RequestTimeout, ExchangeNotAvailable, DNS gagal
            Connection.failed(e)
            if i == tries - 1:
                raise
            wait = min(2 ** i, 30)
            # status koneksi sudah tampil 1x di terminal -> detail retry cukup di file log
            log.info("%s gagal (%s: %s) -> ulang dalam %ds [%d/%d]", getattr(fn, "__name__", "request"),
                     type(e).__name__, str(e)[-120:], wait, i + 1, tries - 1)
            time.sleep(wait)


def is_crypto_spot(market: dict | None) -> bool:
    """True HANYA untuk pair spot crypto.
    instCategory OKX: 1 = crypto, 3 = saham tokenized (XNVDA, XQQQ, XMSTR, ...), lainnya = RWA/komoditas.
    Kategori yang tidak dikenal/kosong ikut ditolak (lebih aman)."""
    if not market or not market.get("spot"):
        return False
    return str((market.get("info") or {}).get("instCategory", "")) == "1"


class MarketData:
    def __init__(self, exchange: ccxt.okx | None = None, cfg=None):
        self.ex = exchange or ccxt.okx({"enableRateLimit": True, "timeout": 20000, **okx_proxy_opts(cfg)})
        retry(self.ex.load_markets)

    def allowed(self, symbol: str, cfg=None) -> bool:
        """Filter terpusat: crypto spot saja, bukan saham tokenized / leveraged token / excluded."""
        m = self.ex.markets.get(symbol)
        if not is_crypto_spot(m) or not m.get("active", True):
            return False
        if cfg is not None:
            if m["quote"] != cfg.quote:
                return False
            base = m["base"].upper()
            if base in {x.upper() for x in cfg.universe.exclude} or LEVERAGED.search(base):
                return False
            if looks_stable(base):
                return False
        return True

    def filter_symbols(self, symbols: list[str], cfg) -> list[str]:
        ok = [s for s in symbols if self.allowed(s, cfg)]
        dropped = sorted(set(symbols) - set(ok))
        if dropped:
            log.warning("Dikeluarkan (bukan crypto spot / excluded / tidak ada di OKX): %s",
                        ", ".join(dropped))
        return ok

    # ---------------- universe ----------------
    def universe(self, cfg) -> list[str]:
        u = cfg.universe
        if u.mode == "manual":
            syms = self.filter_symbols(list(u.manual), cfg)
            tk = retry(self.ex.fetch_tickers, syms) if syms else {}
            return [s for s in syms if not looks_stable(self.ex.markets[s]["base"], tk.get(s))]
        tickers = retry(self.ex.fetch_tickers)
        rows, stables = [], []
        for sym, t in tickers.items():
            if not self.allowed(sym, cfg):
                continue
            if looks_stable(self.ex.markets[sym]["base"], t):   # stablecoin baru (cek perilaku harga)
                stables.append(sym)
                continue
            qv = t.get("quoteVolume") or 0
            if qv >= u.min_quote_volume_24h:
                rows.append((sym, qv))
        if stables:
            log.info("Stablecoin (harga menempel di 1.00) dikeluarkan: %s", ", ".join(stables))
        rows.sort(key=lambda x: x[1], reverse=True)
        return [s for s, _ in rows[: u.top_n]]

    # ---------------- candles ----------------
    def ohlcv(self, symbol: str, tf: str = "1h", limit: int = 300, closed_only: bool = True):
        if limit < 300:   # OKX: maks 300 candle terbaru per request
            rows = retry(self.ex.fetch_ohlcv, symbol, tf, limit=limit + 1)
        else:             # lebih dari itu -> paginasi maju dari 'since'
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
        """Histori panjang untuk backtest, dengan cache CSV di folder data/."""
        cache = DATA_DIR / "ohlcv" / f"{symbol.replace('/', '_').replace(':', '_')}_{tf}.csv"
        cache.parent.mkdir(parents=True, exist_ok=True)
        now_ms = self.ex.milliseconds()
        since = now_ms - days * 86_400_000
        old = None
        if cache.exists():
            old = pd.read_csv(cache, index_col=0, parse_dates=True)
            old.index = pd.to_datetime(old.index, utc=True)
            if len(old) and old.index[0] <= pd.Timestamp(since, unit="ms", tz="UTC") + pd.Timedelta(hours=2):
                since = int(old.index[-1].timestamp() * 1000) + 1
        rows = []
        cursor = since
        while cursor < now_ms - TF_MS[tf]:
            batch = retry(self.ex.fetch_ohlcv, symbol, tf, since=cursor, limit=100)
            if not batch:
                # koin baru listing: periode sebelum listing kosong -> lompat maju
                cursor += 100 * TF_MS[tf]
                continue
            rows += batch
            nxt = batch[-1][0] + TF_MS[tf]
            if nxt <= cursor:
                break
            cursor = nxt
        df = _ohlcv_df(rows) if rows else pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"])
        if old is not None and len(old):
            df = pd.concat([old, df]) if len(df) else old
            df = df[~df.index.duplicated(keep="last")].sort_index()
        df.index = pd.to_datetime(df.index, utc=True)
        df.to_csv(cache)
        start = pd.Timestamp(now_ms - days * 86_400_000, unit="ms", tz="UTC")
        now = pd.Timestamp.now(tz="UTC")
        return df[(df.index >= start) & (df.index + pd.Timedelta(milliseconds=TF_MS[tf]) <= now)]

    def last_prices(self, symbols: list[str], tries: int = 6) -> dict[str, float]:
        if not symbols:
            return {}
        t = retry(self.ex.fetch_tickers, symbols, tries=tries)
        return {s: float(t[s]["last"]) for s in symbols if s in t and t[s].get("last")}


# =====================================================================
#  Brokers
#  Semua broker punya interface sama:
#    buy(symbol, value, price)            -> (qty_net, avg_price, cost_usdt)      market order
#    sell(symbol, qty, price)             -> (qty_sold, avg_price, proceeds_usdt)  market order
#    limit_buy(symbol, value, limit)      -> dict order
#    check_limit(order, last_price)       -> (qty_net, avg, cost, selesai?)
#    cancel_limit(order)                  -> (qty_net, avg, cost) bagian yang sempat terisi
# =====================================================================
def _reject_non_crypto(symbol: str, market: dict | None):
    if not is_crypto_spot(market):
        raise ValueError(f"{symbol} bukan crypto spot (saham tokenized?) -> order DITOLAK")


class OkxBroker:
    """Eksekusi nyata di OKX (API v5 via ccxt) - UANG ASLI.

    Diverifikasi terhadap dokumentasi OKX v5 + source ccxt:
      - POST /api/v5/trade/order : tdMode=cash (spot tanpa margin); market BUY memakai
        tgtCcy=quote_ccy sehingga sz = jumlah USDT; SELL & limit: sz = jumlah koin (base).
      - Setiap order diberi clOrdId unik (alfanumerik <= 32). Jika respons hilang (timeout),
        order dicari ulang lewat clOrdId agar tidak ada koin terbeli yang tidak tercatat.
      - Hasil eksekusi dibaca dari field mentah OKX: accFillSz, avgPx, fee, feeCcy.
        fee NEGATIF = biaya, POSITIF = rebate. Default feeType=0: fee BUY dipotong dalam
        koin base, fee SELL dalam USDT.
      - Market buy: OKX mengunci tambahan ~5% dana untuk risk check -> sizing memakai <= 94% cash.
      - Waktu request harus selisih < 30 dtk dari server (error 50102) -> sinkron otomatis.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.name = "live"
        key, secret, pw = env("OKX_API_KEY"), env("OKX_API_SECRET"), env("OKX_API_PASSPHRASE")
        if not (key and secret and pw):
            raise SystemExit("OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE belum diisi di .env")
        okx_cfg = cfg.get("okx", {}) or {}
        self.ex = ccxt.okx({"apiKey": key, "secret": secret, "password": pw,
                            "enableRateLimit": True, "timeout": 20000,
                            "hostname": okx_cfg.get("hostname") or "www.okx.com",
                            **okx_proxy_opts(cfg),
                            "options": {"defaultType": "spot", "adjustForTimeDifference": True,
                                        # endpoint tunggal POST /api/v5/trade/order (default ccxt: batch)
                                        "createOrder": "privatePostTradeOrder"}})
        self.send_quote_ccy = bool(okx_cfg.get("trade_quote_ccy", True))
        retry(self.ex.load_markets)
        self._balances([cfg.quote])   # validasi key sejak awal
        log.info("OKX %s terhubung (%s)", self.name.upper(), self.ex.hostname)

    # ---------------- util ----------------
    def _balances(self, ccys: list[str] | None = None) -> dict[str, dict]:
        """GET /api/v5/account/balance mentah. availBal = saldo bebas (tanpa pinjaman/ekuitas margin),
        cashBal = saldo kas. availEq sengaja TIDAK dipakai (di mode margin bisa melebihi kas)."""
        params = {"ccy": ",".join(ccys)} if ccys else {}
        data = retry(self.ex.private_get_account_balance, params)["data"]
        details = data[0].get("details", []) if data else []
        return {d["ccy"]: {"avail": float(d.get("availBal") or 0), "cash": float(d.get("cashBal") or 0)}
                for d in details}

    def _free(self, ccy: str) -> float:
        return self._balances([ccy]).get(ccy, {}).get("avail", 0.0)

    def cash(self) -> float:
        return self._free(self.cfg.quote)

    @staticmethod
    def _clid() -> str:
        return f"b{int(time.time() * 1000)}{secrets.token_hex(4)}"       # 22 karakter alfanumerik

    def _params(self, m: dict, clid: str) -> dict:
        p = {"clOrdId": clid}
        if self.send_quote_ccy and m["quote"] in (m.get("info", {}).get("tradeQuoteCcyList") or [m["quote"]]):
            p["tradeQuoteCcy"] = m["quote"]      # wajib untuk pengguna di sebagian wilayah
        return p

    def _place(self, symbol: str, create, clid: str) -> str:
        """Kirim order. Jika koneksi putus setelah terkirim, cari order lewat clOrdId."""
        try:
            return create()["id"]
        except ccxt.NetworkError as e:
            log.warning("%s: respons order hilang (%s) -> cek clOrdId %s", symbol, type(e).__name__, clid)
            for _ in range(6):
                time.sleep(2)
                try:
                    return retry(self.ex.fetch_order, None, symbol, {"clOrdId": clid})["id"]
                except ccxt.OrderNotFound:
                    continue
            raise RuntimeError(f"{symbol}: order tidak ditemukan setelah gangguan jaringan -> dianggap TIDAK terkirim") from e

    def _wait(self, oid: str, symbol: str, timeout_s: float = 15) -> dict:
        o, end = {}, time.time() + timeout_s
        while time.time() < end:
            o = retry(self.ex.fetch_order, oid, symbol)
            if o.get("status") in ("closed", "canceled"):
                return o
            time.sleep(0.5)
        return o

    @staticmethod
    def _raw_fill(o: dict, m: dict):
        """(qty_terisi, harga_rata2, fee_base_bertanda, fee_quote_bertanda) dari field mentah OKX."""
        info = o.get("info") or {}
        filled = float(info.get("accFillSz") or o.get("filled") or 0)
        avg = float(info.get("avgPx") or o.get("average") or 0)
        fee = float(info.get("fee") or 0)                 # negatif = biaya, positif = rebate
        fee_ccy = info.get("feeCcy") or (o.get("fee") or {}).get("currency") or ""
        fee_base = fee if fee_ccy == m["base"] else 0.0
        fee_quote = fee if fee_ccy == m["quote"] else 0.0
        return filled, avg, fee_base, fee_quote

    def _buy_result(self, o: dict, m: dict, price: float):
        filled, avg, fee_base, fee_quote = self._raw_fill(o, m)
        if filled <= 0:
            return 0.0, price, 0.0
        net_qty = filled + fee_base                       # fee base negatif -> qty bersih berkurang
        spent = filled * avg - fee_quote                  # fee quote negatif -> biaya bertambah
        return net_qty, avg, spent

    def _min_qty(self, m: dict) -> float:
        return float((m.get("limits", {}).get("amount", {}) or {}).get("min") or 0)

    # ---------------- market order ----------------
    def buy(self, symbol: str, value: float, price: float):
        m = self.ex.market(symbol)
        _reject_non_crypto(symbol, m)
        if value / price < self._min_qty(m) * 1.05:
            raise ValueError(f"{symbol}: {value:.2f} {m['quote']} di bawah minimum order OKX")
        cost = float(self.ex.cost_to_precision(symbol, value))
        clid = self._clid()
        oid = self._place(symbol, lambda: self.ex.create_market_buy_order_with_cost(
            symbol, cost, self._params(m, clid)), clid)
        o = self._wait(oid, symbol)
        if o.get("status") != "closed":
            log.warning("%s: market BUY status=%s (bukan filled) -> dipakai bagian yang terisi", symbol,
                        o.get("status"))
        return self._buy_result(o, m, price)

    def sell(self, symbol: str, qty: float, price: float):
        m = self.ex.market(symbol)
        qty = min(qty, self._free(m["base"]))
        amount = float(self.ex.amount_to_precision(symbol, qty)) if qty > 0 else 0.0
        if amount <= 0 or amount < self._min_qty(m):
            log.warning("%s: qty %.8f di bawah minimum order (%s) -> tidak bisa dijual", symbol, qty,
                        self._min_qty(m))
            return 0.0, price, 0.0
        clid = self._clid()
        oid = self._place(symbol, lambda: self.ex.create_order(
            symbol, "market", "sell", amount, None, self._params(m, clid)), clid)
        o = self._wait(oid, symbol)
        filled, avg, fee_base, fee_quote = self._raw_fill(o, m)
        if o.get("status") != "closed":
            log.warning("%s: market SELL status=%s, terisi %.8f dari %.8f", symbol, o.get("status"),
                        filled, amount)
        proceeds = filled * avg + fee_quote               # fee quote negatif -> hasil berkurang
        return filled, (avg or price), proceeds

    # ---------------- limit order ----------------
    def limit_buy(self, symbol: str, value: float, limit: float) -> dict:
        m = self.ex.market(symbol)
        _reject_non_crypto(symbol, m)
        px = float(self.ex.price_to_precision(symbol, limit))
        amount = float(self.ex.amount_to_precision(symbol, value / px))
        if amount < self._min_qty(m):
            raise ValueError(f"{symbol}: qty {amount} di bawah minimum order OKX {self._min_qty(m)}")
        clid = self._clid()
        oid = self._place(symbol, lambda: self.ex.create_order(
            symbol, "limit", "buy", amount, px, self._params(m, clid)), clid)
        return {"id": oid, "clOrdId": clid, "symbol": symbol, "limit": px, "value": amount * px}

    def check_limit(self, order: dict, last_price: float | None):
        m = self.ex.market(order["symbol"])
        o = retry(self.ex.fetch_order, order["id"], order["symbol"])
        if o.get("status") in ("closed", "canceled"):     # terisi / dibatalkan dari luar bot
            return (*self._buy_result(o, m, order["limit"]), True)
        return 0.0, order["limit"], 0.0, False

    def cancel_limit(self, order: dict):
        m = self.ex.market(order["symbol"])
        try:
            self.ex.cancel_order(order["id"], order["symbol"])
        except ccxt.OrderNotFound:                         # 51400/51401/51402: sudah terisi/batal
            pass
        o = self._wait(order["id"], order["symbol"])
        return self._buy_result(o, m, order["limit"])

    # ---------------- startup ----------------
    def reconcile(self, positions):
        """Buang posisi yang asetnya sudah tidak ada di akun (dijual manual dll)."""
        keep = {}
        if not positions:
            return keep
        bal = self._balances()
        for sym, p in positions.items():
            base = self.ex.market(sym)["base"]
            have = bal.get(base, {}).get("cash", 0.0)
            if have < p.qty * 0.5:
                log.warning("%s: saldo %s=%.6f < posisi %.6f -> posisi dihapus dari state",
                            sym, base, have, p.qty)
                continue
            p.qty = min(p.qty, have)
            keep[sym] = p
        return keep
