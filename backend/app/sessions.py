"""Session recorder: detects plug-in and unplug, logs energy per price slot,
power samples and decisions. Cost = sum over slots of kWh x that slot's import price.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from .planner import UTC

COST_SQL = """
SELECT s.*, COALESCE(c.cost, 0) AS cost, COALESCE(c.unpriced_kwh, 0) AS unpriced_kwh
FROM sessions s LEFT JOIN (
    SELECT session_id, SUM(kwh * price) AS cost,
           SUM(CASE WHEN price IS NULL THEN kwh ELSE 0 END) AS unpriced_kwh
    FROM session_slots GROUP BY session_id) c ON c.session_id = s.id
"""


class SessionRecorder:
    def __init__(self, db, prices):
        self.db = db
        self.prices = prices
        self.current: dict | None = db.one("SELECT * FROM sessions WHERE ended IS NULL ORDER BY id DESC LIMIT 1")
        self._last_sample = 0
        self._last_code: str | None = None

    def tick(self, now: datetime, snap, plugged: bool, mode: str, soc: float | None, soc_settled: bool,
             solar_fraction: float = 0.0) -> tuple[float, bool, bool]:
        """Returns (kWh delivered since the last tick, just plugged in, just unplugged)."""
        ts = int(now.timestamp())
        if plugged and self.current is None:
            session_id = self.db.execute(
                "INSERT INTO sessions(started, modes, last_energy) VALUES(?,?,?)", (ts, mode, snap.session_kwh))
            self.current = self.db.one("SELECT * FROM sessions WHERE id = ?", (session_id,))
            self._last_code = None
            return 0.0, True, False
        if not plugged:
            if self.current is None:
                return 0.0, False, False
            self.close(now, soc)
            return 0.0, False, True

        cur = self.current
        last = cur["last_energy"]
        # The charger's session counter restarts at zero for a new charger session.
        delta = snap.session_kwh - last if snap.session_kwh >= last else snap.session_kwh
        delta = max(0.0, delta)
        if delta > 0:
            slot = self.prices.at(now)
            slot_start = int(slot.start.timestamp()) if slot else ts - ts % 900
            price = slot.price if slot else None
            self.db.execute(
                "INSERT INTO session_slots(session_id, slot_start, kwh, price) VALUES(?,?,?,?) "
                "ON CONFLICT(session_id, slot_start) DO UPDATE SET kwh = kwh + excluded.kwh, "
                "price = COALESCE(price, excluded.price)",
                (cur["id"], slot_start, delta, price))
            cur["kwh"] += delta
            cur["solar_kwh"] += delta * solar_fraction
        cur["last_energy"] = snap.session_kwh
        if mode not in cur["modes"].split(","):
            cur["modes"] = f"{cur['modes']},{mode}".strip(",")
        if cur["soc_start"] is None and soc_settled and soc is not None:
            cur["soc_start"] = soc
        self.db.execute(
            "UPDATE sessions SET kwh = ?, solar_kwh = ?, last_energy = ?, modes = ?, soc_start = ? WHERE id = ?",
            (cur["kwh"], cur["solar_kwh"], cur["last_energy"], cur["modes"], cur["soc_start"], cur["id"]))
        if ts - self._last_sample >= 60:
            self._last_sample = ts
            self.db.execute(
                "INSERT INTO power_samples(session_id, ts, power_w, soc) VALUES(?,?,?,?)",
                (cur["id"], ts, snap.power_w, soc))
        return delta, False, False

    def note_end_reason(self, reason: str) -> None:
        if self.current is not None:
            self.current["end_reason"] = reason

    def close(self, now: datetime, soc: float | None) -> None:
        cur, self.current = self.current, None
        if cur is None:
            return
        if cur["kwh"] < 0.05:  # plugged in and out without charging: not worth a record
            for table in ("session_slots", "power_samples", "decisions"):
                self.db.execute(f"DELETE FROM {table} WHERE session_id = ?", (cur["id"],))
            self.db.execute("DELETE FROM sessions WHERE id = ?", (cur["id"],))
            return
        self.backfill()
        self.db.execute(
            "UPDATE sessions SET ended = ?, soc_end = ?, end_reason = ? WHERE id = ?",
            (int(now.timestamp()), soc, cur.get("end_reason") or "unplugged", cur["id"]))

    def log_decision(self, now: datetime, code: str, message: str) -> None:
        if code == self._last_code:
            return
        self._last_code = code
        session_id = self.current["id"] if self.current else None
        self.db.execute(
            "INSERT INTO decisions(session_id, ts, code, message) VALUES(?,?,?,?)",
            (session_id, int(now.timestamp()), code, message))

    def backfill(self) -> None:
        """Price the slots that were logged before their price was known."""
        for row in self.db.query("SELECT session_id, slot_start FROM session_slots WHERE price IS NULL"):
            slot = self.prices.at(datetime.fromtimestamp(row["slot_start"], UTC))
            if slot and slot.price is not None:
                self.db.execute(
                    "UPDATE session_slots SET price = ? WHERE session_id = ? AND slot_start = ?",
                    (slot.price, row["session_id"], row["slot_start"]))

    # --- queries -----------------------------------------------------------------
    def current_summary(self) -> dict | None:
        if self.current is None:
            return None
        return self.db.one(COST_SQL + " WHERE s.id = ?", (self.current["id"],))

    def list(self, limit: int = 100) -> list[dict]:
        return self.db.query(COST_SQL + " ORDER BY s.started DESC LIMIT ?", (limit,))

    def detail(self, session_id: int) -> dict | None:
        session = self.db.one(COST_SQL + " WHERE s.id = ?", (session_id,))
        if session is None:
            return None
        session["slots"] = self.db.query(
            "SELECT slot_start, kwh, price FROM session_slots WHERE session_id = ? ORDER BY slot_start", (session_id,))
        session["samples"] = self.db.query(
            "SELECT ts, power_w, soc FROM power_samples WHERE session_id = ? ORDER BY ts", (session_id,))
        session["decisions"] = self.db.query(
            "SELECT ts, code, message FROM decisions WHERE session_id = ? ORDER BY ts", (session_id,))
        return session

    def totals(self, group: str, tz) -> list[dict]:
        fmt = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}[group]
        buckets: dict[str, dict] = defaultdict(lambda: {"kwh": 0.0, "solar_kwh": 0.0, "cost": 0.0, "sessions": 0})
        for row in self.db.query(COST_SQL + " ORDER BY s.started DESC"):
            key = datetime.fromtimestamp(row["started"], UTC).astimezone(tz).strftime(fmt)
            bucket = buckets[key]
            bucket["kwh"] += row["kwh"]
            bucket["cost"] += row["cost"]
            bucket["solar_kwh"] += row["solar_kwh"]
            bucket["sessions"] += 1
        return [{"period": key, **value} for key, value in buckets.items()]
