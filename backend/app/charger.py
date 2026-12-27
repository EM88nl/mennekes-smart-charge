"""High-level charger access on top of a bus (real RTU or simulated).

Every request is retried once after 300 ms, per AMTRON-MODBUS.md section 1.
Values are read one at a time, never batched across gaps in the register map.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict

from .modbus import ModbusError, float_to_regs, regs_to_float, regs_to_uint32

REG_STATUS = 0x0100
REG_AUTH = 0x0101
REG_CURRENT = 0x0302
REG_POWER = 0x0512
REG_ENERGY = 0x0B02
REG_DURATION = 0x0B04
REG_HEARTBEAT = 0x0D00
REG_RELEASE = 0x0D05
HEARTBEAT_VALUE = 0x55AA

STATUS_TEXT = {
    0: "Not initialised",
    1: "No car connected",
    2: "Car connected",
    3: "Checking",
    4: "Ready",
    5: "Charging",
    6: "Error",
    7: "Service",
}


@dataclass
class Snapshot:
    status: int
    auth: int
    current_limit: float
    power_w: float
    session_kwh: float
    session_seconds: int
    release: int

    @property
    def plugged(self) -> bool:
        return 2 <= self.status <= 5

    @property
    def fault(self) -> bool:
        return self.status in (6, 7)

    def to_dict(self) -> dict:
        return {**asdict(self), "plugged": self.plugged, "status_text": STATUS_TEXT.get(self.status, "Unknown")}


class Charger:
    def __init__(self, bus, sleep=time.sleep):
        self.bus = bus
        self._sleep = sleep

    def _retry(self, call):
        try:
            return call()
        except ModbusError:
            self._sleep(0.3)
            return call()

    def heartbeat(self) -> bool:
        try:
            self._retry(lambda: self.bus.write_register(REG_HEARTBEAT, HEARTBEAT_VALUE))
            return True
        except ModbusError:
            return False

    def read_snapshot(self) -> Snapshot | None:
        read = lambda addr, count: self._retry(lambda: self.bus.read_holding(addr, count))
        try:
            return Snapshot(
                status=read(REG_STATUS, 1)[0],
                auth=read(REG_AUTH, 1)[0],
                current_limit=regs_to_float(read(REG_CURRENT, 2)),
                power_w=regs_to_float(read(REG_POWER, 2)),
                session_kwh=regs_to_float(read(REG_ENERGY, 2)),
                session_seconds=regs_to_uint32(read(REG_DURATION, 2)),
                release=read(REG_RELEASE, 1)[0],
            )
        except ModbusError:
            return None

    def set_release(self, on: bool) -> bool:
        try:
            self._retry(lambda: self.bus.write_register(REG_RELEASE, 1 if on else 0))
            return True
        except ModbusError:
            return False

    def set_current(self, amps: float) -> bool:
        try:
            self._retry(lambda: self.bus.write_registers(REG_CURRENT, float_to_regs(amps)))
            return True
        except ModbusError:
            return False
