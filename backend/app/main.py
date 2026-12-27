"""Wires everything together and runs the 10 s control loop."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .api import create_app
from .car import KiaClient, SimKia, SocTracker
from .charger import Charger
from .config import DEFAULT_SETTINGS, Config, JsonStore
from .control import Controller
from .db import Db
from .modbus import RtuBus
from .p1 import P1Mqtt, P1Sim
from .planner import UTC
from .prices import PriceBook
from .sessions import SessionRecorder
from .simulator import SimWorld

TICK_SECONDS = 10
log = logging.getLogger("main")


@dataclass
class Context:
    config: Config
    settings: JsonStore
    db: Db
    controller: Controller
    tracker: SocTracker
    recorder: SessionRecorder
    prices: PriceBook
    world: SimWorld | None
    clock: object
    static_dir: str | None


def build(data_dir: str, static_dir: str | None = None) -> Context:
    config = Config(data_dir)
    settings = JsonStore(config.data_dir / "settings.json", DEFAULT_SETTINGS, private=True)
    state = JsonStore(config.data_dir / "state.json", {})
    db = Db(config.data_dir / "charger.db")
    clock = lambda: datetime.now(UTC)
    car_cfg, charging = config["car"], config["charging"]

    if config.simulation:
        world = SimWorld(clock, car_cfg["battery_kwh"], charging["loss"])
        bus, p1, kia = world, P1Sim(world), SimKia(world)
    else:
        world = None
        serial = config["serial"]
        bus = RtuBus(serial["port"], int(serial["baudrate"]), int(serial["unit"]), float(serial["timeout"]))
        p1 = P1Mqtt(config["mqtt"])
        kia = KiaClient(car_cfg, settings)

    prices = PriceBook(config, db)
    tracker = SocTracker(kia, state, float(car_cfg["battery_kwh"]), float(charging["loss"]),
                         float(charging["unknown_soc"]), float(car_cfg["poll_minutes"]),
                         unplugged_poll_minutes=float(car_cfg["unplugged_poll_minutes"]))
    recorder = SessionRecorder(db, prices)
    controller = Controller(config, settings, state, Charger(bus), p1, prices, tracker, recorder, clock)
    controller.world = world
    return Context(config, settings, db, controller, tracker, recorder, prices, world, clock, static_dir)


def make_app():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    default_static = Path(__file__).resolve().parent.parent / "static"
    ctx = build(os.environ.get("DATA_DIR", "/data"), os.environ.get("STATIC_DIR", str(default_static)))

    @asynccontextmanager
    async def lifespan(app):
        loop = asyncio.get_running_loop()
        ctx.controller.listeners.append(
            lambda state: asyncio.run_coroutine_threadsafe(app.state.broadcast(state), loop))

        async def control_loop():
            next_tick = time.monotonic()
            while True:
                await asyncio.to_thread(ctx.controller.tick)
                next_tick += TICK_SECONDS
                delay = next_tick - time.monotonic()
                if delay < 0:  # a slow tick: do not try to catch up
                    next_tick, delay = time.monotonic(), 0
                await asyncio.sleep(delay)

        async def price_loop():
            while True:
                now = ctx.clock()
                if ctx.prices.refresh_due(now):
                    try:
                        if await asyncio.to_thread(ctx.prices.refresh, now):
                            await asyncio.to_thread(ctx.recorder.backfill)
                    except Exception:
                        log.exception("price refresh failed")
                await asyncio.sleep(60)

        tasks = [asyncio.create_task(control_loop()), asyncio.create_task(price_loop())]
        log.info("charger controller started (simulation=%s)", ctx.config.simulation)
        yield
        for task in tasks:
            task.cancel()

    return create_app(ctx, lifespan)

