from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.car import SimKia, SocTracker
from app.charger import Charger
from app.config import DEFAULT_SETTINGS, Config, JsonStore
from app.control import Controller
from app.db import Db
from app.p1 import P1Sim
from app.planner import UTC, Slot
from app.prices import PriceBook
from app.sessions import SessionRecorder
from app.simulator import SimWorld

TZ = ZoneInfo("Europe/Amsterdam")


def local(year, month, day, hour=0, minute=0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=TZ).astimezone(UTC)


class FakeClock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def hourly(start: datetime, prices: list[float]) -> list[Slot]:
    return [Slot(start + timedelta(hours=n), start + timedelta(hours=n + 1), p) for n, p in enumerate(prices)]


class Rig:
    """A controller on top of the simulated charger, car and P1 meter, with a fake clock."""

    def __init__(self, tmp_path, start: datetime):
        self.tmp_path = tmp_path
        self.clock = FakeClock(start)
        self.config = Config(tmp_path)
        self.settings = JsonStore(tmp_path / "settings.json", DEFAULT_SETTINGS)
        self.db = Db(tmp_path / "charger.db")
        self.world = SimWorld(self.clock)
        self.prices = PriceBook(self.config, self.db)
        self.boot()

    def boot(self) -> None:
        """(Re)create everything that lives in the app process, as after a restart."""
        charging, car = self.config["charging"], self.config["car"]
        self.state = JsonStore(self.tmp_path / "state.json", {})
        self.tracker = SocTracker(SimKia(self.world), self.state, car["battery_kwh"], charging["loss"],
                                  charging["unknown_soc"], car["poll_minutes"], threaded=False)
        self.recorder = SessionRecorder(self.db, self.prices)
        self.controller = Controller(self.config, self.settings, self.state,
                                     Charger(self.world, sleep=lambda s: None), P1Sim(self.world),
                                     self.prices, self.tracker, self.recorder, self.clock)

    def tick(self) -> dict:
        state = self.controller.tick()
        self.clock.advance(10)
        return state

    def run(self, until: datetime | None = None, seconds: float | None = None) -> dict:
        end = until or self.clock.now + timedelta(seconds=seconds)
        state = self.controller.public
        while self.clock.now < end:
            state = self.tick()
        return state

    def plug_in(self, soc: float, scan: bool = True) -> None:
        self.world.soc = soc
        self.world.set_plugged(True)
        if scan:
            self.world.scan_card()

    def writes(self, kind: str) -> list[tuple]:
        return [w for w in self.world.writes if w[1] == kind]


@pytest.fixture
def rig(tmp_path):
    return lambda start: Rig(tmp_path, start)
