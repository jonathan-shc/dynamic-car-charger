"""Plan and reconcile the charger against live Home Assistant state."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .bike import BikeLifecycle, BikeObservation
from .const import DOMAIN, EVENT_CAR_CONNECTED, NAME
from .forecaster import (
    CalibrationDataUnavailable,
    ForecastUnavailable,
    forecast_error_code,
    shared_forecaster,
)
from .planner import (
    DEFAULT_TAPER,
    Plan,
    Slot,
    look_ahead_level,
    make_plan,
    number,
    parse_prices,
    price_unit,
    soc_after,
    timestamp,
)
from .price_forecast import Calibration
from .trips import BikeTripRecorder, TripRecorder
from .zones import zone_for_location

_LOGGER = logging.getLogger(__name__)

TICK = timedelta(seconds=15)
# How far ahead estimated prices are asked for outside a deadline: the forecast's reach.
FORECAST_REACH = timedelta(days=7)
# A price forecast from the weather has to beat a known price by this much (a market price
# in EUR/kWh; half a cent all-in in the Netherlands) before the plan waits for it. In the
# backtest up to this much costs nothing; without it a known price was given up for a
# gain smaller than the forecast's error.
FORECAST_MARGIN_MARKET = 0.004
# A command that is not confirmed within this time is reported as an error,
# but it is still retried at the normal retry interval.
CONFIRM_TIMEOUT = timedelta(minutes=5)
RETRY_INTERVAL = timedelta(seconds=120)
REPLAN_SETTLE = timedelta(seconds=30)
LOAD_MANAGEMENT_SETTLE = timedelta(seconds=45)
# Maximum charging after the power estimate reaches the target while the car
# has not yet reported the target percentage.
SOC_CONFIRMATION_LIMIT = timedelta(minutes=30)
# An input or control problem that lasts this long raises a repair issue.
REPAIR_DELAY = timedelta(minutes=30)
# How often the price forecast checks for new prices and weather forecasts.
# Often enough to ask for the next day's prices every five minutes when they're due.
FORECAST_INTERVAL = timedelta(minutes=5)
CALIBRATION_MAX_AGE = timedelta(hours=48)
CALIBRATION_REUSE_WARNING = (
    "Market data is incomplete; forecast uses a previous tariff calibration (up to 48 hours)"
)
SESSION_END_STATUSES = ("set_deadline", "target_reached", "deadline_passed")
# Below this measured power the charger counts as not charging.
IDLE_POWER_KW = 0.1  # Maximum idle threshold; small chargers use 10% of rated power.
FULL_CHARGE_IDLE_KW = 0.005
# Without a sensor that says the vehicle is plugged in: a charger switched on for this
# long without any draw has nothing on it (away, unplugged or already full). Charging
# then waits until there is a sign of the vehicle, or this long has passed.
NO_DRAW_AFTER = timedelta(minutes=3)
NO_DRAW_RETRY = timedelta(hours=1)
# The bike's location is asked at most this often: each question wakes its GPS module.
BIKE_LOCATION_INTERVAL = timedelta(minutes=15)
# A home fix made after the last Bluetooth contact settles presence for this long: the
# bike was home then and hasn't been seen leaving since.
BIKE_LOCATION_SETTLED = timedelta(hours=3)
# A power reading older than this is ignored (many chargers stop publishing).
POWER_REPORT_MAX_AGE = timedelta(minutes=5)
# Smart plugs usually report power only when it changes, so a bike or car
# drawing a steady load can stay silent for a long time. While the plug is
# switched on, its last reading stays trusted up to this age.
QUIET_PLUG_MAX_AGE = timedelta(hours=6)
PLUG_ENTITY_SKEW = timedelta(seconds=60)
# A bike charger that tapered off and then stays idle has finished.
FULL_BY_DROP_IDLE = timedelta(minutes=10)
FULL_BY_DROP_MIN_SHARE = 0.25  # peak draw vs. configured charger power
FULL_BY_DROP_TAPER_SHARE = 0.5  # last draw before idle vs. peak draw
FULL_CHARGE_CONFIRMATION = timedelta(minutes=3)
# Battery sensors often fluctuate by a few tenths around a requested target.
# Do not create a sub-minute charging slot for that measurement noise.
SOC_TARGET_TOLERANCE = 0.5
# The pause isn't confirmed, but nothing flows: no error, and keep watching.
IDLE_STOP = "idle_stop"
PENDING_STATUSES = ("unlocking_charger", "starting_charge", "stopping_charge")


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Looking ahead in the weekly schedule: how many ready-by times after the current one,
# at most how far, when the vehicle is taken to be back on the charger after one, and
# the least gain in battery % worth raising the target for.
LOOK_AHEAD_DEADLINES = 2
LOOK_AHEAD_REACH = timedelta(days=3)
VEHICLE_BACK_HOUR = 18
LOOK_AHEAD_MIN_POINTS = 1.0


def next_scheduled(days: dict[str, str], now: datetime) -> datetime | None:
    """The next ready-by time of a weekly schedule ({"mon": "07:30", ...}) after now, in
    now's time zone; None when no day has a time."""
    for ahead in range(8):
        day = now.date() + timedelta(days=ahead)
        text = days.get(WEEKDAYS[day.weekday()])
        if not text:
            continue
        hour, minute = (int(part) for part in text.split(":")[:2])
        moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)
        if moment > now:
            return moment
    return None


class ChargerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Own the charging session for one charger."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=entry.title or NAME, config_entry=entry)
        self.entry = entry
        self.settings: dict[str, Any] = {**entry.data, **entry.options}
        # The configured threshold, before any live change from the Number entity.
        self._configured_max_price = self.settings.get("max_price_eur_kwh")
        self.store: Store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.enabled = False
        self.immediate_charging = False
        self.target = 80.0
        # Charging to full once: the target to go back to when that charge is over.
        self._target_before_full: float | None = None
        # Charging now was seen plugged in: unplugging (or riding off) then ends it.
        self._immediate_plugged = False
        # Target used once cheap-after-deadline mode takes over. It is
        # initialized to the normal target for backwards-compatible behavior.
        self.cheap_after_deadline_target = self.target
        # Without a battery sensor the integration charges an amount of energy
        # instead of up to a battery percentage.
        self.energy_mode = not self.settings.get("soc_entity")
        self.energy_goal = 20.0
        self._delivered_kwh = 0.0
        self.currency = "EUR"
        self.deadline: datetime | None = None
        self.session: dict[str, Any] | None = None
        # Every finished session, oldest first: about 150 bytes each, kept for good.
        self.session_log: list[dict[str, Any]] = []
        # Sessions from before the log existed are imported once from the recorder.
        self._sessions_imported = False
        self.use_forecast = False
        # A ready-by time per weekday ({"mon": "07:30"}); followed when switched on.
        self.schedule: dict[str, str] = {}
        # A target percentage for a scheduled day ({"fri": 100}); other days keep the target.
        self.schedule_targets: dict[str, float] = {}
        # Battery % expected to be used after a scheduled day's ready-by time, until the
        # next one ({"mon": 15}): lets the plan charge ahead when that's cheaper.
        self.schedule_usage: dict[str, float] = {}
        self.schedule_enabled = False
        # Settings from before the bidding zone existed follow Home Assistant's country.
        bidding_zone = self.settings.get("bidding_zone") or zone_for_location(
            hass.config.country, hass.config.latitude, hass.config.longitude
        )
        self.forecaster = shared_forecaster(hass, bidding_zone)
        self.forecast_calibration = None
        self._saved_forecast_calibration: dict[str, Any] | None = None
        self.forecast_warning: str | None = None
        self._forecast_unsub = None
        self._lock = asyncio.Lock()
        self._observed_soc: float | None = None
        # Timestamp of the SOC sample used as the baseline for the energy
        # estimate. A repeated percentage with a newer measurement timestamp
        # is still a fresh baseline and must clear the old estimate.
        self._soc_sample_at: datetime | None = None
        # How much longer a % takes near a full battery, learned per band from
        # charging sessions: {band start: [sum of factor x points, points]}.
        self._taper_learned: dict[float, list[float]] = {}
        # The last battery % report while charging, to time the next one against.
        self._soc_mark: tuple[datetime, float] | None = None
        self._credit_kwh = 0.0
        # The deadline the weekly schedule's look-ahead last raised the target for.
        self._look_ahead_for: datetime | None = None
        self._interval_kwh = 0.0
        self._sample_time: datetime | None = None
        self._sample_power = 0.0
        self._power_report_old = False
        self._full_charge_seen_power = False
        self._full_charge_idle_since: datetime | None = None
        self._vehicle_completed = False
        # Switched on without any draw: since when it is watched, and when it was given up.
        self._draw_watch_since: datetime | None = None
        self._no_draw_at: datetime | None = None
        self._no_draw_soc: float | None = None
        self._bike_plan_wanted = False
        self._bike_plan_started_at: datetime | None = None
        self._bike_plan_power_confirmed = False
        # Bike charger finished on its own (see _bike_full_by_power_drop).
        self._drop_peak_kw = 0.0
        self._drop_last_kw = 0.0
        self._drop_idle_since: datetime | None = None
        self._load_management_release: datetime | None = None
        self._command: bool | None = None
        self._command_time: datetime | None = None
        self._command_attempt_time: datetime | None = None
        self._unlock_command_time: datetime | None = None
        self._unlock_attempt_time: datetime | None = None
        # Whether the plan asked for charging at the last check, and whether the
        # charger still has to be locked because the plan stopped charging.
        self._charge_requested = False
        self._lock_pending = False
        self._lock_attempt_time: datetime | None = None
        self._lock_pending_since: datetime | None = None
        self._stopped_by_user = False
        self._active_charge_until: datetime | None = None
        self._active_plan_context: tuple | None = None
        self._replan_stop_time: datetime | None = None
        self._soc_confirmation_since: datetime | None = None
        self._problem: str | None = None
        self._problem_since: datetime | None = None
        self._issue_id: str | None = None
        self._boot = dt_util.utcnow()
        self._stopping = False
        self._pending_stop = False
        self._charger_available = False
        self._unsubs: list = []
        self._stop_unsub = None
        # Cheap-only mode, also (when chosen) once the deadline has passed.
        self.cheap_only = False
        self.cheap_price = 0.10
        self.cheap_after_deadline = False
        # Before the deadline too: hours at or below the cheap price charge on past the
        # day's target, up to the target after the deadline.
        self.cheap_before_deadline = False
        # The car's drives, when its location is known.
        self.trips: TripRecorder | None = None
        self.bike = (
            BikeLifecycle(self.settings.get("bike_min_ride_distance_m", 100))
            if self.settings.get("vehicle_type") == "bicycle"
            else None
        )
        self._location_asked_at: datetime | None = None
        self.data = {"status": "set_deadline", "slots": []}

    async def async_start(self) -> None:
        saved = await self.store.async_load() or {}
        if self.bike:
            self.bike.restore(saved.get("bike") or {})
        calibration = saved.get("forecast_calibration")
        self._saved_forecast_calibration = calibration if isinstance(calibration, dict) else None
        self.target = number(saved.get("target", 80), 0, 100)
        self.cheap_after_deadline_target = number(
            saved.get("cheap_after_deadline_target", self.target), 0, 100
        )
        self.energy_goal = number(saved.get("energy_goal", 20), 0, 200)
        self._delivered_kwh = number(saved.get("delivered_kwh", 0), 0)
        self.enabled = bool(saved.get("enabled", False))
        self.immediate_charging = bool(saved.get("immediate_charging", False))
        before = saved.get("target_before_full")
        self._target_before_full = None if before is None else number(before, 0, 100)
        self._pending_stop = bool(saved.get("pending_stop", False))
        self._charge_requested = bool(saved.get("charge_requested", False))
        self._lock_pending = bool(saved.get("lock_pending", False))
        self.deadline = timestamp(saved["deadline"]) if saved.get("deadline") else None
        self._observed_soc = saved.get("observed_soc")
        self._soc_offline = False
        self._vehicle_completed = bool(saved.get("vehicle_completed", False))
        self._full_charge_seen_power = bool(saved.get("full_charge_seen_power", False))
        self._full_charge_idle_since = (
            timestamp(saved["full_charge_idle_since"])
            if saved.get("full_charge_idle_since")
            else None
        )
        for start, (weighted, points) in (saved.get("taper") or {}).items():
            self._taper_learned[float(start)] = [number(weighted, 0), number(points, 0)]
        self._credit_kwh = number(saved.get("credit_kwh", 0), 0)
        self.session = saved.get("session")
        self.session_log = list(saved.get("session_log") or [])
        self._sessions_imported = bool(saved.get("sessions_imported", False))
        # The last session from before the log existed isn't lost.
        if self.session and not self.session.get("active") and not self.session_log:
            self._log_session(self.session)
        self.use_forecast = bool(saved.get("use_forecast", False))
        self.cheap_only = bool(saved.get("cheap_only", False))
        self.cheap_price = number(saved.get("cheap_price", 0.10), -1, 5)
        self.cheap_after_deadline = bool(saved.get("cheap_after_deadline", False))
        self.cheap_before_deadline = bool(saved.get("cheap_before_deadline", False))
        self.schedule = {
            day: str(time)
            for day, time in (saved.get("schedule") or {}).items()
            if day in WEEKDAYS and time
        }
        self.schedule_targets = {
            day: number(target, 0, 100)
            for day, target in (saved.get("schedule_targets") or {}).items()
            if day in WEEKDAYS and target is not None
        }
        self.schedule_usage = {
            day: number(used, 0, 100)
            for day, used in (saved.get("schedule_usage") or {}).items()
            if day in WEEKDAYS and used is not None
        }
        self.schedule_enabled = bool(saved.get("schedule_enabled", False))
        # Keep a live threshold change across restarts, unless the configured
        # threshold was changed in the options since it was saved.
        if (
            saved.get("max_price_eur_kwh") is not None
            and saved.get("configured_max_price_eur_kwh") == self._configured_max_price
        ):
            self.settings["max_price_eur_kwh"] = number(saved["max_price_eur_kwh"], 0, 5)
        charger_state = self.hass.states.get(self.settings["charger_entity"])
        self._charger_available = self._is_available(charger_state)
        tracked_entities = [
            self.settings[key]
            for key in ("charger_entity", "soc_entity", "price_entity", "power_entity")
            if self.settings.get(key)
        ]
        tracked_entities.extend(
            self.settings[key]
            for key in (
                "connected_entity",
                "lock_entity",
                "bike_live_entity",
                "bike_speed_entity",
                "bike_trip_entity",
                "bike_powered_entity",
                "bike_charging_entity",
                "rider_location_entity",
                "bike_tracker_entity",
            )
            if self.settings.get(key)
        )
        # Some BLE integrations keep the percentage unchanged when a fresh
        # frame repeats it, but update a separate measurement-timestamp sensor.
        # Track that entity so freshness is evaluated from the measurement.
        if measurement_entity := self._soc_measurement_entity():
            tracked_entities.append(measurement_entity)
        self._stop_unsub = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._shutdown)
        self._unsubs = [
            async_track_state_change_event(self.hass, tracked_entities, self._changed),
            async_track_time_interval(self.hass, self._tick, TICK),
        ]
        self._set_forecast_tracking()
        self.hass.async_create_task(
            self._async_import_recorded_sessions(), f"{DOMAIN} import recorded sessions"
        )
        location = self.location_entity()
        coordinates = None if location or self.bike else self.location_sensors()
        trip_entities = () if self.bike else self.trip_entities()
        trip_entity = trip_entities[0] if trip_entities else None
        if location or coordinates or trip_entity:
            recorder = BikeTripRecorder if self.bike else TripRecorder
            if self.bike:
                self.trips = recorder(
                    self.hass,
                    self.entry.entry_id,
                    location,
                    self.settings.get("soc_entity"),
                    coordinates,
                    trip_entity,
                )
            else:
                self.trips = recorder(
                    self.hass,
                    self.entry.entry_id,
                    location,
                    self.settings.get("soc_entity"),
                    coordinates,
                    trip_entity,
                    trip_entities=trip_entities,
                    import_history=trip_entity is None,
                )
            await self.trips.async_start()
        await self.async_reconcile()

    def location_entity(self) -> str | None:
        """The car's device tracker: as set in the options, or the one on the same device
        as the battery sensor."""
        if self.bike:
            return self.settings.get("rider_location_entity")
        if configured := self.settings.get("location_entity"):
            return configured
        soc_entity = self.settings.get("soc_entity")
        if not soc_entity:
            return None
        from homeassistant.helpers import entity_registry as er

        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(soc_entity)
            if entry is None or entry.device_id is None:
                return None
            trackers = [
                other.entity_id
                for other in er.async_entries_for_device(registry, entry.device_id)
                if other.domain == "device_tracker"
            ]
        except Exception:  # noqa: BLE001 - drives are a bonus; never block charging
            return None
        return trackers[0] if trackers else None

    def location_sensors(self) -> tuple[str, str] | None:
        """A latitude and a longitude sensor on the same device as the battery sensor, for
        a vehicle without a device tracker, such as a scooter."""
        soc_entity = self.settings.get("soc_entity")
        if not soc_entity:
            return None
        from homeassistant.helpers import entity_registry as er

        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(soc_entity)
            if entry is None or entry.device_id is None:
                return None
            sensors = [
                other.entity_id
                for other in er.async_entries_for_device(registry, entry.device_id)
                if other.domain == "sensor"
            ]
        except Exception:  # noqa: BLE001 - drives are a bonus; never block charging
            return None
        latitude = [entity_id for entity_id in sensors if entity_id.endswith("latitude")]
        longitude = [entity_id for entity_id in sensors if entity_id.endswith("longitude")]
        return (latitude[0], longitude[0]) if latitude and longitude else None

    def trip_entity(self) -> str | None:
        """A provider's complete last-trip route, when it shares the battery device."""
        entities = self.trip_entities()
        return entities[0] if entities else None

    def trip_entities(self) -> tuple[str, ...]:
        """Provider route entities, including a selectable historical trip."""
        soc_entity = self.settings.get("soc_entity")
        if not soc_entity:
            return ()
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(self.hass)
        try:
            entry = registry.async_get(soc_entity)
        except AttributeError:
            # Lightweight Home Assistant test registries may not implement lookup.
            return ()
        if entry is None or entry.device_id is None:
            return ()
        candidates = {
            other.entity_id
            for other in er.async_entries_for_device(registry, entry.device_id)
            if other.domain == "sensor"
            and other.entity_id.endswith(("_last_trip", "_selected_trip"))
        }
        # Prefer the selectable route first; the last-trip sensor is the fallback
        # and also catches a freshly completed ride before the selection updates.
        return tuple(
            entity_id
            for suffix in ("_selected_trip", "_last_trip")
            for entity_id in sorted(candidates)
            if entity_id.endswith(suffix)
        )

    def range_entity(self) -> str | None:
        """Return the vehicle's remaining-range sensor sharing the SOC device."""
        soc_entity = self.settings.get("soc_entity")
        if not soc_entity:
            return None
        from homeassistant.helpers import entity_registry as er

        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(soc_entity)
            if entry is None or entry.device_id is None:
                return None
            candidates = [
                other
                for other in er.async_entries_for_device(registry, entry.device_id)
                if other.domain == "sensor" and other.entity_id != soc_entity
            ]
        except Exception:  # noqa: BLE001 - optional metadata must never block charging
            return None

        def has_keyword(item) -> bool:
            text = f"{item.entity_id} {item.original_name or ''}".casefold()
            return any(word in text for word in ("range", "bereik", "mileage"))

        matches = [
            item
            for item in candidates
            if item.original_device_class == "distance" or has_keyword(item)
        ]
        return (
            min(
                matches,
                key=lambda item: (
                    0 if item.original_device_class == "distance" else 1,
                    0 if has_keyword(item) else 1,
                    item.entity_id,
                ),
            ).entity_id
            if matches
            else None
        )

    @callback
    def _changed(self, event: Event) -> None:
        entity_id = event.data.get("entity_id")
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")
        connection_entity = self.settings.get("connected_entity")
        if entity_id == connection_entity:
            if self._is_car_connected(new_state) and not self._is_car_connected(old_state):
                self._fire_car_connected(new_state)
        elif not connection_entity and entity_id == self.settings["charger_entity"]:
            # Without a connection sensor, a charger switch that becomes
            # available is the best sign that a car was plugged in.
            available = self._is_available(new_state)
            if available and not self._charger_available:
                self._fire_car_connected(new_state)
            self._charger_available = available
        if not self._stopping:
            self.hass.async_create_task(self.async_reconcile())

    def _fire_car_connected(self, state: State | None) -> None:
        if self.energy_mode:
            # A newly connected car starts a new amount of energy to charge.
            self._delivered_kwh = 0.0
        self.hass.bus.async_fire(
            EVENT_CAR_CONNECTED,
            {
                "config_entry_id": self.entry.entry_id,
                "charger_entity": self.settings["charger_entity"],
                "connected_entity": self.settings.get("connected_entity"),
                "status": state.state if state is not None else None,
            },
        )

    @staticmethod
    def _state_text(state: State | None) -> str:
        return state.state.strip().casefold() if state is not None else ""

    @staticmethod
    def _state_list(value: str | list[str] | None) -> set[str]:
        """States from the setup: a list, or (0.8) a comma-separated text."""
        parts = value if isinstance(value, list) else (value or "").split(",")
        return {str(part).strip().casefold() for part in parts if str(part).strip()}

    def _is_car_connected(self, state: State | None) -> bool:
        """Whether this state of the connected sensor means a car is plugged in.

        A binary sensor is connected when on; other sensors use the configured states.
        """
        if state is None:
            return False
        states = self._state_list(self.settings.get("connected_states"))
        if not states and state.domain == "binary_sensor":
            states = {"on"}
        return self._state_text(state) in states

    def _car_connected(self) -> bool | None:
        """Whether a car is plugged in, or None without a connected sensor."""
        if self.bike:
            return {"connected": True, "disconnected": False}.get(self.bike.cable)
        entity_id = self.settings.get("connected_entity")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not self._is_available(state):
            return None
        return self._is_car_connected(state)

    @staticmethod
    def _is_available(state: State | None) -> bool:
        return state is not None and state.state not in ("unknown", "unavailable")

    async def _tick(self, now: datetime) -> None:
        await self.async_reconcile()

    def _save_data(self) -> dict[str, Any]:
        return {
            "bike": self.bike.saved() if self.bike else None,
            "target": self.target,
            "enabled": self.enabled,
            "immediate_charging": self.immediate_charging,
            "target_before_full": self._target_before_full,
            "deadline": self.deadline.isoformat() if self.deadline else None,
            "observed_soc": self._observed_soc,
            "vehicle_completed": self._vehicle_completed,
            "full_charge_seen_power": self._full_charge_seen_power,
            "full_charge_idle_since": (
                self._full_charge_idle_since.isoformat() if self._full_charge_idle_since else None
            ),
            "taper": {str(start): values for start, values in self._taper_learned.items()},
            "credit_kwh": self._credit_kwh,
            "pending_stop": self._pending_stop,
            "charge_requested": self._charge_requested,
            "lock_pending": self._lock_pending,
            "max_price_eur_kwh": self.settings.get("max_price_eur_kwh"),
            "configured_max_price_eur_kwh": self._configured_max_price,
            "session": self.session,
            "session_log": self.session_log,
            "sessions_imported": self._sessions_imported,
            "use_forecast": self.use_forecast,
            "cheap_only": self.cheap_only,
            "cheap_price": self.cheap_price,
            "cheap_after_deadline": self.cheap_after_deadline,
            "cheap_before_deadline": self.cheap_before_deadline,
            "cheap_after_deadline_target": self.cheap_after_deadline_target,
            "schedule": self.schedule,
            "schedule_targets": self.schedule_targets,
            "schedule_usage": self.schedule_usage,
            "schedule_enabled": self.schedule_enabled,
            "energy_goal": self.energy_goal,
            "delivered_kwh": self._delivered_kwh,
            "forecast_calibration": self._saved_forecast_calibration,
        }

    async def async_set_deadline_preset(self, days: int, hour: int) -> None:
        """Set the deadline to a local-time preset calculated by the integration."""
        current = dt_util.now()
        deadline = current.replace(hour=hour, minute=0, second=0, microsecond=0) + timedelta(
            days=days
        )
        await self.async_change(deadline=deadline)

    async def async_change_price_threshold(self, value: float) -> None:
        """Update the live price threshold from the Number entity."""
        async with self._lock:
            self.settings["max_price_eur_kwh"] = number(value, 0, 5)
            self._changed_by_user()
            await self.store.async_save(self._save_data())
        await self.async_reconcile()

    def _changed_by_user(self) -> None:
        """A change made by hand is one change, not a price update arriving in parts: when
        it ends the running block, the charger stops at once, without the settling time."""
        if self._active_charge_until is not None:
            self._replan_stop_time = dt_util.utcnow() - REPLAN_SETTLE

    async def async_new_charge(self) -> None:
        """Energy mode: start counting the energy to charge from zero again."""
        async with self._lock:
            self._delivered_kwh = 0.0
            await self.store.async_save(self._save_data())
        await self.async_reconcile()

    async def async_change(self, **changes: Any) -> None:
        async with self._lock:
            if changes.pop("full_once", False) and not self.energy_mode:
                # Now, to 100%, and back to the usual target afterwards.
                if self._target_before_full is None and self.target < 100:
                    self._target_before_full = self.target
                changes.update(target=100.0, immediate_charging=True)
            elif "target" in changes:
                self._target_before_full = None  # a target set by hand is the new usual one
            if (
                changes.get("enabled") is True
                or changes.get("immediate_charging") is True
                or any(
                    key in changes for key in ("target", "deadline", "cheap_after_deadline_target")
                )
            ):
                self._vehicle_completed = False
                self._full_charge_seen_power = False
                self._full_charge_idle_since = None
            if (
                self.energy_mode
                and "deadline" in changes
                and (self.deadline is None or self.deadline <= dt_util.utcnow())
            ):
                # A new deadline after the previous one passed is a new charge.
                self._delivered_kwh = 0.0
            if changes.get("enabled") is False or changes.get("immediate_charging") is False:
                # Switched off by hand: the plan didn't stop, so leave the lock alone.
                self._stopped_by_user = True
            if changes.get("enabled") is False:
                self._pending_stop = True
            elif changes.get("enabled") is True:
                self._pending_stop = False
            if changes.get("immediate_charging") is False and not self.enabled:
                self._pending_stop = True
            elif changes.get("immediate_charging") is True:
                self._pending_stop = False
                self._immediate_plugged = False
            for key, value in changes.items():
                setattr(self, key, value)
            if self.schedule_enabled and any(
                key in changes
                for key in ("schedule", "schedule_targets", "schedule_usage", "schedule_enabled")
            ):
                # Switched on or changed: the next scheduled time counts from now on.
                self._take_next_scheduled()
            self._changed_by_user()
            if "use_forecast" in changes:
                self._set_forecast_tracking()
            await self.store.async_save(self._save_data())
        await self.async_reconcile(force_stop=changes.get("enabled") is False)

    @callback
    def _set_forecast_tracking(self) -> None:
        """Only fetch prices and weather while the price forecast is used."""
        if self.use_forecast and self._forecast_unsub is None and not self._stopping:
            self._forecast_unsub = async_track_time_interval(
                self.hass, self._forecast_tick, FORECAST_INTERVAL
            )
            self.hass.async_create_background_task(
                self._forecast_tick(), f"{DOMAIN} price forecast"
            )
        elif not self.use_forecast and self._forecast_unsub is not None:
            self._forecast_unsub()
            self._forecast_unsub = None

    async def _forecast_tick(self, now: datetime | None = None) -> None:
        await self.forecaster.async_update()
        if not self._stopping:
            await self.async_reconcile()

    def _state(self, key: str) -> State:
        state = self.hass.states.get(self.settings[key])
        if (
            state is None
            or state.state in ("unknown", "unavailable")
            or state.attributes.get("restored")
        ):
            raise ValueError(f"{key} is unavailable")
        return state

    def _bike_observation(self, now: datetime) -> BikeObservation:
        def fresh(key):
            state = self.hass.states.get(self.settings.get(key, ""))
            if (
                not self._is_available(state)
                or state.attributes.get("restored")
                or not timedelta(0) <= now - state.last_reported <= timedelta(seconds=30)
            ):
                return None
            return state

        live_state = fresh("bike_live_entity")
        live = bool(live_state and live_state.state == "on")
        speed_state = fresh("bike_speed_entity") if live else None
        try:
            speed = float(speed_state.state) if speed_state else None
        except ValueError:
            speed = None
        if speed is not None and not 0 <= speed <= 100:
            speed = None
        trip_state = fresh("bike_trip_entity") if live else None
        trip_km = None
        trip_report = None
        if trip_state and trip_state.attributes.get("unit_of_measurement") == "km":
            observed = dt_util.parse_datetime(str(trip_state.attributes.get("observed_at", "")))
            if (
                observed
                and observed >= self._boot
                and timedelta(0) <= now - observed <= timedelta(seconds=30)
            ):
                with contextlib.suppress(ValueError):
                    trip_km = float(trip_state.state)
                    trip_report = observed
        powered = fresh("bike_powered_entity")
        # Explicit off is useful after radio loss; its source timestamp prevents
        # a restored or old shutdown event overriding a later live connection.
        if powered is None:
            candidate = self.hass.states.get(self.settings.get("bike_powered_entity", ""))
            observed = (
                dt_util.parse_datetime(str(candidate.attributes.get("observed_at", "")))
                if candidate
                else None
            )
            if (
                candidate
                and candidate.state == "off"
                and observed
                and timedelta(0) <= now - observed <= timedelta(hours=12)
            ):
                powered = candidate
        # A just-observed shutdown can precede the battery freshness timeout.
        # Ignore shutdown events from before the current connection became live.
        if powered and powered.state == "off":
            observed = dt_util.parse_datetime(str(powered.attributes.get("observed_at", "")))
            if observed and (not live_state or observed >= live_state.last_changed):
                live = False
                speed = None
        charging = fresh("bike_charging_entity") if live else None
        rider = self.hass.states.get(self.settings.get("rider_location_entity", ""))
        rider_home = None
        accuracy = rider.attributes.get("gps_accuracy") if rider else None
        if (
            self._is_available(rider)
            and not rider.attributes.get("restored")
            and rider.last_reported >= self._boot
            and timedelta(0) <= now - rider.last_reported <= timedelta(minutes=5)
            and isinstance(accuracy, int | float)
            and 0 <= accuracy <= 100
        ):
            rider_home = rider.state == "home"
        power = fresh("power_entity")
        watts = None
        if power:
            with contextlib.suppress(ValueError):
                watts = float(power.state) * (
                    1000 if power.attributes.get("unit_of_measurement") == "kW" else 1
                )
        plug = self.hass.states.get(self.settings["charger_entity"])
        tracker_home, tracker_report = self._bike_location()
        return BikeObservation(
            live=live,
            live_report=live_state.last_reported if live_state else None,
            speed=speed,
            speed_report=speed_state.last_reported if speed_state else None,
            trip_km=trip_km,
            trip_report=trip_report,
            powered=(powered.state == "on") if powered else None,
            rider_home=rider_home,
            rider_configured=bool(self.settings.get("rider_location_entity")),
            charging=(charging.state == "on") if charging else None,
            watts=watts,
            plug_on=bool(plug and plug.state == "on"),
            power_report=power.last_reported if power else None,
            tracker_home=tracker_home,
            tracker_report=tracker_report,
        )

    def _bike_location(self) -> tuple[bool | None, datetime | None]:
        """The bike's own GPS location: whether it is home, and when it was fixed."""
        state = self.hass.states.get(self.settings.get("bike_tracker_entity", ""))
        if not self._is_available(state) or state.attributes.get("restored"):
            return None, None
        fixed = dt_util.parse_datetime(str(state.attributes.get("last_update", ""))) or (
            state.last_updated
        )
        return state.state == "home", dt_util.as_utc(fixed)

    def _bike_location_button(self) -> str | None:
        """The button that makes the bike report its location: as set, or the one on the
        same device as its tracker whose name says it refreshes the location."""
        if configured := self.settings.get("bike_location_refresh_entity"):
            return configured
        tracker = self.settings.get("bike_tracker_entity")
        if not tracker:
            return None
        from homeassistant.helpers import entity_registry as er

        try:
            registry = er.async_get(self.hass)
            entry = registry.async_get(tracker)
            if entry is None or entry.device_id is None:
                return None
            buttons = [
                other.entity_id
                for other in er.async_entries_for_device(registry, entry.device_id)
                if other.domain == "button" and "location" in other.entity_id
            ]
        except Exception:  # noqa: BLE001 - presence is a bonus; never block charging
            return None
        return buttons[0] if buttons else None

    async def _ask_bike_location(self, now: datetime, charge_planned: bool) -> None:
        """Ask the bike where it is when that settles its presence; not too often."""
        if not self.bike or not self.bike.wants_location(now, charge_planned=charge_planned):
            return
        if self._location_asked_at and now - self._location_asked_at < BIKE_LOCATION_INTERVAL:
            return
        home, fixed = self._bike_location()
        contact = self.bike.last_connected_at
        if (
            not self.bike.departure_pending
            and home
            and fixed is not None
            and (contact is None or fixed > contact)
            and now - fixed < BIKE_LOCATION_SETTLED
        ):
            return  # already known to be home since it was last seen
        button = self._bike_location_button()
        if not button or self.hass.states.get(button) is None:
            return
        self._location_asked_at = now
        try:
            await self.hass.services.async_call(
                "button", "press", {"entity_id": button}, blocking=False
            )
        except HomeAssistantError as err:
            _LOGGER.debug("Asking the bike's location failed: %s", err)

    def _prices(self) -> list[Slot]:
        price_state = self._state("price_entity")
        scale, self.currency = price_unit(price_state.attributes)
        return parse_prices(
            price_state.attributes,
            int(float(self.settings["interval_minutes"])),
            self.settings["price_adjustment"],
            scale,
        )

    def _setup_details(self) -> dict[str, Any]:
        """The entities and car details in use, so dashboards and apps can set themselves up."""
        keys = (
            "charger_entity",
            "soc_entity",
            "price_entity",
            "power_entity",
            "connected_entity",
            "lock_entity",
            "bike_live_entity",
            "bike_speed_entity",
            "bike_trip_entity",
            "bike_charging_entity",
            "bike_powered_entity",
        )
        details: dict[str, Any] = {key: self.settings.get(key) for key in keys}
        # What is charged, to tell schedulers apart: "Dynamic Car Charger" or a given name.
        details["name"] = self.entry.title
        details["mode"] = "energy" if self.energy_mode else "battery"
        details["schema_version"] = 1
        details["vehicle_type"] = self.settings.get("vehicle_type")
        details["rider_location_entity"] = self.settings.get("rider_location_entity")
        details["bike_tracker_entity"] = self.settings.get("bike_tracker_entity")
        details["charger_type"] = self.settings.get("charger_type")
        details["currency"] = self.currency
        # The market the price forecast learns from, as stored in the options.
        details["bidding_zone"] = self.forecaster.zone.code.lower()
        details["power_kw"] = self.settings["power_kw"]
        details["capacity_kwh"] = self.settings["capacity_kwh"]
        details["location_entity"] = self.trips.entity_id if self.trips else None
        # Without a tracker: the latitude and longitude sensors the drives are kept from.
        details["location_sensors"] = (
            list(self.trips.coordinates) if self.trips and self.trips.coordinates else None
        )
        if self.bike:
            details["range_entity"] = self.range_entity()
        return details

    def _price_rows(self, now: datetime) -> list[dict[str, Any]]:
        """Today's and later prices as the planner reads them, adjustment included.

        Price sensors use different attribute layouts; this gives one layout.
        """
        try:
            slots = self._prices()
        except (ValueError, TypeError, KeyError, AttributeError):
            return []
        today = dt_util.start_of_local_day(dt_util.as_local(now))
        return [
            {"start": s.start.isoformat(), "end": s.end.isoformat(), "price": round(s.price, 6)}
            for s in slots
            if s.end > today
        ]

    def _goal_target(self) -> float:
        """The target in percent: of the battery, or of the energy to charge."""
        return 100.0 if self.energy_mode else self.target

    def _target_reached(self, soc: float, target: float | None = None) -> bool:
        """Treat a battery within half a percentage point as at its target."""
        target = self._goal_target() if target is None else target
        return soc >= target if self.energy_mode else soc >= target - SOC_TARGET_TOLERANCE

    def _soc_measurement_entity(self) -> str | None:
        """Find the timestamp sensor for the latest SOC sample, if available."""
        configured = self.settings.get("soc_measurement_entity")
        if configured:
            return configured
        soc_entity = self.settings.get("soc_entity")
        if not soc_entity:
            return None
        candidates = []
        if soc_entity.endswith("_batterij_experimenteel"):
            candidates.append(
                soc_entity[: -len("_batterij_experimenteel")] + "_laatste_batterijmeting"
            )
        if soc_entity.endswith("_battery"):
            candidates.append(soc_entity[: -len("_battery")] + "_last_battery_measurement")
        return next(
            (entity_id for entity_id in candidates if self.hass.states.get(entity_id)), None
        )

    def _soc_reported_at(self) -> datetime | None:
        """Return the latest SOC sample time, falling back to state reporting."""
        soc_state = self.hass.states.get(self.settings["soc_entity"])
        measurement_entity = self._soc_measurement_entity()
        if measurement_entity:
            measurement_state = self.hass.states.get(measurement_entity)
            if measurement_state is not None:
                parsed = dt_util.parse_datetime(str(measurement_state.state))
                if parsed is not None:
                    return dt_util.as_utc(parsed)
        return soc_state.last_reported if soc_state is not None else None

    def _capacity(self) -> float:
        """Energy for 100%: the battery, or the energy to charge."""
        return max(self.energy_goal, 0.1) if self.energy_mode else self.settings["capacity_kwh"]

    def _efficiency(self) -> float:
        """Energy mode counts grid energy, so no losses apply."""
        return 1.0 if self.energy_mode else self.settings["efficiency"]

    def _read(self, now: datetime, *, include_prices: bool = True):
        reported_at = None if self.energy_mode else self._soc_reported_at()
        new_soc_sample = reported_at is not None and reported_at != self._soc_sample_at
        if new_soc_sample:
            self._soc_sample_at = reported_at
        if self.energy_mode:
            soc = None
        else:
            if self.settings.get("offline_soc_estimation", False) or self.bike:
                state = self.hass.states.get(self.settings["soc_entity"])
                valid = (
                    state is not None
                    and state.state not in ("unknown", "unavailable")
                    and not state.attributes.get("restored")
                )
                if self.bike:
                    # A parked bike can be powered off and therefore have no
                    # live BLE flag while its timestamp sensor still proves a
                    # recent battery frame. Do not call that SOC offline.
                    measured_at = self._soc_reported_at()
                    if self._soc_measurement_entity() and measured_at is not None:
                        valid = valid and timedelta(0) <= now - measured_at <= timedelta(
                            minutes=self.settings["soc_max_age_minutes"]
                        )
                    else:
                        valid = valid and self._bike_observation(now).live
                if valid and state.attributes.get("unit_of_measurement") != "%":
                    raise ValueError("Battery sensor must report %")
                if valid:
                    soc = number(state.state, 0, 100)
                    self._soc_offline = False
                elif self._observed_soc is not None:
                    soc = self._observed_soc
                    self._soc_offline = True
                else:
                    raise ValueError("Battery sensor unavailable and no prior SoC saved")
            else:
                soc_state = self._state("soc_entity")
                if soc_state.attributes.get("unit_of_measurement") != "%":
                    raise ValueError("Battery sensor must report %")
                soc = number(soc_state.state, 0, 100)
                self._soc_offline = False
        power_state = self._state("power_entity")
        power = number(power_state.state, 0, 50_000)
        unit = power_state.attributes.get("unit_of_measurement")
        if unit == "W":
            power /= 1000
        elif unit != "kW":
            raise ValueError("Power sensor must report W or kW")
        if power > 50:
            raise ValueError("Charging power out of range")
        power_report = power_state.last_reported
        self._power_report_old = not self._quiet_plug_reading(power_state, now) and (
            power_report < self._boot or now - power_report > POWER_REPORT_MAX_AGE
        )
        if self._power_report_old:
            # Many car and charger integrations stop publishing power after a
            # session finishes. Never integrate that stale reading, but do not
            # turn a normal idle state into an input error either.
            power = 0.0
        # A live BLE percentage is authoritative while the bicycle is parked
        # or being ridden. Once the plug actually draws power, freeze that
        # last fresh report and let the charger energy estimate advance it;
        # the bike often keeps advertising the old percentage while charging.
        if (
            self.bike
            and not self._power_report_old
            and power >= FULL_CHARGE_IDLE_KW
            and self._observed_soc is not None
        ):
            soc = self._observed_soc
            self._soc_offline = True
        # Grid energy delivered since the previous sample.
        self._interval_kwh = 0.0
        if self._sample_time is not None:
            elapsed = (now - self._sample_time).total_seconds()
            if 0 <= elapsed <= 60:
                self._interval_kwh = self._sample_power * elapsed / 3600
        self._sample_time, self._sample_power = now, power
        if not self.energy_mode and not self._power_report_old and power >= FULL_CHARGE_IDLE_KW:
            charger = self.hass.states.get(self.settings["charger_entity"])
            if (self.enabled or self.immediate_charging) and charger and charger.state == "on":
                self._full_charge_seen_power = True
        if self._bike_full_by_power_drop(now, power) and self._soc_offline:
            # The charger itself ended the session: the battery is full,
            # whatever the energy estimate says. A fresh BLE % still wins.
            soc, self._observed_soc, self._credit_kwh = 100.0, 100.0, 0.0
        if self.energy_mode:
            # Progress is the measured energy as a share of the energy to charge.
            self._delivered_kwh += self._interval_kwh
            soc = min(100.0, 100 * self._delivered_kwh / self._capacity())
            prices = self._prices() if include_prices else []
            return soc, soc, prices
        if soc != self._observed_soc and not self._soc_offline:
            self._learn_taper(now, soc)
        if not self._soc_offline and (
            new_soc_sample or soc != self._observed_soc or not self.enabled
        ):
            self._observed_soc, self._credit_kwh = soc, 0.0
        else:
            self._credit_kwh += self._interval_kwh * self.settings["efficiency"]
        # Between battery reports, estimate from the energy; slower near full.
        capacity = self.settings["capacity_kwh"]
        effective_soc = soc_after(soc, self._credit_kwh, capacity, self._taper())
        prices = self._prices() if include_prices else []
        return soc, effective_soc, prices

    def _quiet_plug_reading(self, power_state: State, now: datetime) -> bool:
        """Whether a smart-plug power reading still describes the load.

        Plugs report on change: a steady draw produces no new report at all.
        Trust the last value only while the plug is on, the value was measured
        when or after it was switched on (so it belongs to this session), and
        within a generous safety limit. A switch-off or unavailable plug ends
        it. This also covers a Home Assistant restart: the plug's own live
        reading at start-up is valid (restored placeholders never get here).
        """
        if self.settings.get("charger_type") != "plug":
            return False
        charger = self.hass.states.get(self.settings["charger_entity"])
        if charger is None or charger.state != "on":
            return False
        report = power_state.last_reported
        # Switch and power entities of one plug come up within seconds of
        # each other after a restart, in either order.
        return (
            charger.last_changed - PLUG_ENTITY_SKEW <= report and now - report <= QUIET_PLUG_MAX_AGE
        )

    def _bike_full_by_power_drop(self, now: datetime, power: float) -> bool:
        """Detect a bike charger that finished on its own.

        A bike charger tapers off and then stops drawing power. That pattern
        (real charging, a gradual decline, then a sustained idle plug) is a
        stronger signal of a full battery than the energy estimate. An abrupt
        drop from full power is an unplugged cable, not a full battery.
        """
        charger = self.hass.states.get(self.settings["charger_entity"])
        if (
            not self.bike
            or self.energy_mode
            or self.settings.get("charger_type") != "plug"
            or charger is None
            or charger.state != "on"
        ):
            self._drop_peak_kw = self._drop_last_kw = 0.0
            self._drop_idle_since = None
            return False
        if self._power_report_old:
            return False
        if power >= FULL_CHARGE_IDLE_KW:
            self._drop_peak_kw = max(self._drop_peak_kw, power)
            self._drop_last_kw = power
            self._drop_idle_since = None
            return False
        charged = self._drop_peak_kw >= FULL_BY_DROP_MIN_SHARE * self.settings["power_kw"]
        tapered = self._drop_last_kw <= FULL_BY_DROP_TAPER_SHARE * self._drop_peak_kw
        if not (charged and tapered):
            return False
        if self._drop_idle_since is None:
            self._drop_idle_since = now
        if now - self._drop_idle_since < FULL_BY_DROP_IDLE:
            return False
        # Report once per charging run.
        self._drop_peak_kw = self._drop_last_kw = 0.0
        self._drop_idle_since = None
        return True

    TAPER_MIN_POINTS = 0.5  # battery %-points of evidence before a band's factor is used
    TAPER_MEMORY_POINTS = 10.0  # older sessions fade once a band has this much

    def _taper(self) -> tuple[tuple[float, float], ...]:
        """Slowdown per battery band: learned where there is enough evidence."""
        bands = []
        for start, default in DEFAULT_TAPER:
            weighted, points = self._taper_learned.get(start, (0.0, 0.0))
            learned = weighted / points if points >= self.TAPER_MIN_POINTS else None
            bands.append((start, learned if learned is not None else default))
        return tuple(bands)

    def _learn_taper(self, now: datetime, soc: float) -> None:
        """Time each battery % report against the previous one while charging.

        Only while the charger stays on: the first report after charging starts
        only sets the mark, since the car's % may be older than the start.
        """
        charger = self.hass.states.get(self.settings["charger_entity"])
        if charger is None or charger.state != "on":
            self._soc_mark = None
            return
        mark, self._soc_mark = self._soc_mark, (now, soc)
        if mark is None or soc <= mark[1]:
            return
        minutes = (now - mark[0]).total_seconds() / 60
        points = soc - mark[1]
        if not 0 < minutes <= 45 or points > 10:
            return
        per_point = self.settings["capacity_kwh"] / 100 / self.settings["efficiency"]
        expected = points * per_point / self.settings["power_kw"] * 60
        factor = min(6.0, max(0.8, minutes / expected))
        start = max(band for band, _ in DEFAULT_TAPER if band <= mark[1])
        weighted, total = self._taper_learned.get(start, [0.0, 0.0])
        weighted, total = weighted + factor * points, total + points
        if total > self.TAPER_MEMORY_POINTS:
            scale = self.TAPER_MEMORY_POINTS / total
            weighted, total = weighted * scale, total * scale
        self._taper_learned[start] = [round(weighted, 4), round(total, 4)]

    def _battery_details(self, now: datetime, soc: float, effective: float) -> dict[str, Any]:
        if self.energy_mode:
            return {
                "measured_soc": round(soc, 1),
                "estimated_soc": round(effective, 2),
                "energy_goal_kwh": self.energy_goal,
                "energy_delivered_kwh": round(self._delivered_kwh, 3),
                "charging_power_report_old": self._power_report_old,
            }
        reported = self._soc_reported_at()
        age = now - reported if reported is not None else timedelta.max
        # The age is informational only: a battery percentage that does not
        # change is normal while parked and must not stop the plan.
        return {
            "soc_reported_at": reported.isoformat() if reported else None,
            "soc_offline": self._soc_offline,
            "soc_report_old": age > timedelta(minutes=self.settings["soc_max_age_minutes"]),
            "measured_soc": None if self._soc_offline else soc,
            "estimated_soc": round(effective, 2),
            "charging_power_report_old": self._power_report_old,
            # How much longer a % takes from each battery %, and which are learned.
            "charging_speed": {f"{start:g}": round(f, 2) for start, f in self._taper()},
            "charging_speed_learned": [
                f"{start:g}"
                for start, (_, points) in sorted(self._taper_learned.items())
                if points >= self.TAPER_MIN_POINTS
            ],
        }

    def _clear_active_run(self) -> None:
        self._active_charge_until = None
        self._active_plan_context = None
        self._replan_stop_time = None
        self._soc_confirmation_since = None

    def _load_management_waiting(self) -> bool:
        """Respect the charger's own household load protection."""
        entity_id = self.settings.get("connected_entity")
        state = self.hass.states.get(entity_id) if entity_id else None
        return self._state_text(state) == "waiting in queue by power boost"

    def _load_management_settling(self, now: datetime) -> bool:
        return self._load_management_release is not None and now < self._load_management_release

    def _vehicle_charge_completion(
        self, now: datetime, data: dict[str, Any], desired: bool
    ) -> str | None:
        """A vehicle can finish at a rounded 99%; never restart it while confirming."""
        # The Veloretti BLE sensor stops publishing once the bike is full or
        # asleep. In that case ``measured_soc`` is intentionally None while
        # the energy estimate is just below 100% and the smart plug reports
        # no draw. Treat a connected, idle bike at the top of its estimate as
        # complete after the same confirmation period used for cars. Without
        # this branch the schedule keeps reporting ``charging`` forever and
        # the plug can remain on even though the bike is no longer charging.
        if self.bike and self.target >= 100:
            estimated = data.get("estimated_soc")
            if self._vehicle_completed and (
                self.bike.cable == "disconnected" or (estimated is not None and estimated < 95)
            ):
                # Ridden since, or plainly no longer full: a new charge.
                self._vehicle_completed = False
                self._full_charge_seen_power = False
                self._full_charge_idle_since = None
            # Preserve the terminal state after the outlet is switched off;
            # otherwise the next planner tick can start the outlet again.
            if self._vehicle_completed:
                return "complete"
            charger = self.hass.states.get(self.settings["charger_entity"])
            cable_connected = self.bike.cable == "connected"
            idle = self._sample_power < FULL_CHARGE_IDLE_KW
            # The plug is normally switched off as soon as the bike stops
            # drawing power. Keep the completion confirmation alive after
            # that stop: a fresh charging run already proved that this is a
            # real full-charge candidate, even though the plug is now off.
            charger_was_used = charger is not None and (
                charger.state == "on" or self._full_charge_seen_power
            )
            if (
                estimated is not None
                and estimated >= 98.5
                and cable_connected
                and charger_was_used
                and idle
            ):
                if (
                    not (self.enabled or self.immediate_charging)
                    or data.get("status") == "input_error"
                    or self._load_management_waiting()
                    or self._load_management_settling(now)
                ):
                    self._full_charge_idle_since = None
                    return None
                if self._full_charge_idle_since is None:
                    # Completion is also valid after the plug's short cable
                    # probe. At that point there is deliberately no active
                    # charge request anymore: the probe only checks whether
                    # the bike reports a connected cable. Requiring an
                    # active request here caused the plug to be re-enabled
                    # indefinitely when an estimated 98.5%+ battery drew 0 W.
                    self._full_charge_idle_since = now
                confirm_at = self._full_charge_idle_since + FULL_CHARGE_CONFIRMATION
                if now < confirm_at:
                    data["completion_confirmation_until"] = confirm_at.isoformat()
                    return "checking"
                self._vehicle_completed = True
                return "complete"
            self._full_charge_idle_since = None

        soc = data.get("measured_soc")
        if self.energy_mode or soc is None:
            return None
        if soc <= 98 or self.target < 100:
            if self._vehicle_completed or self.target < 100:
                self._full_charge_seen_power = False
            self._vehicle_completed = False
            self._full_charge_idle_since = None
            return None
        if self._vehicle_completed:
            return "complete"
        if (
            soc < 99
            or self.target < 100
            or not (self.enabled or self.immediate_charging)
            or not self._full_charge_seen_power
            or self._power_report_old
            or self._sample_power >= FULL_CHARGE_IDLE_KW
            or data.get("status") == "input_error"
            or self._load_management_waiting()
            or self._load_management_settling(now)
        ):
            self._full_charge_idle_since = None
            return None
        if self._full_charge_idle_since is None:
            # A scheduled pause or a stop we sent is not the vehicle finishing.
            if not desired or not self._charge_requested or self._command is False:
                return None
            self._full_charge_idle_since = now
        confirm_at = self._full_charge_idle_since + FULL_CHARGE_CONFIRMATION
        if now < confirm_at:
            data["completion_confirmation_until"] = confirm_at.isoformat()
            return "checking"
        self._vehicle_completed = True
        return "complete"

    async def async_reconcile(self, force_stop: bool = False) -> None:
        async with self._lock:
            if self._stopping:
                return
            now = dt_util.utcnow()
            bike_observation = self._bike_observation(now) if self.bike else None
            if self.bike:
                self.bike.update(now, bike_observation)
                if isinstance(self.trips, BikeTripRecorder):
                    trip_sensor = self.hass.states.get(self.settings.get("bike_trip_entity", ""))
                    trip_km = None
                    if bike_observation.live and self._is_available(trip_sensor):
                        with contextlib.suppress(ValueError):
                            trip_km = float(trip_sensor.state)
                    self.trips.set_bike_state(self.bike.state, now, trip_km)
            self._follow_schedule(now)
            self._end_immediate_when_unplugged()
            desired = False
            prices: list[Slot] = []
            self._interval_kwh = 0.0
            data: dict[str, Any] = {
                "schema_version": 1,
                "updated_at": now.isoformat(),
                "status": "set_deadline",
                "slots": [],
                "enabled": self.enabled,
                "immediate_charging": self.immediate_charging,
                "target_percentage": self._goal_target(),
                "mode": "energy" if self.energy_mode else "battery",
                "currency": self.currency,
                "deadline": self.deadline.isoformat() if self.deadline else None,
                "error": None,
                "estimated_cost_eur": None,
                "setup": self._setup_details(),
                # So dashboards and apps don't need to know charger or car wording.
                "car_connected": self._car_connected(),
                "prices": self._price_rows(now),
                "cheap_only": self.cheap_only,
                "cheap_price_eur_kwh": self.cheap_price,
                "cheap_after_deadline": self.cheap_after_deadline,
                "cheap_before_deadline": self.cheap_before_deadline,
                "cheap_after_deadline_target": self.cheap_after_deadline_target,
                "schedule": {
                    "enabled": self.schedule_enabled,
                    "days": dict(self.schedule),
                    "targets": dict(self.schedule_targets),
                    "usage": dict(self.schedule_usage),
                },
            }
            try:
                if self.immediate_charging:
                    desired = self._reconcile_immediate(now, data)
                elif self.cheap_only:
                    desired, prices = self._reconcile_cheap(now, data)
                elif self.cheap_after_deadline and (
                    self.deadline is None or now >= self.deadline + self._grace()
                ):
                    # No deadline, or it passed: charge when cheap until a new one is set.
                    desired, prices = self._reconcile_cheap(now, data, after_deadline=True)
                elif self.deadline is not None:
                    desired, prices = self._reconcile_deadline(now, data)
            except (ValueError, TypeError, KeyError, OverflowError) as err:
                data.update(status="input_error", error=str(err))
                self._sample_time = None
                desired = False
            previously_completed = self._vehicle_completed
            completion = self._vehicle_charge_completion(now, data, desired)
            if completion == "complete":
                desired = False
                self._clear_active_run()
                if self.immediate_charging and not self.enabled:
                    self._pending_stop = True
                self.immediate_charging = False
                data.update(
                    status="target_reached",
                    plan_status="target_reached",
                    immediate_charging=False,
                    completion_reason="vehicle_stopped_near_full",
                    slots=[],
                    required_grid_kwh=0.0,
                    planned_grid_kwh=0.0,
                    shortfall_kwh=0.0,
                    estimated_cost_eur=0.0,
                    active_charge_until=None,
                )
                if self.bike and not self.energy_mode and data.get("measured_soc") is None:
                    data["completion_reason"] = "bike_idle_near_full_estimate"
                    data["battery_completion_estimated"] = True
                    # A Veloretti can stop at 98–99% and stop publishing BLE
                    # packets. With no power flow this is the full state.
                    data["estimated_soc"] = 100.0
            elif completion == "checking":
                desired = False
                data.update(
                    status="awaiting_soc_confirmation", plan_status="awaiting_soc_confirmation"
                )
            plan_status = data.get("plan_status", data["status"])
            control_enabled = self.enabled or self.immediate_charging
            bike_plan_wanted = bool(self.bike and desired and control_enabled and not force_stop)
            bike_plan_started = bike_plan_wanted and not self._bike_plan_wanted
            self._bike_plan_wanted = bike_plan_wanted
            if bike_plan_started:
                self._bike_plan_started_at = now
                self._bike_plan_power_confirmed = False
                # A later planned window is a new physical check, even if an
                # earlier one in the preceding hour found no bike.
                self._no_draw_at = None
            elif not bike_plan_wanted:
                self._bike_plan_started_at = None
                self._bike_plan_power_confirmed = False
            if (
                bike_plan_wanted
                and self._bike_plan_started_at is not None
                and self.bike.cable == "connected"
                and self.bike.cable_evidence == "measured_power"
                and self.bike.cable_at is not None
                and self.bike.cable_at >= self._bike_plan_started_at
            ):
                self._bike_plan_power_confirmed = True
            data["charging_requested"] = desired and control_enabled and not force_stop
            control_demand = desired and control_enabled and not force_stop
            bike_connection_check = bike_plan_wanted and not self._bike_plan_power_confirmed
            if bike_connection_check:
                # Every planned bike start briefly powers the dedicated outlet. A new
                # draw of at least 100 W proves home and connected, even when a cloud
                # location is stuck at an earlier destination.
                control_demand = True
                data.update(status="starting_charge", charging_requested=False)
            elif self.bike and self.bike.state not in (
                "home_on",
                "home_off",
                "home_unreachable",
            ):
                control_demand = False
                if desired and control_enabled:
                    data.update(status="waiting_for_car", charging_requested=False)
            if not self.settings.get("connected_entity"):
                control_demand = self._draw_seen_or_waiting(
                    now,
                    data,
                    control_demand,
                    minimum_draw_kw=0.1 if bike_connection_check else FULL_CHARGE_IDLE_KW,
                )
            probe_control = False
            if self.bike:
                control_demand, probe_control = self.bike.control(
                    now,
                    bike_observation,
                    scheduled=control_demand,
                    allow_probe=self.settings.get("bike_arrival_probe", False),
                    cancel=force_stop or self._pending_stop or self._stopped_by_user,
                )
                # Persist ownership before turning on: a restart cleans up the probe.
                if probe_control:
                    await self.store.async_save(self._save_data())
                await self._ask_bike_location(now, bool(desired and control_enabled))
                data["bike"] = self.bike.details()
                tracker_home, tracker_report = self._bike_location()
                if tracker_report is not None:
                    data["bike"]["location_home"] = tracker_home
                    data["bike"]["location_fixed_at"] = tracker_report.isoformat()
                if self._location_asked_at is not None:
                    data["bike"]["location_asked_at"] = self._location_asked_at.isoformat()
                data["car_connected"] = self._car_connected()
            if (control_enabled or force_stop or self._pending_stop or probe_control) and (
                completion != "checking"
                or force_stop
                or self._pending_stop
                or (probe_control and not control_demand)
            ):
                error = await self._control(control_demand, now, force_stop)
                if error == IDLE_STOP:
                    pass  # not an error; a pending stop stays pending until confirmed
                elif error == "waiting_for_power":
                    data.update(
                        status="waiting_for_power", error=None, wait_reason="household_load"
                    )
                elif error == "waiting_for_car":
                    data.update(status="waiting_for_car", error=None, charging_requested=False)
                elif probe_control and not data["charging_requested"] and error in PENDING_STATUSES:
                    pass  # a cable check is not a scheduled charging window
                elif error in PENDING_STATUSES:
                    data.update(status=error, error=None)
                elif error:
                    data.update(status="control_error", error=error)
                elif not self.enabled:
                    self._pending_stop = False
            # What the plan wants, also while waiting for the car or the charger.
            if completion != "checking":
                await self._update_lock(now, desired and control_enabled)
            self._update_session(
                now, prices, data["charging_requested"], control_enabled, plan_status
            )
            self._update_repair_issue(now, data, control_enabled)
            # The currency is only known once the price sensor has been read.
            data["currency"] = data["setup"]["currency"] = self.currency
            error = data.get("error")
            data["error_code"] = (
                "input_unavailable"
                if error and str(error).endswith(" is unavailable")
                else "invalid_input"
                if data["status"] == "input_error"
                else "charger_control"
                if data["status"] == "control_error"
                else None
            )
            if not self.immediate_charging and self._target_before_full is not None:
                # The charge to full is over (done, or switched off): the usual target again.
                self.target, self._target_before_full = self._target_before_full, None
                data["target_percentage"] = self.target
                self.store.async_delay_save(self._save_data, 1)
            self.async_set_updated_data(data)
            self._push(data)
            if self._vehicle_completed and not previously_completed:
                await self.store.async_save(self._save_data())
            else:
                self.store.async_delay_save(self._save_data, 30)

    def _draw_seen_or_waiting(
        self,
        now: datetime,
        data: dict[str, Any],
        demand: bool,
        *,
        minimum_draw_kw: float = FULL_CHARGE_IDLE_KW,
    ) -> bool:
        """Whether to keep the charger on, for a vehicle without a plugged-in sensor.

        A smart plug can't tell whether a scooter or bike is on it. When it has been on
        for NO_DRAW_AFTER and nothing was drawn, the vehicle isn't there (or is full):
        the plug goes off and the plan waits. It tries again once the vehicle shows
        itself (a Bluetooth contact, a new battery %), or after NO_DRAW_RETRY.
        """
        if self._no_draw_at is not None:
            contact = self.bike.last_connected_at if self.bike else None
            soc = data.get("measured_soc")
            if (
                now - self._no_draw_at < NO_DRAW_RETRY
                and not (contact and contact > self._no_draw_at)
                and (soc is None or soc == self._no_draw_soc)
            ):
                data["no_power_draw_since"] = self._no_draw_at.isoformat()
                if demand:
                    data.update(status="waiting_for_car", charging_requested=False)
                return False
            self._no_draw_at = None
        charger = self.hass.states.get(self.settings["charger_entity"])
        if not demand or charger is None or charger.state != "on":
            self._draw_watch_since = None
            return demand
        if self._sample_power >= minimum_draw_kw:
            self._draw_watch_since = None
            return True
        # Counted from when the charger came on, not from when the plan first asked.
        self._draw_watch_since = self._draw_watch_since or max(charger.last_changed, now - TICK)
        if now - self._draw_watch_since < NO_DRAW_AFTER:
            return True
        self._no_draw_at, self._draw_watch_since = now, None
        self._no_draw_soc = data.get("measured_soc")
        data["no_power_draw_since"] = now.isoformat()
        data.update(status="waiting_for_car", charging_requested=False)
        return False

    def _push(self, data: dict[str, Any]) -> None:
        """Keep the Charge Remote app's Live Activity current, also while it is closed."""
        hub = self.hass.data.get(f"{DOMAIN}_push")
        if hub is None or not hub.configured or self._stopping:
            return
        kind = (
            "bike"
            if self.bike
            else "scooter"
            if self.settings.get("charger_type") == "plug"
            or not self.settings.get("connected_entity")
            else "car"
        )
        self.hass.async_create_background_task(
            hub.async_vehicle_update(
                self.entry.entry_id, self.entry.title, dict(data), self._sample_power, kind
            ),
            f"{DOMAIN} push",
        )

    def _reconcile_immediate(self, now: datetime, data: dict[str, Any]) -> bool:
        soc, effective, _prices = self._read(now, include_prices=False)
        data.update(self._battery_details(now, soc, effective))
        data["plan_status"] = "immediate_charging"
        data["plan_is_provisional"] = False
        estimated_target_reached = self.target < 100 and self._target_reached(effective)
        if self._target_reached(soc) or estimated_target_reached:
            self.immediate_charging = False
            if not self.enabled:
                self._pending_stop = True
            data["immediate_charging"] = False
            data["status"] = data["plan_status"] = "target_reached"
            if estimated_target_reached and not self._target_reached(soc):
                data["target_reached_estimated"] = True
            return False
        data["status"] = "charging"
        return True

    def _calibrate_forecast(self, prices: list[Slot]) -> Calibration:
        """Check current prices, or reuse this entry's tariff for at most 48 hours."""
        now = dt_util.utcnow()
        scale, _ = price_unit(self._state("price_entity").attributes)
        context = {
            "price_entity": self.settings["price_entity"],
            "currency": self.currency,
            "bidding_zone": self.forecaster.zone.code,
            "price_adjustment": self.settings["price_adjustment"],
            "scale": scale,
            "interval_minutes": self.settings["interval_minutes"],
        }
        saved = self._saved_forecast_calibration
        if not isinstance(saved, dict) or saved.get("context") != context:
            self._saved_forecast_calibration = saved = None
        self.forecast_calibration = None
        self.forecast_warning = None
        try:
            calibration = self.forecaster.calibration(prices, self.currency)
        except CalibrationDataUnavailable as err:
            try:
                validated_at = timestamp(saved["validated_at"])
                if not timedelta(0) <= now - validated_at < CALIBRATION_MAX_AGE:
                    raise ValueError("Expired calibration")
                calibration = Calibration(
                    number(
                        saved["slope"],
                        0.5 if self.currency == "EUR" else 1e-12,
                        2.0 if self.currency == "EUR" else None,
                    ),
                    number(saved["offset"]),
                    int(number(saved["points"], 12)),
                )
            except (ValueError, TypeError, KeyError, OverflowError):
                raise CalibrationDataUnavailable(
                    f"{err}; no valid tariff calibration from the last 48 hours"
                ) from err
            self.forecast_warning = CALIBRATION_REUSE_WARNING
        except ForecastUnavailable as err:
            # Evidence of a different tariff invalidates the old conversion immediately.
            if str(err) == "Published prices do not match market prices":
                self._saved_forecast_calibration = None
                self.store.async_delay_save(self._save_data, 5)
            raise
        else:
            validated_at = min(now, calibration.matched_until or now)
            updated = {
                "context": context,
                "slope": calibration.slope,
                "offset": calibration.offset,
                "points": calibration.points,
                "validated_at": validated_at.isoformat(),
            }
            if updated != self._saved_forecast_calibration:
                self._saved_forecast_calibration = updated
                self.store.async_delay_save(self._save_data, 5)
        self.forecast_calibration = calibration
        return calibration

    def _estimate_forecast(self, prices: list[Slot], until: datetime) -> list[Slot]:
        calibration = self._calibrate_forecast(prices)
        estimated, _ = self.forecaster.estimate(
            prices, until, self.currency, calibration=calibration
        )
        return estimated

    def _estimates(self, prices: list[Slot], until: datetime) -> list[Slot]:
        """Forecast prices after the published ones, when the forecast is on and ready."""
        if not self.use_forecast:
            return []
        try:
            estimated = self._estimate_forecast(prices, until)
        except ForecastUnavailable:
            return []
        return estimated

    def _forecast_margin(self) -> float:
        """The margin in the price sensor's all-in prices and currency: through the same
        slope as the estimates (VAT and, for another currency, the exchange rate)."""
        calibration = self.forecast_calibration
        return FORECAST_MARGIN_MARKET * calibration.slope if calibration else 0.0

    def _take_next_scheduled(self) -> None:
        """The next scheduled ready-by time, with that day's target if it has its own."""
        moment = next_scheduled(self.schedule, dt_util.now())
        if moment is None:
            return
        self.deadline = dt_util.as_utc(moment)
        target = self.schedule_targets.get(WEEKDAYS[moment.weekday()])
        if target is not None and not self.energy_mode:
            if self._target_before_full is not None:
                # Charging to full once: that goes on, and the day's own target counts after.
                self._target_before_full = target
            else:
                self.target = target

    def _end_immediate_when_unplugged(self) -> None:
        """Charging now is for the vehicle that is plugged in: once it is unplugged or rides
        off, the plan and the schedule count again, also when it comes back later."""
        if not self.immediate_charging:
            return
        connected = self._car_connected()
        if connected:
            self._immediate_plugged = True
        elif connected is False and self._immediate_plugged:
            self.immediate_charging = False
            self._immediate_plugged = False
            if not self.enabled:
                self._pending_stop = True

    def _follow_schedule(self, now: datetime) -> None:
        """With the weekly schedule on, a ready-by time that passed makes way for the next
        scheduled one; one set by hand counts until it has passed. A charge running on
        after its deadline is first given its extension."""
        if not self.schedule_enabled or (self.deadline is not None and now < self.deadline):
            return
        extended = (self.data or {}).get("deadline_extension_active")
        if self.deadline is not None and extended and now < self.deadline + self._grace():
            return
        self._take_next_scheduled()

    def _look_ahead(self, now: datetime, effective: float, prices: list[Slot], data) -> float:
        """The target by the deadline, raised where the weekly schedule's next ready-by
        times are cheaper to charge for now than later (see planner.look_ahead_level)."""
        target = self._goal_target()
        # Once raised for this deadline the raise holds while it's still worth charging
        # ahead for: the remaining gain shrinks as the battery fills, and that is the
        # charge doing its job, not a reason to stop. Measured against the estimate at
        # every tick, a few seconds of charging near the top dropped the raise again,
        # the day's target (already reached) stopped charging, and the next battery
        # report reset the estimate and started it again: on and off every few minutes.
        raised = self._look_ahead_for is not None and self._look_ahead_for == self.deadline
        self._look_ahead_for = None
        if (
            self.energy_mode
            or not self.schedule_enabled
            or self.deadline is None
            or now >= self.deadline
        ):
            return target
        previous = dt_util.as_local(self.deadline)
        used = self.schedule_usage.get(WEEKDAYS[previous.weekday()], 0.0)
        later_target = self.target
        later = []
        for _ in range(LOOK_AHEAD_DEADLINES):
            moment = next_scheduled(self.schedule, previous)
            if moment is None or moment - dt_util.as_local(self.deadline) > LOOK_AHEAD_REACH:
                break
            later_target = self.schedule_targets.get(WEEKDAYS[moment.weekday()], later_target)
            # Taken to be back on the charger in the evening after a ready-by time.
            back = max(previous, previous.replace(hour=VEHICLE_BACK_HOUR, minute=0))
            later.append((dt_util.as_utc(moment), later_target, used, dt_util.as_utc(back)))
            used = self.schedule_usage.get(WEEKDAYS[moment.weekday()], 0.0)
            previous = moment
        if not later:
            return target
        pool = prices + self._estimates(prices, later[-1][0])
        # Only as far as there are prices, published or estimated.
        known_until = max((slot.end for slot in pool), default=now)
        later = [item for item in later if item[0] <= known_until]
        if not later:
            return target
        level = look_ahead_level(
            pool,
            now,
            self.deadline,
            target,
            later,
            effective,
            self._capacity(),
            self.settings["power_kw"],
            self._efficiency(),
            taper=self._taper(),
            forecast_margin=self._forecast_margin(),
        )
        floor = target if raised else max(target, effective)
        if level < floor + LOOK_AHEAD_MIN_POINTS:
            return target
        self._look_ahead_for = self.deadline
        level = round(level, 1)
        data["look_ahead"] = {
            "target_percentage": level,
            "deadlines": [
                {"deadline": moment.isoformat(), "target_percentage": goal, "usage_percentage": use}
                for moment, goal, use, _ in later
            ],
        }
        return level

    def _grace(self) -> timedelta:
        return timedelta(minutes=number(self.settings.get("deadline_grace_minutes", 60), 0, 720))

    def _reconcile_cheap(self, now: datetime, data: dict[str, Any], after_deadline=False):
        """Without a deadline: to the target in the hours at or below the cheap price,
        cheapest first. In the cheap-only mode, or once the deadline passed when chosen."""
        soc, effective, prices = self._read(now, include_prices=True)
        target = (
            self.cheap_after_deadline_target
            if after_deadline and not self.energy_mode
            else self._goal_target()
        )
        if after_deadline:
            data["target_percentage"] = target
        planning_target = effective if self._target_reached(effective, target) else target
        # With the forecast the cheap-only mode also waits for a cheaper hour expected
        # later; estimated hours never start charging.
        pool = prices + self._estimates(prices, now + FORECAST_REACH)
        data["forecast_warning"] = self.forecast_warning if self.use_forecast else None
        known_until = max((slot.end for slot in pool), default=now)
        plan = make_plan(
            pool,
            now,
            max(known_until, now + timedelta(minutes=1)),
            effective,
            planning_target,
            self._capacity(),
            self.settings["power_kw"],
            self._efficiency(),
            max_price=self.cheap_price,
            taper=None if self.energy_mode else self._taper(),
            forecast_margin=self._forecast_margin(),
        )
        data.update(plan.as_dict(self.settings["power_kw"]))
        data.update(self._battery_details(now, soc, effective))
        data["planning_method"] = "cheap_after_deadline" if after_deadline else "cheap_only"
        data["plan_is_provisional"] = True
        estimated_target_reached = target < 100 and self._target_reached(effective, target)
        desired = plan.charging_at(now) and not (
            self._target_reached(soc, target) or estimated_target_reached
        )
        self._clear_active_run()
        if self._target_reached(soc, target) or estimated_target_reached:
            status = "target_reached"
            if estimated_target_reached and not self._target_reached(soc, target):
                data["target_reached_estimated"] = True
        elif desired:
            status = "charging"
        elif target >= 100 and effective >= target:
            status = "awaiting_soc_confirmation"
        elif plan.slots:
            status = "scheduled"
        else:
            status = "waiting_for_cheap_price"
        data["status"] = status if self.enabled or status == "target_reached" else "preview"
        data["plan_status"] = status
        return desired, prices

    def _choose_plan(self, prices, now, effective, data, goal=None) -> tuple[Plan, bool]:
        """Return the plan to follow and whether published prices reach the deadline."""
        threshold = self.settings.get("max_price_eur_kwh", 0.20)
        goal = self._goal_target() if goal is None else goal
        planning_target = effective if self._target_reached(effective, goal) else goal
        args = (
            now,
            self.deadline,
            effective,
            planning_target,
            self._capacity(),
            self.settings["power_kw"],
            self._efficiency(),
        )
        # The slow last part of a charge needs extra time (not in energy mode).
        taper = None if self.energy_mode else self._taper()
        threshold_plan = make_plan(prices, *args, max_price=threshold, taper=taper)
        full_plan = make_plan(prices, *args, taper=taper)
        safety_hours = max(1.0, threshold_plan.required_kwh / self.settings["power_kw"] * 1.5)
        safety_mode = (self.deadline - now).total_seconds() / 3600 <= safety_hours
        data["price_threshold_eur_kwh"] = threshold
        data["threshold_safety_mode"] = safety_mode
        data["forecast_status"] = self.forecaster.status if self.use_forecast else "off"
        data["forecast_error"] = None
        data["forecast_error_code"] = (
            forecast_error_code(self.forecaster.error) if self.use_forecast else None
        )
        if self.use_forecast:
            # Kept current even when the plan doesn't need the forecast: the forecast
            # sensor shows its estimates in all-in prices only with a calibration.
            with contextlib.suppress(ForecastUnavailable):
                self._calibrate_forecast(prices)
        data["forecast_warning"] = self.forecast_warning if self.use_forecast else None
        # Once prices are known continuously through the deadline, use the
        # normal least-cost plan. Near the deadline, use any published price.
        if full_plan.coverage_complete or safety_mode:
            data["planning_method"] = "published_prices"
            return full_plan, full_plan.coverage_complete
        if self.use_forecast:
            # Plan over published and estimated prices together. Estimated
            # hours never start charging; they only show whether waiting for
            # unpublished prices is likely to be cheaper.
            try:
                estimated = self._estimate_forecast(prices, self.deadline)
            except ForecastUnavailable as err:
                data["forecast_error"] = str(err)
                data["forecast_error_code"] = forecast_error_code(str(err))
            else:
                data["planning_method"] = "forecast"
                return (
                    make_plan(
                        prices + estimated,
                        *args,
                        taper=taper,
                        forecast_margin=self._forecast_margin(),
                    ),
                    False,
                )
        # The threshold limits provisional planning while future prices are
        # unknown, and is the fallback when the forecast is unavailable.
        data["planning_method"] = "threshold"
        return threshold_plan, False

    def _reconcile_deadline(self, now: datetime, data: dict[str, Any]):
        grace_minutes = number(self.settings.get("deadline_grace_minutes", 60), 0, 720)
        extension_until = self.deadline + timedelta(minutes=grace_minutes)
        after_deadline = now >= self.deadline
        soc, effective, prices = self._read(now, include_prices=not after_deadline)
        # Before the deadline, raised where charging ahead for the next ones is cheaper.
        target = (
            self._goal_target()
            if after_deadline
            else self._look_ahead(now, effective, prices, data)
        )
        plan_context = (
            tuple((slot.start, slot.end, slot.price) for slot in prices),
            self.deadline,
            target,
            self.settings.get("max_price_eur_kwh", 0.20),
            self.use_forecast,
        )
        plan, coverage_complete = self._choose_plan(prices, now, effective, data, target)
        data.update(plan.as_dict(self.settings["power_kw"]))
        data.update(self._battery_details(now, soc, effective))
        data["deadline_grace_minutes"] = grace_minutes
        data["deadline_extension_until"] = (
            extension_until.isoformat() if grace_minutes > 0 else None
        )

        planned_now = plan.charging_at(now)
        estimated_target_reached = target < 100 and self._target_reached(effective, target)
        awaiting_soc_confirmation = (
            target >= 100
            and not self._target_reached(soc, target)
            and effective >= target
            and self._credit_kwh > 0
            and self._active_charge_until is not None
        )
        data["soc_confirmation_until"] = None
        if awaiting_soc_confirmation:
            # The energy estimate must not end an active session before the
            # car itself reports the requested SOC. Keep charging in a short
            # rolling window, but for at most SOC_CONFIRMATION_LIMIT, so a
            # car limit below the target or a rounded sensor cannot keep
            # charging outside the plan until the deadline.
            if self._soc_confirmation_since is None:
                self._soc_confirmation_since = now
            confirmation_until = self._soc_confirmation_since + SOC_CONFIRMATION_LIMIT
            if now < confirmation_until:
                planned_now = True
                self._active_charge_until = min(now + timedelta(minutes=5), confirmation_until)
                data["soc_confirmation_until"] = confirmation_until.isoformat()
            else:
                planned_now = False
                self._active_charge_until = None
                self._active_plan_context = None
        elif planned_now:
            continuous_end = None
            for slot in (s for s in plan.slots if not s.estimated):
                if slot.start <= now < slot.end:
                    continuous_end = slot.end
                elif continuous_end is not None and slot.start <= continuous_end:
                    continuous_end = max(continuous_end, slot.end)
                elif continuous_end is not None:
                    break
            if continuous_end is not None:
                self._active_charge_until = continuous_end
                self._active_plan_context = plan_context
                self._replan_stop_time = None
        elif (
            self._active_charge_until is not None
            and now < self._active_charge_until
            and plan_context == self._active_plan_context
        ):
            # Keep an already-started continuous run stable. A new SOC report
            # or replanning must not create an off/on cycle at an hourly
            # price boundary.
            planned_now = True
            self._replan_stop_time = None
        elif self._active_charge_until is not None and now < self._active_charge_until:
            # Price/deadline updates can arrive in several HA state changes.
            # Give the new plan one short settling window so an adjacent block
            # is not interrupted by an intermediate calculation. A real changed
            # plan still stops afterwards.
            if self._replan_stop_time is None:
                self._replan_stop_time = now
            if now - self._replan_stop_time < REPLAN_SETTLE:
                planned_now = True
            else:
                self._clear_active_run()
        else:
            self._clear_active_run()

        charger_state = self.hass.states.get(self.settings["charger_entity"])
        active_session = (
            charger_state is not None and charger_state.state == "on"
        ) or self._command is True
        extension_active = (
            after_deadline
            and grace_minutes > 0
            and now < extension_until
            and not self._target_reached(soc, target)
            and not estimated_target_reached
            and active_session
        )
        desired = ((planned_now and not after_deadline) or extension_active) and not (
            self._target_reached(soc, target) or estimated_target_reached
        )
        data["deadline_extension_active"] = extension_active
        if extension_active:
            self._active_charge_until = extension_until
        data["active_charge_until"] = (
            self._active_charge_until.isoformat() if self._active_charge_until else None
        )
        if self._target_reached(soc, target) or estimated_target_reached:
            self._clear_active_run()
            status = "target_reached"
            if estimated_target_reached and not self._target_reached(soc, target):
                data["target_reached_estimated"] = True
        elif extension_active:
            status = "charging_overtime"
        elif after_deadline:
            self._clear_active_run()
            status = "deadline_passed"
        elif effective >= target:
            status = "awaiting_soc_confirmation"
        elif desired:
            # The car is actively being asked to charge. The underlying price
            # plan may still be provisional, but that should not hide the
            # current charging state.
            status = "charging"
        elif plan.shortfall_kwh > 0.001:
            status = "insufficient_time" if coverage_complete else "waiting_for_prices"
        elif not coverage_complete:
            status = "provisional_plan"
        else:
            status = "scheduled"
        data["plan_is_provisional"] = not coverage_complete
        if self.cheap_before_deadline and not after_deadline and not self.energy_mode:
            extra = self._cheap_extra(now, prices, plan, soc, effective, target, data)
            if extra and extra.charging_at(now) and not desired:
                desired = True
                status = "charging"
            elif extra and extra.slots and status == "target_reached":
                status = "scheduled"
        data["status"] = status if self.enabled or status == "target_reached" else "preview"
        data["plan_status"] = status
        return desired, prices

    def _cheap_extra(self, now, prices, plan, soc, effective, target, data) -> Plan | None:
        """Cheap hours before the deadline: past the day's target, up to the target after
        the deadline, in published hours at or below the cheap price the plan doesn't use."""
        goal = self.cheap_after_deadline_target
        start = max(effective, target)
        if goal <= target or self._target_reached(soc, goal) or self._target_reached(start, goal):
            return None
        used = [(slot.start, slot.end) for slot in plan.slots]
        free = [
            slot
            for slot in prices
            if not slot.estimated
            and slot.price <= self.cheap_price
            and not any(slot.start < end and begin < slot.end for begin, end in used)
        ]
        if not free:
            return None
        extra = make_plan(
            free,
            now,
            self.deadline,
            start,
            goal,
            self._capacity(),
            self.settings["power_kw"],
            self._efficiency(),
            max_price=self.cheap_price,
            taper=self._taper(),
        )
        if not extra.slots:
            return None
        rows = extra.as_dict(self.settings["power_kw"])
        data["slots"] = sorted(data["slots"] + rows["slots"], key=lambda slot: slot["start"])
        data["cheap_extra_kwh"] = rows["planned_grid_kwh"]
        data["cheap_extra_target_percentage"] = goal
        data["estimated_cost_eur"] = round(
            (data.get("estimated_cost_eur") or 0) + rows["estimated_cost_eur"], 4
        )
        return extra

    def _price_at(self, now: datetime, prices: list[Slot]) -> float | None:
        if not prices:
            try:
                prices = self._prices()
            except (ValueError, TypeError, KeyError, OverflowError):
                return None
        for slot in prices:
            if slot.start <= now < slot.end:
                return slot.price
        return None

    def _update_session(
        self,
        now: datetime,
        prices: list[Slot],
        charging_requested: bool,
        control_enabled: bool,
        plan_status: str,
    ) -> None:
        """Account measured grid energy and its cost per charging session."""
        session = self.session
        active = session is not None and session.get("active")
        if not active and charging_requested:
            session = self.session = {
                "active": True,
                "started": now.isoformat(),
                "ended": None,
                "energy_kwh": 0.0,
                "cost_eur": 0.0,
                "cost_complete": True,
            }
            active = True
        if not active:
            return
        if self._interval_kwh > 0:
            price = self._price_at(now, prices)
            session["energy_kwh"] = round(session["energy_kwh"] + self._interval_kwh, 4)
            if price is None:
                session["cost_complete"] = False
            else:
                session["cost_eur"] = round(session["cost_eur"] + self._interval_kwh * price, 4)
        if not control_enabled or plan_status in SESSION_END_STATUSES:
            session["active"] = False
            session["ended"] = now.isoformat()
            self._log_session(session)

    def _log_session(self, session: dict[str, Any]) -> None:
        """Keep a finished session; one that charged nothing isn't worth keeping."""
        if session.get("energy_kwh", 0) < 0.05:
            return
        if any(entry["started"] == session["started"] for entry in self.session_log):
            return
        self.session_log.append(
            {
                "started": session["started"],
                "ended": session.get("ended"),
                "energy_kwh": round(session["energy_kwh"], 3),
                "cost": round(session["cost_eur"], 4),
                "cost_complete": session.get("cost_complete", True),
                "currency": self.currency,
            }
        )

    async def _async_import_recorded_sessions(self) -> None:
        """Once: add the sessions the recorder still has (its history of the
        session cost sensor) to the log, so they are kept for good too."""
        if self._sessions_imported or "recorder" not in self.hass.config.components:
            return
        from homeassistant.components.recorder import get_instance, history
        from homeassistant.helpers import entity_registry as er

        entity_id = er.async_get(self.hass).async_get_entity_id(
            "sensor", DOMAIN, f"{self.entry.entry_id}_session_cost"
        )
        if entity_id is None:
            return
        start = dt_util.utcnow() - timedelta(days=366)
        try:
            found = await get_instance(self.hass).async_add_executor_job(
                partial(
                    history.state_changes_during_period,
                    self.hass,
                    start,
                    entity_id=entity_id,
                    include_start_time_state=True,
                )
            )
        except Exception:  # noqa: BLE001 - the import is a bonus; never block charging
            _LOGGER.warning("Could not read earlier charging sessions from the recorder")
            return
        added = self.import_sessions(found.get(entity_id, []))
        self._sessions_imported = True
        self.store.async_delay_save(self._save_data, 1)
        _LOGGER.info("Imported %d earlier charging sessions from the recorder", added)

    def import_sessions(self, states: list[State]) -> int:
        """Finished sessions from recorded states of the session cost sensor.

        A session appears many times while it runs; its last record has the totals.
        """
        last: dict[str, State] = {}
        for state in states:
            started = state.attributes.get("started")
            if started:
                last[started] = state
        known = {entry["started"] for entry in self.session_log}
        added = 0
        for started, state in last.items():
            attributes = state.attributes
            if started in known or attributes.get("active") or not attributes.get("ended"):
                continue
            try:
                cost = float(state.state)
                energy = float(attributes.get("energy_kwh") or 0)
            except ValueError:
                continue
            if energy < 0.05:
                continue
            self.session_log.append(
                {
                    "started": started,
                    "ended": attributes["ended"],
                    "energy_kwh": round(energy, 3),
                    "cost": round(cost, 4),
                    "cost_complete": attributes.get("cost_complete", True),
                    "currency": state.attributes.get("unit_of_measurement") or self.currency,
                }
            )
            added += 1
        self.session_log.sort(key=lambda entry: entry["started"])
        return added

    def add_sessions(self, sessions: list[dict[str, Any]]) -> int:
        """Add sessions from elsewhere; ones already in the log are skipped."""
        known = {timestamp(entry["started"]) for entry in self.session_log}
        added = 0
        for session in sessions:
            started = dt_util.as_utc(session["started"])
            if started in known or session["energy_kwh"] < 0.05:
                continue
            entry = {
                "started": started.isoformat(),
                "ended": dt_util.as_utc(session["ended"]).isoformat(),
                "energy_kwh": round(session["energy_kwh"], 3),
                "cost": round(session["cost"], 4),
                "cost_complete": session.get("cost_complete", True),
                "currency": session.get("currency") or self.currency,
            }
            if session.get("reconstructed"):
                entry["reconstructed"] = True
            self.session_log.append(entry)
            known.add(started)
            added += 1
        self.session_log.sort(key=lambda entry: timestamp(entry["started"]))
        self.store.async_delay_save(self._save_data, 1)
        return added

    def average_price_paid(self, days: int = 60) -> float | None:
        """What a kWh from the grid cost on average in the recent charging sessions."""
        since = dt_util.utcnow() - timedelta(days=days)
        energy = cost = 0.0
        for entry in self.session_log:
            if not entry.get("cost_complete", True) or timestamp(entry["started"]) < since:
                continue
            energy += entry["energy_kwh"]
            cost += entry["cost"]
        return cost / energy if energy >= 1 else None

    def trips_response(self, limit: int) -> dict[str, Any]:
        """For the get_trips action; energy and cost only where the battery's size is known."""
        if self.trips is None:
            return {"trips": [], "total": 0}
        if self.energy_mode:
            return self.trips.response(limit)
        return self.trips.response(
            limit,
            capacity_kwh=self.settings["capacity_kwh"],
            efficiency=self.settings["efficiency"],
            price=self.average_price_paid(),
            currency=self.currency,
        )

    def sessions_response(self) -> dict[str, Any]:
        """For the get_sessions action: the log, and the running session if any."""
        running = None
        if self.session and self.session.get("active"):
            running = {
                "started": self.session["started"],
                "energy_kwh": round(self.session["energy_kwh"], 3),
                "cost": round(self.session["cost_eur"], 4),
                "cost_complete": self.session.get("cost_complete", True),
                "currency": self.currency,
            }
        return {"sessions": list(self.session_log), "running": running}

    def _update_repair_issue(
        self, now: datetime, data: dict[str, Any], control_enabled: bool
    ) -> None:
        """Raise a repair issue when an input or control problem persists."""
        problem = data["status"] if data["status"] in ("input_error", "control_error") else None
        if not control_enabled:
            problem = None
        if problem != self._problem:
            self._problem, self._problem_since = problem, now
        issue_id = f"{problem}_{self.entry.entry_id}" if problem else None
        if self._issue_id and self._issue_id != issue_id:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
            self._issue_id = None
        if problem and not self._issue_id and now - self._problem_since >= REPAIR_DELAY:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=problem,
                translation_placeholders={
                    "title": self.entry.title,
                    "error": str(data.get("error")),
                },
            )
            self._issue_id = issue_id

    async def _control(self, desired: bool, now: datetime, force: bool = False) -> str | None:
        if desired and self._load_management_waiting():
            # Wallbox reports its pause/resume switch as off during Power Boost.
            # It owns this pause and resumes itself; repeated starts are rejected.
            self._load_management_release = now + LOAD_MANAGEMENT_SETTLE
            self._command = None
            self._command_time = None
            self._command_attempt_time = None
            return "waiting_for_power"
        charger = self.hass.states.get(self.settings["charger_entity"])
        if (
            desired
            and self._load_management_settling(now)
            and (charger is None or charger.state != "on")
        ):
            # Status and switch updates can arrive separately when Wallbox resumes.
            return "waiting_for_power"
        if desired:
            unlock_status = await self._ensure_unlocked(now)
            if unlock_status is not None:
                return unlock_status
        entity_id = self.settings["charger_entity"]
        state = self.hass.states.get(entity_id)
        wanted = "on" if desired else "off"
        actual = state.state if state else "unavailable"
        # The car and charger may need time to wake up and complete their
        # handshake. Keep that normal transition separate from a real failure.
        if actual == wanted:
            self._command = None
            self._command_time = None
            self._command_attempt_time = None
            return None
        if actual not in ("on", "off"):
            return "waiting_for_car" if desired else None
        if self._command != desired:
            self._command = desired
            self._command_time = now
            self._command_attempt_time = None
        # Some chargers (Wallbox) refuse to pause while the car draws nothing,
        # e.g. when it is full, and keep showing the switch as on. After one
        # attempt, don't insist and don't report it: nothing flows. Once power
        # flows again, the pause is sent (and checked) as usual.
        idle_stop = not desired and not force and self._charger_idle() and not self.bike
        if idle_stop and self._command_attempt_time is not None:
            return IDLE_STOP

        pending = "starting_charge" if desired else "stopping_charge"
        # After the confirmation timeout the command is reported as an error,
        # but it keeps being retried so the charger recovers on its own.
        if not force and now - self._command_time >= CONFIRM_TIMEOUT:
            pending = f"Charger did not confirm {wanted} within 5 minutes; retrying"
        should_send = (
            force
            or self._command_attempt_time is None
            or now - self._command_attempt_time >= RETRY_INTERVAL
        )
        if not should_send:
            return pending

        self._command_attempt_time = now
        try:
            async with asyncio.timeout(30):
                await self.hass.services.async_call(
                    "switch", f"turn_{wanted}", {"entity_id": entity_id}, blocking=True
                )
        except (HomeAssistantError, TimeoutError):
            if idle_stop:
                return IDLE_STOP
            return f"Charger did not accept {wanted}; will retry"
        return pending

    async def _ensure_unlocked(self, now: datetime) -> str | None:
        """Unlock the charger before the first start request."""
        entity_id = self.settings.get("lock_entity")
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        actual = state.state if state is not None else "unavailable"
        if actual == "unlocked":
            self._unlock_command_time = None
            self._unlock_attempt_time = None
            return None
        if actual in ("unknown", "unavailable"):
            return "waiting_for_car"
        if self._unlock_command_time is None:
            self._unlock_command_time = now
            self._unlock_attempt_time = None
        pending = "unlocking_charger"
        if now - self._unlock_command_time >= CONFIRM_TIMEOUT:
            pending = "Charger lock did not confirm unlocked within 5 minutes; retrying"
        if self._unlock_attempt_time is None or now - self._unlock_attempt_time >= RETRY_INTERVAL:
            self._unlock_attempt_time = now
            try:
                async with asyncio.timeout(30):
                    await self.hass.services.async_call(
                        "lock", "unlock", {"entity_id": entity_id}, blocking=True
                    )
            except (HomeAssistantError, TimeoutError):
                return "Charger did not accept unlock; will retry"
        return pending

    def _charger_idle(self) -> bool:
        """The latest fresh power reading shows no charging."""
        return (
            not self._power_report_old
            and self._sample_time is not None
            and (self._sample_power < min(IDLE_POWER_KW, 0.1 * self.settings["power_kw"]))
        )

    async def _update_lock(self, now: datetime, requested: bool) -> None:
        """Lock the charger once when the plan stops charging.

        Only the moment the plan stops counts: a charger unlocked by hand while
        the plan isn't charging stays unlocked. Switching automatic charging or
        charging now off by hand leaves the lock alone.
        """
        stopped = self._charge_requested and not requested and not self._stopped_by_user
        self._charge_requested = requested
        self._stopped_by_user = False
        if requested or not self.settings.get("lock_entity"):
            self._lock_pending = False
            return
        if stopped:
            self._lock_pending = True
            self._lock_pending_since = now
            self._lock_attempt_time = None
        if not self._lock_pending:
            return
        # Lock once the charger has stopped: a locked charger may refuse the
        # pause. If it never confirms, lock anyway: locked, it can't charge.
        charger = self.hass.states.get(self.settings["charger_entity"])
        stopped_charging = charger is None or charger.state != "on" or self._charger_idle()
        waited = now - (self._lock_pending_since or now) >= CONFIRM_TIMEOUT
        if not stopped_charging and not waited:
            return
        entity_id = self.settings["lock_entity"]
        state = self.hass.states.get(entity_id)
        if state is not None and state.state == "locked":
            self._lock_pending = False
            return
        if state is None or state.state in ("unknown", "unavailable"):
            return  # try again once the lock is back
        if self._lock_attempt_time is not None and now - self._lock_attempt_time < RETRY_INTERVAL:
            return
        self._lock_attempt_time = now
        try:
            async with asyncio.timeout(30):
                await self.hass.services.async_call(
                    "lock", "lock", {"entity_id": entity_id}, blocking=True
                )
        except (HomeAssistantError, TimeoutError):
            _LOGGER.warning("The charger could not be locked after charging; will retry")
            return
        self._lock_pending = False
        self._unlock_command_time = None
        self._unlock_attempt_time = None

    async def _shutdown(self, event: Event) -> None:
        # A one-time listener is already removed once it has fired.
        self._stop_unsub = None
        await self.async_stop()

    async def async_stop(self) -> None:
        async with self._lock:
            self._stopping = True
            for unsub in self._unsubs:
                unsub()
            self._unsubs.clear()
            if self._stop_unsub is not None:
                self._stop_unsub()
                self._stop_unsub = None
            if self._forecast_unsub is not None:
                self._forecast_unsub()
                self._forecast_unsub = None
            if self.trips is not None:
                await self.trips.async_stop()
            if self.enabled or self.immediate_charging:
                error = await self._control(False, dt_util.utcnow(), force=True)
                if error and error not in PENDING_STATUSES:
                    _LOGGER.warning("Integration stopped: %s. Check the charger", error)
            if self._issue_id:
                ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
                self._issue_id = None
            await self.store.async_save(self._save_data())
