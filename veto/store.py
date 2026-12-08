"""SQLite storage: matches (state as JSON) and settings. One process, so a
plain lock around one connection is enough."""

import json
import secrets
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS matches (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    game TEXT NOT NULL,
    token_a TEXT NOT NULL UNIQUE,
    token_b TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL,
    archived INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id TEXT NOT NULL,
    at REAL NOT NULL,
    who TEXT NOT NULL,
    what TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    # matches
    def create(self, title, game, state):
        with self.lock:
            mid = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")
            now = time.time()
            self.db.execute("INSERT INTO matches (id, title, game, token_a, token_b, state, created, updated) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (mid, title, game, secrets.token_urlsafe(16), secrets.token_urlsafe(16),
                             json.dumps(state), now, now))
            self.db.commit()
            return self.get(mid)

    def get(self, mid):
        with self.lock:
            row = self.db.execute("SELECT * FROM matches WHERE id=?", (mid,)).fetchone()
            return _row(row)

    def by_token(self, token):
        with self.lock:
            row = self.db.execute("SELECT * FROM matches WHERE token_a=? OR token_b=?", (token, token)).fetchone()
            if not row:
                return None, None
            m = _row(row)
            return m, "A" if row["token_a"] == token else "B"

    def list(self, archived=False):
        with self.lock:
            rows = self.db.execute("SELECT * FROM matches WHERE archived=? ORDER BY created DESC",
                                   (1 if archived else 0,)).fetchall()
            return [_row(r) for r in rows]

    def save(self, mid, state):
        with self.lock:
            state["version"] = state.get("version", 0) + 1
            self.db.execute("UPDATE matches SET state=?, updated=? WHERE id=?", (json.dumps(state), time.time(), mid))
            self.db.commit()

    def set_archived(self, mid, archived):
        with self.lock:
            self.db.execute("UPDATE matches SET archived=? WHERE id=?", (1 if archived else 0, mid))
            self.db.commit()

    def delete(self, mid):
        with self.lock:
            self.db.execute("DELETE FROM matches WHERE id=?", (mid,))
            self.db.execute("DELETE FROM log WHERE match_id=?", (mid,))
            self.db.commit()

    def new_tokens(self, mid):
        with self.lock:
            self.db.execute("UPDATE matches SET token_a=?, token_b=? WHERE id=?",
                            (secrets.token_urlsafe(16), secrets.token_urlsafe(16), mid))
            self.db.commit()

    # log
    def log(self, mid, who, what):
        with self.lock:
            self.db.execute("INSERT INTO log (match_id, at, who, what) VALUES (?,?,?,?)", (mid, time.time(), who, what))
            self.db.commit()

    def history(self, mid, limit=200):
        with self.lock:
            rows = self.db.execute("SELECT at, who, what FROM log WHERE match_id=? ORDER BY id DESC LIMIT ?",
                                   (mid, limit)).fetchall()
            return [dict(r) for r in rows]

    # settings
    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row["value"]) if row else default

    def set_setting(self, key, value):
        with self.lock:
            self.db.execute("INSERT INTO settings (key, value) VALUES (?,?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))
            self.db.commit()


def _row(row):
    if not row:
        return None
    d = dict(row)
    d["state"] = json.loads(d["state"])
    d["archived"] = bool(d["archived"])
    return d
