"""Planner: pure logic, no I/O. Decides release and current from the situation.

All datetimes are timezone-aware UTC. `tz` is only used to format times in messages.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo

UTC = timezone.utc
QUARTER = timedelta(minutes=15)


@dataclass
class Slot:
    start: datetime
    end: datetime
    price: float | None  # all-in EUR/kWh; None if unknown
    estimated: bool = False  # price copied from the same time one day earlier


@dataclass
class PlanInput:
    now: datetime
    mode: str  # smart | green | boost | pause
    plugged: bool
    fault: bool
    soc: float
    target: float
    deadline: datetime
    slots: list[Slot]  # covering now..deadline, see build_slots
    power_w: float
    battery_kwh: float
    loss: float
    margin_min: float
    surplus_w: float | None  # None when P1 data is stale
    voltage: float
    surplus_share: float
    min_amps: float
    max_amps: float
    phases: int
    target_latched: bool = False  # target was reached earlier in this session
    car_stopped: bool = False  # the car stopped drawing power by itself
    tz: tzinfo = UTC


@dataclass
class Decision:
    release: bool
    amps: float
    code: str
    message: str
    planned: list[Slot] = field(default_factory=list)
    energy_needed_kwh: float = 0.0
    minutes_needed: float = 0.0
    expected_soc: float = 0.0
    expected_cost: float | None = None
    will_miss: bool = False


def next_deadline(now: datetime, hhmm: str, tz: tzinfo) -> datetime:
    """The next occurrence of local time hh:mm, as UTC."""
    hour, minute = (int(part) for part in hhmm.split(":"))
    local = now.astimezone(tz)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate.astimezone(UTC) <= now:
        next_day = (local + timedelta(days=1)).date()
        candidate = datetime(next_day.year, next_day.month, next_day.day, hour, minute, tzinfo=tz)
    return candidate.astimezone(UTC)


def build_slots(now: datetime, deadline: datetime, known: list[Slot]) -> list[Slot]:
    """Cover now..deadline with slots. Gaps in the known prices are filled with
    quarter-hour slots priced like the same time one day earlier, if that is known."""
    known = sorted(known, key=lambda s: s.start)

    def price_at(t: datetime) -> float | None:
        for slot in known:
            if slot.start <= t < slot.end:
                return slot.price
        return None

    out: list[Slot] = []
    cursor = now
    for slot in known:
        if slot.end <= cursor or slot.start >= deadline:
            continue
        if slot.start > cursor:
            out.extend(_fill(cursor, min(slot.start, deadline), price_at))
        out.append(Slot(max(slot.start, cursor), min(slot.end, deadline), slot.price))
        cursor = min(slot.end, deadline)
    if cursor < deadline:
        out.extend(_fill(cursor, deadline, price_at))
    return out


def _fill(start: datetime, end: datetime, price_at) -> list[Slot]:
    out = []
    cursor = start
    while cursor < end:
        boundary = cursor.replace(minute=cursor.minute // 15 * 15, second=0, microsecond=0) + QUARTER
        stop = min(boundary, end)
        guess = price_at(cursor - timedelta(days=1))
        out.append(Slot(cursor, stop, guess, estimated=guess is not None))
        cursor = stop
    return out


def _minutes(slot: Slot) -> float:
    return (slot.end - slot.start).total_seconds() / 60


def _hhmm(t: datetime, tz: tzinfo) -> str:
    return t.astimezone(tz).strftime("%H:%M")


def plan(i: PlanInput) -> Decision:
    done = i.soc >= i.target or (i.target_latched and i.soc > i.target - 2)
    gap = 0.0 if done else i.target - i.soc
    energy_needed = gap / 100 * i.battery_kwh * (1 + i.loss)
    minutes_needed = energy_needed * 1000 / i.power_w * 60
    minutes_left = max(0.0, (i.deadline - i.now).total_seconds() / 60)

    # Pick the cheapest slots that add up to the time needed plus a margin.
    slots = [s for s in i.slots if s.end > i.now and s.start < i.deadline]
    known_prices = [s.price for s in slots if s.price is not None]
    fallback = sum(known_prices) / len(known_prices) if known_prices else 0.0

    def order(slot: Slot):
        if slot.price is None:  # unknown: assume average, prefer the latest
            return (fallback, 1, -slot.start.timestamp())
        return (slot.price, 0, slot.start.timestamp())

    need = minutes_needed + i.margin_min if minutes_needed > 0 else 0.0
    green = i.mode == "green"  # solar only: no slots are bought and there is no deadline
    if green:
        need = 0.0
    chosen: list[Slot] = []
    covered = 0.0
    for slot in sorted(slots, key=order):
        if covered >= need:
            break
        chosen.append(slot)
        covered += _minutes(slot)
    chosen = _fill_short_gaps(sorted(slots, key=lambda s: s.start), chosen)
    everything_needed = need > 0 and sum(_minutes(s) for s in slots) <= need

    # Expected cost: fill the time needed cheapest-first.
    cost, remaining = 0.0, minutes_needed
    for slot in sorted(chosen, key=order):
        used = min(_minutes(slot), remaining)
        cost += used / 60 * i.power_w / 1000 * (slot.price if slot.price is not None else fallback)
        remaining -= used
    will_miss = minutes_needed > minutes_left + 0.5 and not green
    reachable = min(minutes_needed, minutes_left) / 60 * i.power_w / 1000
    expected_soc = min(i.target, i.soc + reachable / (1 + i.loss) / i.battery_kwh * 100) if gap and not green else i.soc

    def decide(release: bool, amps: float, code: str, message: str) -> Decision:
        return Decision(
            release=release,
            amps=amps,
            code=code,
            message=message,
            planned=_merge(chosen),
            energy_needed_kwh=energy_needed,
            minutes_needed=minutes_needed,
            expected_soc=expected_soc,
            expected_cost=cost if known_prices and not green else None,
            will_miss=will_miss,
        )

    if i.fault:
        return decide(False, i.max_amps, "charger_error", "Charger reports an error")
    if not i.plugged:
        return decide(False, i.max_amps, "unplugged", "No car connected")
    if i.mode == "pause":
        return decide(False, i.max_amps, "paused", "Paused")
    if i.mode == "boost":
        if i.car_stopped:
            return decide(True, i.max_amps, "boost_done", "Boost: the car stopped charging (full or at its own limit)")
        return decide(True, i.max_amps, "boost", "Boost: charging at full power")

    if done:
        return decide(False, i.max_amps, "target_reached", f"Target reached ({i.target:.0f}%)")
    if i.car_stopped:
        return decide(False, i.max_amps, "stopped_by_car", "The car stopped charging by itself")

    current = next((s for s in chosen if s.start <= i.now < s.end), None)
    if current:
        if will_miss:
            msg = f"Charging now: {expected_soc:.0f}% expected at {_hhmm(i.deadline, i.tz)}"
            return decide(True, i.max_amps, "latest_start", msg)
        if everything_needed:
            msg = f"Charging now to be ready at {_hhmm(i.deadline, i.tz)}"
            return decide(True, i.max_amps, "latest_start", msg)
        return decide(True, i.max_amps, "cheap_slot", "Charging in a cheap slot")

    min_power = i.min_amps * i.phases * i.voltage
    if green:
        # Same surplus threshold as Smart (the Solar surplus setting); no slots, no deadline.
        if i.surplus_w is None:
            return decide(False, i.max_amps, "green_no_p1", "Green: no meter data, so no solar charging")
        if i.surplus_w >= i.surplus_share * min_power:
            amps = round(min(i.max_amps, i.surplus_w / (i.phases * i.voltage)), 1)
            return decide(True, max(i.min_amps, amps), "green", "Green: charging on solar surplus")
        return decide(False, i.max_amps, "green_waiting",
                      f"Green: waiting for {i.surplus_share * min_power / 1000:.1f} kW of solar surplus")
    if i.surplus_w is not None and i.surplus_w >= i.surplus_share * min_power:
        amps = round(min(i.max_amps, max(i.min_amps, i.surplus_w / (i.phases * i.voltage))), 1)
        return decide(True, amps, "surplus", "Charging on solar surplus")

    if chosen:
        return decide(False, i.max_amps, "waiting", f"Waiting for the cheap slot at {_hhmm(chosen[0].start, i.tz)}")
    return decide(False, i.max_amps, "waiting", "Waiting")


def _fill_short_gaps(ordered: list[Slot], chosen: list[Slot], max_gap_min: float = 30,
                     max_extra: float = 0.03) -> list[Slot]:
    """Charge through a short gap between two planned slots instead of stopping and
    restarting, unless the gap is clearly more expensive. Returns slots sorted by start."""
    picked = {id(s) for s in chosen}
    prices = [s.price for s in chosen if s.price is not None]
    ceiling = max(prices) + max_extra if prices else None
    out: list[Slot] = []
    gap: list[Slot] = []
    for slot in ordered:
        if id(slot) in picked:
            affordable = all(g.price is None or ceiling is None or g.price <= ceiling for g in gap)
            if out and gap and sum(_minutes(g) for g in gap) <= max_gap_min and affordable:
                out.extend(gap)
            gap = []
            out.append(slot)
        elif out:
            gap.append(slot)
    return out


def _merge(slots: list[Slot]) -> list[Slot]:
    """Join adjacent planned slots into blocks (price = time-weighted average)."""
    out: list[Slot] = []
    for slot in slots:
        last = out[-1] if out else None
        if last and last.end == slot.start and last.price is not None and slot.price is not None:
            total = _minutes(last) + _minutes(slot)
            price = (last.price * _minutes(last) + slot.price * _minutes(slot)) / total
            out[-1] = Slot(last.start, slot.end, price, last.estimated or slot.estimated)
        else:
            out.append(Slot(slot.start, slot.end, slot.price, slot.estimated))
    return out
