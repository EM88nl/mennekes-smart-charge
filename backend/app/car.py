"""Car state of charge: Kia Connect readings, with an estimate from delivered energy,
manual entry, and an assumed low value when nothing is known.

Kia Connect is normally asked for the server-cached state only. The car is woken for a
fresh reading at plug-in and once when charging stops (at most once an hour).
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timedelta

from .planner import UTC

log = logging.getLogger("car")


FRESH_DELAY = timedelta(minutes=2)
FRESH_MIN_GAP = timedelta(hours=1)
FIRST_WAIT = timedelta(seconds=150)  # a fresh reading from the car can take a minute or two


class KiaClient:
    def __init__(self, car_cfg: dict, settings):
        self.car_cfg = car_cfg
        self.settings = settings
        self._manager = None
        self._key = None

    def fetch(self, force: bool = False) -> tuple:
        """Returns (soc, reading time, the car's AC charge limit, range, range unit).
        With force the car is asked for a fresh reading first. Blocking; raises on failure."""
        user, password = self.settings.get("kia_username"), self.settings.get("kia_password")
        if not user or not password:
            raise RuntimeError("Kia Connect is not set up")
        key = (user, password, self.settings.get("kia_pin"))
        if self._manager is None or self._key != key:
            from hyundai_kia_connect_api import VehicleManager

            self._manager = VehicleManager(
                region=int(self.car_cfg["kia_region"]),
                brand=int(self.car_cfg["kia_brand"]),
                username=user,
                password=password,
                pin=self.settings.get("kia_pin") or "",
            )
            self._key = key
        try:
            self._manager.check_and_refresh_token()
            if force:
                try:
                    self._manager.force_refresh_all_vehicles_states()
                except Exception as exc:  # the cached state is still worth having
                    log.warning("Fresh reading from the car failed: %s", exc)
            self._manager.update_all_vehicles_with_cached_state()
        except Exception:
            self._manager = None  # log in again next time
            raise
        vehicles = list(self._manager.vehicles.values())
        if not vehicles:
            raise RuntimeError("No vehicle in the Kia account")
        vehicle = vehicles[0]
        soc = vehicle.ev_battery_percentage
        if soc is None:
            raise RuntimeError("Kia Connect returned no battery level")
        stamp = vehicle.last_updated_at
        if stamp is not None and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        limit = getattr(vehicle, "ev_charge_limits_ac", None)
        distance = getattr(vehicle, "ev_driving_range", None)
        unit = getattr(vehicle, "ev_driving_range_unit", None) or "km"
        return (float(soc), stamp.astimezone(UTC) if stamp else None, float(limit) if limit else None,
                float(distance) if distance else None, str(unit))


class SimKia:
    def __init__(self, world):
        self.world = world

    def fetch(self, force: bool = False):
        if force:
            self.world.forced_reads = getattr(self.world, "forced_reads", 0) + 1
        limit = self.world.car_limit if self.world.report_limit else None
        soc = self.world.car_soc()
        return soc, self.world.clock(), limit, round(soc * 4.6), "km"


class SocTracker:
    """Keeps the best SOC estimate and decides when to poll the car."""

    def __init__(self, client, state, battery_kwh: float, loss: float, unknown_soc: float,
                 poll_minutes: float, threaded: bool = True, unplugged_poll_minutes: float = 120):
        self.client = client
        self.state = state  # JsonStore
        self.battery_kwh, self.loss, self.unknown_soc = battery_kwh, loss, unknown_soc
        self.poll_interval = timedelta(minutes=poll_minutes)
        self.unplugged_interval = timedelta(minutes=unplugged_poll_minutes)
        self.threaded = threaded
        saved = state.get("soc") or {}
        self.soc: float | None = saved.get("soc")
        self.source: str | None = saved.get("source")  # kia | manual | assumed
        self.estimated: bool = saved.get("estimated", False)
        self.reading_at: datetime | None = _parse(saved.get("reading_at"))
        self.car_limit: float | None = saved.get("car_limit")  # the car's own AC charge limit
        self.car_limit_at: datetime | None = _parse(saved.get("car_limit_at"))
        self.range_per_pct: float | None = saved.get("range_per_pct")  # from the car's own range estimate
        self.range_unit: str = saved.get("range_unit") or "km"
        self.kia_ok: bool | None = None
        self.kia_error: str = ""
        self.last_poll: datetime | None = None
        self.awaiting_first = False  # first poll after plug-in has not returned yet
        self._first_since: datetime | None = None
        self._unplug_poll_at: datetime | None = None
        self._was_charging = False
        self._stopped_at: datetime | None = None  # charging stopped; fresh reading due
        self._last_forced: datetime | None = None
        self._energy: deque[tuple[datetime, float]] = deque(maxlen=4000)
        self._lock = threading.Lock()
        self._busy = False
        self._result = None

    # --- polling ---------------------------------------------------------------
    def request_poll(self, now: datetime, force: bool = False) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
        self.last_poll = now
        if force:
            self._last_forced = now
        if self.threaded:
            threading.Thread(target=self._poll, args=(force,), daemon=True).start()
        else:
            self._poll(force)
        return True

    def _poll(self, force: bool = False) -> None:
        try:
            result = ("ok", self.client.fetch(force=True) if force else self.client.fetch())
        except Exception as exc:
            log.warning("Kia Connect poll failed: %s", exc)
            result = ("error", str(exc) or exc.__class__.__name__)
        with self._lock:
            self._result = result
            self._busy = False

    def tick(self, now: datetime, plugged: bool, just_plugged: bool, just_unplugged: bool,
             charging: bool = False) -> None:
        # Charging stopped: two minutes later ask the car itself, so the estimate is replaced
        # by a real reading. At most once an hour, because this wakes the car.
        if self._was_charging and not charging and plugged:
            self._stopped_at = now
        if charging or not plugged:
            self._stopped_at = None
        self._was_charging = charging
        fresh_due = (self._stopped_at is not None and now - self._stopped_at >= FRESH_DELAY
                     and (self._last_forced is None or now - self._last_forced >= FRESH_MIN_GAP))

        if just_plugged:
            # The stored value predates the drive, so it cannot be trusted any more.
            self.awaiting_first, self._first_since = True, now
            with self._lock:
                self._result = None
            # Ask the car itself: Kia's stored report is usually from before or during the drive.
            self.request_poll(now, force=True)
        elif just_unplugged:
            self._unplug_poll_at = now + timedelta(minutes=5)
        elif fresh_due:
            if self.request_poll(now, force=True):
                self._stopped_at = None
        elif plugged and (self.last_poll is None or now - self.last_poll >= self.poll_interval):
            self.request_poll(now)
        elif self._unplug_poll_at and now >= self._unplug_poll_at:
            self._unplug_poll_at = None
            self.request_poll(now)
        elif self.last_poll is None:
            self.request_poll(now)  # once at startup
        elif not plugged and now - self.last_poll >= self.unplugged_interval:
            self.request_poll(now)

        with self._lock:
            result, self._result = self._result, None
        if result:
            kind, payload = result
            if kind == "ok":
                self.kia_ok, self.kia_error = True, ""
                if payload[2] is not None and 20 <= payload[2] <= 100:
                    self.car_limit, self.car_limit_at = payload[2], now
                if payload[3] is not None and payload[0] > 0:
                    self.range_per_pct, self.range_unit = payload[3] / payload[0], payload[4]
                self._on_reading(payload[0], payload[1] or now, now)
            else:
                self.kia_ok, self.kia_error = False, payload
                if self.awaiting_first:
                    self._assume(now)
        if self.awaiting_first and self._first_since and now - self._first_since > FIRST_WAIT:
            self._assume(now)  # the poll hangs; do not wait for it

    def _on_reading(self, soc: float, reading_at: datetime, now: datetime) -> None:
        is_new = self.reading_at is None or reading_at > self.reading_at
        if not (is_new or self.awaiting_first or self.source != "kia"):
            return  # same cached reading as before: keep the running estimate
        if self.source == "manual" and not is_new and not self.awaiting_first:
            return  # a manual value beats a reading we have already seen
        added = self._energy_since(reading_at)
        self.soc = min(100.0, soc + self._to_soc(added))
        self.source, self.estimated, self.reading_at = "kia", added > 0.01, reading_at
        self.awaiting_first = False
        self._save()

    def _assume(self, now: datetime) -> None:
        self.awaiting_first = False
        if self.source == "manual" and self.reading_at and self._first_since and self.reading_at >= self._first_since:
            return  # the user already typed a value for this session
        self.soc, self.source, self.estimated, self.reading_at = self.unknown_soc, "assumed", False, now
        self._save()

    # --- updates ---------------------------------------------------------------
    def set_manual(self, soc: float, now: datetime) -> None:
        self.soc, self.source, self.estimated, self.reading_at = float(soc), "manual", False, now
        self.awaiting_first = False
        self._save()

    def add_energy(self, now: datetime, kwh: float) -> None:
        if kwh <= 0:
            return
        total = (self._energy[-1][1] if self._energy else 0.0) + kwh
        self._energy.append((now, total))
        if self.soc is not None:
            self.soc = min(100.0, self.soc + self._to_soc(kwh))
            self.estimated = True

    def range(self) -> int | None:
        """Expected range: the car's own figure, scaled to the current SOC estimate."""
        if self.range_per_pct is None or self.soc is None or self.source == "assumed":
            return None
        return round(self.range_per_pct * self.soc)

    def charge_limit(self, now: datetime) -> float | None:
        """The car's AC charge limit, if Kia Connect reported it in the last 24 hours."""
        if self.car_limit is None or self.car_limit_at is None or now - self.car_limit_at > timedelta(hours=24):
            return None
        return self.car_limit

    def _to_soc(self, kwh: float) -> float:
        return kwh / (1 + self.loss) / self.battery_kwh * 100

    def _energy_since(self, t: datetime) -> float:
        if not self._energy:
            return 0.0
        before = 0.0
        for stamp, total in self._energy:
            if stamp > t:
                break
            before = total
        return self._energy[-1][1] - before

    def _save(self) -> None:
        self.state.update(soc={
            "soc": self.soc,
            "source": self.source,
            "estimated": self.estimated,
            "reading_at": self.reading_at.isoformat() if self.reading_at else None,
            "range_per_pct": self.range_per_pct,
            "range_unit": self.range_unit,
            "car_limit": self.car_limit,
            "car_limit_at": self.car_limit_at.isoformat() if self.car_limit_at else None,
        })

    def save(self) -> None:
        self._save()

    def to_dict(self) -> dict:
        return {
            "soc": round(self.soc, 1) if self.soc is not None else None,
            "source": self.source,
            "estimated": self.estimated,
            "reading_at": self.reading_at.isoformat() if self.reading_at else None,
            "range": self.range(),
            "range_unit": self.range_unit,
            "kia_ok": self.kia_ok,
            "kia_error": self.kia_error,
        }


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
