from datetime import timedelta
from zoneinfo import ZoneInfo

from app.modbus import crc16, float_to_regs, frame, regs_to_float, regs_to_uint32
from app.planner import UTC, PlanInput, Slot, build_slots, next_deadline, plan
from conftest import TZ, hourly, local


def test_crc_known_vector():
    # Read 1 register at 0x0100 from unit 50: a standard Modbus CRC check.
    assert crc16(bytes.fromhex("010300000001")) == 0x0A84
    assert frame(bytes.fromhex("010300000001")).hex() == "010300000001840a"


def test_float32_high_word_first():
    assert float_to_regs(16.0) == [0x4180, 0x0000]
    assert regs_to_float([0x4180, 0x0000]) == 16.0
    assert abs(regs_to_float(float_to_regs(7.3)) - 7.3) < 1e-5


def test_uint32_high_word_first():
    assert regs_to_uint32([0x0001, 0x0002]) == 65538


def test_next_deadline_today_or_tomorrow():
    assert next_deadline(local(2026, 12, 27, 6, 0), "07:00", TZ) == local(2026, 12, 27, 7, 0)
    assert next_deadline(local(2026, 12, 27, 7, 0), "07:00", TZ) == local(2026, 12, 28, 7, 0)
    assert next_deadline(local(2026, 12, 27, 18, 0), "07:00", TZ) == local(2026, 12, 28, 7, 0)


def test_deadline_across_time_change():
    # Clocks go forward on 2027-03-28: the night is one hour shorter.
    now = local(2027, 3, 27, 22, 0)
    deadline = next_deadline(now, "07:00", TZ)
    assert deadline == local(2027, 3, 28, 7, 0)
    assert deadline - now == timedelta(hours=8)
    # Clocks go back on 2027-10-31: the night is one hour longer.
    now = local(2027, 10, 30, 22, 0)
    assert next_deadline(now, "07:00", TZ) - now == timedelta(hours=10)


def base(now, deadline, slots, **over) -> PlanInput:
    values = dict(
        now=now, mode="smart", plugged=True, fault=False, soc=30.0, target=80.0, deadline=deadline,
        slots=build_slots(now, deadline, slots), power_w=11000.0, battery_kwh=64.0, loss=0.10,
        margin_min=15, surplus_w=None, voltage=230.0, surplus_share=0.6, min_amps=6.0, max_amps=16.0,
        phases=3, tz=ZoneInfo("Europe/Amsterdam"))
    values.update(over)
    return PlanInput(**values)


def test_energy_and_time_needed():
    now, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    d = plan(base(now, deadline, hourly(now, [0.30] * 13)))
    assert abs(d.energy_needed_kwh - 35.2) < 0.01  # 50% of 64 kWh, plus 10% loss
    assert abs(d.minutes_needed - 192) < 0.1  # 35.2 kWh at 11 kW


def test_picks_cheapest_slots_and_waits():
    now, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    prices = [0.30] * 7 + [0.10, 0.11, 0.12, 0.13] + [0.25, 0.25]  # cheap from 01:00 to 05:00
    d = plan(base(now, deadline, hourly(now, prices)))
    assert not d.release and d.code == "waiting"
    assert d.planned[0].start == local(2026, 12, 28, 1) and d.planned[-1].end == local(2026, 12, 28, 5)
    assert "01:00" in d.message
    assert d.expected_soc == 80 and not d.will_miss
    # 192 minutes, cheapest first: 60 min each at 0.10, 0.11, 0.12 and 12 min at 0.13
    assert abs(d.expected_cost - 11 * (0.10 + 0.11 + 0.12 + 0.2 * 0.13)) < 0.01


def test_charges_inside_cheap_slot():
    start, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    prices = [0.30] * 7 + [0.10, 0.11, 0.12, 0.13] + [0.25, 0.25]
    d = plan(base(local(2026, 12, 28, 2, 30), deadline, hourly(start, prices)))
    assert d.release and d.amps == 16 and d.code == "cheap_slot"


def test_latest_start_overrides_price():
    start, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    prices = [0.30] * 7 + [0.10, 0.11, 0.12, 0.13] + [0.25, 0.99]
    # 06:00 with 192 minutes needed and 60 left: charge now, the target will be missed.
    d = plan(base(local(2026, 12, 28, 6), deadline, hourly(start, prices)))
    assert d.release and d.code == "latest_start" and d.will_miss
    assert 30 < d.expected_soc < 80


def test_target_reached_and_latch():
    now, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    slots = hourly(now, [0.10] * 13)
    assert plan(base(now, deadline, slots, soc=80.0)).code == "target_reached"
    assert plan(base(now, deadline, slots, soc=79.0, target_latched=True)).code == "target_reached"
    assert plan(base(now, deadline, slots, soc=79.0)).release
    assert plan(base(now, deadline, slots, soc=77.5, target_latched=True)).release


def test_unknown_prices_use_yesterdays_profile():
    # Only prices until midnight are known; the night is estimated from last night.
    now, deadline = local(2026, 12, 27, 10), local(2026, 12, 28, 7)
    known = hourly(local(2026, 12, 27, 0), [0.10] * 6 + [0.30] * 18)  # last night was cheap
    d = plan(base(now, deadline, known))
    assert not d.release
    assert d.planned[0].start >= local(2026, 12, 28, 0) and d.planned[0].estimated


def test_no_prices_at_all_charges_last():
    now, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    d = plan(base(now, deadline, []))
    assert not d.release and d.expected_cost is None
    assert d.planned[-1].end == deadline
    planned_minutes = sum((s.end - s.start).total_seconds() / 60 for s in d.planned)
    assert 207 <= planned_minutes <= 225  # 192 needed + 15 margin, in quarter-hour slots
    assert d.planned[0].start >= deadline - timedelta(minutes=225)


def test_surplus_follows_and_needs_threshold():
    now, deadline = local(2026, 6, 27, 12), local(2026, 6, 28, 7)
    slots = hourly(now, [0.30] * 12 + [0.05] * 7)
    assert not plan(base(now, deadline, slots, surplus_w=2000)).release  # below 60% of 4140 W
    d = plan(base(now, deadline, slots, surplus_w=2600))
    assert d.release and d.amps == 6.0 and d.code == "surplus"
    d = plan(base(now, deadline, slots, surplus_w=6900))
    assert d.release and d.amps == 10.0
    assert plan(base(now, deadline, slots, surplus_w=20000)).amps == 16.0
    assert not plan(base(now, deadline, slots, surplus_w=6900, soc=80)).release  # only up to the target


def test_modes_and_conditions():
    now, deadline = local(2026, 12, 27, 18), local(2026, 12, 28, 7)
    slots = hourly(now, [0.30] * 13)
    assert plan(base(now, deadline, slots, mode="boost", soc=95)).release
    assert not plan(base(now, deadline, slots, mode="pause")).release
    assert not plan(base(now, deadline, slots, mode="boost", plugged=False)).release
    assert not plan(base(now, deadline, slots, mode="boost", fault=True)).release
    assert plan(base(now, deadline, slots, car_stopped=True, soc=30)).code == "stopped_by_car"


def test_short_gap_between_planned_slots_is_charged_through():
    now, deadline = local(2026, 12, 28, 0), local(2026, 12, 28, 7)
    quarter = lambda n, price: Slot(now + timedelta(minutes=15 * n), now + timedelta(minutes=15 * (n + 1)), price)
    # 01:00-04:30 is cheap, except one slightly dearer quarter in the middle.
    slots = [quarter(n, 0.101 if n == 10 else 0.10 if 4 <= n < 18 else 0.30) for n in range(28)]
    d = plan(base(now, deadline, slots, soc=35.0))  # 172.8 + 15 min needed: 13 of the 14 cheap quarters
    assert len(d.planned) == 1  # one block, no stop and restart around the dearer quarter
    # A real price spike in the gap is still skipped.
    slots[10] = quarter(10, 0.60)
    assert len(plan(base(now, deadline, slots, soc=35.0)).planned) == 2
