"""Penyimpanan state bot (SQLite): posisi, order pending, riwayat trade, equity, perintah dashboard.

Bot dan dashboard masing-masing membuka koneksi sendiri ke file yang sama (mode WAL),
jadi dashboard bisa dibuka kapan saja tanpa mengganggu bot.
"""
from __future__ import annotations

import json
import sqlite3
import time

from .config import DATA_DIR
from .risk import Position


class Store:
    def __init__(self, mode: str, pos_cls=Position):
        self.pos_cls = pos_cls
        self.path = DATA_DIR / f"state_{mode}.db"
        self.db = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS positions (symbol TEXT PRIMARY KEY, data TEXT);
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, entry_time TEXT,
                exit_time TEXT, entry_price REAL, exit_price REAL, qty REAL, cost REAL,
                proceeds REAL, pnl REAL, pnl_pct REAL, r_multiple REAL, bars INTEGER,
                reason TEXT, regime TEXT, entry_score INTEGER, trigger TEXT);
            CREATE TABLE IF NOT EXISTS equity (ts REAL PRIMARY KEY, equity REAL, cash REAL);
            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, action TEXT, payload TEXT,
                done INTEGER DEFAULT 0);
        """)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(trades)")}
        for col, typ in (("side", "TEXT"), ("leverage", "REAL"), ("fees", "REAL")):   # kolom opsional (skema lama)
            if col not in have:
                self.db.execute(f"ALTER TABLE trades ADD COLUMN {col} {typ}")
        self.db.commit()

    # ---- kv ----
    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v, default=str)))
        self.db.commit()

    # ---- positions ----
    def positions(self) -> dict[str, Position]:
        rows = self.db.execute("SELECT symbol, data FROM positions").fetchall()
        return {s: self.pos_cls.from_dict(json.loads(d)) for s, d in rows}

    def save_position(self, p: Position):
        self.db.execute("INSERT OR REPLACE INTO positions VALUES (?,?)",
                        (p.symbol, json.dumps(p.to_dict())))
        self.db.commit()

    def delete_position(self, symbol: str):
        self.db.execute("DELETE FROM positions WHERE symbol=?", (symbol,))
        self.db.commit()

    # ---- trades ----
    def record_trade(self, t: dict):
        cols = ",".join(t)
        self.db.execute(f"INSERT INTO trades ({cols}) VALUES ({','.join('?' * len(t))})",
                        tuple(t.values()))
        self.db.commit()

    def trades(self, limit: int = 50):
        cur = self.db.execute("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
        names = [c[0] for c in cur.description]
        return [dict(zip(names, r)) for r in cur.fetchall()]

    def realized_since(self, since: str) -> float:
        r = self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE exit_time >= ?", (since,))
        return float(r.fetchone()[0])

    def trade_summary(self, tz_hours: int = 7) -> dict:
        """Ringkasan trade. 'today_pnl' = hari ini menurut zona waktu tz_hours (default WIB, UTC+7)."""
        shift = f"{int(tz_hours):+d} hours"
        r = self.db.execute("""SELECT COUNT(*), COALESCE(SUM(pnl),0),
                   COALESCE(SUM(CASE WHEN pnl>0 THEN pnl END),0),
                   COALESCE(SUM(CASE WHEN pnl<=0 THEN pnl END),0),
                   COALESCE(SUM(CASE WHEN pnl>0 THEN 1 ELSE 0 END),0),
                   COALESCE(SUM(CASE WHEN date(exit_time, ?)=date('now', ?) THEN pnl END),0)
                   FROM trades""", (shift, shift)).fetchone()
        n, total, gw, gl, wins, today = r
        return {"trades": n, "realized_pnl": total, "today_pnl": today,
                "win_rate": wins / n * 100 if n else 0.0,
                "profit_factor": (gw / abs(gl)) if gl else None}

    # ---- equity curve ----
    def record_equity(self, equity: float, cash: float):
        self.db.execute("INSERT OR REPLACE INTO equity VALUES (?,?,?)", (time.time(), equity, cash))
        self.db.commit()

    def equity_history(self, since_s: float = 30 * 86400, max_points: int = 600):
        rows = self.db.execute("SELECT ts, equity FROM equity WHERE ts>=? ORDER BY ts",
                               (time.time() - since_s,)).fetchall()
        step = max(1, len(rows) // max_points)
        return rows[::step] + (rows[-1:] if rows and (len(rows) - 1) % step else [])

    # ---- perintah dari dashboard -> diproses oleh loop bot ----
    def add_command(self, action: str, payload: dict):
        self.db.execute("INSERT INTO commands (ts, action, payload) VALUES (?,?,?)",
                        (time.time(), action, json.dumps(payload)))
        self.db.commit()

    def pop_commands(self, max_age_s: float | None = None) -> list[tuple[str, dict]]:
        """Ambil perintah dashboard yang belum diproses. Jika max_age_s diisi, perintah yang lebih tua
        (mis. diklik saat bot mati) ditandai selesai tanpa dijalankan."""
        rows = self.db.execute("SELECT id, ts, action, payload FROM commands WHERE done=0 ORDER BY id").fetchall()
        if rows:
            self.db.execute(f"UPDATE commands SET done=1 WHERE id IN ({','.join('?' * len(rows))})",
                            [r[0] for r in rows])
            self.db.commit()
        now = time.time()
        out = []
        for _, ts, a, p in rows:
            if max_age_s is not None and ts is not None and now - float(ts) > max_age_s:
                import logging
                logging.getLogger(__name__).warning("Perintah dashboard %s kedaluwarsa (%.0f mnt) -> diabaikan",
                                                    a, (now - float(ts)) / 60)
                continue
            out.append((a, json.loads(p)))
        return out
