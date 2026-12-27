"""Simulated charger, car and P1 meter, for tests and SIMULATION=true.

SimWorld speaks the same bus interface as RtuBus (register level), so the real
Charger class and control loop run unchanged on top of it.
"""
from __future__ import annotations

import random

from .charger import (
    REG_AUTH, REG_CURRENT, REG_DURATION, REG_ENERGY, REG_HEARTBEAT, REG_POWER, REG_RELEASE, REG_STATUS,
)
from .modbus import ModbusError, float_to_regs, regs_to_float

VOLTAGE = 230.0


class SimWorld:
    def __init__(self, clock, battery_kwh: float = 64.0, loss: float = 0.10):
        self.clock = clock
        self.battery_kwh = battery_kwh
        self.loss = loss
        # car
        self.plugged = False
        self.soc = 45.0
        self.car_limit = 100.0
        self.car_max_w = 11040.0
        self.kia_fail = False
        self.report_limit = False  # Kia Connect reports the car's charge limit
        # charger
        self.auth_required = True
        self.authorized = False
        self.fault = False
        self.release = 0
        self.current = 16.0
        self.energy_kwh = 0.0
        self.duration_s = 0.0
        self.power_w = 0.0
        # house: net import (+) or export (-) in W, without the charger
        self.house_net_w = 300.0
        self.p1_stale = False
        # bus behaviour
        self.offline = False
        self.fail_rate = 0.0
        self.random = random.Random(1)
        self.writes: list[tuple] = []  # (time, register, value)
        self.heartbeats = 0
        self._last = clock()

    # --- physics -------------------------------------------------------------
    def step(self) -> None:
        now = self.clock()
        dt = (now - self._last).total_seconds()
        self._last = now
        if dt <= 0:
            return
        if self.plugged:
            self.duration_s += dt
            kwh = self.power_w * dt / 3.6e6
            self.energy_kwh += kwh
            self.soc = min(100.0, self.soc + kwh / (1 + self.loss) / self.battery_kwh * 100)
        self.power_w = self._power()

    def _power(self) -> float:
        allowed = self.plugged and self.release == 1 and not self.fault
        allowed = allowed and (self.authorized or not self.auth_required)
        if not allowed or self.soc >= self.car_limit or self.current < 6:
            return 0.0
        return min(self.car_max_w, min(self.current, 16.0) * 3 * VOLTAGE)

    def set_plugged(self, plugged: bool) -> None:
        self.step()
        if plugged and not self.plugged:
            self.energy_kwh = 0.0
            self.duration_s = 0.0
        self.plugged = plugged
        self.authorized = False
        self.power_w = self._power()

    def scan_card(self) -> None:
        self.step()
        self.authorized = True
        self.power_w = self._power()

    @property
    def status(self) -> int:
        if self.fault:
            return 6
        if not self.plugged:
            return 1
        if self.power_w > 0:
            return 5
        return 2

    # --- P1 and car ----------------------------------------------------------
    def p1(self) -> tuple[float, float] | None:
        """(delivered_kw, returned_kw) or None when stale."""
        if self.p1_stale:
            return None
        self.step()
        net = self.house_net_w + self.power_w
        return (max(net, 0.0) / 1000, max(-net, 0.0) / 1000)

    def car_soc(self) -> float:
        if self.kia_fail:
            raise RuntimeError("simulated Kia Connect failure")
        self.step()
        return float(int(self.soc))

    # --- bus interface -------------------------------------------------------
    def _access(self) -> None:
        if self.offline or self.random.random() < self.fail_rate:
            raise ModbusError("simulated timeout")
        self.step()

    def read_holding(self, addr: int, count: int) -> list[int]:
        self._access()
        if addr == REG_STATUS and count == 1:
            return [self.status]
        if addr == REG_AUTH and count == 1:
            return [0 if not self.auth_required else 1 if self.authorized else 2]
        if addr == REG_CURRENT and count == 2:
            return float_to_regs(self.current)
        if addr == REG_POWER and count == 2:
            return float_to_regs(self.power_w)
        if addr == REG_ENERGY and count == 2:
            return float_to_regs(self.energy_kwh)
        if addr == REG_DURATION and count == 2:
            seconds = int(self.duration_s)
            return [seconds >> 16, seconds & 0xFFFF]
        if addr == REG_RELEASE and count == 1:
            return [self.release]
        raise ModbusError("undefined register (timeout)")

    def write_register(self, addr: int, value: int) -> None:
        self._access()
        if addr == REG_HEARTBEAT:
            self.heartbeats += 1
            return
        if addr == REG_RELEASE:
            self.writes.append((self.clock(), "release", value))
            self.release = value
            self.power_w = self._power()
            return
        raise ModbusError("undefined register (timeout)")

    def write_registers(self, addr: int, values: list[int]) -> None:
        self._access()
        if addr == REG_CURRENT and len(values) == 2:
            amps = regs_to_float(values)
            self.writes.append((self.clock(), "current", amps))
            self.current = amps
            self.power_w = self._power()
            return
        raise ModbusError("undefined register (timeout)")

    def close(self) -> None:
        pass

    def to_dict(self) -> dict:
        return {
            "plugged": self.plugged,
            "soc": round(self.soc, 1),
            "car_limit": self.car_limit,
            "authorized": self.authorized,
            "fault": self.fault,
            "house_net_w": self.house_net_w,
            "offline": self.offline,
            "kia_fail": self.kia_fail,
            "report_limit": self.report_limit,
            "p1_stale": self.p1_stale,
        }
