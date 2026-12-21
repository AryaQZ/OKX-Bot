from __future__ import annotations

import logging
import logging.handlers
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs"


class Cfg(dict):
    """dict dengan akses atribut: cfg.risk.stop_atr_mult"""

    def __getattr__(self, k):
        try:
            v = self[k]
        except KeyError as e:
            raise AttributeError(k) from e
        return Cfg(v) if isinstance(v, dict) else v


_ACTIVE_PROXY: str = ""
_DOH_INSTALLED: bool = False
_DOH_CACHE: dict[str, tuple[float, list[str]]] = {}


def _install_okx_doh(proxy_url: str) -> None:
    """Resolve domain *.okx.com lewat Cloudflare DoH (1.1.1.1) di dalam proses bot saja,
    agar WARP Local Proxy (mode proxy) tidak memakai DNS ISP yang memblokir okx.com.
    Verifikasi sertifikat TLS/SNI tetap penuh untuk hostname asli.
    """
    global _DOH_INSTALLED
    if _DOH_INSTALLED:
        return
    import socket
    import time
    import requests as _req

    orig_getaddrinfo = socket.getaddrinfo
    prox = {"http": proxy_url, "https": proxy_url}

    def _resolve_doh(host: str) -> list[str]:
        now = time.time()
        hit = _DOH_CACHE.get(host)
        if hit and now - hit[0] < 3600:
            return hit[1]
        try:
            r = _req.get(
                "https://1.1.1.1/dns-query",
                params={"name": host, "type": "A"},
                headers={"accept": "application/dns-json"},
                proxies=prox,
                timeout=10,
            )
            r.raise_for_status()
            ips = [a["data"] for a in (r.json().get("Answer") or []) if a.get("type") == 1 and a.get("data")]
            if ips:
                _DOH_CACHE[host] = (now, ips)
                return ips
        except Exception:  # noqa: BLE001
            if hit:
                return hit[1]   # pakai IP valid terakhir, JANGAN fallback ke DNS ISP!
        return hit[1] if hit else []

    def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if isinstance(host, str) and (host == "okx.com" or host.endswith(".okx.com")):
            try:
                ips = _resolve_doh(host)
                if ips:
                    return orig_getaddrinfo(ips[0], port, socket.AF_INET, type, proto, flags)
            except Exception:  # noqa: BLE001
                pass
        return orig_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = _patched_getaddrinfo
    _DOH_INSTALLED = True


def load_config(path: str | Path = ROOT / "config.yaml") -> Cfg:
    global _ACTIVE_PROXY
    load_dotenv(ROOT / ".env")
    with open(path, encoding="utf-8") as f:
        cfg = Cfg(yaml.safe_load(f))
    _ACTIVE_PROXY = str((cfg.get("okx") or {}).get("proxy") or "").strip()
    DATA_DIR.mkdir(exist_ok=True)
    LOG_DIR.mkdir(exist_ok=True)
    return cfg


def okx_proxy_opts(cfg=None) -> dict:
    """Return dict {'proxies': ...} untuk ccxt jika okx.proxy diset (mis. socks5://127.0.0.1:40000)."""
    proxy = str(((cfg or {}).get("okx") or {}).get("proxy") or "").strip() or _ACTIVE_PROXY
    if not proxy:
        return {}
    # Pakai socks5:// (client-side DoH) agar WARP Local Proxy tidak memakai DNS ISP
    if proxy.startswith("socks5h://"):
        proxy = "socks5://" + proxy[len("socks5h://"):]
    if proxy.startswith("socks5://"):
        _install_okx_doh(proxy)
    return {"proxies": {"http": proxy, "https": proxy}}


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def okx_demo(cfg) -> bool:
    """True jika okx.demo: true -> semua order ke OKX Demo Trading (uang virtual)."""
    return bool(((cfg or {}).get("okx") or {}).get("demo", False))


def okx_keys(cfg) -> tuple[str, str, str]:
    """API key OKX sesuai mode. Demo: OKX_DEMO_API_KEY / _SECRET / _PASSPHRASE
    (jika kosong, jatuh ke OKX_API_KEY dst. -> key live DITOLAK OKX di mode demo, jadi aman)."""
    names = ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE")
    if okx_demo(cfg):
        demo = tuple(env(n.replace("OKX_", "OKX_DEMO_", 1)) for n in names)
        if all(demo):
            return demo
    keys = tuple(env(n) for n in names)
    if not all(keys):
        pre = "OKX_DEMO_API_KEY / OKX_DEMO_API_SECRET / OKX_DEMO_API_PASSPHRASE" if okx_demo(cfg) \
            else "OKX_API_KEY / OKX_API_SECRET / OKX_API_PASSPHRASE"
        raise SystemExit(f"{pre} belum diisi di .env")
    return keys


def okx_mode_label(cfg) -> str:
    return "DEMO" if okx_demo(cfg) else "LIVE"


def grid_store_name(cfg) -> str:
    """Database bot grid futures (terpisah dari bot futures tren), demo & live juga terpisah."""
    return "grid_demo" if okx_demo(cfg) else "grid"


def futures_store_name(cfg) -> str:
    """Database terpisah untuk demo agar riwayat live tidak tercampur."""
    return "futures_demo" if okx_demo(cfg) else "futures"


class _NotConsole(logging.Filter):
    def filter(self, record):
        return record.name != "console"


def setup_logging(name: str = "bot", pretty: bool = False) -> logging.Logger:
    """pretty=True (mode run): terminal hanya ringkasan + peringatan; detail lengkap ke logs/<name>.log"""
    import sys
    LOG_DIR.mkdir(exist_ok=True)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not root.handlers:
        sh = logging.StreamHandler(sys.stdout)
        if pretty:
            from .console import ConsoleFilter, ConsoleFormatter
            sh.setFormatter(ConsoleFormatter())
            sh.addFilter(ConsoleFilter())
        else:
            sh.setFormatter(fmt)
        fh = logging.handlers.TimedRotatingFileHandler(
            LOG_DIR / f"{name}.log", when="midnight", backupCount=14, encoding="utf-8")
        fh.setFormatter(fmt)
        fh.addFilter(_NotConsole())
        root.addHandler(sh)
        root.addHandler(fh)
    for noisy in ("urllib3", "ccxt", "websocket"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return logging.getLogger(name)
