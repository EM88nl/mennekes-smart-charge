"""Minimal Modbus RTU master (FC 0x03, 0x06, 0x10) over a serial port.

Rules from AMTRON-MODBUS.md that live here:
- one request at a time (lock),
- on any failure the port is closed and reopened on the next attempt.
Retrying is done one level up, in charger.py.
"""
from __future__ import annotations

import struct
import threading
import time


class ModbusError(Exception):
    pass


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame(payload: bytes) -> bytes:
    return payload + struct.pack("<H", crc16(payload))


def check(resp: bytes) -> bytes:
    if len(resp) < 4 or crc16(resp[:-2]) != struct.unpack("<H", resp[-2:])[0]:
        raise ModbusError("bad CRC")
    return resp[:-2]


def float_to_regs(value: float) -> list[int]:
    hi, lo = struct.unpack(">HH", struct.pack(">f", value))
    return [hi, lo]


def regs_to_float(regs: list[int]) -> float:
    return struct.unpack(">f", struct.pack(">HH", regs[0], regs[1]))[0]


def regs_to_uint32(regs: list[int]) -> int:
    return (regs[0] << 16) | regs[1]


class RtuBus:
    def __init__(self, port: str, baudrate: int, unit: int, timeout: float):
        self.port, self.baudrate, self.unit, self.timeout = port, baudrate, unit, timeout
        self._serial = None
        self._lock = threading.Lock()

    def _open(self):
        if self._serial is None:
            import serial

            self._serial = serial.Serial(
                self.port,
                self.baudrate,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_TWO,
                timeout=self.timeout,
                write_timeout=self.timeout,
                exclusive=True,
            )
        return self._serial

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

    def _read_exact(self, ser, count: int) -> bytes:
        data = ser.read(count)
        if len(data) != count:
            raise ModbusError(f"timeout ({len(data)}/{count} bytes)")
        return data

    def _transact(self, pdu: bytes, body_len) -> bytes:
        """Send a request and return the response PDU (without unit and CRC)."""
        with self._lock:
            try:
                ser = self._open()
                ser.reset_input_buffer()
                ser.write(frame(bytes([self.unit]) + pdu))
                ser.flush()
                head = self._read_exact(ser, 3)
                if head[1] & 0x80:
                    check(head + self._read_exact(ser, 2))
                    raise ModbusError(f"exception code {head[2]}")
                rest = self._read_exact(ser, body_len(head) + 2)
                resp = check(head + rest)
                if resp[0] != self.unit or resp[1] != pdu[0]:
                    raise ModbusError("unexpected response")
                time.sleep(0.01)  # inter-frame gap before the next request
                return resp[1:]
            except Exception as exc:
                self._close()
                if isinstance(exc, ModbusError):
                    raise
                raise ModbusError(str(exc)) from exc

    def read_holding(self, addr: int, count: int) -> list[int]:
        resp = self._transact(struct.pack(">BHH", 0x03, addr, count), lambda head: head[2])
        if resp[1] != 2 * count:
            raise ModbusError("wrong byte count")
        return list(struct.unpack(f">{count}H", resp[2:]))

    def write_register(self, addr: int, value: int) -> None:
        self._transact(struct.pack(">BHH", 0x06, addr, value), lambda head: 3)

    def write_registers(self, addr: int, values: list[int]) -> None:
        pdu = struct.pack(">BHHB", 0x10, addr, len(values), 2 * len(values))
        pdu += struct.pack(f">{len(values)}H", *values)
        self._transact(pdu, lambda head: 3)
