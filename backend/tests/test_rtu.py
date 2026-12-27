"""The real RTU driver against a fake slave on a pseudo-terminal."""
import os
import pty
import struct
import threading

import pytest

from app.charger import Charger
from app.modbus import ModbusError, RtuBus, check, float_to_regs, frame

UNIT = 50


class FakeSlave(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.master, slave = pty.openpty()
        self.port = os.ttyname(slave)
        self.registers = {0x0100: 5, 0x0101: 1, 0x0302: 0x4180, 0x0303: 0, 0x0512: 0x462C, 0x0513: 0x8000,
                          0x0B02: 0x4148, 0x0B03: 0, 0x0B04: 1, 0x0B05: 2, 0x0D05: 1}
        self.requests: list[bytes] = []
        self.drop_next = 0
        self.start()

    def run(self):
        buffer = b""
        while True:
            buffer += os.read(self.master, 256)
            size = 8 if len(buffer) < 7 or buffer[1] != 0x10 else 9 + buffer[6]
            if len(buffer) < size:
                continue
            request, buffer = buffer[:size], b""
            pdu = check(request)
            self.requests.append(pdu)
            if self.drop_next:
                self.drop_next -= 1
                continue
            fc, addr, value = struct.unpack(">BHH", pdu[1:6])
            if fc == 0x03:
                if any(addr + n not in self.registers for n in range(value)):
                    continue  # undefined address: the charger stays silent
                data = b"".join(struct.pack(">H", self.registers[addr + n]) for n in range(value))
                reply = bytes([UNIT, fc, len(data)]) + data
            elif fc == 0x06:
                self.registers[addr] = value
                reply = pdu[:6]
            else:
                for n in range(value):
                    self.registers[addr + n] = struct.unpack(">H", pdu[7 + 2 * n:9 + 2 * n])[0]
                reply = pdu[:6]
            os.write(self.master, frame(reply))


@pytest.fixture
def slave():
    return FakeSlave()


def test_snapshot_heartbeat_and_writes_on_the_wire(slave):
    charger = Charger(RtuBus(slave.port, 57600, UNIT, 0.3), sleep=lambda s: None)
    assert charger.heartbeat()
    assert slave.requests[-1] == bytes([UNIT, 0x06, 0x0D, 0x00, 0x55, 0xAA])
    snap = charger.read_snapshot()
    assert (snap.status, snap.auth, snap.release, snap.session_seconds) == (5, 1, 1, 65538)
    assert snap.current_limit == 16.0 and snap.power_w == 11040.0 and snap.session_kwh == 12.5
    assert charger.set_current(7.5)
    assert slave.requests[-1] == bytes([UNIT, 0x10, 0x03, 0x02, 0x00, 0x02, 0x04]) + struct.pack(">HH", *float_to_regs(7.5))
    assert charger.set_release(False) and slave.registers[0x0D05] == 0
    # Reads are one value at a time: no request spans a gap in the register map.
    reads = [(struct.unpack(">HH", r[2:6])) for r in slave.requests if r[1] == 0x03]
    assert reads == [(0x0100, 1), (0x0101, 1), (0x0302, 2), (0x0512, 2), (0x0B02, 2), (0x0B04, 2), (0x0D05, 1)]


def test_lost_response_is_retried_once_then_gives_up(slave):
    bus = RtuBus(slave.port, 57600, UNIT, 0.2)
    charger = Charger(bus, sleep=lambda s: None)
    slave.drop_next = 1
    assert charger.read_snapshot() is not None  # one lost response is bridged by the retry
    slave.drop_next = 2
    assert charger.read_snapshot() is None
    with pytest.raises(ModbusError):
        bus.read_holding(0x0200, 1)  # undefined register: timeout
    assert charger.read_snapshot() is not None  # the port was reopened
