"""Exercise the coordinator against real Home Assistant states and services."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.dynamic_car_charger.config_flow import (
    OptionsFlow,
    interval_default,
    schema,
    validate,
)
from custom_components.dynamic_car_charger.const import DEFAULTS, EVENT_CAR_CONNECTED
from custom_components.dynamic_car_charger.coordinator import ChargerCoordinator, next_scheduled
from custom_components.dynamic_car_charger.forecaster import (
    CalibrationDataUnavailable,
    ForecastUnavailable,
)
from custom_components.dynamic_car_charger.planner import Slot, make_plan
from custom_components.dynamic_car_charger.price_forecast import Calibration
from custom_components.dynamic_car_charger.zones import zone


@pytest.fixture
async def rig(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    settings = dict(
        DEFAULTS,
        charger_entity="switch.charger",
        soc_entity="sensor.battery",
        price_entity="sensor.electricity_price",
        power_entity="sensor.charging_power",
        capacity_kwh=50.0,
        power_kw=10.0,
        efficiency=1.0,
    )
    entry = SimpleNamespace(
        entry_id="test",
        title="Dynamic Car Charger",
        data=settings,
        options={},
        async_on_unload=lambda f: None,
    )
    c = ChargerCoordinator(hass, entry)
    c.store = SimpleNamespace(async_save=AsyncMock(), async_delay_save=lambda *a: None)
    calls = []

    async def command(call):
        calls.append(call.service)
        hass.states.async_set("switch.charger", "on" if call.service == "turn_on" else "off")

    hass.services.async_register("switch", "turn_on", command)
    hass.services.async_register("switch", "turn_off", command)
    hass.states.async_set("switch.charger", "off")
    hass.states.async_set("sensor.battery", "20", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    now = dt_util.utcnow()
    hass.states.async_set(
        "sensor.electricity_price",
        ".1",
        {
            "unit_of_measurement": "EUR/kWh",
            "prices": [
                {
                    "start": (now - timedelta(minutes=1)).isoformat(),
                    "end": (now + timedelta(minutes=59)).isoformat(),
                    "price": 0.1,
                },
                {
                    "start": (now + timedelta(minutes=59)).isoformat(),
                    "end": (now + timedelta(minutes=119)).isoformat(),
                    "price": 0.3,
                },
            ],
        },
    )
    c.deadline = now + timedelta(minutes=90)
    c.target = 30
    yield hass, c, calls
    await hass.async_block_till_done()
    await hass.async_stop(force=True)


async def test_preview_sends_no_command(rig):
    _, c, calls = rig
    await c.async_reconcile()
    assert c.data["status"] == "preview"
    assert c.data["slots"]
    assert calls == []


async def test_enable_executes_and_disable_pauses(rig):
    _, c, calls = rig
    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    await c.async_reconcile()
    assert c.data["status"] == "charging"
    await c.async_change(enabled=False)
    assert calls == ["turn_on", "turn_off"]


async def test_target_reached_pauses(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.battery", "35", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert calls[-1] == "turn_off"
    assert not c.data["charging_requested"]


async def test_tiny_gap_to_target_does_not_make_short_slot(rig):
    hass, c, calls = rig
    c.target = 80
    hass.states.async_set("sensor.battery", "79.8", {"unit_of_measurement": "%"})

    await c.async_change(enabled=True)

    assert c.data["status"] == "target_reached"
    assert c.data["slots"] == []
    assert c.data["charging_requested"] is False
    assert calls == []


async def test_estimated_target_waits_for_measured_soc(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})

    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    assert c._active_charge_until is not None

    # The power integration estimates that enough energy has been delivered,
    # but the car itself still reports 99%. Charging must continue. (The last
    # 2% counts as twice as slow by default: 1% of 50 kWh takes 1 kWh.)
    c._credit_kwh = 1.0
    await c.async_reconcile()
    assert c.data["status"] == "awaiting_soc_confirmation"
    assert c.data["charging_requested"] is True
    assert calls == ["turn_on"]

    hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c.data["status"] == "stopping_charge"
    await c.async_reconcile()
    assert c.data["status"] == "target_reached"
    assert c.data["charging_requested"] is False
    assert calls[-1] == "turn_off"


async def test_immediate_charging_works_without_automatic_mode(rig):
    hass, c, calls = rig
    assert c.enabled is False

    await c.async_change(immediate_charging=True)
    assert calls == ["turn_on"]
    assert c.data["charging_requested"] is True

    await c.async_reconcile()
    assert c.data["status"] == "charging"
    assert c.data["plan_status"] == "immediate_charging"

    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c.immediate_charging is False
    assert c.data["status"] == "stopping_charge"
    await c.async_reconcile()
    assert c.data["status"] == "target_reached"
    assert calls[-1] == "turn_off"


async def test_charging_to_full_once_goes_back_to_the_usual_target(rig):
    hass, c, calls = rig
    c.target = 70.0
    await c.async_change(full_once=True)
    assert c.target == 100 and c.immediate_charging is True
    assert calls == ["turn_on"]
    hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c.immediate_charging is False
    assert c.target == 70
    assert c.data["target_percentage"] == 70
    # Switched off by hand before it is full: also back to the usual target.
    hass.states.async_set("sensor.battery", "50", {"unit_of_measurement": "%"})
    await c.async_change(full_once=True)
    await c.async_change(immediate_charging=False)
    assert c.target == 70
    # A target set by hand meanwhile is the new usual one.
    await c.async_change(full_once=True)
    await c.async_change(target=90.0)
    await c.async_change(immediate_charging=False)
    assert c.target == 90


async def test_charging_to_full_once_then_follows_the_weekly_schedule(rig):
    hass, c, calls = rig
    c.target = 70.0
    c.schedule_enabled = True
    c.schedule = {day: "07:30" for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    c.schedule_targets = {day: 80.0 for day in c.schedule}
    c.deadline = dt_util.utcnow() - timedelta(minutes=1)
    await c.async_change(full_once=True)
    # The ready-by time passed meanwhile: the next one is taken, the full charge goes on.
    assert c.target == 100 and c.immediate_charging is True
    assert c.deadline > dt_util.utcnow()
    hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    # Done: the schedule's target for that day, and its ready-by time.
    assert c.immediate_charging is False
    assert c.target == 80


async def test_charging_now_ends_when_the_vehicle_is_unplugged(rig):
    hass, c, calls = rig
    c.settings["connected_entity"] = "binary_sensor.plugged"
    c.enabled = True
    c.target = 70.0
    # Pressed before plugging in: it waits for the vehicle.
    hass.states.async_set("binary_sensor.plugged", "off")
    await c.async_change(full_once=True)
    await c.async_reconcile()
    assert c.immediate_charging is True
    hass.states.async_set("binary_sensor.plugged", "on")
    await c.async_reconcile()
    assert c.immediate_charging is True
    # As on 13 November: ridden off before full; back later, the plan counts again.
    hass.states.async_set("binary_sensor.plugged", "off")
    await c.async_reconcile()
    assert c.immediate_charging is False
    assert c.target == 70
    hass.states.async_set("binary_sensor.plugged", "on")
    await c.async_reconcile()
    assert c.immediate_charging is False


async def test_cheap_hours_before_the_deadline_charge_past_the_target(rig):
    hass, c, calls = rig
    c.target = 20  # the battery is at 20%: the day's target is reached
    c.cheap_after_deadline_target = 100.0
    c.cheap_price = 0.15
    await c.async_change(enabled=True)
    assert c.data["status"] == "target_reached"
    assert calls == []
    # Also before the deadline: the hour at 0.10 charges on, the one at 0.30 doesn't.
    await c.async_change(cheap_before_deadline=True)
    assert c.data["status"] in ("starting_charge", "charging")
    assert calls == ["turn_on"]
    assert [slot["price_eur_kwh"] for slot in c.data["slots"]] == [0.1]
    assert c.data["cheap_extra_target_percentage"] == 100
    # Dearer than the cheap price: nothing extra.
    await c.async_change(cheap_price=0.05)
    assert c.data["status"] in ("stopping_charge", "target_reached")
    assert calls[-1] == "turn_off"
    await c.async_reconcile()
    assert c.data["status"] == "target_reached"


async def test_charger_status_fires_connected_event(rig):
    hass, c, _ = rig
    c.settings["connected_entity"] = "sensor.charger_status"
    c.settings["connected_states"] = ["Locked, car connected"]
    received = []
    hass.bus.async_listen(EVENT_CAR_CONNECTED, received.append)

    c._changed(
        SimpleNamespace(
            data={
                "entity_id": "sensor.charger_status",
                "old_state": State("sensor.charger_status", "Locked"),
                "new_state": State("sensor.charger_status", "Locked, car connected"),
            }
        )
    )
    await hass.async_block_till_done()

    assert len(received) == 1
    assert received[0].data["status"] == "Locked, car connected"


async def test_charging_unlocks_charger_before_resume(rig):
    hass, c, calls = rig
    c.settings["lock_entity"] = "lock.charger"
    hass.states.async_set("lock.charger", "locked")
    lock_calls = []

    async def unlock(call):
        lock_calls.append(call.service)
        hass.states.async_set("lock.charger", "unlocked")

    hass.services.async_register("lock", "unlock", unlock)
    await c.async_change(enabled=True)

    assert lock_calls == ["unlock"]
    assert calls == []
    assert c.data["status"] == "unlocking_charger"

    await c.async_reconcile()
    assert calls == ["turn_on"]


async def charging_with_lock(rig):
    """Charging with a charger lock; returns the lock calls."""
    hass, c, calls = rig
    c.settings["lock_entity"] = "lock.charger"
    hass.states.async_set("lock.charger", "locked")
    lock_calls = []

    async def lock(call):
        lock_calls.append(call.service)
        hass.states.async_set("lock.charger", "locked" if call.service == "lock" else "unlocked")

    hass.services.async_register("lock", "lock", lock)
    hass.services.async_register("lock", "unlock", lock)
    await c.async_change(enabled=True)
    await c.async_reconcile()
    assert calls == ["turn_on"]
    assert lock_calls == ["unlock"]
    return lock_calls


async def test_plan_stop_locks_charger(rig):
    hass, c, calls = rig
    lock_calls = await charging_with_lock(rig)
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()

    assert calls[-1] == "turn_off"
    assert lock_calls == ["unlock", "lock"]
    assert hass.states.get("lock.charger").state == "locked"


async def test_charger_unlocked_by_hand_while_idle_stays_unlocked(rig):
    hass, c, _ = rig
    lock_calls = await charging_with_lock(rig)
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    hass.states.async_set("lock.charger", "unlocked")
    await c.async_reconcile()
    await c.async_reconcile()

    assert lock_calls == ["unlock", "lock"]
    assert hass.states.get("lock.charger").state == "unlocked"


async def test_switching_off_by_hand_leaves_the_lock_alone(rig):
    hass, c, calls = rig
    lock_calls = await charging_with_lock(rig)
    await c.async_change(enabled=False)

    assert calls[-1] == "turn_off"
    assert lock_calls == ["unlock"]
    assert hass.states.get("lock.charger").state == "unlocked"


async def test_waiting_for_the_car_does_not_lock(rig):
    hass, c, _ = rig
    lock_calls = await charging_with_lock(rig)
    hass.states.async_set("switch.charger", "unavailable")
    await c.async_reconcile()

    assert c.data["status"] == "waiting_for_car"
    assert lock_calls == ["unlock"]


async def test_failed_lock_is_retried(rig):
    hass, c, _ = rig
    lock_calls = await charging_with_lock(rig)
    attempts = []

    async def failing(call):
        attempts.append(call.service)
        raise HomeAssistantError("offline")

    hass.services.async_remove("lock", "lock")
    hass.services.async_register("lock", "lock", failing)
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert attempts == ["lock"]

    async def working(call):
        hass.states.async_set("lock.charger", "locked")

    hass.services.async_remove("lock", "lock")
    hass.services.async_register("lock", "lock", working)
    c._lock_attempt_time -= timedelta(minutes=10)
    await c.async_reconcile()
    assert hass.states.get("lock.charger").state == "locked"
    assert lock_calls == ["unlock"]


async def test_missing_soc_pauses_and_recovers(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.battery", "unavailable")
    await c.async_reconcile()
    assert calls[-1] == "turn_off"
    await c.async_reconcile()
    assert c.data["status"] == "input_error"
    hass.states.async_set("sensor.battery", "21", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert calls[-1] == "turn_on"


async def test_stale_power_is_not_integrated_or_treated_as_error(rig):
    _, c, calls = rig
    c._boot = dt_util.utcnow() + timedelta(seconds=1)
    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    assert c.data["status"] == "starting_charge"
    assert c.data["charging_power_report_old"] is True
    assert c._sample_power == 0


def quiet_plug(rig, *, charger_type="plug"):
    """Plug on, then a steady 0.13 kW reading that is never re-reported."""
    hass, c, _ = rig
    c.settings["charger_type"] = charger_type
    c._boot = dt_util.utcnow() - timedelta(hours=1)
    hass.states.async_set("switch.charger", "on")
    hass.states.async_set("sensor.charging_power", "0.13", {"unit_of_measurement": "kW"})
    return hass, c


async def test_quiet_plug_keeps_integrating_steady_power(rig):
    _, c = quiet_plug(rig)
    later = dt_util.utcnow() + timedelta(minutes=40)
    c._read(later, include_prices=False)
    c._read(later + timedelta(seconds=15), include_prices=False)
    assert not c._power_report_old
    assert c._sample_power == pytest.approx(0.13)
    assert c._interval_kwh == pytest.approx(0.13 * 15 / 3600)


async def test_quiet_reading_from_before_switch_on_is_stale(rig):
    hass, c = quiet_plug(rig)
    earlier = (dt_util.utcnow() - timedelta(minutes=2)).timestamp()
    hass.states.async_set(
        "sensor.charging_power", "0.2", {"unit_of_measurement": "kW"}, timestamp=earlier
    )
    hass.states.async_set("switch.charger", "off")
    hass.states.async_set("switch.charger", "on")  # switched on after the last report
    c._read(dt_util.utcnow() + timedelta(minutes=40), include_prices=False)
    assert c._power_report_old
    assert c._sample_power == 0


async def test_quiet_plug_reading_survives_home_assistant_restart(rig):
    _, c = quiet_plug(rig)
    c._boot = dt_util.utcnow() + timedelta(seconds=5)  # plug came up just before us
    c._read(dt_util.utcnow() + timedelta(minutes=30), include_prices=False)
    assert not c._power_report_old
    assert c._sample_power == pytest.approx(0.13)


def charging_bike(rig):
    """Offline bike at 19% on a plug that is charging it at 0.13 kW."""
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c = quiet_plug(rig)
    c.bike = BikeLifecycle()
    c.settings.update(bike_live_entity="binary_sensor.bike_live", power_kw=0.14)
    hass.states.async_set("binary_sensor.bike_live", "off")
    c._observed_soc = 19
    start = dt_util.utcnow()
    c._read(start, include_prices=False)
    return hass, c, start


def set_power(hass, kw):
    hass.states.async_set("sensor.charging_power", str(kw), {"unit_of_measurement": "kW"})


async def test_bike_charger_that_tapers_and_stops_means_full(rig):
    hass, c, start = charging_bike(rig)
    for minute, kw in ((60, 0.08), (80, 0.02), (90, 0.0)):
        set_power(hass, kw)
        _, effective, _ = c._read(start + timedelta(minutes=minute), include_prices=False)
    assert effective < 98  # idle, but not for long enough yet
    _, effective, _ = c._read(start + timedelta(minutes=101), include_prices=False)
    assert effective == 100
    assert c._observed_soc == 100


async def test_unplugged_bike_is_not_reported_full(rig):
    hass, c, start = charging_bike(rig)
    set_power(hass, 0.0)  # abrupt stop from full power: cable pulled
    c._read(start + timedelta(minutes=30), include_prices=False)
    _, effective, _ = c._read(start + timedelta(minutes=60), include_prices=False)
    assert effective < 98
    assert c._observed_soc == 19


async def test_quiet_plug_reading_expires_when_off_or_very_old(rig):
    hass, c = quiet_plug(rig)
    c._read(dt_util.utcnow() + timedelta(hours=7), include_prices=False)
    assert c._power_report_old
    hass.states.async_set("switch.charger", "off")
    c._read(dt_util.utcnow() + timedelta(minutes=40), include_prices=False)
    assert c._power_report_old


async def test_quiet_power_from_non_plug_charger_stays_stale(rig):
    _, c = quiet_plug(rig, charger_type=None)
    c._read(dt_util.utcnow() + timedelta(minutes=40), include_prices=False)
    assert c._power_report_old
    assert c._sample_power == 0


async def test_expired_deadline_stops(rig):
    _, c, calls = rig
    c.settings["deadline_grace_minutes"] = 0
    await c.async_change(enabled=True)
    await c.async_change(deadline=dt_util.utcnow() - timedelta(seconds=1))
    assert calls[-1] == "turn_off"
    assert not c.data["charging_requested"]


async def test_active_session_continues_after_deadline_within_grace(rig):
    _, c, calls = rig
    now = dt_util.utcnow()
    c.settings["deadline_grace_minutes"] = 60
    c.deadline = now + timedelta(seconds=1)

    await c.async_change(enabled=True)
    assert calls == ["turn_on"]

    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=30),
    ):
        await c.async_reconcile()
    assert c.data["status"] == "charging_overtime"
    assert c.data["deadline_extension_active"] is True
    assert c.data["charging_requested"] is True
    assert calls == ["turn_on"]

    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=61, seconds=1),
    ):
        await c.async_reconcile()
    assert c.data["status"] == "stopping_charge"
    assert c.data["charging_requested"] is False
    assert calls[-1] == "turn_off"


async def test_failed_service_retries_without_flooding(rig):
    hass, c, calls = rig
    from homeassistant.exceptions import HomeAssistantError

    async def broken(call):
        calls.append("failed")
        raise HomeAssistantError("offline")

    hass.services.async_register("switch", "turn_on", broken)
    await c.async_change(enabled=True)
    assert c.data["status"] == "control_error"
    await c.async_reconcile()
    assert calls == ["failed"]
    c._command_attempt_time -= timedelta(seconds=121)
    await c.async_reconcile()
    assert calls == ["failed", "failed"]


async def test_failed_disable_keeps_retrying(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    from homeassistant.exceptions import HomeAssistantError

    async def broken(call):
        calls.append("failed_stop")
        raise HomeAssistantError("offline")

    hass.services.async_register("switch", "turn_off", broken)
    # Power still flows, so the pause is retried until the charger accepts it.
    hass.states.async_set("sensor.charging_power", "7", {"unit_of_measurement": "kW"})
    await c.async_change(enabled=False)
    assert c._pending_stop
    c._command_attempt_time -= timedelta(seconds=121)
    await c.async_reconcile()
    assert calls[-2:] == ["failed_stop", "failed_stop"]


async def test_disable_on_an_idle_charger_keeps_watching(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    refuse_turn_off(hass, calls)
    await c.async_change(enabled=False)
    await c.async_reconcile()
    assert c.data["status"] != "control_error"
    # Still pending: if the car starts drawing power, it is paused then.
    assert c._pending_stop
    hass.states.async_set("sensor.charging_power", "7", {"unit_of_measurement": "kW"})
    c._command_attempt_time -= timedelta(seconds=121)
    await c.async_reconcile()
    assert calls.count("refused") == 2


async def test_measured_power_credits_energy_between_soc_changes(rig):
    hass, c, _ = rig
    c.enabled = True
    await c.async_reconcile()
    c._sample_time = dt_util.utcnow() - timedelta(seconds=30)
    c._sample_power = 10
    await c.async_reconcile()
    assert c._credit_kwh == pytest.approx(10 / 120, abs=0.001)
    hass.states.async_set("sensor.battery", "21", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c._credit_kwh == 0


async def _restart(hass, c, options=None):
    """Start a new coordinator for the same entry with the last saved data."""
    saved = c.store.async_save.call_args.args[0]
    entry = SimpleNamespace(
        entry_id="test",
        title="Dynamic Car Charger",
        data=c.entry.data,
        options=options or {},
        async_on_unload=lambda f: None,
    )
    restarted = ChargerCoordinator(hass, entry)
    restarted.store = SimpleNamespace(
        async_load=AsyncMock(return_value=saved),
        async_save=AsyncMock(),
        async_delay_save=lambda *a: None,
    )
    await restarted.async_start()
    await restarted.async_stop()
    return restarted


async def test_price_threshold_survives_restart(rig):
    hass, c, _ = rig
    await c.async_change_price_threshold(0.12)
    restarted = await _restart(hass, c)
    assert restarted.settings["max_price_eur_kwh"] == 0.12


async def test_changed_configured_threshold_replaces_live_threshold(rig):
    hass, c, _ = rig
    await c.async_change_price_threshold(0.12)
    restarted = await _restart(hass, c, options={"max_price_eur_kwh": 0.25})
    assert restarted.settings["max_price_eur_kwh"] == 0.25


async def test_config_schema_and_units(rig):
    hass, c, _ = rig
    assert schema(c.settings)(c.settings)["power_kw"] == 10
    assert validate(hass, c.settings) == {}
    # Cents and other currencies per kWh are accepted; other units are not.
    hass.states.async_set("sensor.electricity_price", "12", {"unit_of_measurement": "ct/kWh"})
    assert validate(hass, c.settings) == {}
    hass.states.async_set("sensor.electricity_price", "120", {"unit_of_measurement": "EUR/MWh"})
    assert validate(hass, c.settings) == {"price_entity": "price_unit"}


async def test_delayed_start_is_pending_before_it_is_an_error(rig):
    hass, c, calls = rig

    async def delayed_start(call):
        calls.append(call.service)

    hass.services.async_register("switch", "turn_on", delayed_start)
    await c.async_change(enabled=True)
    assert c.data["status"] == "starting_charge"
    assert c.data["error"] is None
    assert c.data["charging_requested"] is True

    c._command_time -= timedelta(seconds=90)
    c._command_attempt_time -= timedelta(seconds=90)
    await c.async_reconcile()
    assert c.data["status"] == "starting_charge"
    assert calls == ["turn_on"]

    hass.states.async_set("switch.charger", "on")
    await c.async_reconcile()
    assert c.data["status"] == "charging"


async def test_unconfirmed_start_becomes_error_but_keeps_retrying(rig):
    hass, c, calls = rig

    async def delayed_start(call):
        calls.append(call.service)

    hass.services.async_register("switch", "turn_on", delayed_start)
    await c.async_change(enabled=True)
    c._command_time -= timedelta(seconds=301)
    await c.async_reconcile()
    assert c.data["status"] == "control_error"
    assert c.data["error"] == "Charger did not confirm on within 5 minutes; retrying"
    assert calls == ["turn_on"]

    c._command_attempt_time -= timedelta(seconds=121)
    await c.async_reconcile()
    assert calls == ["turn_on", "turn_on"]
    assert c.data["status"] == "control_error"

    hass.states.async_set("switch.charger", "on")
    await c.async_reconcile()
    assert c.data["status"] == "charging"
    assert c.data["error"] is None


async def test_new_prices_may_interrupt_active_run(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    assert c._active_charge_until is not None

    now = dt_util.utcnow()
    hass.states.async_set(
        "sensor.electricity_price",
        ".1",
        {
            "unit_of_measurement": "EUR/kWh",
            "prices": [
                {
                    "start": (now - timedelta(minutes=1)).isoformat(),
                    "end": (now + timedelta(minutes=59)).isoformat(),
                    "price": 0.5,
                },
                {
                    "start": (now + timedelta(minutes=59)).isoformat(),
                    "end": (now + timedelta(minutes=119)).isoformat(),
                    "price": 0.1,
                },
            ],
        },
    )
    await c.async_reconcile()
    assert c.data["charging_requested"] is True
    c._replan_stop_time -= timedelta(seconds=31)
    await c.async_reconcile()
    assert c.data["charging_requested"] is False
    assert calls == ["turn_on", "turn_off"]


async def test_adjacent_price_slots_do_not_restart_charging(rig):
    hass, c, calls = rig
    before = dt_util.utcnow()
    boundary = before + timedelta(minutes=1)
    c.deadline = boundary + timedelta(hours=1)
    hass.states.async_set(
        "sensor.electricity_price",
        ".1",
        {
            "unit_of_measurement": "EUR/kWh",
            "prices": [
                {
                    "start": (boundary - timedelta(hours=1)).isoformat(),
                    "end": boundary.isoformat(),
                    "price": 0.1,
                },
                {
                    "start": boundary.isoformat(),
                    "end": (boundary + timedelta(hours=1)).isoformat(),
                    "price": 0.1,
                },
            ],
        },
    )

    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=before,
    ):
        await c.async_change(enabled=True)
    assert calls == ["turn_on"]

    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=boundary + timedelta(seconds=1),
    ):
        await c.async_reconcile()
    assert c.data["charging_requested"] is True
    assert calls == ["turn_on"]


async def test_deadline_change_may_interrupt_active_run(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    hass.states.async_set(
        "sensor.electricity_price",
        ".1",
        {
            "unit_of_measurement": "EUR/kWh",
            "prices": [
                {
                    "start": (now - timedelta(minutes=1)).isoformat(),
                    "end": (now + timedelta(minutes=59)).isoformat(),
                    "price": 0.1,
                },
                {
                    "start": (now + timedelta(minutes=59)).isoformat(),
                    "end": (now + timedelta(minutes=119)).isoformat(),
                    "price": 0.3,
                },
                {
                    "start": (now + timedelta(minutes=119)).isoformat(),
                    "end": (now + timedelta(minutes=179)).isoformat(),
                    "price": 0.05,
                },
            ],
        },
    )
    await c.async_change(enabled=True)
    assert calls == ["turn_on"]

    # Changed by hand: no settling time.
    await c.async_change(deadline=now + timedelta(minutes=179))
    assert c.data["charging_requested"] is False
    assert calls == ["turn_on", "turn_off"]


async def test_soc_confirmation_charges_at_most_30_minutes_past_estimate(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(enabled=True)
    c._credit_kwh = 1.0
    await c.async_reconcile()
    assert c.data["status"] == "awaiting_soc_confirmation"
    assert c.data["charging_requested"] is True
    assert c.data["soc_confirmation_until"] is not None

    # The car never reports 100%, for example because its own limit is lower.
    c._soc_confirmation_since -= timedelta(minutes=30)
    await c.async_reconcile()
    assert c.data["charging_requested"] is False
    assert calls[-1] == "turn_off"
    await c.async_reconcile()
    assert c.data["status"] == "awaiting_soc_confirmation"
    assert c.data["charging_requested"] is False
    assert calls == ["turn_on", "turn_off"]


async def test_old_battery_report_is_flagged_but_does_not_stop_the_plan(rig):
    _, c, calls = rig
    c.settings["soc_max_age_minutes"] = 5
    later = dt_util.utcnow() + timedelta(minutes=10)
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=later,
    ):
        await c.async_change(enabled=True)
    assert c.data["soc_report_old"] is True
    assert c.data["charging_requested"] is True
    assert calls == ["turn_on"]


async def test_separate_soc_measurement_timestamp_counts_as_fresh(rig):
    hass, c, _ = rig
    measured_at = dt_util.utcnow()
    c.settings["soc_measurement_entity"] = "sensor.battery_measurement"
    hass.states.async_set(
        "sensor.battery_measurement",
        measured_at.isoformat(),
        {"device_class": "timestamp"},
    )

    assert c._soc_reported_at() == measured_at

    later = measured_at + timedelta(minutes=10)
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=later,
    ):
        await c.async_change(enabled=True)
    assert c.data["soc_report_old"] is False


async def test_new_unchanged_soc_sample_resets_old_energy_estimate(rig):
    hass, c, _ = rig
    c.enabled = True
    c.settings["soc_measurement_entity"] = "sensor.battery_measurement"
    measured_at = dt_util.utcnow()
    hass.states.async_set(
        "sensor.battery_measurement", measured_at.isoformat(), {"device_class": "timestamp"}
    )
    c._credit_kwh = 1.0

    soc, effective, _ = c._read(measured_at)

    assert soc == 20
    assert effective == pytest.approx(20)


async def test_unconfirmed_unlock_becomes_error_but_keeps_retrying(rig):
    hass, c, calls = rig
    c.settings["lock_entity"] = "lock.charger"
    hass.states.async_set("lock.charger", "locked")
    unlock_calls = []

    async def unlock(call):
        unlock_calls.append(call.service)

    hass.services.async_register("lock", "unlock", unlock)
    await c.async_change(enabled=True)
    assert c.data["status"] == "unlocking_charger"

    c._unlock_command_time -= timedelta(seconds=301)
    c._unlock_attempt_time -= timedelta(seconds=121)
    await c.async_reconcile()
    assert unlock_calls == ["unlock", "unlock"]
    assert c.data["status"] == "control_error"

    hass.states.async_set("lock.charger", "unlocked")
    await c.async_reconcile()
    assert calls == ["turn_on"]


async def test_session_cost_accounts_measured_energy(rig):
    hass, c, _ = rig
    await c.async_change(enabled=True)
    assert c.session["active"] is True

    c._sample_time = dt_util.utcnow() - timedelta(seconds=36)
    c._sample_power = 10
    await c.async_reconcile()
    assert c.session["energy_kwh"] == pytest.approx(0.1, abs=0.001)
    assert c.session["cost_eur"] == pytest.approx(0.01, abs=0.0001)
    assert c.session["cost_complete"] is True

    hass.states.async_set("sensor.battery", "35", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c.session["active"] is False
    assert c.session["ended"] is not None
    assert c.session["energy_kwh"] == pytest.approx(0.1, abs=0.001)
    # The finished session is kept in the log, once, and saved with the rest.
    await c.async_reconcile()
    assert len(c.session_log) == 1
    logged = c.session_log[0]
    assert logged["energy_kwh"] == pytest.approx(0.1, abs=0.001)
    assert logged["cost"] == pytest.approx(0.01, abs=0.0001)
    assert logged["ended"] == c.session["ended"]
    assert c._save_data()["session_log"] == c.session_log
    assert c.sessions_response() == {"sessions": c.session_log, "running": None}


async def test_get_sessions_service_returns_the_log(rig):
    hass, c, _ = rig
    from custom_components.dynamic_car_charger import async_setup

    c.session_log = [
        {
            "started": "2026-09-25T11:00:00+00:00",
            "ended": "2026-09-26T11:26:00+00:00",
            "energy_kwh": 22.0,
            "cost": 3.9,
            "cost_complete": True,
            "currency": "EUR",
        }
    ]
    await async_setup(hass, {})
    with patch("custom_components.dynamic_car_charger._coordinator_for", return_value=c):
        answer = await hass.services.async_call(
            "dynamic_car_charger", "get_sessions", {}, blocking=True, return_response=True
        )
    assert answer["sessions"][0]["energy_kwh"] == 22.0
    assert answer["running"] is None


def test_average_price_paid_over_recent_complete_sessions(rig):
    _, c, _ = rig
    recent = (dt_util.utcnow() - timedelta(days=3)).isoformat()
    old = (dt_util.utcnow() - timedelta(days=90)).isoformat()
    c.session_log = [
        {"started": recent, "energy_kwh": 20.0, "cost": 5.0},
        {"started": recent, "energy_kwh": 10.0, "cost": 4.0},
        {"started": recent, "energy_kwh": 10.0, "cost": 0.1, "cost_complete": False},
        {"started": old, "energy_kwh": 50.0, "cost": 1.0},
    ]
    assert c.average_price_paid() == pytest.approx(0.3)
    c.session_log = []
    assert c.average_price_paid() is None


async def test_sessions_that_charged_nothing_are_not_logged(rig):
    _, c, _ = rig
    c._log_session(
        {"started": "2026-09-25T11:00:00+00:00", "ended": None, "energy_kwh": 0.0, "cost_eur": 0.0}
    )
    assert c.session_log == []


async def test_session_without_price_marks_cost_incomplete(rig):
    hass, c, _ = rig
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.electricity_price", "unavailable")
    c._sample_time = dt_util.utcnow() - timedelta(seconds=36)
    c._sample_power = 10
    await c.async_reconcile()
    assert c.session["energy_kwh"] == pytest.approx(0.1, abs=0.001)
    assert c.session["cost_complete"] is False


async def test_persistent_input_error_raises_and_clears_repair_issue(rig):
    hass, c, _ = rig
    from homeassistant.helpers import issue_registry as ir

    await ir.async_load(hass)
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.battery", "unavailable")
    await c.async_reconcile()
    await c.async_reconcile()
    assert c.data["status"] == "input_error"
    registry = ir.async_get(hass)
    assert registry.async_get_issue("dynamic_car_charger", "input_error_test") is None

    c._problem_since -= timedelta(minutes=30)
    await c.async_reconcile()
    issue = registry.async_get_issue("dynamic_car_charger", "input_error_test")
    assert issue is not None
    assert issue.translation_placeholders["error"] == "soc_entity is unavailable"

    hass.states.async_set("sensor.battery", "21", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert registry.async_get_issue("dynamic_car_charger", "input_error_test") is None


async def test_set_session_service_changes_session(rig):
    hass, c, calls = rig
    from custom_components.dynamic_car_charger import async_setup

    await async_setup(hass, {})
    with patch("custom_components.dynamic_car_charger._coordinator_for", return_value=c):
        await hass.services.async_call(
            "dynamic_car_charger",
            "set_session",
            {
                "target_percentage": 70,
                "ready_by": "2030-01-02T07:30:00+01:00",
                "automatic_charging": True,
            },
            blocking=True,
        )
    assert c.target == 70
    assert c.deadline == datetime(2030, 1, 2, 6, 30, tzinfo=UTC)
    assert c.enabled is True


async def test_set_session_service_requires_a_change(rig):
    hass, c, _ = rig
    from homeassistant.exceptions import ServiceValidationError

    from custom_components.dynamic_car_charger import async_setup

    await async_setup(hass, {})
    with (
        patch("custom_components.dynamic_car_charger._coordinator_for", return_value=c),
        pytest.raises(ServiceValidationError),
    ):
        await hass.services.async_call("dynamic_car_charger", "set_session", {}, blocking=True)


async def test_deadline_preset_keeps_local_time_across_dst_change(rig):
    _, c, _ = rig
    evening = datetime(2026, 10, 24, 20, 15, tzinfo=ZoneInfo("Europe/Amsterdam"))
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.now",
        return_value=evening,
    ):
        await c.async_set_deadline_preset(1, 7)
    # Summer time ends on 25 October: 07:00 local is 06:00 UTC.
    assert c.deadline == datetime(2026, 10, 25, 6, tzinfo=UTC)


async def test_options_flow_updates_unique_id_for_new_charger(rig):
    hass, c, _ = rig
    hass.states.async_set("switch.other_charger", "off")
    entry = SimpleNamespace(
        entry_id="test", unique_id="switch.charger", data=c.settings, options={}
    )
    config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry], async_update_entry=Mock()
    )

    class Flow(OptionsFlow):
        config_entry = entry

    flow = Flow()
    flow.hass = SimpleNamespace(states=hass.states, config_entries=config_entries)
    result = await flow.async_step_init({**c.settings, "charger_entity": "switch.other_charger"})
    assert result["type"] == "create_entry"
    config_entries.async_update_entry.assert_called_once_with(
        entry, unique_id="switch.other_charger"
    )


def test_bidding_zone_defaults_to_home_but_keeps_a_choice():
    fields = {str(key): key for key in schema({}, "be").schema}
    assert fields["bidding_zone"].default() == "be"
    fields = {str(key): key for key in schema({"bidding_zone": "fr"}, "be").schema}
    assert fields["bidding_zone"].default() == "fr"


async def test_coordinator_without_zone_setting_uses_home_country(rig):
    hass, c, _ = rig
    hass.config.country, hass.config.latitude, hass.config.longitude = "SE", 55.6, 13.0
    settings = {**c.entry.data}
    settings.pop("bidding_zone", None)
    entry = SimpleNamespace(**{**vars(c.entry), "data": settings})
    assert ChargerCoordinator(hass, entry).forecaster.zone.code == "SE4"
    entry = SimpleNamespace(**{**vars(c.entry), "data": {**settings, "bidding_zone": "nl"}})
    assert ChargerCoordinator(hass, entry).forecaster.zone.code == "NL"


def test_interval_default_accepts_stored_numbers():
    assert interval_default({"interval_minutes": 60.0}) == "60"
    assert interval_default({"interval_minutes": 15}) == "15"
    assert interval_default({}) == "60"


class FakeForecaster:
    """Stands in for PriceForecaster without network access."""

    def __init__(self, hass=None, slots=(), error=None, bidding_zone=None):
        self.zone = zone(bidding_zone)
        self.status = "ready"
        self.error = None
        self.model = None
        self.estimates = {}
        self.market_source = "energy-charts"
        self.arrivals = []
        self.trained_at = None
        self.estimated_at = None
        self.slots = list(slots)
        self.fail = error
        self.async_update = AsyncMock()

    def estimate(self, known, deadline, currency="EUR", *, calibration=None):
        return self.slots, calibration or self.calibration(known, currency)

    def calibration(self, known, currency="EUR"):
        if self.fail:
            if isinstance(self.fail, Exception):
                raise self.fail
            raise ForecastUnavailable(self.fail)
        return Calibration(1.21, 0.1327, 48)


def _forecast_rig(c, **kwargs):
    """Deadline beyond the published prices, with a cheap estimated hour."""
    now = dt_util.utcnow()
    c.deadline = now + timedelta(hours=5)
    published_end = now + timedelta(minutes=119)
    cheap = Slot(published_end, published_end + timedelta(hours=1), 0.05, True)
    c.forecaster = FakeForecaster(slots=[cheap], **kwargs)
    return cheap


async def test_forecast_waits_for_cheaper_estimated_hour(rig):
    _, c, calls = rig
    cheap = _forecast_rig(c)
    c.use_forecast = True
    await c.async_change(enabled=True)
    assert c.data["planning_method"] == "forecast"
    assert c.data["charging_requested"] is False
    assert c.data["status"] == "provisional_plan"
    assert c.data["plan_is_provisional"] is True
    assert [s["estimated"] for s in c.data["slots"]] == [True]
    assert c.data["slots"][0]["start"] == cheap.start.isoformat()
    assert calls == []


async def test_forecast_reuses_saved_tariff_and_recovers(rig):
    _, c, calls = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_change(enabled=True)
    saved = c._save_data()["forecast_calibration"].copy()
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["planning_method"] == "forecast"
    assert "previous tariff calibration" in c.data["forecast_warning"]
    assert c.data["forecast_error"] is None
    assert c._save_data()["forecast_calibration"] == saved
    assert calls == []  # An estimated cheap interval never starts charging.

    c.forecaster.fail = None
    await c.async_reconcile()
    assert c.data["planning_method"] == "forecast"
    assert c.data["forecast_warning"] is None


async def test_tariff_calibration_reuse_survives_restart(rig):
    hass, c, _ = rig
    _forecast_rig(c)
    await c.async_change(use_forecast=True)
    await c.store.async_save(c._save_data())
    saved = c._save_data()["forecast_calibration"].copy()
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    with patch(
        "custom_components.dynamic_car_charger.coordinator.shared_forecaster",
        return_value=c.forecaster,
    ):
        restarted = await _restart(hass, c)
    assert restarted._save_data()["forecast_calibration"] == saved
    assert restarted.data["planning_method"] == "forecast"
    assert restarted.data["forecast_warning"]


@pytest.mark.parametrize("age", [timedelta(hours=48), timedelta(hours=49), timedelta(minutes=-1)])
async def test_expired_or_future_tariff_calibration_falls_back(rig, age):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_reconcile()
    c._saved_forecast_calibration["validated_at"] = (dt_util.utcnow() - age).isoformat()
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["planning_method"] == "threshold"
    assert "last 48 hours" in c.data["forecast_error"]
    assert c.forecast_calibration is None
    assert c.data["forecast_warning"] is None


@pytest.mark.parametrize(
    "setting,value",
    [
        ("price_adjustment", 0.05),
        ("interval_minutes", 15),
    ],
)
async def test_changed_tariff_settings_cannot_reuse_calibration(rig, setting, value):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_reconcile()
    c.settings[setting] = value
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["planning_method"] == "threshold"
    assert c._saved_forecast_calibration is None


@pytest.mark.parametrize(
    "context,value",
    [
        ("price_entity", "sensor.other_price"),
        ("currency", "SEK"),
        ("bidding_zone", "BE"),
    ],
)
async def test_calibration_from_another_source_currency_or_market_is_rejected(rig, context, value):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_reconcile()
    c._saved_forecast_calibration["context"][context] = value
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["planning_method"] == "threshold"
    assert c._saved_forecast_calibration is None


async def test_tariff_mismatch_invalidates_saved_calibration(rig):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_reconcile()
    c.forecaster.fail = "Published prices do not match market prices"
    await c.async_reconcile()
    assert c.data["planning_method"] == "threshold"
    assert c._saved_forecast_calibration is None
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["planning_method"] == "threshold"


async def test_historical_matches_do_not_extend_calibration_lifetime(rig):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    last_match = dt_util.utcnow() - timedelta(hours=24)
    c.forecaster.calibration = Mock(return_value=Calibration(1.21, 0.1327, 24, last_match))
    await c.async_reconcile()
    assert c._saved_forecast_calibration["validated_at"] == last_match.isoformat()
    await c.async_reconcile()
    assert c._saved_forecast_calibration["validated_at"] == last_match.isoformat()


async def test_cheap_only_also_reports_reused_calibration(rig):
    _, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    c.cheap_only = True
    await c.async_reconcile()
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    await c.async_reconcile()
    assert c.data["forecast_warning"]


async def test_shared_market_does_not_share_supplier_calibration(rig):
    hass, c, _ = rig
    _forecast_rig(c)
    c.use_forecast = True
    await c.async_reconcile()
    c.forecaster.fail = CalibrationDataUnavailable("Insufficient matching market prices")
    with patch(
        "custom_components.dynamic_car_charger.coordinator.shared_forecaster",
        return_value=c.forecaster,
    ):
        other = ChargerCoordinator(hass, c.entry)
    other.use_forecast = True
    other.deadline = c.deadline
    await other.async_reconcile()
    assert c._saved_forecast_calibration is not None
    assert other._saved_forecast_calibration is None
    assert other.data["planning_method"] == "threshold"


async def test_threshold_charges_in_the_same_situation(rig):
    _, c, calls = rig
    _forecast_rig(c)
    await c.async_change(enabled=True)
    assert c.data["planning_method"] == "threshold"
    assert c.data["forecast_status"] == "off"
    assert c.data["charging_requested"] is True
    assert calls == ["turn_on"]


async def test_unavailable_forecast_falls_back_to_threshold(rig):
    _, c, calls = rig
    _forecast_rig(c, error="Price forecast is not ready")
    c.use_forecast = True
    await c.async_change(enabled=True)
    assert c.data["planning_method"] == "threshold"
    assert c.data["forecast_error"] == "Price forecast is not ready"
    assert calls == ["turn_on"]


async def test_published_prices_to_deadline_ignore_forecast(rig):
    _, c, _ = rig
    c.forecaster = FakeForecaster()
    c.use_forecast = True
    await c.async_reconcile()
    assert c.data["planning_method"] == "published_prices"
    assert c.data["plan_is_provisional"] is False
    # The forecast sensor still gets its calibration, to show estimates in all-in prices.
    assert c.forecast_calibration is not None


async def test_estimated_slot_never_starts_charging(rig):
    _, c, _ = rig
    now = dt_util.utcnow()
    estimated = Slot(now - timedelta(minutes=1), now + timedelta(minutes=59), 0.01, True)
    plan = make_plan([estimated], now, now + timedelta(hours=1), 20, 30, 50, 10, 1)
    assert plan.slots and plan.slots[0].estimated
    assert plan.charging_at(now) is False


async def test_forecast_switch_starts_updates_and_survives_restart(rig):
    hass, c, _ = rig
    c.forecaster = FakeForecaster()
    await c.async_change(use_forecast=True)
    await hass.async_block_till_done()
    c.forecaster.async_update.assert_awaited()
    assert c._forecast_unsub is not None

    with patch(
        "custom_components.dynamic_car_charger.coordinator.shared_forecaster",
        lambda *args: FakeForecaster(),
    ):
        restarted = await _restart(hass, c)
    assert restarted.use_forecast is True

    await c.async_change(use_forecast=False)
    assert c._forecast_unsub is None


EXPECTED_ENTITIES = {
    "sensor": {"plan", "cost", "session_cost", "price_forecast_status"},
    "number": {"target", "price_threshold", "cheap_price", "cheap_after_deadline_target"},
    "datetime": {"deadline"},
    "switch": {
        "automatic",
        "immediate_charging",
        "price_forecast",
        "cheap_only",
        "cheap_after_deadline",
        "cheap_before_deadline",
        "weekly_schedule",
    },
    "button": {"tomorrow_0700", "tomorrow_0900", "day_after_tomorrow_0900"},
}


async def test_every_platform_creates_its_entities_with_names(rig):
    import importlib
    import json
    from pathlib import Path

    from custom_components.dynamic_car_charger.const import PLATFORMS

    hass, c, _ = rig
    strings = json.loads(
        (
            Path(__file__).parents[1] / "custom_components/dynamic_car_charger/strings.json"
        ).read_text()
    )
    entry = SimpleNamespace(entry_id="test", runtime_data=c)
    assert set(PLATFORMS) == set(EXPECTED_ENTITIES)
    for platform in PLATFORMS:
        module = importlib.import_module(f"custom_components.dynamic_car_charger.{platform}")
        added = []
        await module.async_setup_entry(
            hass, entry, lambda entities, added=added: added.extend(entities)
        )
        keys = {entity.translation_key for entity in added}
        assert keys == EXPECTED_ENTITIES[platform], platform
        assert {entity.unique_id for entity in added} == {f"test_{key}" for key in keys}
        for key in keys:
            assert strings["entity"][platform][key]["name"], (platform, key)


async def test_shutdown_does_not_remove_the_stop_listener_twice(rig, caplog):
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    hass, c, _ = rig
    c.store.async_load = AsyncMock(return_value={})
    await c.async_start()
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert c._stopping is True
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_plan_shows_setup_and_prices_for_apps(rig):
    hass, c, _ = rig
    await c.async_reconcile()
    setup = c.data["setup"]
    assert setup["charger_entity"] == "switch.charger"
    assert setup["soc_entity"] == "sensor.battery"
    assert setup["connected_entity"] is None
    assert c.data["car_connected"] is None
    assert setup["power_kw"] == 10.0
    assert setup["bidding_zone"] == "nl"
    assert [row["price"] for row in c.data["prices"]] == [0.1, 0.3]
    assert {"start", "end", "price"} <= set(c.data["prices"][0])


async def test_plan_prices_are_empty_when_the_price_sensor_is_unusable(rig):
    hass, c, _ = rig
    hass.states.async_set("sensor.electricity_price", "unavailable")
    await c.async_reconcile()
    assert c.data["prices"] == []
    assert c.data["setup"]["price_entity"] == "sensor.electricity_price"


def _energy_mode(c):
    """Turn the rig into a set-up without a battery sensor."""
    c.settings.pop("soc_entity")
    c.energy_mode = True
    c.energy_goal = 5.0


async def test_energy_mode_charges_an_amount_without_a_battery_sensor(rig):
    hass, c, calls = rig
    _energy_mode(c)
    await c.async_change(enabled=True)
    await c.async_reconcile()
    assert c.data["mode"] == "energy"
    assert c.data["required_grid_kwh"] == pytest.approx(5.0)
    assert c.data["energy_goal_kwh"] == 5.0
    assert c.data["status"] == "charging"
    assert calls == ["turn_on"]

    c._delivered_kwh = 5.0
    await c.async_reconcile()
    assert c.data["status"] == "stopping_charge"
    await c.async_reconcile()
    assert c.data["status"] == "target_reached"
    assert calls[-1] == "turn_off"


async def test_energy_mode_counts_delivered_energy_from_the_power_sensor(rig):
    hass, c, _ = rig
    _energy_mode(c)
    hass.states.async_set("sensor.charging_power", "7200", {"unit_of_measurement": "W"})
    start = dt_util.utcnow()
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow", return_value=start
    ):
        await c.async_change(enabled=True)
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=start + timedelta(seconds=30),
    ):
        await c.async_reconcile()
    # 7.2 kW for 30 seconds is 0.06 kWh.
    assert c.data["energy_delivered_kwh"] == pytest.approx(0.06, abs=0.001)


async def test_energy_mode_starts_a_new_charge(rig):
    hass, c, _ = rig
    _energy_mode(c)
    c._delivered_kwh = 3.0
    await c.async_new_charge()
    assert c._delivered_kwh == 0

    # A new deadline after the previous one passed is a new charge too.
    c._delivered_kwh = 3.0
    c.deadline = dt_util.utcnow() - timedelta(minutes=1)
    await c.async_change(deadline=dt_util.utcnow() + timedelta(hours=2))
    assert c._delivered_kwh == 0

    # Moving a deadline that hasn't passed keeps counting.
    c._delivered_kwh = 3.0
    await c.async_change(deadline=dt_util.utcnow() + timedelta(hours=3))
    assert c._delivered_kwh == 3.0


async def test_connected_binary_sensor_fires_event_and_starts_new_charge(rig):
    hass, c, _ = rig
    _energy_mode(c)
    c._delivered_kwh = 4.0
    c.settings["connected_entity"] = "binary_sensor.car_plug"
    received = []
    hass.bus.async_listen(EVENT_CAR_CONNECTED, received.append)
    c._changed(
        SimpleNamespace(
            data={
                "entity_id": "binary_sensor.car_plug",
                "old_state": State("binary_sensor.car_plug", "off"),
                "new_state": State("binary_sensor.car_plug", "on"),
            }
        )
    )
    await hass.async_block_till_done()
    assert len(received) == 1
    assert c._delivered_kwh == 0


async def test_connected_states_can_be_configured(rig):
    hass, c, _ = rig
    c.settings["connected_entity"] = "sensor.charger_state"
    c.settings["connected_states"] = "Connected, Charging"
    assert c._is_car_connected(State("sensor.charger_state", "charging"))
    assert c._is_car_connected(State("sensor.charger_state", "Connected"))
    assert not c._is_car_connected(State("sensor.charger_state", "Available"))


async def test_prices_in_cents_and_other_currencies(rig):
    hass, c, _ = rig
    now = dt_util.utcnow()
    hass.states.async_set(
        "sensor.electricity_price",
        "10",
        {
            "unit_of_measurement": "öre/kWh",
            "currency": "SEK",
            "raw_today": [
                {
                    "start": (now - timedelta(minutes=1)).isoformat(),
                    "end": (now + timedelta(minutes=59)).isoformat(),
                    "value": 10,
                },
                {
                    "start": (now + timedelta(minutes=59)).isoformat(),
                    "end": (now + timedelta(minutes=119)).isoformat(),
                    "value": 30,
                },
            ],
        },
    )
    await c.async_reconcile()
    assert c.currency == "SEK"
    assert c.data["currency"] == "SEK"
    assert [row["price"] for row in c.data["prices"]] == [0.1, 0.3]


async def test_energy_mode_creates_energy_entities(rig):
    import importlib

    hass, c, _ = rig
    _energy_mode(c)
    entry = SimpleNamespace(entry_id="test", runtime_data=c)
    for platform, expected in (
        ("number", {"energy_goal", "price_threshold", "cheap_price"}),
        ("button", {"tomorrow_0700", "tomorrow_0900", "day_after_tomorrow_0900", "new_charge"}),
    ):
        module = importlib.import_module(f"custom_components.dynamic_car_charger.{platform}")
        added = []
        await module.async_setup_entry(
            hass, entry, lambda entities, added=added: added.extend(entities)
        )
        assert {entity.translation_key for entity in added} == expected


def test_version_1_settings_become_general_fields():
    from custom_components.dynamic_car_charger.config_flow import migrate_settings

    old = {
        "charger_entity": "switch.charger",
        "status_entity": "sensor.charger_status",
        "vehicle_state_entity": "sensor.car_state",
    }
    new = migrate_settings(old)
    assert "status_entity" not in new
    assert new["connected_entity"] == "sensor.charger_status"
    # Every Wallbox state with a car plugged in, not only the locked one.
    assert "Paused" in new["connected_states"]
    assert "Charging" in new["connected_states"]
    assert "Locked, car connected" in new["connected_states"]
    assert "Ready" not in new["connected_states"]
    assert "Locked" not in new["connected_states"]
    # The plan decides the lock now: the vehicle state sensor is gone.
    assert "vehicle_state_entity" not in new
    assert "driving_states" not in migrate_settings(
        {"vehicle_state_entity": "sensor.car_state", "driving_states": ["Driving"]}
    )
    # Existing general settings stay.
    kept = migrate_settings({"status_entity": "sensor.a", "connected_entity": "binary_sensor.b"})
    assert kept == {"connected_entity": "binary_sensor.b"}


def test_version_3_wallbox_states_are_completed():
    from custom_components.dynamic_car_charger.config_flow import migrate_settings

    for stored in (["Locked, car connected"], "Locked, car connected", ["locked", "car connected"]):
        new = migrate_settings({"connected_entity": "sensor.status", "connected_states": stored})
        assert "Paused" in new["connected_states"]
    # States chosen by the user stay as they are.
    own = migrate_settings({"connected_entity": "sensor.s", "connected_states": ["Connected"]})
    assert own["connected_states"] == ["Connected"]


async def test_sensor_needs_its_states_but_binary_sensor_does_not(rig):
    hass, c, _ = rig
    hass.states.async_set("sensor.charger_status", "Charging")
    hass.states.async_set("binary_sensor.car_plug", "on")
    settings = dict(c.settings, connected_entity="sensor.charger_status")
    assert validate(hass, settings) == {"connected_states": "states_required"}
    settings["connected_states"] = "Charging"
    assert validate(hass, settings) == {}
    settings = dict(c.settings, connected_entity="binary_sensor.car_plug")
    assert validate(hass, settings) == {}


async def test_plan_reports_whether_a_car_is_connected(rig):
    hass, c, _ = rig
    c.settings["connected_entity"] = "sensor.charger_status"
    c.settings["connected_states"] = "Charging, Paused"
    hass.states.async_set("sensor.charger_status", "Paused")
    await c.async_reconcile()
    assert c.data["car_connected"] is True
    hass.states.async_set("sensor.charger_status", "Ready")
    await c.async_reconcile()
    assert c.data["car_connected"] is False
    # Without configured states a regular sensor never counts as connected.
    c.settings["connected_states"] = ""
    hass.states.async_set("sensor.charger_status", "Locked, car connected")
    await c.async_reconcile()
    assert c.data["car_connected"] is False


async def test_learns_how_much_slower_the_last_percent_charges(rig):
    hass, c, _ = rig
    hass.states.async_set("switch.charger", "on")
    start = dt_util.utcnow()
    # 50 kWh at 10 kW and efficiency 1: a % normally takes 3 minutes.
    c._learn_taper(start, 98.0)  # the first report only sets the mark
    c._learn_taper(start + timedelta(minutes=9), 99.0)
    assert dict(c._taper())[98.0] == pytest.approx(3.0)
    assert dict(c._taper())[0.0] == 1.0  # nothing learned there yet
    # Saved with the rest, so it survives a restart.
    assert c._save_data()["taper"]["98.0"][1] == pytest.approx(1.0)

    # A pause in between is not charging time.
    hass.states.async_set("switch.charger", "off")
    c._learn_taper(start + timedelta(minutes=30), 99.5)
    hass.states.async_set("switch.charger", "on")
    c._learn_taper(start + timedelta(minutes=40), 99.6)
    c._learn_taper(start + timedelta(minutes=41), 99.9)  # 1 min for 0.3%: faster
    weighted, points = c._taper_learned[98.0]
    assert points == pytest.approx(1.3)
    assert weighted / points < 3.0


async def test_plan_reports_the_charging_speed(rig):
    hass, c, _ = rig
    await c.async_change(enabled=True)
    speed = c.data["charging_speed"]
    assert speed["98"] == 2.0  # the default until learned
    assert c.data["charging_speed_learned"] == []


def refuse_turn_off(hass, calls):
    """A charger that answers every pause with an API error, like a Wallbox
    that has nothing to pause."""

    async def refuse(call):
        calls.append("refused")
        raise HomeAssistantError("Error communicating with Wallbox API")

    hass.services.async_remove("switch", "turn_off")
    hass.services.async_register("switch", "turn_off", refuse)


async def test_idle_charger_refusing_pause_is_not_an_error(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    refuse_turn_off(hass, calls)
    # The car is full and draws nothing; the plan stops.
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert calls == ["turn_on", "refused"]
    assert c.data["status"] == "target_reached"
    assert c.data["error"] is None
    # No retries while nothing flows, and still no error after 5 minutes.
    c._command_time -= timedelta(minutes=6)
    c._command_attempt_time -= timedelta(minutes=6)
    await c.async_reconcile()
    assert calls == ["turn_on", "refused"]
    assert c.data["status"] == "target_reached"


async def test_refused_pause_while_power_flows_is_an_error(rig):
    hass, c, calls = rig
    await c.async_change(enabled=True)
    refuse_turn_off(hass, calls)
    hass.states.async_set("sensor.charging_power", "7", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert c.data["status"] == "control_error"
    assert "did not accept off" in c.data["error"]


async def test_lock_waits_until_the_charger_has_stopped(rig):
    hass, c, calls = rig
    lock_calls = await charging_with_lock(rig)

    async def ignore(call):
        calls.append("ignored")  # accepted, but the switch stays on

    hass.services.async_remove("switch", "turn_off")
    hass.services.async_register("switch", "turn_off", ignore)
    hass.states.async_set("sensor.charging_power", "7", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert lock_calls == ["unlock"]  # still charging: a lock could block the pause

    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert lock_calls == ["unlock", "lock"]


async def test_lock_anyway_when_the_charger_never_stops(rig):
    hass, c, calls = rig
    lock_calls = await charging_with_lock(rig)

    async def ignore(call):
        calls.append("ignored")

    hass.services.async_remove("switch", "turn_off")
    hass.services.async_register("switch", "turn_off", ignore)
    hass.states.async_set("sensor.charging_power", "7", {"unit_of_measurement": "kW"})
    hass.states.async_set("sensor.battery", "30", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert lock_calls == ["unlock"]
    c._lock_pending_since -= timedelta(minutes=6)
    hass.states.async_set("sensor.charging_power", "7.1", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert lock_calls == ["unlock", "lock"]  # locked, it can't charge either


def test_imports_finished_sessions_from_recorded_states(rig):
    _, c, _ = rig

    def record(started, cost, energy, *, ended=None, active=False):
        return State(
            "sensor.dynamic_car_charger_session_charging_cost",
            str(cost),
            {
                "started": started,
                "ended": ended,
                "energy_kwh": energy,
                "active": active,
                "cost_complete": True,
                "unit_of_measurement": "EUR",
            },
        )

    states = [
        # 18 September: recorded while running, then its final totals.
        record("2026-09-18T20:00:00+00:00", 0.5, 3.0, active=True),
        record("2026-09-18T20:00:00+00:00", 2.1, 12.4, ended="2026-09-19T05:00:00+00:00"),
        # Charged nothing: left out. Still running: left out.
        record("2026-09-20T20:00:00+00:00", 0.0, 0.0, ended="2026-09-20T21:00:00+00:00"),
        record("2026-09-26T20:00:00+00:00", 0.3, 2.0, active=True),
        State("sensor.dynamic_car_charger_session_charging_cost", "unknown", {}),
    ]
    c.session_log = [
        {
            "started": "2026-09-25T11:00:00+00:00",
            "ended": "2026-09-26T11:26:00+00:00",
            "energy_kwh": 22.0,
            "cost": 3.9,
            "cost_complete": True,
            "currency": "EUR",
        }
    ]
    assert c.import_sessions(states) == 1
    assert [entry["started"] for entry in c.session_log] == [
        "2026-09-18T20:00:00+00:00",
        "2026-09-25T11:00:00+00:00",
    ]
    assert c.session_log[0]["energy_kwh"] == 12.4
    assert c.session_log[0]["cost"] == 2.1
    # Importing again adds nothing.
    assert c.import_sessions(states) == 0


async def test_add_sessions_service_keeps_them_once(rig):
    hass, c, _ = rig
    from custom_components.dynamic_car_charger import async_setup

    await async_setup(hass, {})
    session = {
        "started": "2026-09-19T00:30:00+02:00",
        "ended": "2026-09-19T16:47:00+02:00",
        "energy_kwh": 36.2,
        "cost": 4.82,
        "reconstructed": True,
    }
    with patch("custom_components.dynamic_car_charger._coordinator_for", return_value=c):
        answer = await hass.services.async_call(
            "dynamic_car_charger",
            "add_sessions",
            {"sessions": [session]},
            blocking=True,
            return_response=True,
        )
        again = await hass.services.async_call(
            "dynamic_car_charger",
            "add_sessions",
            {"sessions": [session]},
            blocking=True,
            return_response=True,
        )
    assert answer == {"added": 1}
    assert again == {"added": 0}
    entry = c.session_log[0]
    assert entry["started"] == "2026-09-18T22:30:00+00:00"
    assert entry["energy_kwh"] == 36.2
    assert entry["reconstructed"] is True


async def test_cheap_only_charges_only_at_or_below_its_price(rig):
    _, c, calls = rig
    c.deadline = None
    c.cheap_price = 0.05
    await c.async_change(cheap_only=True, enabled=True)
    assert c.data["status"] == "waiting_for_cheap_price"
    assert c.data["slots"] == [] and calls == []
    await c.async_change(cheap_price=0.15)
    await c.async_reconcile()
    assert c.data["status"] == "charging"
    assert calls == ["turn_on"]
    assert c.data["planning_method"] == "cheap_only"


async def test_forecast_sensor_estimates_start_where_published_prices_end(rig):
    """The market has tomorrow (after about 13:00) but the price sensor not yet: tomorrow's
    hours must still be shown, from the market's prices, not left empty."""
    _, c, _ = rig
    from custom_components.dynamic_car_charger.sensor import PriceForecastSensor

    await c.async_reconcile()
    published_until = max(dt_util.parse_datetime(row["end"]) for row in c.data["prices"])
    hour = published_until.replace(minute=0, second=0, microsecond=0)
    c.use_forecast = True
    c.forecast_calibration = Calibration(1.0, 0.1, 48)
    c.forecaster = FakeForecaster()
    # The market's last known day is tomorrow, and it has an hour right after the
    # published prices as well as one before.
    c.forecaster.model = SimpleNamespace(
        last_known_day=(hour + timedelta(days=1)).date(),
        local_date=lambda h: h.date(),
    )
    c.forecaster.estimates = {hour - timedelta(hours=1): 0.2, hour + timedelta(hours=1): 0.05}
    attributes = PriceForecastSensor(c).extra_state_attributes
    assert attributes["estimates"] == [
        {"start": (hour + timedelta(hours=1)).isoformat(), "price_eur_kwh": 0.15}
    ]


async def test_forecast_sensor_includes_a_partial_hour_before_the_last_price(rig):
    """A later official price must not hide a missing quarter-hour earlier in the day."""
    _, c, _ = rig
    from custom_components.dynamic_car_charger.sensor import PriceForecastSensor

    await c.async_reconcile()
    row = c.data["prices"][0]
    hour = dt_util.parse_datetime(row["start"]).replace(minute=0, second=0, microsecond=0)
    row["start"] = (hour + timedelta(minutes=15)).isoformat()
    c.use_forecast = True
    c.forecast_calibration = Calibration(1.0, 0.1, 48)
    c.forecaster = FakeForecaster()
    c.forecaster.model = SimpleNamespace(last_known_day=hour.date(), local_date=lambda h: h.date())
    c.forecaster.estimates = {hour: 0.2}
    assert PriceForecastSensor(c).extra_state_attributes["estimates"] == [
        {"start": hour.isoformat(), "price_eur_kwh": 0.3}
    ]


async def test_after_the_deadline_it_charges_when_cheap_if_chosen(rig):
    _, c, calls = rig
    c.deadline = dt_util.utcnow() - timedelta(hours=3)
    await c.async_change(enabled=True)
    assert c.data["status"] == "deadline_passed" and calls == []
    # Chosen: the hour now (0.10) is at the cheap price, so it charges.
    await c.async_change(cheap_after_deadline=True, cheap_price=0.10)
    await c.async_reconcile()
    assert c.data["status"] == "charging"
    assert c.data["planning_method"] == "cheap_after_deadline"
    assert calls == ["turn_on"]


async def test_without_a_deadline_it_waits_for_the_cheap_price_if_chosen(rig):
    _, c, calls = rig
    c.deadline = None
    c.cheap_after_deadline, c.cheap_price = True, 0.05
    await c.async_change(enabled=True)
    assert c.data["status"] == "waiting_for_cheap_price" and calls == []
    # A deadline set again plans for it.
    await c.async_change(deadline=dt_util.utcnow() + timedelta(minutes=90))
    assert c.data["planning_method"] == "published_prices"


async def test_schedulers_in_one_market_share_the_price_forecast(rig):
    hass, c, _ = rig
    scooter = SimpleNamespace(**{**vars(c.entry), "entry_id": "scooter", "title": "Scooter"})
    other = ChargerCoordinator(hass, scooter)
    assert other.forecaster is c.forecaster
    assert other._setup_details()["name"] == "Scooter"
    assert c._setup_details()["name"] == "Dynamic Car Charger"
    abroad = SimpleNamespace(**{**vars(scooter), "data": {**c.entry.data, "bidding_zone": "se3"}})
    assert ChargerCoordinator(hass, abroad).forecaster is not c.forecaster


async def test_options_flow_renames_the_scheduler(rig):
    hass, c, _ = rig
    entry = SimpleNamespace(
        entry_id="test",
        unique_id="switch.charger",
        title="Dynamic Car Charger",
        data=c.settings,
        options={},
    )
    config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry], async_update_entry=Mock()
    )

    class Flow(OptionsFlow):
        config_entry = entry

    flow = Flow()
    flow.hass = SimpleNamespace(states=hass.states, config_entries=config_entries)
    result = await flow.async_step_init({**c.settings, "name": " Scooter "})
    assert result["type"] == "create_entry"
    config_entries.async_update_entry.assert_called_once_with(entry, title="Scooter")


async def test_options_flow_clears_an_emptied_optional_field(rig):
    hass, c, _ = rig
    data = {**c.settings, "location_entity": "device_tracker.front_door"}
    entry = SimpleNamespace(
        entry_id="test", unique_id="switch.charger", title="Scooter", data=data, options={}
    )
    config_entries = SimpleNamespace(
        async_entries=lambda domain: [entry], async_update_entry=Mock()
    )

    class Flow(OptionsFlow):
        config_entry = entry

    flow = Flow()
    flow.hass = SimpleNamespace(states=hass.states, config_entries=config_entries)
    result = await flow.async_step_init(dict(c.settings))
    assert {**data, **result["data"]}["location_entity"] is None


def test_next_scheduled_takes_the_first_time_after_now():
    zone = ZoneInfo("Europe/Amsterdam")
    days = {"mon": "07:30", "fri": "09:00"}
    friday = datetime(2026, 10, 9, 8, 0, tzinfo=zone)
    assert next_scheduled(days, friday) == datetime(2026, 10, 9, 9, 0, tzinfo=zone)
    assert next_scheduled(days, friday.replace(hour=9)) == datetime(
        2026, 10, 12, 7, 30, tzinfo=zone
    )
    # Only today's time, already passed: next week's.
    assert next_scheduled({"fri": "07:00"}, friday) == datetime(2026, 10, 16, 7, 0, tzinfo=zone)
    assert next_scheduled({}, friday) is None


async def test_weekly_schedule_sets_the_next_ready_by_time(rig):
    _, c, _ = rig
    by_hand = c.deadline
    await c.async_change(
        schedule={day: "07:30" for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    )
    assert c.deadline == by_hand  # not switched on yet
    await c.async_change(schedule_enabled=True)
    first = c.deadline
    assert first != by_hand and dt_util.as_local(first).strftime("%H:%M") == "07:30"
    assert c.data["schedule"] == {
        "enabled": True,
        "days": c.schedule,
        "targets": {},
        "usage": {},
    }
    # A time set by hand counts until it has passed.
    await c.async_change(deadline=by_hand)
    assert c.deadline == by_hand
    # Passed: the next scheduled time takes over.
    c.deadline = dt_util.utcnow() - timedelta(minutes=1)
    await c.async_reconcile()
    assert c.deadline == first
    # Switched off, a passed time stays passed.
    await c.async_change(schedule_enabled=False)
    c.deadline = dt_util.utcnow() - timedelta(minutes=1)
    await c.async_reconcile()
    assert c.deadline < dt_util.utcnow()


async def test_a_scheduled_day_brings_its_own_target(rig):
    _, c, _ = rig
    c.target = 60
    today = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[
        (dt_util.now() + timedelta(minutes=5)).weekday()
    ]
    time = (dt_util.now() + timedelta(minutes=5)).strftime("%H:%M")
    await c.async_change(
        schedule={today: time}, schedule_targets={today: 90}, schedule_enabled=True
    )
    assert c.target == 90
    assert c.data["schedule"]["targets"] == {today: 90}
    # A day without its own target keeps the target as it is.
    await c.async_change(target=70)
    await c.async_change(schedule_targets={})
    assert c.target == 70


def test_an_emptied_optional_field_is_not_filled_in_again():
    values = {"location_entity": "device_tracker.front_door", "name": "Scooter"}
    form = schema(values)
    filled = {
        "charger_entity": "switch.charger",
        "price_entity": "sensor.price",
        "power_entity": "sensor.power",
    }
    # The form's answer leaves out what was emptied: the schema must not put it back.
    answer = form(filled)
    assert "location_entity" not in answer and "name" not in answer
    # The current value is still shown.
    shown = {str(key): key.description for key in form.schema}
    assert shown["location_entity"] == {"suggested_value": "device_tracker.front_door"}


@pytest.mark.parametrize("mode", ["automatic", "immediate", "cheap"])
async def test_vehicle_stopping_at_99_is_not_restarted(rig, mode):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.target = 100
    hass.states.async_set("sensor.battery", "98", {"unit_of_measurement": "%"})
    if mode == "immediate":
        await c.async_change(immediate_charging=True)
    else:
        await c.async_change(enabled=True, cheap_only=mode == "cheap", cheap_price=0.5)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert calls == ["turn_on"]
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    hass.states.async_set("switch.charger", "off")
    await c.async_reconcile()
    assert c.data["status"] == "awaiting_soc_confirmation" and calls == ["turn_on"]
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=4),
    ):
        await c.async_reconcile()
    assert c.data["status"] == "target_reached"
    assert c.data["completion_reason"] == "vehicle_stopped_near_full"
    assert c.data["measured_soc"] == 99 and not c.data["charging_requested"]
    assert calls == ["turn_on"]
    assert c._save_data()["vehicle_completed"] is True
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=8),
    ):
        await c.async_reconcile()
    assert c.data["status"] == "target_reached" and calls == ["turn_on"]


async def test_99_percent_keeps_charging_while_power_flows(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.03", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c.data["charging_requested"] and c.data["status"] == "charging"
    assert not c._vehicle_completed and calls == ["turn_on"]


async def test_99_without_observed_charging_does_not_mean_complete(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    assert c.data["charging_requested"] and not c._vehicle_completed
    assert calls == ["turn_on"]


async def test_charge_resuming_during_confirmation_cancels_completion(rig):
    hass, c, _ = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c._full_charge_idle_since is not None
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c._full_charge_idle_since is None and not c._vehicle_completed
    assert c.data["charging_requested"]


async def test_completed_vehicle_can_charge_after_battery_drops(rig):
    hass, c, calls = rig
    c.target = 100
    c.enabled = True
    c._vehicle_completed = True
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert calls == [] and c.data["status"] == "target_reached"
    hass.states.async_set("sensor.battery", "98", {"unit_of_measurement": "%"})
    await c.async_reconcile()
    assert not c._vehicle_completed and calls == ["turn_on"]


async def test_explicit_new_charge_clears_completion(rig):
    hass, c, calls = rig
    c.target = 100
    c._vehicle_completed = True
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    assert not c._vehicle_completed and calls == ["turn_on"]


async def test_near_full_completion_survives_restart(rig):
    hass, c, calls = rig
    c.target = 100
    c.enabled = True
    c._vehicle_completed = True
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.store.async_save(c._save_data())
    restarted = await _restart(hass, c)
    assert restarted._vehicle_completed
    assert restarted.data["plan_status"] == "target_reached"
    assert "turn_on" not in calls
    assert restarted.data["slots"] == []


async def test_scheduled_pause_at_99_does_not_mark_vehicle_complete(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    await c.async_change(cheap_only=True, cheap_price=0.05)
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert not c._vehicle_completed and c._full_charge_idle_since is None
    assert calls == ["turn_on", "turn_off"]


async def test_stale_zero_power_is_not_proof_of_completion(rig):
    hass, c, _ = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=dt_util.utcnow() + timedelta(minutes=6),
    ):
        await c.async_reconcile()
    assert not c._vehicle_completed and c._full_charge_idle_since is None


async def test_completion_candidate_does_not_turn_off_a_briefly_idle_charger(rig):
    hass, c, calls = rig
    c.target = 100
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert hass.states.get("switch.charger").state == "on"
    assert calls == ["turn_on"] and not c._vehicle_completed


async def test_power_boost_never_sends_start_or_unlock_retries(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.settings["connected_entity"] = "sensor.wallbox_status"
    c.settings["lock_entity"] = "lock.charger"
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    hass.states.async_set("lock.charger", "locked")
    await c.async_change(enabled=True)
    assert calls == []
    assert c.data["status"] == "waiting_for_power" and c.data["error"] is None
    for minutes in [2, 6, 20]:
        with patch(
            "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
            return_value=now + timedelta(minutes=minutes),
        ):
            await c.async_reconcile()
        assert calls == [] and c.data["status"] == "waiting_for_power"
        assert c.data["wait_reason"] == "household_load"
        assert c._command_time is None


async def test_power_boost_resumes_without_sending_start(rig):
    hass, c, calls = rig
    c.settings["connected_entity"] = "sensor.wallbox_status"
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    await c.async_change(enabled=True)
    # The status changes first: wait for the corresponding switch state.
    hass.states.async_set("sensor.wallbox_status", "Charging")
    await c.async_reconcile()
    assert calls == [] and c.data["status"] == "waiting_for_power"
    hass.states.async_set("switch.charger", "on")
    await c.async_reconcile()
    assert calls == [] and c.data["status"] == "charging"


async def test_power_boost_still_allows_user_stop(rig):
    hass, c, calls = rig
    c.settings["connected_entity"] = "sensor.wallbox_status"
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    hass.states.async_set("switch.charger", "on")
    await c.async_change(enabled=True)
    assert calls == []
    await c.async_change(enabled=False)
    assert calls == ["turn_off"]


async def test_power_boost_does_not_complete_a_99_percent_battery(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.target = 100
    c.settings["connected_entity"] = "sensor.wallbox_status"
    hass.states.async_set("sensor.wallbox_status", "Charging")
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    hass.states.async_set("switch.charger", "off")
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=4),
    ):
        await c.async_reconcile()
    assert not c._vehicle_completed and c._full_charge_idle_since is None
    assert c.immediate_charging and c.data["status"] == "waiting_for_power"
    assert calls == ["turn_on"]


async def test_power_boost_cancels_an_existing_full_charge_confirmation(rig):
    hass, c, _ = rig
    c.target = 100
    c.settings["connected_entity"] = "sensor.wallbox_status"
    hass.states.async_set("sensor.wallbox_status", "Charging")
    hass.states.async_set("sensor.battery", "99", {"unit_of_measurement": "%"})
    await c.async_change(immediate_charging=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    hass.states.async_set("sensor.charging_power", "0", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c._full_charge_idle_since is not None
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    await c.async_reconcile()
    assert c._full_charge_idle_since is None and not c._vehicle_completed
    assert c.data["status"] == "waiting_for_power"


async def test_start_timeout_restarts_fresh_after_power_boost(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.settings["connected_entity"] = "sensor.wallbox_status"
    c._command = True
    c._command_time = now - timedelta(minutes=10)
    hass.states.async_set("sensor.wallbox_status", "Waiting in queue by Power Boost")
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.wallbox_status", "Paused")
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(seconds=46),
    ):
        await c.async_reconcile()
    assert calls == ["turn_on"]
    assert c.data["status"] == "starting_charge" and c.data["error"] is None


async def test_bike_probe_owns_plug_while_scheduler_disabled(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, calls = rig
    c.settings.update(
        vehicle_type="bicycle",
        charger_type="plug",
        bike_arrival_probe=True,
        bike_live_entity="binary_sensor.bike_live",
        bike_speed_entity="sensor.bike_speed",
    )
    c.bike = BikeLifecycle()
    c.bike.home = True
    now = dt_util.utcnow()
    c.bike.arrived_at = now
    hass.states.async_set("binary_sensor.bike_live", "on")
    hass.states.async_set("sensor.bike_speed", "0", {"unit_of_measurement": "km/h"})
    await c.async_reconcile()
    assert calls == ["turn_on"]
    assert c.data["bike"]["probe_active"]
    assert not c.data["charging_requested"]
    assert c.store.async_save.await_count == 1  # saved ownership BEFORE enabling power
    await c.async_reconcile(force_stop=True)
    assert calls == ["turn_on", "turn_off"]
    await c.async_reconcile()
    assert not c.data["bike"]["probe_active"]
    await c.async_reconcile()
    assert calls == ["turn_on", "turn_off"]


async def test_planned_bike_start_checks_power_despite_stale_away_location(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, calls = rig
    c.settings.update(vehicle_type="bicycle", charger_type="plug")
    c.bike = BikeLifecycle()
    c.bike.state = "away"
    c.bike.away = True
    c.bike.cable = "disconnected"
    c._observed_soc = 20

    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    assert c.data["status"] == "starting_charge"
    assert not c.data["charging_requested"]

    hass.states.async_set("sensor.charging_power", "0.099", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c.bike.state == "away" and c.bike.cable == "disconnected"
    assert not c.data["charging_requested"]

    hass.states.async_set("sensor.charging_power", "0.1", {"unit_of_measurement": "kW"})
    await c.async_reconcile()
    assert c.bike.state == "home_unreachable"
    assert c.bike.cable == "connected"
    assert c.data["charging_requested"]
    assert calls == ["turn_on"]


async def test_every_planned_bike_start_requires_new_hundred_watt_proof(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    _hass, c, calls = rig
    c.settings.update(vehicle_type="bicycle", charger_type="plug")
    c.bike = BikeLifecycle()
    c.bike.state = "home_off"
    c.bike.home = True
    c.bike.cable = "connected"
    c.bike.cable_evidence = "measured_power"
    c.bike.cable_at = dt_util.utcnow() - timedelta(hours=1)
    c._observed_soc = 20

    await c.async_change(enabled=True)

    assert calls == ["turn_on"]
    assert c.data["status"] == "starting_charge"
    assert not c.data["charging_requested"]
    assert not c._bike_plan_power_confirmed


async def test_bike_retained_soc_is_not_a_new_measurement(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, _calls = rig
    c.bike = BikeLifecycle()
    c.settings["bike_live_entity"] = "binary_sensor.bike_live"
    hass.states.async_set("binary_sensor.bike_live", "off")
    c._observed_soc = 19
    soc, _effective, _prices = c._read(dt_util.utcnow())
    assert soc == 19  # retained battery sensor says 20: don't reset offline energy credit
    assert c._soc_offline


async def test_bike_trip_requires_a_fresh_packet_timestamp(rig):
    hass, c, _ = rig
    c.settings.update(
        bike_live_entity="binary_sensor.bike_live", bike_trip_entity="sensor.bike_trip"
    )
    hass.states.async_set("binary_sensor.bike_live", "on")
    hass.states.async_set("sensor.bike_trip", "0.64", {"unit_of_measurement": "km"})
    assert c._bike_observation(dt_util.utcnow()).trip_km is None
    old = dt_util.utcnow() - timedelta(minutes=1)
    hass.states.async_set(
        "sensor.bike_trip", "0.64", {"unit_of_measurement": "km", "observed_at": old.isoformat()}
    )
    assert c._bike_observation(dt_util.utcnow()).trip_km is None
    now = dt_util.utcnow()
    hass.states.async_set(
        "sensor.bike_trip", "0.64", {"unit_of_measurement": "km", "observed_at": now.isoformat()}
    )
    assert c._bike_observation(dt_util.utcnow()).trip_km == 0.64


async def test_detected_cable_turns_probe_off_even_during_completion_check(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, calls = rig
    c.settings.update(
        vehicle_type="bicycle",
        charger_type="plug",
        bike_arrival_probe=True,
        bike_live_entity="binary_sensor.bike_live",
        bike_speed_entity="sensor.bike_speed",
        bike_charging_entity="binary_sensor.bike_charging",
    )
    c.bike = BikeLifecycle()
    c.bike.home = True
    c.bike.arrived_at = dt_util.utcnow()
    hass.states.async_set("binary_sensor.bike_live", "on")
    hass.states.async_set("sensor.bike_speed", "0", {"unit_of_measurement": "km/h"})
    await c.async_reconcile()
    assert calls == ["turn_on"]
    hass.states.async_set("binary_sensor.bike_charging", "on")
    with patch.object(c, "_vehicle_charge_completion", return_value="checking"):
        await c.async_reconcile()
    assert calls == ["turn_on", "turn_off"]
    assert c.bike.cable == "connected"


async def test_bike_full_once_does_not_block_later_full_charges(rig):
    hass, c, start = charging_bike(rig)
    c.bike.home = True
    c.bike.cable = "connected"
    c.target = 100.0
    c.enabled = True
    c.deadline = start + timedelta(hours=8)
    c._vehicle_completed = True  # full some days ago, ridden to 65% since
    c._observed_soc = 65
    await c.async_reconcile()
    assert not c._vehicle_completed
    assert c.data["plan_status"] != "target_reached"
    assert c.data["slots"]


async def test_bike_ridden_off_after_full_is_a_new_charge(rig):
    hass, c, start = charging_bike(rig)
    c.target = 100.0
    c.enabled = True
    c.deadline = start + timedelta(hours=8)
    c._vehicle_completed = True
    c._observed_soc = 99
    set_power(hass, 0.0)
    c.bike.home, c.bike.away = False, True
    c.bike.cable = "disconnected"
    await c.async_reconcile()
    assert c.bike.cable == "disconnected"
    assert not c._vehicle_completed


async def test_bike_full_by_power_drop_switches_plug_off(rig):
    hass, c, start = charging_bike(rig)
    calls = rig[2]
    c.bike.home = True
    c.bike.cable = "connected"
    c.target = 100.0
    c.deadline = start + timedelta(hours=8)
    await c.async_change(enabled=True)
    assert hass.states.get("switch.charger").state == "on"
    set_power(hass, 0.02)
    c._read(start + timedelta(minutes=80), include_prices=False)
    set_power(hass, 0.0)
    c._read(start + timedelta(minutes=90), include_prices=False)
    for minute in (101, 105):
        with patch(
            "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
            return_value=start + timedelta(minutes=minute),
        ):
            await c.async_reconcile()
    assert c.data["estimated_soc"] == 100
    assert c.data["completion_reason"] == "bike_idle_near_full_estimate"
    assert calls[-1] == "turn_off"
    assert hass.states.get("switch.charger").state == "off"


async def test_a_plug_without_any_draw_is_switched_off_until_the_vehicle_shows_itself(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.deadline = now + timedelta(hours=3)

    def at(minutes):
        return patch(
            "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
            return_value=now + timedelta(minutes=minutes),
        )

    await c.async_change(enabled=True)
    assert calls == ["turn_on"]
    with at(1):
        await c.async_reconcile()
    assert c.data["charging_requested"] is True
    # Nothing drawn for three minutes: nothing is on the plug.
    with at(5):
        await c.async_reconcile()
    assert calls[-1] == "turn_off"
    with at(5.5):
        await c.async_reconcile()
    assert c.data["status"] == "waiting_for_car"
    assert c.data["no_power_draw_since"]
    # And it stays off, also when the plan would charge.
    with at(20):
        await c.async_reconcile()
    assert calls.count("turn_on") == 1
    # A new battery % is a sign of the vehicle: try again.
    hass.states.async_set("sensor.battery", "21", {"unit_of_measurement": "%"})
    with at(25):
        await c.async_reconcile()
    assert calls[-1] == "turn_on"


async def test_a_plug_that_draws_stays_on(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.deadline = now + timedelta(hours=3)
    await c.async_change(enabled=True)
    hass.states.async_set("sensor.charging_power", "0.6", {"unit_of_measurement": "kW"})
    for minutes in (1, 5, 10):
        with patch(
            "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
            return_value=now + timedelta(minutes=minutes),
        ):
            await c.async_reconcile()
    assert calls == ["turn_on"]
    assert "no_power_draw_since" not in c.data


async def test_a_vehicle_with_a_plugged_in_sensor_is_not_second_guessed(rig):
    hass, c, calls = rig
    now = dt_util.utcnow()
    c.deadline = now + timedelta(hours=3)
    c.settings["connected_entity"] = "binary_sensor.plugged"
    hass.states.async_set("binary_sensor.plugged", "on")
    await c.async_change(enabled=True)
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=10),
    ):
        await c.async_reconcile()
    assert "turn_off" not in calls


async def test_the_schedule_charges_ahead_when_tonight_is_cheaper_than_later(rig):
    hass, c, _ = rig
    now = dt_util.utcnow().replace(second=0, microsecond=0)
    hour = timedelta(hours=1)
    rows = [
        {
            "start": (now - timedelta(minutes=1) + i * hour).isoformat(),
            "end": (now - timedelta(minutes=1) + (i + 1) * hour).isoformat(),
            "price": 0.1 if i == 0 else 0.3,
        }
        for i in range(40)
    ]
    hass.states.async_set(
        "sensor.electricity_price", ".1", {"unit_of_measurement": "EUR/kWh", "prices": rows}
    )
    first = dt_util.as_local(now + timedelta(hours=3))
    day = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[first.weekday()]
    following = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[(first.weekday() + 1) % 7]
    times = {day: first.strftime("%H:%M"), following: first.strftime("%H:%M")}
    # 20% to 30% by the first; 20% used after it, so 50% the morning after.
    await c.async_change(
        schedule=times, schedule_usage={day: 20}, schedule_targets={}, schedule_enabled=True
    )
    assert c.data["target_percentage"] == 30
    # The cheap hour (59 minutes left, 9.8 kWh) gives the 10% to 30% and what is left of
    # it, nearly 10%, ahead; the rest waits for after the first ready-by time.
    assert 39 < c.data["look_ahead"]["target_percentage"] <= 40
    assert c.data["look_ahead"]["deadlines"][0]["usage_percentage"] == 20
    # Without the expected use there is nothing to charge ahead for.
    await c.async_change(schedule_usage={})
    assert "look_ahead" not in c.data


async def test_the_bikes_location_is_asked_before_charging_and_not_too_often(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, calls = rig
    c.settings.update(
        vehicle_type="bicycle",
        charger_type="plug",
        bike_live_entity="binary_sensor.bike_live",
        bike_speed_entity="sensor.bike_speed",
        bike_tracker_entity="device_tracker.bike",
        bike_location_refresh_entity="button.bike_refresh_location",
    )
    c.bike = BikeLifecycle()
    c.bike.home = True
    c._observed_soc = 20  # last known while the bike was in range
    hass.states.async_set("binary_sensor.bike_live", "off")
    hass.states.async_set("button.bike_refresh_location", "unknown")
    # Its last fix: hours old.
    hass.states.async_set(
        "device_tracker.bike",
        "home",
        {"last_update": (dt_util.utcnow() - timedelta(hours=4)).isoformat()},
    )
    pressed = []

    async def press(call):
        pressed.append(call.data["entity_id"])

    hass.services.async_register("button", "press", press)
    await c.async_change(enabled=True)
    await hass.async_block_till_done()
    assert pressed == ["button.bike_refresh_location"]
    assert c.data["bike"]["location_asked_at"]
    await c.async_reconcile()
    await hass.async_block_till_done()
    assert len(pressed) == 1  # not again within 15 minutes
    # Its answer: away, fixed after the last Bluetooth contact.
    hass.states.async_set(
        "device_tracker.bike", "not_home", {"last_update": dt_util.utcnow().isoformat()}
    )
    await c.async_reconcile()
    assert c.data["bike"]["state"] == "away"
    # A planned start now verifies the dedicated outlet before trusting the
    # cloud-away fix, because that fix may be stuck at the previous destination.
    assert calls[-1] == "turn_on"
    assert c.data["status"] == "starting_charge"
    await c.async_reconcile()
    assert c.data["status"] == "starting_charge"


async def test_a_home_fix_after_the_last_contact_settles_the_question(rig):
    from custom_components.dynamic_car_charger.bike import BikeLifecycle

    hass, c, _calls = rig
    c.settings.update(
        vehicle_type="bicycle",
        charger_type="plug",
        bike_live_entity="binary_sensor.bike_live",
        bike_speed_entity="sensor.bike_speed",
        bike_tracker_entity="device_tracker.bike",
        bike_location_refresh_entity="button.bike_refresh_location",
    )
    c.bike = BikeLifecycle()
    c.bike.home = True
    c._observed_soc = 20
    hass.states.async_set("binary_sensor.bike_live", "off")
    hass.states.async_set("button.bike_refresh_location", "unknown")
    # Asked nearly three hours ago, and it answered: home.
    hass.states.async_set(
        "device_tracker.bike",
        "home",
        {"last_update": (dt_util.utcnow() - timedelta(hours=2, minutes=50)).isoformat()},
    )
    pressed = []

    async def press(call):
        pressed.append(call.data["entity_id"])

    hass.services.async_register("button", "press", press)
    await c.async_change(enabled=True)
    await hass.async_block_till_done()
    assert pressed == []
    # A quarter of an hour later that answer is too old to go by.
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=dt_util.utcnow() + timedelta(minutes=16),
    ):
        await c.async_reconcile()
    await hass.async_block_till_done()
    assert pressed == ["button.bike_refresh_location"]


def _schedule_rig(hass, c, now, battery):
    hour = timedelta(hours=1)
    rows = [
        {
            "start": (now - timedelta(minutes=1) + i * hour).isoformat(),
            "end": (now - timedelta(minutes=1) + (i + 1) * hour).isoformat(),
            "price": 0.1 if i == 0 else 0.3,
        }
        for i in range(40)
    ]
    hass.states.async_set(
        "sensor.electricity_price", ".1", {"unit_of_measurement": "EUR/kWh", "prices": rows}
    )
    hass.states.async_set("sensor.battery", str(battery), {"unit_of_measurement": "%"})
    first = dt_util.as_local(now + timedelta(hours=3))
    day = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[first.weekday()]
    following = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")[(first.weekday() + 1) % 7]
    return {day: first.strftime("%H:%M"), following: first.strftime("%H:%M")}, day


async def test_charging_ahead_for_the_schedule_does_not_stop_once_energy_flows(rig):
    """A nearly full scooter charged ahead for the next ready-by times kept turning on and
    off: every few seconds of charging raised the estimate past the look-ahead's minimum
    gain, the raised target fell back to the day's target (already reached) and charging
    stopped; the next battery report reset the estimate and it started again."""
    hass, c, calls = rig
    now = dt_util.utcnow().replace(second=0, microsecond=0)
    times, day = _schedule_rig(hass, c, now, 99)
    c.target = 80
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow", return_value=now
    ):
        await c.async_change(
            enabled=True,
            schedule=times,
            schedule_usage={day: 50},
            schedule_targets={},
            schedule_enabled=True,
        )
    assert c.data["look_ahead"]["target_percentage"] == 100
    assert c.data["charging_requested"] is True
    assert calls[-1] == "turn_on"
    set_power(hass, 0.3)
    for seconds in (5, 20, 35, 50):
        with patch(
            "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
            return_value=now + timedelta(seconds=seconds),
        ):
            await c.async_reconcile()
        assert c.data["status"] == "charging", seconds
        assert c.data["look_ahead"]["target_percentage"] == 100
    assert "turn_off" not in calls
    # The battery reaching the raised target ends it, once.
    hass.states.async_set("sensor.battery", "100", {"unit_of_measurement": "%"})
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(seconds=65),
    ):
        await c.async_reconcile()
    assert c.data["plan_status"] == "target_reached"
    assert calls.count("turn_off") == 1
    # And stays off at the next battery report.
    with patch(
        "custom_components.dynamic_car_charger.coordinator.dt_util.utcnow",
        return_value=now + timedelta(minutes=3),
    ):
        await c.async_reconcile()
    assert c.data["status"] == "target_reached"
    assert calls.count("turn_on") == 1
