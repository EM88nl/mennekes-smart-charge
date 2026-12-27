"""Prices: pluggable provider, cached in SQLite.

A provider fetches raw slots and turns a raw price into the all-in price per kWh.
To support another supplier, add a class and register it in PROVIDERS, then set
`prices.provider` in config.yaml.
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

import requests

from .planner import UTC, Slot

log = logging.getLogger("prices")
HTTP_TIMEOUT = 20


def fetch_energy_charts(start: datetime, end: datetime, tz) -> list[tuple[int, int, float]]:
    """EPEX day-ahead NL, quarter-hourly. Returns (start, end, EUR/kWh)."""
    last_day = (end - timedelta(seconds=1)).astimezone(tz).date()
    resp = requests.get(
        "https://api.energy-charts.info/price",
        params={"bzn": "NL", "start": start.astimezone(tz).date().isoformat(), "end": last_day.isoformat()},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    stamps, prices = data.get("unix_seconds") or [], data.get("price") or []
    step = stamps[1] - stamps[0] if len(stamps) > 1 else 900
    return [(int(t), int(t) + step, p / 1000) for t, p in zip(stamps, prices) if p is not None]


def fetch_energyzero(start: datetime, end: datetime, tz) -> list[tuple[int, int, float]]:
    """EPEX day-ahead NL, hourly, excluding VAT. Returns (start, end, EUR/kWh)."""
    fmt = "%Y-%m-%dT%H:%M:%S.000Z"
    resp = requests.get(
        "https://api.energyzero.nl/v1/energyprices",
        params={
            "fromDate": start.astimezone(UTC).strftime(fmt),
            "tillDate": (end - timedelta(seconds=1)).astimezone(UTC).strftime(fmt),
            "interval": 4,
            "usageType": 1,
            "inclBtw": "false",
        },
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    out = []
    for row in resp.json().get("Prices") or []:
        t = int(datetime.fromisoformat(row["readingDate"].replace("Z", "+00:00")).timestamp())
        out.append((t, t + 3600, float(row["price"])))
    return out


SOURCES = {"energy_charts": fetch_energy_charts, "energyzero": fetch_energyzero}


class EpexFormulaProvider:
    """all-in = (EPEX + markup + energy tax) x (1 + VAT). Defaults: Zonneplan."""

    def __init__(self, config):
        self.config = config
        self.cfg = config["prices"]

    def fetch(self, start: datetime, end: datetime) -> list[tuple[int, int, float, str]]:
        """Raw slots from the first source; later sources only fill what is missing."""
        rows: list[tuple[int, int, float, str]] = []
        for name in self.cfg["sources"]:
            try:
                fetched = SOURCES[name](start, end, self.config.tz)
            except Exception as exc:  # network, JSON, HTTP errors
                log.warning("price source %s failed: %s", name, exc)
                continue
            covered_until = max((row[1] for row in rows), default=0)
            rows += [(s, e, p, name) for s, e, p in fetched if s >= covered_until]
        return [row for row in rows if start.timestamp() <= row[0] < end.timestamp()]

    def all_in(self, raw: float, start: datetime) -> float:
        tax = self.config.energy_tax(start.astimezone(self.config.tz).date())
        return (raw + float(self.cfg["markup_ex_vat"]) + tax) * (1 + float(self.cfg["vat"]))


PROVIDERS = {"epex_formula": EpexFormulaProvider}


class PriceBook:
    def __init__(self, config, db, provider=None):
        self.config = config
        self.db = db
        self.provider = provider or PROVIDERS[config["prices"]["provider"]](config)
        self._lock = threading.Lock()
        self._slots: list[Slot] = []
        self.last_success: datetime | None = None
        self.last_attempt: datetime | None = None
        self._load()

    def _load(self) -> None:
        cutoff = int(datetime.now(UTC).timestamp()) - 3 * 86400
        rows = self.db.query("SELECT start, end, epex FROM prices WHERE end > ? ORDER BY start", (cutoff,))
        slots = []
        for row in rows:
            start = datetime.fromtimestamp(row["start"], UTC)
            slots.append(Slot(start, datetime.fromtimestamp(row["end"], UTC), self.provider.all_in(row["epex"], start)))
        with self._lock:
            self._slots = slots

    def set_slots(self, slots: list[Slot]) -> None:
        """For tests and simulation."""
        with self._lock:
            self._slots = sorted(slots, key=lambda s: s.start)

    def slots(self, start: datetime, end: datetime) -> list[Slot]:
        with self._lock:
            return [s for s in self._slots if s.end > start and s.start < end]

    def at(self, t: datetime) -> Slot | None:
        with self._lock:
            for slot in self._slots:
                if slot.start <= t < slot.end:
                    return slot
        return None

    def known_until(self) -> datetime | None:
        with self._lock:
            return self._slots[-1].end if self._slots else None

    def refresh_due(self, now: datetime) -> bool:
        if self.last_attempt is None:
            return True
        since_attempt = (now - self.last_attempt).total_seconds()
        if self.last_success is None or (now - self.last_success).total_seconds() > 3600:
            return since_attempt > 300
        local = now.astimezone(self.config.tz)
        tomorrow_noon = (local + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        known = self.known_until()
        missing_tomorrow = known is None or known <= tomorrow_noon.astimezone(UTC)
        return local.hour >= 13 and missing_tomorrow and since_attempt > 600

    def refresh(self, now: datetime) -> bool:
        """Fetch today and tomorrow. Runs in a background thread."""
        self.last_attempt = now
        local = now.astimezone(self.config.tz)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end_day = (local + timedelta(days=2)).date()
        end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=self.config.tz)
        rows = self.provider.fetch(start.astimezone(UTC), end.astimezone(UTC))
        if not rows:
            return False
        first, last = min(r[0] for r in rows), max(r[1] for r in rows)
        self.db.execute("DELETE FROM prices WHERE start >= ? AND start < ?", (first, last))
        self.db.executemany("INSERT OR REPLACE INTO prices(start, end, epex, source) VALUES(?,?,?,?)", rows)
        self._load()
        self.last_success = now
        return True
