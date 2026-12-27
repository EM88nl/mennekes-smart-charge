# Mennekes AMTRON Compact: Modbus RTU control spec (handoff)

## 1. Physical link / serial settings
| Setting | Value |
|---|---|
| Protocol | Modbus RTU over RS-485 |
| Adapter | USB RS-485 (CH340, 1a86) at `/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0` |
| Baud rate | **57600** |
| Framing | **8 data bits, no parity, 2 stop bits (8N2)** |
| Slave / unit address | **50** |
| Read/write timeout | 1000 ms |
| Function codes | 0x03 Read Holding Registers, 0x06 Write Single Register, 0x10 Write Multiple Registers |
| Byte order | Big-endian. 32-bit values span 2 registers, **high word first** |

Rules:
- Read each value on its own. **Never batch a read across gaps in the register map**: undefined addresses make the charger time out.
- Serialize all bus access with one lock (one request at a time).
- The USB adapter loses about 7% of responses (timeouts). Retry once after 300 ms. On any failure, close and reopen the port on the next attempt.

## 2. Registers used
| Addr | Name | Type | Access | Notes |
|---|---|---|---|---|
| 0x0100 | EVSE status | uint16 | R | 0 NotInit, 1 Idle (no car), 2 Connected, 3 Checking, 4 Ready, 5 Charging, 6 Error, 7 Service. "Plugged in" = 2..5 |
| 0x0101 | Authorization status | uint16 | R | 0 Not required, 1 Authorized, 2 Not authorized. **When the value is 2, the charger ignores release and current limit** |
| 0x0302 | Charging current limit | float32 (2 regs) | R/W | Amps. Write with FC 0x10, 2 registers. **At most one change per 300 s (protects the car)** |
| 0x0512 | Total active power | float32 | R | W |
| 0x0B02 | Session energy | float32 | R | kWh |
| 0x0B04 | Session duration | 2 regs | R | seconds. The app reads it as **uint32** |
| 0x0D00 | Heartbeat / watchdog | uint16 | W | Write **0x55AA** at least every 10 s, or the charger falls back to its failsafe |
| 0x0D05 | Charging release | uint16 | R/W | 1 = charging allowed, 0 = stopped (start/stop switch) |

Other writable registers (per the spec, not used by the app): 0x0D03 solar mode, 0x0D04 phases, 0x0D06 Lock EVSE, 0x0D19 restart.
**You cannot authorize RFID over Modbus.** 0x0101 and 0x0312 ("authorization enabled") are read-only. You either scan the card, or turn authorization off in the charger config and let 0x0D05 gate charging.

## 3. Control loop: order of operations (every 10 s)
1. **Heartbeat:** FC06 write `0x55AA` → `0x0D00`. If it fails, wait 300 ms and retry once.
2. **Read snapshot** (separate reads, in this order): 0x0100 (1 reg), 0x0101 (1), 0x0302 (2), 0x0512 (2), 0x0B02 (2), 0x0B04 (2), 0x0D05 (1).
   If it fails, wait 300 ms and retry once. If the retry fails too, write nothing this tick and show the previous snapshot once (only if it is under 30 s old, never twice in a row).
3. **Decide** the target amps and release from the mode. Check the snapshot first:
   - Car not plugged in (status not 2..5) → release = 0.
   - Auth status = 2 → tell the user to scan RFID. Writes have no effect.
4. **Apply** in this order:
   1. **Release (0x0D05):** write only when the value changes, at most once per 300 s (stops the contactor chattering). A manual mode change resets this throttle so it acts immediately.
   2. **Current (0x0302):** write only when the target is ≥ 0.5 A and differs from the last written value by more than 0.25 A. **Hard 300 s guard, never bypassed, not even by a mode change.** Never write 0 A to stop: stop with release = 0. A 0 A write would start the 300 s guard and delay the next real setpoint.

Current limits: min 6 A, max 16 A, 3 phases. Amps = watts / (phases × voltage), with the voltage averaged from the P1 phase voltages (fallback 230 V).

## 4. Writing the float32 current
```
bytes = IEEE754 float32 big-endian of amps     // 16.0 → 41 80 00 00
FC 0x10, slave 50, start 0x0302, qty 2, regs = [0x4180, 0x0000]
```
Read it back the same way: reg[0] is the high word, reg[1] the low word, then decode big-endian.

## 5. Solar surplus input (P1 meter over MQTT)
- Broker `localhost:1883`. Field names follow DSMR, values in kW (strings or numbers).
- `dsmr/electricity-net-flow` is the **authoritative** source for `electricity_currently_delivered` / `electricity_currently_returned`. Raw `dsmr/json` totals are unreliable: with unequal phases or a home battery they show delivered and returned at the same time. `dsmr/json` is only used for `phase_voltage_l1..l3`. If the net-flow data goes stale, treat it as "no P1 data" and don't fall back to raw.
- Surplus available to the charger: `solarW = (returned − delivered) × 1000 + chargerPowerW` (from 0x0512), smoothed over the last 3 ticks (30 s).

## 6. Modes (current app)
- **Eco:** full power (16 A, release 1) during the N cheapest hours (default 6) of a rolling 16 h window that crosses midnight. Prices are dynamic hourly (Frank Energie GraphQL, EnergyZero as fallback).
- **Solar Only:** amps = solarW / (3 × V). If that is ≥ 6 A, charge at min(amps, 16). Otherwise release = 0.
- **Solar+:** clamp(solarW / (3 × V), 6, 16) with release always on.
- **Boost:** 16 A now. Goes back to the previous mode when the car is unplugged.
- **Paused:** release = 0.
- Optional: when the all-in price is negative, charge at full power (in Eco, Solar, Solar+).

## 7. Deployment
Docker Compose. The backend runs with `network_mode: host` (for MQTT on localhost), the serial device is passed through with `devices:`, and data lives in the `/data` volume. `SIMULATION=true` env runs without hardware.
