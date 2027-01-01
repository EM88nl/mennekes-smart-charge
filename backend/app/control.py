"""Control loop: one tick every 10 s.

Order per AMTRON-MODBUS.md section 3: heartbeat, read snapshot, decide, apply
(release first, then current), each under its 300 s guard.
"""
from __future__ import annotations

import logging
import threading
from collections import deque
from datetime import datetime, timedelta

from .planner import PlanInput, build_slots, next_deadline, plan

log = logging.getLogger("control")

GUARD = timedelta(seconds=300)
CAR_IDLE = timedelta(minutes=5)  # release on but no power for this long: the car stopped
CAR_RETRY = timedelta(minutes=60)
MODES = ("smart", "green", "boost", "pause")


class Controller:
    def __init__(self, config, settings, state, charger, p1, prices, tracker, recorder, clock):
        self.config, self.settings, self.state = config, settings, state
        self.charger, self.p1, self.prices = charger, p1, prices
        self.tracker, self.recorder, self.clock = tracker, recorder, clock
        self.lock = threading.RLock()
        self.listeners: list = []
        self.public: dict = {"ready": False}
        self.world = None  # the simulator, when SIMULATION=true
        self.heartbeat_ok = False
        self.target_info = {"value": float(settings.get("target_soc")), "source": "setting"}

        self.last_release_write = _parse(state.get("last_release_write"))
        self.last_current_write = _parse(state.get("last_current_write"))
        self.last_snap = None
        self.last_snap_at: datetime | None = None
        self.bridged = False
        self.online = False
        self.surplus_hist: deque[float] = deque(maxlen=3)
        self.idle_since: datetime | None = None
        self.car_stopped_at: datetime | None = None
        self.latched_target: float | None = None
        self.plugged = recorder.current is not None  # last known; statuses 0, 6, 7 do not tell
        # Planning assumes 11 kW (config). During a session the power actually read from the
        # charger at full current replaces it; the next session starts from 11 kW again.
        self.learned_power = float(config["charging"]["default_power_w"])

    # --- user actions ------------------------------------------------------------
    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError("unknown mode")
        with self.lock:
            self.settings.update(mode=mode)
            self.last_release_write = None  # a manual change acts immediately
            self.idle_since = self.car_stopped_at = None
            self.recorder.log_decision(self.clock(), f"mode_{mode}", f"Mode set to {mode}")

    def settings_changed(self) -> None:
        with self.lock:
            self.last_release_write = None

    # --- the tick ------------------------------------------------------------------
    def tick(self) -> dict:
        with self.lock:
            try:
                self.public = self._tick()
            except Exception:
                log.exception("tick failed")
            for listener in self.listeners:
                listener(self.public)
            return self.public

    def _tick(self) -> dict:
        now = self.clock()
        cfg = self.config["charging"]
        self.heartbeat_ok = self.charger.heartbeat()
        if not self.heartbeat_ok:
            log.warning("heartbeat write failed")
        snap = self.charger.read_snapshot()

        if snap is None:
            # Write nothing. Show the previous snapshot once if it is fresh.
            fresh = self.last_snap_at is not None and now - self.last_snap_at < timedelta(seconds=30)
            if fresh and not self.bridged:
                self.bridged = True
            else:
                self.online = False
            return self._publish(now, self.last_snap, None, None, [], "Charger offline: no Modbus response")
        self.bridged, self.online = False, True
        self.last_snap, self.last_snap_at = snap, now

        # Error, service and not-initialised statuses hide whether a car is connected:
        # keep the last known state so a charger error does not end the session.
        if 2 <= snap.status <= 5:
            self.plugged = True
        elif snap.status == 1:
            self.plugged = False
        plugged = self.plugged

        # Solar share of what the charger draws right now. The P1 meter sees the whole house,
        # so the rule is: the house uses the solar first, the charger gets what is left.
        # Grid part of the charger = grid import, at most the charger's own power.
        flow = self.p1.read()
        solar_fraction = 0.0  # without P1 data everything counts as grid
        if flow is not None and snap.power_w > 100:
            solar_fraction = min(1.0, max(0.0, 1 - flow[0] * 1000 / snap.power_w))

        mode = self.settings.get("mode")
        delta, just_plugged, just_unplugged = self.recorder.tick(
            now, snap, plugged, mode, self.tracker.soc, soc_settled=not self.tracker.awaiting_first,
            solar_fraction=solar_fraction)
        self.tracker.tick(now, plugged, just_plugged, just_unplugged, charging=snap.power_w > 500)
        self.tracker.add_energy(now, delta)
        if just_plugged or just_unplugged:
            self.idle_since = self.car_stopped_at = self.latched_target = None
        if just_unplugged:
            self.learned_power = float(cfg["default_power_w"])
            self.tracker.save()
            if mode == "boost":
                mode = "smart"
                self.settings.update(mode=mode)

        # Solar surplus available to the charger, smoothed over 3 ticks.
        if flow is None:
            self.surplus_hist.clear()
            surplus = None
        else:
            self.surplus_hist.append((flow[1] - flow[0]) * 1000 + snap.power_w)
            surplus = sum(self.surplus_hist) / len(self.surplus_hist)

        # Learn the real charge power at full current.
        if snap.release == 1 and snap.current_limit >= cfg["max_amps"] - 0.5 and snap.power_w > 5000:
            self.learned_power = 0.95 * self.learned_power + 0.05 * snap.power_w

        # Target: the car's own AC charge limit when Kia Connect reports it, else the app setting.
        car_limit = self.tracker.charge_limit(now)
        target = car_limit if car_limit is not None else float(self.settings.get("target_soc"))
        self.target_info = {"value": target, "source": "car" if car_limit is not None else "setting"}
        soc = self.tracker.soc if self.tracker.soc is not None else float(cfg["unknown_soc"])

        # The car stopped by itself: release on, authorised, but no power for 5 minutes.
        if plugged and snap.release == 1 and snap.auth != 2 and snap.power_w < 100:
            self.idle_since = self.idle_since or now
            if self.car_stopped_at is None and now - self.idle_since >= CAR_IDLE:
                self.car_stopped_at = now
        else:
            self.idle_since = None
        if (self.car_stopped_at and now - self.car_stopped_at >= CAR_RETRY
                and self.tracker.source != "assumed" and soc < target - 2):
            self.car_stopped_at = self.idle_since = None  # still below target: try again

        # Remember that the target was reached, so a 1% dip does not restart charging.
        if self.latched_target is not None and (self.latched_target != target or soc <= target - 2):
            self.latched_target = None
        if plugged and soc >= target:
            self.latched_target = target

        deadline = next_deadline(now, self.settings.get("deadline"), self.config.tz)
        slots = build_slots(now, deadline, self.prices.slots(now - timedelta(days=1), deadline))
        decision = plan(PlanInput(
            now=now, mode=mode, plugged=plugged, fault=snap.fault, soc=soc, target=target,
            deadline=deadline, slots=slots, power_w=self.learned_power,
            battery_kwh=float(self.config["car"]["battery_kwh"]), loss=float(cfg["loss"]),
            margin_min=float(cfg["margin_minutes"]), surplus_w=surplus, voltage=self.p1.voltage(),
            surplus_share=float(self.settings.get("surplus_share")), min_amps=float(cfg["min_amps"]),
            max_amps=float(cfg["max_amps"]), phases=int(cfg["phases"]),
            target_latched=self.latched_target is not None, car_stopped=self.car_stopped_at is not None,
            tz=self.config.tz))

        code, message = decision.code, decision.message
        want_release = decision.release
        if plugged and mode in ("smart", "green") and self.tracker.awaiting_first:
            # Do not start before the battery level is known; leave a running charge alone.
            want_release, code, message = snap.release == 1 and decision.release, "soc_wait", "Reading the car's battery level"
        if plugged and decision.code == "target_reached":
            self.recorder.note_end_reason("target_reached")
        elif plugged and self.car_stopped_at:
            self.recorder.note_end_reason("stopped_by_car")

        if plugged and snap.auth == 2:
            # The charger ignores release and current until a card is scanned.
            if mode != "pause":
                code, message = "rfid", "Scan your RFID card to start"
        else:
            self._apply(now, snap, plugged, want_release, decision)
            # A 300 s guard can delay a start or stop. Say so instead of claiming it happened.
            if plugged and (snap.release == 1) != want_release:
                wait = self._wait(self.last_release_write, now) or self._wait(self.last_current_write, now)
                verb = "Starts" if want_release else "Stops"
                code, message = code + "_pending", f"{verb} charging in {max(wait, 10)} s (start/stop protection)"
                self.recorder.log_decision(now, code, f"{decision.message}: waiting for the start/stop protection")
                return self._publish(now, snap, decision, surplus, slots, message, code, deadline, flow)
        self.recorder.log_decision(now, code, message)
        return self._publish(now, snap, decision, surplus, slots, message, code, deadline, flow)

    def _apply(self, now, snap, plugged: bool, want_release: bool, decision) -> None:
        current_free = self.last_current_write is None or now - self.last_current_write >= GUARD
        release_free = self.last_release_write is None or now - self.last_release_write >= GUARD
        needs_current = (plugged and want_release and decision.amps >= 0.5
                         and abs(decision.amps - snap.current_limit) > 0.25)

        if (snap.release == 1) != want_release and release_free:
            # Do not start a surplus charge at a higher current than the surplus allows.
            too_high = needs_current and snap.current_limit > decision.amps and not current_free
            if not (want_release and too_high) and self.charger.set_release(want_release):
                snap.release = 1 if want_release else 0
                self.last_release_write = now
                self.state.update(last_release_write=now.isoformat())

        # Hard 300 s guard on current changes. Never bypassed. Never 0 A: stopping is release = 0.
        if needs_current and current_free and snap.release == 1:
            if self.charger.set_current(decision.amps):
                snap.current_limit = decision.amps
                self.last_current_write = now
                self.state.update(last_current_write=now.isoformat())

    # --- state for the app -----------------------------------------------------------
    def _wait(self, last: datetime | None, now: datetime) -> int:
        if last is None:
            return 0
        return max(0, int((GUARD - (now - last)).total_seconds()))

    def _publish(self, now, snap, decision, surplus, slots, message, code="offline", deadline=None, flow=None) -> dict:
        iso = lambda t: t.isoformat() if t else None
        slot_dict = lambda s: {"start": iso(s.start), "end": iso(s.end), "price": s.price, "estimated": s.estimated}
        current_price = self.prices.at(now)
        # Low, medium or high: where the current price sits among the prices of the
        # last 12 and the next 24 hours (thirds).
        level = None
        window = sorted(s.price for s in self.prices.slots(now - timedelta(hours=12), now + timedelta(hours=24)))
        if current_price and len(window) >= 3:
            low, high = window[len(window) // 3], window[2 * len(window) // 3]
            level = "low" if current_price.price <= low else "high" if current_price.price > high else "medium"
        session = self.recorder.current_summary()
        return {
            "ready": True,
            "time": iso(now),
            "simulation": self.config.simulation,
            "mode": self.settings.get("mode"),
            "message": message,
            "code": code,
            "online": self.online,
            "charger": {**snap.to_dict(), "plugged": self.plugged} if snap else None,
            "car": self.tracker.to_dict(),
            "p1": {
                "ok": flow is not None,
                "delivered_w": flow[0] * 1000 if flow else None,
                "returned_w": flow[1] * 1000 if flow else None,
                "surplus_w": surplus,
            },
            "plan": None if decision is None else {
                "release": decision.release,
                "amps": decision.amps,
                "deadline": iso(deadline),
                "energy_needed_kwh": round(decision.energy_needed_kwh, 2),
                "minutes_needed": round(decision.minutes_needed),
                "expected_soc": round(decision.expected_soc, 1),
                "expected_cost": None if decision.expected_cost is None else round(decision.expected_cost, 2),
                "will_miss": decision.will_miss,
                "slots": [slot_dict(s) for s in decision.planned],
            },
            "prices": [slot_dict(s) for s in slots],
            "price_now": current_price.price if current_price else None,
            "price_level": level,
            "session": None if session is None else {
                "id": session["id"],
                "started": session["started"],
                "kwh": round(session["kwh"], 2),
                "solar_kwh": round(session["solar_kwh"], 2),
                "cost": round(session["cost"], 2),
                "unpriced_kwh": round(session["unpriced_kwh"], 2),
            },
            "target": self.target_info,
            "guards": {
                "current_wait_s": self._wait(self.last_current_write, now),
                "release_wait_s": self._wait(self.last_release_write, now),
            },
            "settings": {
                "target_soc": self.settings.get("target_soc"),
                "deadline": self.settings.get("deadline"),
                "surplus_share": self.settings.get("surplus_share"),
            },
            "sim": self.world.to_dict() if self.world else None,
        }


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
