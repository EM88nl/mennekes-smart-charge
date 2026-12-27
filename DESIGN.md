# Mennekes SmartCharge: design

Date: 2026-12-27. Status: design approved, implementation not started.

Hardware and Modbus details are in [AMTRON-MODBUS.md](AMTRON-MODBUS.md). That document is
the authority for registers, serial settings and bus rules; this design does not repeat them.

## 1. Understanding summary

- **What:** a new charger controller that replaces the running app in `/home/erik/mennekes`
  (containers `mennekes-backend-1`, `mennekes-frontend-1`). A server part on this machine
  talks Modbus RTU to the Mennekes AMTRON Compact around the clock; an installable web app
  on the phone is the remote control.
- **Why:** charge a Kia Niro EV (64 kWh) as cheaply as possible on dynamic prices
  (Zonneplan), guarantee it reaches the target (default 80%) by 07:00, and limit solar
  export to the grid while the car is plugged in.
- **Modes:** Smart, Boost, Pause.
- **Car SOC:** unofficial Kia Connect API, with an estimate and manual entry as fallback.
- **Logging:** every session with energy, cost, SOC and the reasons for each decision.
- **Access:** local network only, PIN login.
- **Not included:** separate solar modes, Home Assistant integration, native Android app,
  notifications, exposure to the internet, controlling the car (SOC is read only),
  migrating the old app's session history, 1-phase switching.

## 2. Assumptions

- The Modbus rules in the spec stay unchanged: heartbeat every 10 s, separate reads, one
  retry after 300 ms, 300 s guard on current changes, stop via release and never via 0 A.
- The car has an 11 kW onboard charger (16 A, 3 phases), confirmed by the user. The
  planner starts from 11 kW and refines it with the power actually measured during
  sessions (register 0x0512), since the real figure depends on grid voltage and the car.
- Charging loss: 10%, adjustable.
- Target (80%) and deadline (07:00) are defaults, adjustable in the app.
- Zonneplan has no public price API. Prices are public EPEX day-ahead plus a configured
  formula. Zonneplan's current markup and slot length (hourly or quarter-hourly) are to be
  verified during the build.
- Surplus charging is not held back by the export price.
- RFID authorization is enabled on the charger. A card must be scanned before each session;
  the app can only remind the user.
- The car's own AC charge limit is set by the user in the car and must be at or above the
  app's target, otherwise Smart can never reach the target. Boost charges up to that car
  limit, so a car limit of 100% means Boost charges to 100%.
- Time zone: Europe/Amsterdam.

## 3. Architecture

One Docker Compose service, `charger`: host networking (MQTT on `localhost:1883`), the
RS-485 adapter passed through with `devices:`, data in a `/data` volume. Port 3001 during
development so it can run in simulation next to the old app.

One Python process (FastAPI, asyncio):

| Part | Job |
|---|---|
| Modbus driver | The only code that touches the serial port. One lock, separate reads, one retry, reopen the port after a failure. Has a simulated twin for tests and `SIMULATION=true`. |
| Control loop | Ticks every 10 s: heartbeat, read snapshot, ask the planner, apply release and current under the 300 s guards. |
| Planner | Pure logic, no I/O. Input: SOC, target, deadline, prices, surplus, mode. Output: release on/off, amps, planned slots, reason. |
| Price provider | Pluggable interface returning (start, end, all-in price per kWh) slots. |
| P1 client | MQTT subscriber for net flow and phase voltages, with stale detection. |
| Car client | Kia Connect SOC with estimate and manual fallback. |
| Session recorder | Detects plug-in and unplug, logs energy per price slot into SQLite. |
| API and web app | REST, WebSocket for live updates, PIN login, serves the built React app. |

The heartbeat and control loop do not depend on prices, MQTT or Kia Connect. If any of
those fail, the loop keeps running and the planner falls back to safe behaviour.

## 4. Planner and modes

### Smart (recalculated every tick)

1. Energy needed = (target − SOC) × 64 kWh, plus charging loss.
2. Time needed = energy needed ÷ measured charge power.
3. Deadline = the next 07:00. Plugging in after 07:00 targets the next morning.
4. Pick the cheapest price slots between now and the deadline that add up to the time
   needed plus a margin (default 15 min). In those slots: release on, 16 A.
5. Outside those slots, if the car is below target and the solar surplus is at least a
   configured share (default 60%) of the 3-phase minimum (6 A, about 4.1 kW): charge with
   the current following the surplus, clamped to 6..16 A. The rest comes from the grid.
6. Stop when SOC reaches the target (release off).

Surplus available to the charger = (returned − delivered) × 1000 + charger power, smoothed
over 3 ticks, as in the spec. Amps = watts ÷ (3 × average phase voltage, fallback 230 V).

### Rules that override price

- **Latest start:** if time left until the deadline ≤ time needed + margin, charge now.
- **Tomorrow's prices not published yet:** plan with the known slots, replan when the
  rest arrives. Latest start covers the gap.
- **No prices at all:** charge back to back in the last hours before the deadline.
- **SOC unknown:** assume a low SOC (default 20%). The car's own limit decides the stop.

### Boost

Release on, 16 A immediately, until the car stops by itself at its own charge limit. The
app's target is ignored in Boost. Returns to Smart on unplug.

### Pause

Release off. Heartbeat keeps running.

## 5. Conditions during a session

A session starts when EVSE status goes from Idle to plugged in (2..5) and ends when it
returns to Idle. After an app restart the open session is resumed from the database and the
charger's session energy counter (0x0B02).

| Condition | Detection | Behaviour |
|---|---|---|
| RFID not scanned | Auth status = 2 | Show "scan your card". Write nothing. Keep planning so charging starts on scan. |
| Car stops by itself | Release on, status not Charging, power near 0 for several minutes | Mark "stopped by car". Plan no more slots unless SOC later shows it is below target. |
| Car draws less than set | Measured power well below setpoint | Use measured power for time needed; the plan adds slots. |
| Charger error or service | Status 6 or 7 | Release off, warning in the app, resume when the status recovers. |
| Unplugged mid-charge | Status returns to Idle | Close the session, release off, Boost reverts to Smart. |
| Will miss the deadline | Time needed > time left | Charge continuously, show expected SOC at the deadline. |
| Modbus read fails twice | Driver error | No writes that tick. Show the previous snapshot once if under 30 s old. After repeated failures show "charger offline" and keep retrying. |
| P1 data stale | No net-flow message within the stale window | Treat as no surplus. Price planning continues. No fallback to raw `dsmr/json` totals. |
| Kia Connect fails | Client error | Estimate SOC from last known value plus delivered energy, marked as estimate. |

Guards: current changes at most once per 300 s, never bypassed. Release changes at most
once per 300 s, reset only by a manual mode change.

Slots and the deadline use local time, including the summer and winter time switch.

## 6. Prices

- Provider interface: return a list of (start, end, all-in price per kWh). The planner and
  the cost log work with any slot length.
- First provider: public EPEX day-ahead for the Netherlands (EnergyZero, plus a second
  public source as backup), converted with a configured formula:
  `(EPEX + markup + energy tax) × VAT`.
- Fetch on startup, then hourly. From 13:00, retry until tomorrow's prices are in.
- Prices are cached in the database.

## 7. Car SOC

- Kia Connect, server-cached value only (never wakes the car): on plug-in, every 30 min
  while plugged in, once after unplug.
- Between polls the SOC is estimated from delivered energy; each real reading corrects it.
- Manual SOC entry in the app overrides until the next real reading.
- Kia login and PIN are entered in the app's settings and stored in `/data`.

## 8. Data (SQLite in `/data`)

- **sessions:** start, end, kWh, total cost, average price, SOC at start and end, modes
  used, how it ended (target reached, stopped by car, unplugged, error).
- **session_slots:** kWh and cost per price slot. Session cost = sum of energy × that
  slot's import price. There is no solar/grid split: P1 data steers charging only.
- **power_samples:** one per minute, for the session graph.
- **decisions:** why charging started or stopped ("cheap slot", "surplus", "latest start").
- **prices:** cached slots.

## 9. Configuration

- `/data/config.yaml` for rarely changed values: price provider and formula, battery size,
  charging loss, MQTT topics, serial settings.
- Settings screen for the rest: target %, deadline, surplus threshold, Kia credentials,
  app PIN.

## 10. Web app

React, installable (PWA), built for a phone screen. Live updates over WebSocket, with an
offline indicator.

- **Home:** charger status, live power, SOC now and target, one sentence on what is
  happening and why, mode buttons (Smart, Boost, Pause).
- **Plan:** price chart until the deadline with planned slots highlighted, expected SOC at
  the deadline, expected cost, quick controls for tonight's target and deadline, manual SOC.
- **History:** sessions with kWh and cost, totals per day, month and year, per-session
  power graph and decision log.
- **Settings.**

## 11. Security

- PIN stored as a salted hash. Login gives a long-lived session cookie per device.
- Wrong PIN attempts are rate-limited.
- Local network only.

## 12. Testing

- Unit tests: planner (slot picking, latest start, missing prices, unknown SOC, time
  change), guards, float32 and uint32 encoding.
- Scenario tests against the simulated charger and car, running a night in fast-forward:
  RFID waiting, car stops by itself, Modbus timeouts, stale P1 data, restart mid-session.

## 13. Rollout

1. Build and run the new app with `SIMULATION=true` on port 3001 next to the old app.
2. Switchover at an approved moment with no charging in progress: stop the old containers,
   start the new app on the real serial port. The charger misses heartbeats for under a minute.
3. First real session supervised: check status reads, one release change and one current
   change against the charger.
4. The old app stays on disk, stopped, so going back is one command.

## 14. Risks

- **Kia Connect is unofficial** and can break or rate-limit. Mitigated by the estimate and
  manual fallback; the 07:00 guarantee never depends on it.
- **Zonneplan formula drift:** logged costs differ from the bill if the markup or tax
  changes. Mitigated by keeping the formula in config.
- **Rewritten Modbus layer:** the old, proven driver is not reused. Mitigated by the
  simulator tests and the supervised first session.
- **Partial grid top-up** during surplus charging buys some grid energy at daytime prices.
  The threshold is adjustable.

## 15. Decision log

| # | Decision | Alternatives considered | Why |
|---|---|---|---|
| 1 | Replace the old app with a fresh build; old code is reference only | Extend the old app; ignore the old code entirely | User's choice. Clean design for the new requirements, old app keeps running until switchover. |
| 2 | Installable web app (PWA) | Native Android app; both | No APK to build or sideload; works on any device. |
| 3 | SOC from Kia Connect with estimate and manual fallback | Manual or estimate only; via Home Assistant | Real SOC makes the plan accurate; the fallback keeps it working when the API fails. |
| 4 | EPEX day-ahead plus configurable Zonneplan formula, pluggable provider | Frank Energie all-in prices; a supplier API | User is with Zonneplan, which has no public price API, and wants the supplier easy to change. |
| 5 | No separate solar mode; P1 data is used inside Smart to limit export | Separate Solar mode; no P1 at all | User first chose no solar, then asked to use P1 data to limit grid export. |
| 6 | Absorb surplus up to the normal target | Allow surplus past the target; only when the export price is low | User's choice. |
| 7 | Start surplus charging at a share of the 4.1 kW minimum (default 60%), grid tops up | Strict solar only; 1-phase switching via 0x0D04 | More solar into the car without using an untested register. |
| 8 | All energy costed at the slot's import price, no solar/grid split | House-first split; solar at missed export value | User's choice: the P1 meter sees the whole house, so a split is an attribution guess. |
| 9 | Local network only, PIN login | No login; safe for internet exposure | User's choice. |
| 10 | RFID stays enabled; app reminds the user to scan | Disable authorization in the charger | Current charger setup, confirmed by the user. |
| 11 | No notifications | Web push; via Home Assistant | User's choice, for now. |
| 12 | One Python service plus React web app, SQLite | Keep ASP.NET with a Python sidecar; build inside Home Assistant | The maintained Kia Connect library is Python; one language and one container. |
| 13 | Boost runs until the car stops at its own charge limit | Boost stops at the app's target | User's choice. |

## 16. Changes made during the build

- **Quarter-hour prices.** Zonneplan has billed per quarter-hour since 1 August 2026, so the
  first price source is energy-charts.info (EPEX day-ahead NL, quarter-hourly), with
  EnergyZero (hourly) as backup. Formula defaults: markup 0.01653 EUR/kWh ex VAT (0.02 incl.),
  energy tax 0.09157 (2026) and 0.0880 (2027) ex VAT, VAT 21%.
- **Prices not published yet** are estimated from the same time one day earlier instead of
  being ignored, so a morning plug-in does not buy expensive daytime hours while the night
  is still unknown. Estimates are marked in the chart.
- **Short gaps.** The planner charges through a gap of at most 30 minutes between planned
  slots, unless the gap is more than 0.03 EUR/kWh dearer, to avoid a stop and restart.
- **Charger error keeps the session open.** Statuses 0, 6 and 7 do not say whether a car is
  connected, so the last known state is kept.
- **Surplus start waits for the current guard.** A surplus charge does not start at a higher
  current than the surplus allows; it waits until the current may be lowered.
- **Car stopped by itself** is retried once per hour while the known SOC is below target.
- **Data folder** is a bind mount next to docker-compose.yml (`data/`, or `data-sim/` for
  simulation) instead of a named volume.
- **Modbus driver** is a small own implementation on pyserial (FC 03, 06, 10), tested
  against a fake slave on a pseudo-terminal.
- **Target follows the car (added after go-live, user's request).** The target is the car's
  own AC charge limit as reported by Kia Connect. The app's target setting is the fallback,
  used when Kia Connect has not reported the limit in the last 24 hours. This replaces
  decision 13's assumption that the app's target is independent of the car's limit.
- **Solar share per session (added after go-live, user's request).** Logged per session as
  `solar_kwh`. Rule: the house uses the solar first, the charger gets what is left, so the
  grid part of the charger's draw is the grid import, at most the charger's own power.
  Without P1 data the energy counts as grid. Costs are unchanged: every kWh is still costed
  at the slot's import price (decision 8).
- **Charge power** shown on the Plan tab is the value measured from register 0x0512 at full
  current; 11 kW is only the starting value before the first measured charge.
