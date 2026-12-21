#!/usr/bin/env python3
"""Watchdog bot Futures untuk VPS Linux (systemd). Hanya MEMBACA state bot, tidak pernah order.

  python deploy/watchdog.py            -> dijalankan timer tiap 2 menit: alert Telegram jika loop macet,
                                          analisa 1H berhenti, OKX tidak terjangkau, atau error berulang.
  python deploy/watchdog.py --exit     -> dijalankan systemd (ExecStopPost) saat bot berhenti tidak normal.

Alert jenis yang sama maksimal 1x per 30 menit. Token & chat id dibaca dari .env bot.
"""
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _cfg() -> dict:
    try:
        import yaml
        return yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return {}


def _demo() -> bool:
    """okx.demo di config.yaml -> bot memakai database demo terpisah."""
    return bool((_cfg().get("okx") or {}).get("demo", False))


def _grid() -> bool:
    """grid.enabled -> service okx-futures menjalankan bot grid (database state_grid*.db)."""
    return bool((_cfg().get("grid") or {}).get("enabled", False))


STATE = ROOT / "data" / (("state_grid" if _grid() else "state_futures") + ("_demo" if _demo() else "") + ".db")
MARK = ROOT / "data" / "watchdog_marks.json"


def _env() -> dict:
    out = {}
    try:
        for line in open(ROOT / ".env", encoding="utf-8"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def send(text: str) -> None:
    env = _env()
    tok, chat = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if _demo():
        text = "🧪 [DEMO] " + text
    print(text)
    if not (tok and chat):
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data, timeout=10)
    except Exception as e:  # noqa: BLE001
        print(f"telegram gagal: {type(e).__name__}")


def exit_alert() -> None:
    res, st = os.environ.get("SERVICE_RESULT", "?"), os.environ.get("EXIT_STATUS", "?")
    if st == "75":
        send(f"⛔ OKX FUTURES service TIDAK jalan di {os.uname().nodename}: bot lain sudah berjalan (lock). "
             f"Hentikan proses manual (pkill -f 'main.py futures-run') lalu: sudo systemctl restart okx-futures")
        return
    if res != "success":
        send(f"⛔ OKX FUTURES bot mati ({res}, status {st}) di {os.uname().nodename}. "
             f"systemd menyalakan ulang dalam 30 detik. SL/TP tetap aktif di server OKX.")


def check() -> None:
    if not STATE.exists():
        return
    db = sqlite3.connect(f"file:{STATE}?mode=ro", uri=True, timeout=5)
    row = db.execute("SELECT v FROM kv WHERE k='heartbeat'").fetchone()
    hb = json.loads(row[0]) if row else {}
    now = time.time()
    problems = []
    stopped = (hb.get("stopped") or {}).get("ts", 0)
    if stopped and stopped >= hb.get("last_monitor", 0):
        return   # bot dihentikan dengan sengaja (systemctl stop / Ctrl+C) -> tidak ada alert
    if hb.get("last_monitor") and now - hb["last_monitor"] > 300:
        problems.append(("stall", f"loop macet: monitor terakhir {int((now - hb['last_monitor']) / 60)} menit lalu"))
    if hb.get("last_analyze") and now - hb["last_analyze"] > 75 * 60:
        problems.append(("analyze", f"tidak ada analisa 1H yang berhasil selama "
                                    f"{int((now - hb['last_analyze']) / 60)} menit"))
    net = hb.get("net") or {}
    if net.get("down_since") and now - net["down_since"] > 600:
        problems.append(("net", f"OKX tidak terjangkau {int((now - net['down_since']) / 60)} menit"))
    err = hb.get("last_error") or {}
    if err and now - err.get("ts", 0) < 180 and int(hb.get("err_streak", 0)) >= 3:
        problems.append(("error", f"error loop: {str(err.get('msg', ''))[:200]}"))
    try:
        marks = json.loads(MARK.read_text())
    except (OSError, ValueError):
        marks = {}
    for kind, msg in problems:
        if now - marks.get(kind, 0) > 1800:
            send(f"⚠ OKX FUTURES WATCHDOG: {msg}")
            marks[kind] = now
    try:
        MARK.write_text(json.dumps(marks))
    except OSError:
        pass


if __name__ == "__main__":
    exit_alert() if "--exit" in sys.argv else check()
