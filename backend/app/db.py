"""SQLite storage. One connection, guarded by a lock. Timestamps are epoch seconds (UTC)."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices(
    start INTEGER PRIMARY KEY, end INTEGER NOT NULL, epex REAL NOT NULL, source TEXT);
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY, started INTEGER NOT NULL, ended INTEGER,
    kwh REAL NOT NULL DEFAULT 0, soc_start REAL, soc_end REAL,
    modes TEXT NOT NULL DEFAULT '', end_reason TEXT, last_energy REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS session_slots(
    session_id INTEGER NOT NULL, slot_start INTEGER NOT NULL, kwh REAL NOT NULL, price REAL,
    PRIMARY KEY(session_id, slot_start));
CREATE TABLE IF NOT EXISTS power_samples(
    session_id INTEGER NOT NULL, ts INTEGER NOT NULL, power_w REAL, soc REAL);
CREATE INDEX IF NOT EXISTS power_samples_session ON power_samples(session_id, ts);
CREATE TABLE IF NOT EXISTS decisions(
    id INTEGER PRIMARY KEY, session_id INTEGER, ts INTEGER NOT NULL, code TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS decisions_session ON decisions(session_id, ts);
CREATE TABLE IF NOT EXISTS auth_tokens(token_hash TEXT PRIMARY KEY, created INTEGER NOT NULL);
"""


class Db:
    def __init__(self, path: Path | str):
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        columns = [row[1] for row in self._conn.execute("PRAGMA table_info(sessions)")]
        if "solar_kwh" not in columns:  # added after the first release
            self._conn.execute("ALTER TABLE sessions ADD COLUMN solar_kwh REAL NOT NULL DEFAULT 0")

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, params).lastrowid

    def executemany(self, sql: str, rows: list[tuple]) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            self._conn.executemany(sql, rows)
            self._conn.execute("COMMIT")

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None
