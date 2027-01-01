"""Whole situations in fast-forward against the simulated charger, car and P1 meter."""
from datetime import timedelta

from conftest import hourly, local

EVENING = local(2026, 12, 27, 18)
MORNING = local(2026, 12, 28, 7)
# 18:00-01:00 expensive, 01:00-05:00 cheap, 05:00-07:00 medium, then a normal day
NIGHT_PRICES = [0.30] * 7 + [0.10, 0.11, 0.12, 0.13] + [0.25, 0.25] + [0.30] * 24


def night(rig, soc=30.0):
    r = rig(EVENING)
    r.prices.set_slots(hourly(EVENING, NIGHT_PRICES))
    r.run(seconds=30)
    r.plug_in(soc)
    return r


def gaps_ok(writes, minimum=300) -> bool:
    times = [w[0] for w in writes]
    return all((b - a).total_seconds() >= minimum for a, b in zip(times, times[1:]))


def test_night_charge_in_cheap_hours_ready_by_seven(rig):
    r = night(rig)
    state = r.run(until=local(2026, 12, 28, 0, 59))
    assert r.world.energy_kwh == 0 and state["code"] == "waiting"
    state = r.run(until=MORNING)
    assert r.world.soc >= 79.5
    assert state["code"] == "target_reached" and state["charger"]["release"] == 0
    # Charged only inside the cheap window.
    on = [w for w in r.writes("release") if w[2] == 1]
    off = [w for w in r.writes("release") if w[2] == 0]
    assert local(2026, 12, 28, 1) <= on[0][0] < local(2026, 12, 28, 1, 1)
    assert off[-1][0] <= local(2026, 12, 28, 5)
    assert gaps_ok(r.writes("release")) and gaps_ok(r.writes("current"))
    assert r.world.heartbeats >= 13 * 360  # one per tick, all night
    # The session is logged with its cost at the slot prices.
    session = r.recorder.list()[0]
    assert abs(session["kwh"] - r.world.energy_kwh) < 0.05
    assert 0.10 * session["kwh"] < session["cost"] < 0.13 * session["kwh"]
    assert session["unpriced_kwh"] == 0
    assert round(session["soc_start"]) == 30
    assert session["solar_kwh"] == 0  # a winter night: all from the grid
    codes = [d["code"] for d in r.recorder.detail(session["id"])["decisions"]]
    assert "waiting" in codes and "cheap_slot" in codes and "target_reached" in codes


def test_rfid_not_scanned_writes_nothing(rig):
    r = rig(local(2026, 12, 28, 2))
    r.prices.set_slots(hourly(local(2026, 12, 28, 0), [0.10] * 24))
    r.world.current = 10.0
    r.run(seconds=30)
    r.plug_in(30, scan=False)
    state = r.run(seconds=1200)
    assert state["code"] == "rfid" and "RFID" in state["message"]
    assert r.world.writes == [] and r.world.energy_kwh == 0
    r.world.scan_card()
    r.run(seconds=60)
    assert r.world.release == 1 and r.world.power_w > 0


def test_car_stops_by_itself(rig):
    r = night(rig, soc=55)
    r.world.car_limit = 60.0
    r.run(until=MORNING)
    assert 59.5 < r.world.soc < 61
    assert r.controller.public["code"] == "stopped_by_car" and r.world.release == 0
    r.world.set_plugged(False)
    r.run(seconds=20)
    assert r.recorder.list()[0]["end_reason"] == "stopped_by_car"


def test_modbus_timeouts_do_not_break_the_night(rig):
    r = night(rig)
    r.world.fail_rate = 0.07
    r.run(until=MORNING)
    assert r.world.soc >= 79.5
    assert gaps_ok(r.writes("release")) and gaps_ok(r.writes("current"))


def test_charger_offline_writes_nothing_and_recovers(rig):
    r = night(rig)
    r.run(until=local(2026, 12, 28, 1, 30))
    r.world.offline = True
    before = len(r.world.writes)
    first = r.tick()
    assert first["online"] and first["charger"] is not None  # previous snapshot shown once
    state = r.run(seconds=600)
    assert not state["online"] and state["code"] == "offline"
    assert len(r.world.writes) == before
    r.world.offline = False
    state = r.run(until=MORNING)
    assert state["online"] and r.world.soc >= 79.5


def test_restart_mid_session_resumes(rig):
    r = night(rig)
    r.run(until=local(2026, 12, 28, 2))
    session_id, kwh_before = r.recorder.current["id"], r.recorder.current["kwh"]
    writes_before = len(r.writes("current"))
    assert kwh_before > 5
    r.boot()  # the app restarts
    r.run(seconds=60)
    assert r.recorder.current["id"] == session_id
    assert r.recorder.current["kwh"] >= kwh_before
    assert len(r.writes("current")) == writes_before  # guard times survived the restart
    r.run(until=MORNING)
    assert r.world.soc >= 79.5
    assert len(r.recorder.list()) == 1
    assert abs(r.recorder.list()[0]["kwh"] - r.world.energy_kwh) < 0.05


def test_late_plug_in_charges_at_once(rig):
    r = rig(local(2026, 12, 28, 5, 30))
    r.prices.set_slots(hourly(local(2026, 12, 28, 0), [0.10] * 5 + [0.50, 0.60] + [0.30] * 17))
    r.run(seconds=30)
    r.plug_in(30)
    state = r.run(seconds=60)
    assert state["code"] == "latest_start" and state["plan"]["will_miss"]
    assert r.world.release == 1 and r.world.power_w > 10000
    r.run(until=MORNING)
    assert 50 < r.world.soc < 60  # about 1.5 h at 11 kW


def test_boost_ignores_target_and_reverts_on_unplug(rig):
    r = night(rig, soc=78)
    r.world.car_limit = 90.0
    r.controller.set_mode("boost")
    r.run(seconds=3 * 3600)
    assert 89.5 < r.world.soc < 91
    assert r.controller.public["code"] == "boost_done"
    r.world.set_plugged(False)
    state = r.run(seconds=30)
    assert state["mode"] == "smart" and r.world.release == 0


def test_mode_change_acts_at_once_but_current_guard_holds(rig):
    r = night(rig)
    r.world.current = 8.0
    r.run(seconds=120)
    r.controller.set_mode("boost")
    r.run(seconds=20)
    assert r.world.release == 1 and r.world.current == 16.0  # first current write is allowed
    r.controller.set_mode("pause")
    r.run(seconds=20)
    r.controller.set_mode("boost")
    r.run(seconds=20)
    assert [w[2] for w in r.writes("release")] == [1, 0, 1]  # each manual change acted at once
    assert len(r.writes("current")) == 1


def test_surplus_charging_follows_the_sun(rig):
    noon = local(2026, 6, 27, 12)
    r = rig(noon)
    r.prices.set_slots(hourly(noon, [0.30] * 13 + [0.05] * 6))  # cheap only from 01:00
    r.world.house_net_w = -5000.0  # exporting 5 kW
    r.run(seconds=30)
    r.plug_in(50)
    state = r.run(seconds=120)
    assert state["code"] == "surplus" and r.world.release == 1
    assert abs(r.world.current - 5000 / (3 * 230)) < 0.15
    assert abs(r.world.power_w - 5000) < 150  # export is absorbed
    # Export fully absorbed: the charge is (almost) all solar, at the hourly price all the same.
    session = r.recorder.current_summary()
    assert session["solar_kwh"] / session["kwh"] > 0.9 and session["cost"] > 0
    # More sun: the current follows, but not faster than once per 300 s.
    r.world.house_net_w = -9000.0
    r.run(seconds=400)
    assert abs(r.world.current - 9000 / (3 * 230)) < 0.15
    assert gaps_ok(r.writes("current"))
    # A cloud: below 60% of the minimum, charging stops with release, never with 0 A.
    r.world.house_net_w = -1000.0
    r.run(seconds=400)
    assert r.world.release == 0 and r.controller.public["code"] == "waiting"
    assert all(w[2] >= 6 for w in r.writes("current"))


def test_stale_p1_means_no_surplus(rig):
    noon = local(2026, 6, 27, 12)
    r = rig(noon)
    r.prices.set_slots(hourly(noon, [0.30] * 13 + [0.05] * 6))
    r.world.house_net_w = -5000.0
    r.world.p1_stale = True
    r.run(seconds=30)
    r.plug_in(50)
    state = r.run(seconds=600)
    assert state["code"] == "waiting" and not state["p1"]["ok"] and r.world.energy_kwh == 0


def test_kia_failure_assumes_low_soc_and_still_charges(rig):
    r = rig(EVENING)
    r.prices.set_slots(hourly(EVENING, NIGHT_PRICES))
    r.world.kia_fail = True
    r.run(seconds=30)
    r.plug_in(60)
    state = r.run(seconds=60)
    assert state["car"]["source"] == "assumed" and state["car"]["soc"] == 20
    assert state["car"]["range"] is None  # no range shown for an unknown battery level
    assert state["plan"]["minutes_needed"] > 220  # plans for 20% -> 80%
    r.world.kia_fail = False  # the next poll corrects the estimate
    state = r.run(seconds=1900)
    assert state["car"]["source"] == "kia" and state["car"]["soc"] == 60
    assert state["car"]["range"] == 276 and state["car"]["range_unit"] == "km"  # 60% x 4.6 km


def test_manual_soc_entry(rig):
    r = night(rig, soc=30)
    r.world.kia_fail = True
    r.run(seconds=60)
    r.tracker.set_manual(70, r.clock.now)
    state = r.run(seconds=20)
    assert state["car"]["source"] == "manual" and state["car"]["soc"] == 70
    assert 35 < state["plan"]["minutes_needed"] < 45


def test_charger_error_stops_and_recovers(rig):
    r = night(rig)
    r.run(until=local(2026, 12, 28, 1, 30))
    assert r.world.power_w > 0
    r.world.fault = True
    state = r.run(seconds=400)
    assert state["code"] == "charger_error" and r.world.release == 0
    r.world.fault = False
    r.run(until=MORNING)
    assert r.world.soc >= 79.5


def test_short_plug_without_energy_is_not_logged(rig):
    r = night(rig)
    r.run(seconds=120)
    r.world.set_plugged(False)
    r.run(seconds=30)
    assert r.recorder.list() == []


def test_target_follows_the_cars_charge_limit(rig):
    r = rig(EVENING)
    r.prices.set_slots(hourly(EVENING, NIGHT_PRICES))
    r.world.report_limit, r.world.car_limit = True, 70.0
    r.run(seconds=30)
    assert r.controller.public["target"] == {"value": 70.0, "source": "car"}  # read at startup
    r.plug_in(30)
    state = r.run(seconds=60)
    assert state["target"] == {"value": 70.0, "source": "car"}
    assert abs(state["plan"]["energy_needed_kwh"] - 0.40 * 64 * 1.1) < 0.3
    r.run(until=MORNING)
    assert 69.5 <= r.world.soc <= 70.5 and r.world.release == 0
    # Kia Connect stops reporting: the last value is kept for 24 hours, then the setting applies.
    r.world.kia_fail = True
    assert r.run(seconds=3600)["target"]["source"] == "car"
    assert r.run(seconds=25 * 3600)["target"] == {"value": 80.0, "source": "setting"}


def test_solar_share_with_partial_surplus(rig):
    noon = local(2026, 6, 27, 12)
    r = rig(noon)
    r.prices.set_slots(hourly(noon, [0.30] * 13 + [0.05] * 6))
    r.world.house_net_w = -3105.0  # 75% of the 4140 W minimum: the grid tops up the rest
    r.run(seconds=30)
    r.plug_in(50)
    r.run(seconds=1800)
    session = r.recorder.current_summary()
    assert session["kwh"] > 1.5
    assert abs(session["solar_kwh"] / session["kwh"] - 0.75) < 0.03


def test_car_is_polled_every_two_hours_while_unplugged(rig):
    r = rig(EVENING)
    r.world.soc = 70
    state = r.run(seconds=60)
    assert state["car"]["soc"] == 70  # read at startup
    r.world.soc = 55  # the car is driven
    assert r.run(seconds=110 * 60)["car"]["soc"] == 70  # not yet polled again
    assert r.run(seconds=15 * 60)["car"]["soc"] == 55  # polled after two hours


def test_green_mode_charges_on_full_solar_surplus_only(rig):
    noon = local(2026, 6, 27, 12)
    r = rig(noon)
    r.prices.set_slots(hourly(noon, [0.30] * 13 + [0.01] * 6))
    r.controller.set_mode("green")
    r.settings.update(surplus_share=1.0)  # the slider at 100%: only with the full 4.14 kW minimum
    r.world.house_net_w = -3500.0
    r.run(seconds=30)
    r.plug_in(50)
    state = r.run(seconds=600)
    assert state["code"] == "green_waiting" and r.world.energy_kwh == 0 and state["plan"]["slots"] == []
    r.world.house_net_w = -6000.0
    state = r.run(seconds=600)
    assert state["code"] == "green" and abs(r.world.power_w - 6000) < 150
    session = r.recorder.current_summary()
    assert session["solar_kwh"] / session["kwh"] > 0.97  # nothing from the grid
    r.world.house_net_w = -3500.0
    assert r.run(seconds=600)["code"] == "green_waiting" and r.world.release == 0
    # No deadline in Green: the cheap night hours and the 07:00 deadline are ignored.
    r.world.house_net_w = 300.0
    r.run(until=local(2026, 6, 28, 7))
    assert r.world.release == 0 and r.world.soc < 60
    assert r.controller.public["mode"] == "green" and not r.controller.public["plan"]["will_miss"]
    r.world.p1_stale = True
    assert r.run(seconds=60)["code"] == "green_no_p1"
    # The Solar surplus slider applies to Green as well: at 60% a 3.5 kW surplus is enough.
    r.world.p1_stale = False
    r.world.house_net_w = -3500.0
    r.settings.update(surplus_share=0.6)
    assert r.run(seconds=600)["code"] == "green" and r.world.current == 6.0


def test_message_is_honest_while_the_guard_delays_a_start(rig):
    r = night(rig)
    r.controller.set_mode("boost")
    r.run(seconds=20)
    r.controller.set_mode("pause")
    r.run(seconds=20)
    r.controller.last_release_write = r.clock.now  # as if the stop was not a manual change
    r.settings.update(mode="boost")
    state = r.run(seconds=30)
    assert r.world.release == 0 and state["code"] == "boost_pending"
    assert state["message"].startswith("Starts charging in")
    state = r.run(seconds=300)
    assert r.world.release == 1 and state["code"] == "boost"


def test_fresh_car_reading_when_charging_stops(rig):
    r = night(rig)
    state = r.run(until=local(2026, 12, 28, 3))
    assert state["charger"]["power_w"] > 500
    assert state["car"]["estimated"]  # reading plus counted energy
    assert r.world.forced_reads == 1  # asked at plug-in, not woken again while charging
    state = r.run(until=MORNING)
    assert r.world.forced_reads == 2  # once more, after charging stopped
    assert not state["car"]["estimated"]
    assert abs(state["car"]["soc"] - r.world.soc) < 0.6
