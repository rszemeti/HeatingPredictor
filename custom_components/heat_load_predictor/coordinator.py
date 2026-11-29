"""Coordinator: fetch the forecast, run the model, hold the results."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    BATTERY_DEFAULTS,
    CONF_BASELOAD,
    CONF_BATTERY_ENABLED,
    CONF_BATTERY_KWH,
    CONF_CHARGE_KW,
    CONF_CHEAP_WINDOWS,
    CONF_DISCHARGE_KW,
    CONF_DISCHARGE_THRESHOLD,
    CONF_DISCHARGE_WINDOWS,
    CONF_EXPORT_LIMIT,
    CONF_MIN_SOC,
    CONF_RESERVE_SOC,
    CONF_SOC_ENTITY,
    CONF_CHEAP_TOLERANCE,
    CONF_HOUSE_LOAD,
    CONF_SOLAR_POWER,
    CONF_STORAGE_MODE_ENTITY,
    CONF_HP_SINCE,
    CONF_LEARN_DAYS,
    CONF_LOAD_MARGIN,
    CONF_CHARGE_STRATEGY,
    CONF_RATES_TODAY,
    CONF_EXPORT_RATES_TODAY,
    CONF_GRID_IMPORT_ENERGY,
    CONF_GRID_EXPORT_ENERGY,
    CONF_EXPORT_RATES_TOMORROW,
    CONF_EXPORT_MARGIN,
    CONF_ROUND_TRIP,
    CONF_RATES_TOMORROW,
    CONF_SOLAR_CONFIDENCE,
    CONF_SOLAR_HEADROOM,
    CONF_SOLAR_TODAY,
    CONF_SOLAR_TOMORROW,
    CONF_CAPACITY,
    CONF_COP_CURVE,
    CONF_GAINS,
    CONF_HEAT_LOSS,
    CONF_HORIZON,
    CONF_INDOOR,
    CONF_MAX_OUTPUT_CURVE,
    CONF_PERIOD,
    CONF_PREHEAT,
    CONF_STANDBY,
    CONF_WEATHER,
    DEFAULT_HORIZON,
    DEFAULT_PERIOD,
    DOMAIN,
    LEARN_EVERY_HOURS,
    SOLAR_CONFIDENCE_FIELD,
    SOLAR_HIGH_FIELD,
    CONF_ROOM_FORECAST,
    WRITE_LEAD_MINUTES,
    STORAGE_VERSION,
    VERSION,
    CONF_EMITTER_K,
    CONF_EMITTER_N,
    CONF_FLOW_LPM,
    CONF_FLOW_MAX,
    CONF_FLOW_MIN,
    CONF_HP_FLOW,
    CONF_HP_FLOW_RATE,
    CONF_HP_HEAT,
    CONF_HP_LEARN_DAYS,
    CONF_HP_OUTDOOR,
    CONF_HP_FLOW_TARGET,
    CONF_CORR_I,
    CONF_CORR_P,
    FLOW_WRITE_MIN_MINUTES,
    CONF_HP_POWER,
    CONF_HP_RETURN,
    CONF_HP_ROOM,
    FLOW_DEFAULTS,
)
from . import flowlaw
from .learn import base_profile, half_hour_means, slot_of
from .planner import BatteryParams, _later, cheap_ranges, make_plan, occurrences, parse_windows
from .model import (
    HouseParams,
    align_down,
    default_schedule,
    forecast_interpolator,
    nudge_forecast,
    parse_curve,
    schedule_temp,
    simulate,
    validate_schedule,
)

_LOGGER = logging.getLogger(__name__)


def _to_c(value: float, unit: str | None) -> float:
    if unit and unit != UnitOfTemperature.CELSIUS:
        return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
    return value


class HeatLoadCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Runs the heating load model on a schedule."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.period = int(entry.options.get(CONF_PERIOD, DEFAULT_PERIOD))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {entry.title}",
            update_interval=timedelta(minutes=min(15, self.period)),
        )
        self._store: Store[dict] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        # Things worth keeping over a restart: the flow correction's integral
        # and the last good weather forecast.
        self._state_store: Store[dict] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}.state")
        self._weather_cache: list[tuple[datetime, float]] = []
        self._weather_cache_at: datetime | None = None
        self.weather_note: str | None = None
        self._grid_today: dict | None = None
        self.outdoor_now: dict | None = None
        self.schedule: dict = default_schedule()
        # Modelled indoor temperature from the last run, (UTC time, °C), used
        # as the starting point when there's no indoor sensor.
        self._last_tin: list[tuple[datetime, float]] = []
        self._battery_error: str | None = None
        # Learned baseload: (48 half-hourly kW values, days of data, when).
        self._profile: tuple[list[float], float, datetime] | None = None
        # The battery planner's inputs and output from the last run.
        self.plan_inputs: dict | None = None
        # Flow planning: what's been learned from the heat pump, and when.
        self._flow_learned: flowlaw.Learned | None = None
        self._flow_learned_at: datetime | None = None
        self._flow_house: flowlaw.HouseFit | None = None
        self._flow_status = "not run yet"
        self._flow_correction = 0.0
        self._daily_cop: list[dict] = []
        self._cop_totals: dict = {}
        self._daily_cop_at: datetime | None = None
        # Flow control (the switch): off unless turned on.
        self.flow_control = False
        self.flow_restore_to: float | None = None
        self._flow_written: float | None = None
        self._flow_written_at: datetime | None = None
        self._flow_control_status = "off"
        self._flow_following = False   # the pump is on the plan (for the correction)
        self._flow_off_at: datetime | None = None
        self._flow_last_err = 0.0      # last non-zero room error (for crossing)
        self._flow_corr_at: datetime | None = None
        self._warned_gas: set[str] = set()

    # ---------------------------------------------------------------- schedule

    @callback
    def async_watch_battery_inputs(self) -> Callable[[], None]:
        """Rebuild a failed battery plan as soon as its inputs come back.

        At start-up the inverter's SOC sensor (or the solar forecast) may not
        exist yet; rather than wait for the next scheduled update, refresh when
        one of them changes while the plan is unavailable.
        """
        o = self.config_entry.options
        ids = [o.get(k) for k in (CONF_SOC_ENTITY, CONF_SOLAR_TODAY, CONF_SOLAR_TOMORROW)]
        ids = [i for i in ids if i]
        if not o.get(CONF_BATTERY_ENABLED) or not ids:
            return lambda: None

        soc_id = o.get(CONF_SOC_ENTITY)

        @callback
        def _changed(event: Event) -> None:
            plan = (self.data or {}).get("battery")
            if plan is not None and "error" not in plan:
                return
            new = event.data.get("new_state")
            if event.data.get("entity_id") == soc_id:
                try:
                    float(new.state if new else "x")
                except ValueError:
                    return  # still not a number; wait for one
            self.hass.async_create_task(self.async_request_refresh())

        return async_track_state_change_event(self.hass, ids, _changed)

    async def async_load_schedule(self) -> None:
        stored = await self._store.async_load()
        if stored:
            try:
                self.schedule = validate_schedule(stored)
            except (ValueError, KeyError, TypeError) as err:
                _LOGGER.warning("Stored schedule invalid (%s); using default", err)
        await self._async_load_state()

    async def _async_load_state(self) -> None:
        try:
            st = await self._state_store.async_load() or {}
        except Exception as err:  # noqa: BLE001 - a fresh start is fine
            _LOGGER.debug("No saved state: %s", err)
            return
        now = dt_util.utcnow()
        at = dt_util.parse_datetime(str(st.get("correction_at") or ""))
        if at and now - at < timedelta(hours=6):
            self._flow_correction = max(-5.0, min(5.0, float(st.get("correction", 0.0))))
        wat = dt_util.parse_datetime(str(st.get("weather_at") or ""))
        if wat and now - wat < timedelta(hours=12):
            pts = []
            for t, v in st.get("weather") or []:
                when = dt_util.parse_datetime(t)
                if when is not None:
                    pts.append((when, float(v)))
            self._weather_cache, self._weather_cache_at = pts, wat

    async def async_save_state_now(self) -> None:
        await self._state_store.async_save(self._state_data())

    def _state_data(self) -> dict:
        return {
            "correction": self._flow_correction,
            "correction_at": dt_util.utcnow().isoformat(),
            "weather": [(t.isoformat(), v) for t, v in self._weather_cache],
            "weather_at": self._weather_cache_at.isoformat() if self._weather_cache_at else None,
        }

    def _save_state(self) -> None:
        self._state_store.async_delay_save(self._state_data, 60)

    async def async_set_schedule(self, schedule: dict) -> dict:
        cleaned = validate_schedule(schedule)  # raises ValueError
        self.schedule = cleaned
        await self._store.async_save(cleaned)
        await self.async_refresh()
        return cleaned

    # ---------------------------------------------------------------- forecast

    async def _async_forecast_points(self) -> list[tuple[datetime, float]]:
        """The weather forecast; if the weather entity is down (Met.no has
        outages), the last good forecast for up to 12 hours rather than
        stopping every plan."""
        try:
            points = await self._async_fetch_forecast_points()
        except UpdateFailed as err:
            now = dt_util.utcnow()
            cached = [p for p in self._weather_cache if p[0] >= now - timedelta(hours=1)]
            if (self._weather_cache_at and now - self._weather_cache_at < timedelta(hours=12)
                    and len(cached) >= 2 and max(p[0] for p in cached) > now + timedelta(hours=6)):
                if self.weather_note is None:
                    _LOGGER.warning("%s; using the forecast from %s", err,
                                    dt_util.as_local(self._weather_cache_at).strftime("%H:%M"))
                self.weather_note = (f"{err}; using the forecast from "
                                     f"{dt_util.as_local(self._weather_cache_at):%H:%M}")
                return await self._async_nudge(cached)
            # Last resort: the heat pump's own outdoor reading, held flat.
            measured = await self._async_outdoor_measured()
            if measured is None:
                raise
            if self.weather_note is None or "held flat" not in self.weather_note:
                _LOGGER.warning("%s and no recent forecast; using the outdoor sensor, held flat", err)
            self.weather_note = f"{err}; no recent forecast, so the outdoor sensor's {measured:.1f} °C held flat"
            horizon_h = int(self.config_entry.options.get(CONF_HORIZON, DEFAULT_HORIZON))
            self.outdoor_now = {"measured": round(measured, 1), "forecast": None, "difference": None}
            return [(now - timedelta(hours=1), measured), (now + timedelta(hours=horizon_h + 1), measured)]
        if self.weather_note:
            _LOGGER.info("Weather forecast available again")
        self.weather_note = None
        self._weather_cache, self._weather_cache_at = points, dt_util.utcnow()
        self._save_state()
        return await self._async_nudge(points)

    async def _async_outdoor_measured(self) -> float | None:
        """The heat pump's outdoor sensor, averaged over the last 30 minutes
        (the unit's own airflow and defrosts move a single reading about)."""
        eid = self.config_entry.options.get(CONF_HP_OUTDOOR)
        if not eid:
            return None
        if "recorder" in self.hass.config.components:
            from homeassistant.components.recorder.statistics import statistics_during_period
            from homeassistant.helpers.recorder import get_instance

            now = dt_util.utcnow()

            def fetch() -> dict:
                return statistics_during_period(
                    self.hass, now - timedelta(minutes=35), None, {eid}, "5minute",
                    {"temperature": "°C"}, {"mean"})
            try:
                rows = (await get_instance(self.hass).async_add_executor_job(fetch)).get(eid, [])
                vals = [r["mean"] for r in rows if r.get("mean") is not None]
                if len(vals) >= 3:
                    return sum(vals) / len(vals)
            except Exception as err:  # noqa: BLE001 - fall back to the current reading
                _LOGGER.debug("No outdoor statistics: %s", err)
        return self._num(eid, "°C")

    async def _async_nudge(self, points: list[tuple[datetime, float]]) -> list[tuple[datetime, float]]:
        """Start the forecast from the heat pump's outdoor reading, fading
        back to the forecast over three hours. Ignored if it's wildly out
        (more than 6 °C off the forecast: a fault, not the weather)."""
        measured = await self._async_outdoor_measured()
        if measured is None:
            self.outdoor_now = None
            return points
        now = dt_util.utcnow()
        forecast_now = forecast_interpolator(points)(now)
        if abs(measured - forecast_now) > 6:
            self.outdoor_now = {"measured": round(measured, 1), "forecast": round(forecast_now, 1),
                                "difference": round(measured - forecast_now, 1),
                                "used": False}
            return points
        nudged, bias = nudge_forecast(points, now, measured)
        self.outdoor_now = {"measured": round(measured, 1), "forecast": round(forecast_now, 1),
                            "difference": round(bias, 1), "used": True}
        return nudged

    async def _async_fetch_forecast_points(self) -> list[tuple[datetime, float]]:
        entity_id = self.config_entry.options[CONF_WEATHER]
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            raise UpdateFailed(f"{entity_id} is unavailable")
        unit = self.hass.config.units.temperature_unit
        points: list[tuple[datetime, float]] = []

        current = state.attributes.get("temperature")
        if current is not None:
            current_unit = state.attributes.get("temperature_unit", unit)
            points.append((dt_util.utcnow(), _to_c(float(current), current_unit)))

        forecast: list[dict] = []
        for kind in ("hourly", "twice_daily", "daily"):
            try:
                resp = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": entity_id, "type": kind},
                    blocking=True,
                    return_response=True,
                )
            except HomeAssistantError as err:
                _LOGGER.debug("%s forecast not available from %s: %s", kind, entity_id, err)
                continue
            forecast = (resp or {}).get(entity_id, {}).get("forecast") or []
            if forecast:
                if kind != "hourly":
                    _LOGGER.info("%s has no hourly forecast; using %s", entity_id, kind)
                break

        for item in forecast:
            when = dt_util.parse_datetime(str(item.get("datetime")))
            temp = item.get("temperature")
            if when is None or temp is None:
                continue
            points.append((dt_util.as_utc(when), _to_c(float(temp), unit)))
        if len(points) < 2:
            raise UpdateFailed(f"No usable forecast from {entity_id}")
        return points

    def _indoor_temp(self) -> float | None:
        entity_id = self.config_entry.options.get(CONF_INDOOR)
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        try:
            value = float(state.state)
        except ValueError:
            return None
        return _to_c(value, state.attributes.get("unit_of_measurement"))

    # ---------------------------------------------------------------- update

    def _params(self) -> HouseParams:
        o = self.config_entry.options
        return HouseParams(
            heat_loss_w_per_k=float(o[CONF_HEAT_LOSS]),
            thermal_capacity_kwh_per_k=float(o[CONF_CAPACITY]),
            internal_gains_w=float(o[CONF_GAINS]),
            standby_w=float(o[CONF_STANDBY]),
            cop_curve=parse_curve(o[CONF_COP_CURVE]),
            capacity_curve=parse_curve(o[CONF_MAX_OUTPUT_CURVE]),
            preheat=bool(o.get(CONF_PREHEAT, True)),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        points = await self._async_forecast_points()
        outdoor = forecast_interpolator(points)
        last_forecast = max(p[0] for p in points)

        now_local = dt_util.now()
        start = dt_util.as_utc(align_down(now_local, self.period))
        horizon_h = int(self.config_entry.options.get(CONF_HORIZON, DEFAULT_HORIZON))
        end = min(start + timedelta(hours=horizon_h), max(last_forecast, start) + timedelta(hours=1))
        periods = max(1, int((end - start).total_seconds() // (self.period * 60)))

        schedule = self.schedule

        def target(when: datetime) -> float:
            return schedule_temp(schedule, dt_util.as_local(when))

        indoor = self._indoor_temp()
        if indoor is not None:
            t_in0 = indoor
        else:
            t_in0 = self._carried_tin(start)
            if t_in0 is None:
                t_in0 = target(start)

        results = simulate(
            start=start,
            periods=periods,
            period_minutes=self.period,
            outdoor_temp=outdoor,
            target_temp=target,
            t_in_start=t_in0,
            params=self._params(),
        )
        self._last_tin = [(results[0].start, results[0].t_in_start)] + [
            (r.end, r.t_in_end) for r in results
        ]
        data = summarise(results, now_local, self.period, indoor is not None)
        await self._async_maybe_learn_flow()
        await self._async_maybe_daily_cop()
        data["daily_cop"] = self._daily_cop
        data["cop_totals"] = self._cop_totals
        data["flow"] = self._plan_flow(results, data, now_local, target)
        await self._async_control_flow(data["flow"])
        if self.config_entry.options.get(CONF_BATTERY_ENABLED):
            await self._async_maybe_learn()
        o = self.config_entry.options
        if o.get(CONF_BATTERY_ENABLED):
            await self._async_grid_today()
            data["battery"] = self._plan_battery(results, now_local)
        return data

    async def _async_grid_today(self) -> None:
        """Today's actual grid import and export so far, and what they cost
        and earned at each half-hour's price, from the grid energy totals
        (their recorded readings, on a 5-minute grid)."""
        o = self.config_entry.options
        ids = {"import": o.get(CONF_GRID_IMPORT_ENERGY), "export": o.get(CONF_GRID_EXPORT_ENERGY)}
        ids = {k: v for k, v in ids.items() if v}
        self._grid_today = None
        if not ids or "recorder" not in self.hass.config.components:
            return
        try:
            h = await self._async_history(ids, hours=25, step_min=5)
        except Exception as err:  # noqa: BLE001 - the plan matters more
            _LOGGER.debug("No grid energy history: %s", err)
            return
        midnight = dt_util.as_utc(dt_util.start_of_local_day())
        t0 = dt_util.parse_datetime(h["start"])
        step = timedelta(minutes=h["step_minutes"])
        prices = {"import": self._rates(),
                  "export": self._rates((CONF_EXPORT_RATES_TODAY, CONF_EXPORT_RATES_TOMORROW))}
        out: dict[str, Any] = {"upto": None}
        for k in ids:
            vals = h["series"][k]
            kwh = cost = 0.0
            priced = True
            for j in range(1, len(vals)):
                a_, b_ = vals[j - 1], vals[j]
                start = t0 + step * j                  # this step runs start..start+step
                if start < midnight or not isinstance(a_, (int, float)) or not isinstance(b_, (int, float)):
                    continue
                ch = b_ - a_
                if ch <= 0:                            # no change, or the total reset
                    continue
                price = next((p_ for s_, e_, p_ in prices[k]
                              if dt_util.as_utc(s_) <= start < dt_util.as_utc(e_)), None)
                kwh += ch
                if price is None:
                    priced = False
                else:
                    cost += ch * price
            out[f"{k}_kwh"], out[f"{k}_money"] = kwh, (cost if priced else None)
        out["upto"] = dt_util.utcnow()
        self._grid_today = out

    # ---------------------------------------------------------------- flow

    def _num(self, entity_id: str | None, unit_to: str | None = None) -> float | None:
        """A sensor's numeric value, in kW for power and °C for temperature."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return None
        try:
            v = float(state.state)
        except ValueError:
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit_to == "kW" and unit == "W":
            return v / 1000
        if unit_to == "°C":
            return _to_c(v, unit)
        return v

    def _plan_flow(self, results: list, data: dict, now_local: datetime, target) -> dict:
        """Advisory flow temperature for each period (nothing is written)."""
        o = {**FLOW_DEFAULTS, **self.config_entry.options}
        learned = self._flow_learned or flowlaw.Learned()
        lpm = self._num(o.get(CONF_HP_FLOW_RATE))
        lpm_source = "sensor"
        if lpm is None or lpm < 2:
            lpm, lpm_source = float(o[CONF_FLOW_LPM]), "setting"
        k = learned.k or float(o[CONF_EMITTER_K])
        p = flowlaw.FlowParams(
            k=k, n=float(o[CONF_EMITTER_N]), flow_lpm=lpm,
            flow_min=float(o[CONF_FLOW_MIN]), flow_max=float(o[CONF_FLOW_MAX]),
        )
        # Live correction: a slow integral of (target - room). The forecast
        # already starts from the measured room temperature; this only takes
        # out a steady bias (radiators or heat loss a bit off).
        # PI on (target - room): only while the heat pump is following the plan
        # (Flow control on), and only once the target has been steady for two
        # hours (not during a scheduled warm-up or cool-down, which the plan
        # already allows for). A 0.1 °C dead band for the room sensor's steps.
        # About 2 °C of flow per °C of room error, the integral adding 1 °C of
        # flow per °C of error per hour.
        room = self._num(o.get(CONF_HP_ROOM), "°C") or self._indoor_temp()
        now_utc = dt_util.utcnow()
        t_now = target(now_utc)
        k_p, k_i = float(o[CONF_CORR_P]), float(o[CONF_CORR_I])
        settled = all(abs(target(now_utc - timedelta(minutes=m)) - t_now) < 0.05
                      for m in (30, 60, 90, 120))
        err = 0.0
        if room is not None and settled:
            e = t_now - room
            err = 0.0 if abs(e) <= 0.05 else e - (0.05 if e > 0 else -0.05)
        # The integral is held (and saved) while Flow control is off, over a
        # restart, or when a run can't confirm the pump is following; it's
        # cleared only after six hours off.
        if not self.flow_control or not self._flow_following:
            err = 0.0
        elif self._flow_corr_at is not None and err:
            # The room has crossed the target: the build-up that got it there
            # is now too much (the house responds slowly), so halve it once
            # rather than unwinding it slowly. 13 Nov: +2.8 °C built over a
            # low day kept the room 0.3 °C high all evening.
            if self._flow_correction * err < 0 and self._flow_last_err * err <= 0:
                self._flow_correction *= 0.5
            dt_h = min(1.0, (now_utc - self._flow_corr_at).total_seconds() / 3600)
            self._flow_correction = max(-5.0, min(5.0, self._flow_correction + k_i * err * dt_h))
            self._save_state()
        if err:
            self._flow_last_err = err
        self._flow_corr_at = now_utc
        correction = (max(-6.0, min(6.0, self._flow_correction + k_p * err))
                      if self.flow_control else 0.0)

        house = self._flow_house
        if house:
            per_h = (results[1].start - results[0].start).total_seconds() / 3600 if len(results) > 1 else 0.5
            def setback(r) -> bool:
                # The schedule stepped down within the last six hours.
                t0 = dt_util.as_utc(r.start)
                return any(target(t0 - timedelta(minutes=30 * k)) > r.t_target + 0.25
                           for k in range(1, 13))
            flows = flowlaw.plan_house_flows(
                [(r.t_target, r.t_in_start, r.t_in_end, r.t_out, r.heat_kw, setback(r)) for r in results],
                house, p, correction, per_h)
        else:
            rows = [(r.heat_kw, (r.t_in_start + r.t_in_end) / 2) for r in results]
            flows = flowlaw.plan_flows(rows, p, correction)
        cop_model = learned.cop
        plan = []
        for r, f, row in zip(results, flows, data["periods"]):
            row["flow"] = f
            row["heat_kw"] = round(r.heat_kw, 2)
            item = {"start": dt_util.as_local(r.start).isoformat(), "flow": f,
                    "heat_kw": round(r.heat_kw, 2)}
            if cop_model and f is not None:
                cop = flowlaw.cop_at(cop_model, r.t_out, f)
                item["cop_learned"] = round(cop, 2)
                item["elec_kwh_learned"] = round(r.heat_kwh / cop, 3)
            plan.append(item)
        h = learned.heat_loss_w_per_k or float(self.config_entry.options.get(CONF_HEAT_LOSS, 200))
        gains = float(self.config_entry.options.get(CONF_GAINS, 400)) / 1000
        t_room = target(now_utc)
        return {
            "now": flows[0] if flows else None,
            "idle_now": bool(flows) and flows[0] is None,
            "plan": plan,
            "correction": round(correction, 2),
            "weather_note": self.weather_note,
            "outdoor_now": self.outdoor_now,
            "correction_parts": {"proportional": round(k_p * err, 2) if self.flow_control else 0.0,
                                 "integral": round(self._flow_correction, 2),
                                 "room_error": round(err, 2), "target_steady": settled},
            "emitter_k": round(k, 4),
            "emitter_k_from": "learned" if learned.k else "setting",
            "flow_rate_lpm": round(lpm, 1),
            "flow_rate_from": lpm_source,
            "heat_loss_w_per_k": round(h),
            "heat_loss_from": "learned" if learned.heat_loss_w_per_k else "setting",
            "room": None if room is None else round(room, 2),
            "room_entity": o.get(CONF_HP_ROOM) or self.config_entry.options.get(CONF_INDOOR),
            "target_now": round(t_room, 2),
            "curve_from": "history" if house else "settings",
            "learn_status": self._flow_status,
            "house_fit": house.as_dict() if house else None,
            "water_law": (
                [{"outdoor": t, "flow": round(house.flow(t_room, t), 1)} for t in (-10, -5, 0, 5, 10, 15)]
                if house else
                [{"outdoor": t, "flow": f} for t, f in flowlaw.water_law(h, gains, t_room, k, p.n, lpm)]),
            "holds_target_down_to": round(
                house.holds_down_to(t_room, p.flow_max) if house else
                flowlaw.balance_point(h, gains, t_room, k, p.n, lpm, p.flow_max), 1),
            "learned": learned.as_dict(),
            "learned_at": self._flow_learned_at.isoformat() if self._flow_learned_at else None,
        }

    # ------------------------------------------------------------ flow control

    def _flow_target_state(self) -> tuple[str | None, Any]:
        eid = self.config_entry.options.get(CONF_HP_FLOW_TARGET)
        return eid, (self.hass.states.get(eid) if eid else None)

    async def _async_write_flow(self, eid: str, value: float) -> None:
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": eid, "value": value}, blocking=True)
        self._flow_written, self._flow_written_at = value, dt_util.utcnow()
        _LOGGER.info("Flow control: %s -> %s °C", eid, value)

    async def async_set_flow_control(self, on: bool) -> None:
        """Called by the switch. On: remember the pump's flow target so it can
        be put back. Off: put it back."""
        eid, st = self._flow_target_state()
        if on and not self.flow_control:
            try:
                self.flow_restore_to = float(st.state) if st else None
            except ValueError:
                self.flow_restore_to = None
            self._flow_written_at = None          # write straight away
        if not on and self.flow_control and eid and self.flow_restore_to is not None:
            try:
                await self._async_write_flow(eid, self.flow_restore_to)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Flow control: couldn't put back %s: %s", eid, err)
        # A brief pause keeps the correction; after six hours off it starts
        # afresh (as after a restart). 7 Nov: off and on for a moment lost it.
        now = dt_util.utcnow()
        if not on and self.flow_control:
            self._flow_off_at = now
        if on and not self.flow_control:
            if self._flow_off_at and now - self._flow_off_at > timedelta(hours=6):
                self._flow_correction = 0.0
                self._save_state()
            self._flow_off_at = None
            self._flow_corr_at = None     # don't count the time it was off
        self.flow_control = on
        if not on:
            self._flow_control_status = "off"
        await self.async_request_refresh()

    async def _async_control_flow(self, flow: dict) -> None:
        """Write the planned flow for now to the heat pump, if Flow control is on.

        Only when it has changed by at least a step, at most once per run,
        and only with a live room reading (the correction depends on it)."""
        flow["control"] = self._flow_control_info()
        self._flow_following = False
        if not self.flow_control:
            self._flow_control_status = "off"
            flow["control"] = self._flow_control_info()
            return
        o = {**FLOW_DEFAULTS, **self.config_entry.options}
        eid, st = self._flow_target_state()
        status = None
        if not eid:
            status = "holding: set the heat pump flow target entity in Flow temperature planning"
        elif st is None or st.state in ("unavailable", "unknown"):
            status = "holding: the heat pump's flow target is unavailable"
        elif (self._num(o.get(CONF_HP_ROOM), "°C") or self._indoor_temp()) is None:
            status = "holding: no room temperature reading"
        if status:
            self._flow_control_status = status
            flow["control"] = self._flow_control_info()
            return
        attrs = st.attributes
        step = float(attrs.get("step") or 0.5)
        lo = max(float(o[CONF_FLOW_MIN]), float(attrs.get("min", -100)))
        hi = min(float(o[CONF_FLOW_MAX]), float(attrs.get("max", 100)))
        # Idle: the lowest flow, so the heat pump stops on its own.
        want = flow["now"] if flow["now"] is not None else lo
        want = round(min(hi, max(lo, want)) / step) * step
        want = round(want, 2)
        try:
            cur = float(st.state)
        except ValueError:
            cur = None
        now = dt_util.utcnow()
        if cur is not None and abs(want - cur) < max(step, 0.5) - 1e-6:
            self._flow_control_status = f"holding {cur:g} °C (plan {want:g} °C)"
            self._flow_following = True
        elif self._flow_written_at and now - self._flow_written_at < timedelta(minutes=FLOW_WRITE_MIN_MINUTES):
            self._flow_control_status = f"waiting to write {want:g} °C (wrote recently)"
            self._flow_following = True
        else:
            try:
                await self._async_write_flow(eid, want)
                self._flow_following = True
                self._flow_control_status = f"wrote {want:g} °C" + (" (idle)" if flow["now"] is None else "")
            except Exception as err:  # noqa: BLE001 - never let control break the forecast
                self._flow_control_status = f"write failed: {err}"
                _LOGGER.warning("Flow control: couldn't write %s: %s", eid, err)
        flow["control"] = self._flow_control_info()

    def _flow_control_info(self) -> dict:
        return {
            "on": self.flow_control,
            "status": self._flow_control_status,
            "entity": self.config_entry.options.get(CONF_HP_FLOW_TARGET),
            "last_written": self._flow_written,
            "last_written_at": self._flow_written_at.isoformat() if self._flow_written_at else None,
            "restore_to": self.flow_restore_to,
        }

    async def _async_history(self, ids: dict[str, str], hours: int = 48, step_min: int = 5,
                             attrs: dict[str, tuple[str, str]] | None = None) -> dict:
        """Recent history on a 5-minute grid (the value at the end of each
        step: the last reading so far). Numbers stay numbers; anything else
        (a mode, say) is kept as text. `attrs` maps a name to (entity,
        attribute) for values kept in an attribute."""
        from homeassistant.components.recorder import history
        from homeassistant.helpers.recorder import get_instance

        attrs = attrs or {}
        ids = {k: v for k, v in ids.items() if v}
        attrs = {k: v for k, v in attrs.items() if v[0]}
        end = dt_util.utcnow()
        start = end - timedelta(hours=hours)

        def fetch() -> tuple[dict, dict]:
            plain = history.get_significant_states(
                self.hass, start, end + timedelta(minutes=1), list(ids.values()),
                significant_changes_only=False, minimal_response=True, no_attributes=True) if ids else {}
            full = history.get_significant_states(
                self.hass, start, end + timedelta(minutes=1), list({e for e, _ in attrs.values()}),
                significant_changes_only=False) if attrs else {}
            return plain, full

        plain, full = await get_instance(self.hass).async_add_executor_job(fetch)

        def value(v):
            try:
                return round(float(v), 3)
            except (TypeError, ValueError):
                return None if v in (None, "unknown", "unavailable") else v

        def changes_of(states, attr: str | None = None) -> list:
            out = []
            for st in states:
                if isinstance(st, dict):
                    val = st.get("state")
                    when = st.get("last_changed")
                    when = dt_util.parse_datetime(when) if isinstance(when, str) else (
                        dt_util.utc_from_timestamp(st["last_changed_ts"]) if "last_changed_ts" in st else None)
                else:
                    val = st.attributes.get(attr) if attr else st.state
                    when = st.last_updated if attr else st.last_changed
                if when is not None:
                    out.append((when, value(val)))
            return sorted(out, key=lambda c: c[0])

        n = hours * 60 // step_min

        def grid(changes: list) -> list:
            out, j, cur = [], 0, None
            for i in range(n):
                t = start + timedelta(minutes=step_min * (i + 1))
                while j < len(changes) and changes[j][0] <= t:
                    cur = changes[j][1]
                    j += 1
                out.append(cur)
            return out

        series = {name: grid(changes_of(plain.get(eid, []))) for name, eid in ids.items()}
        for name, (eid, attr) in attrs.items():
            series[name] = grid(changes_of(full.get(eid, []), attr))
        entities = {**ids, **{k: f"{e} ({a})" for k, (e, a) in attrs.items()}}
        return {"start": start.isoformat(), "step_minutes": step_min, "entities": entities,
                "note": "value at the end of each step (last reading so far)", "series": series}

    def _own_entity(self, platform: str, key: str) -> str | None:
        from homeassistant.helpers import entity_registry as er
        return er.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{self.config_entry.entry_id}_{key}")

    async def async_flow_history(self, hours: int = 48, step_min: int = 5) -> dict:
        """The heat pump's and the room's recent history, for the download."""
        o = self.config_entry.options
        return await self._async_history({
            "room": o.get(CONF_HP_ROOM) or o.get(CONF_INDOOR),
            "outdoor": o.get(CONF_HP_OUTDOOR),
            "flow": o.get(CONF_HP_FLOW), "return": o.get(CONF_HP_RETURN),
            "flow_rate": o.get(CONF_HP_FLOW_RATE),
            "heat": o.get(CONF_HP_HEAT), "electricity": o.get(CONF_HP_POWER),
            "pump_flow_target": o.get(CONF_HP_FLOW_TARGET),
            "planned_flow": self._own_entity("sensor", "flow_target"),
            "room_target": self._own_entity("sensor", "room_target"),
        }, hours, step_min)

    async def async_battery_history(self, hours: int = 48, step_min: int = 5) -> dict:
        """What the battery, solar and house actually did, and the storage mode
        planned and set, for the download."""
        o = self.config_entry.options
        return await self._async_history({
            "battery_soc": o.get(CONF_SOC_ENTITY),
            "house_load": o.get(CONF_HOUSE_LOAD),
            "solar_power": o.get(CONF_SOLAR_POWER),
            "inverter_mode": o.get(CONF_STORAGE_MODE_ENTITY),
        }, hours, step_min, attrs={
            "planned_mode": (self._own_entity("sensor", "battery_plan"), "storage_mode"),
        })

    async def _async_maybe_daily_cop(self) -> None:
        """Heat out, electricity in and COP for each of the last 7 days and
        today so far, and totals over the last 7 and 30 whole days, from the
        heat pump's hourly statistics (mean kW over an hour is that hour's
        kWh). Every 30 minutes."""
        o = self.config_entry.options
        heat_id, elec_id = o.get(CONF_HP_HEAT), o.get(CONF_HP_POWER)
        if not (heat_id and elec_id) or "recorder" not in self.hass.config.components:
            self._daily_cop = []
            return
        now = dt_util.utcnow()
        if self._daily_cop_at and now - self._daily_cop_at < timedelta(minutes=30):
            return
        from homeassistant.components.recorder.statistics import statistics_during_period
        from homeassistant.helpers.recorder import get_instance

        start = dt_util.start_of_local_day() - timedelta(days=30)

        def fetch() -> dict:
            return statistics_during_period(
                self.hass, dt_util.as_utc(start), None, {heat_id, elec_id}, "hour",
                {"power": "kW"}, {"mean"})

        try:
            stats = await get_instance(self.hass).async_add_executor_job(fetch)
        except Exception as err:  # noqa: BLE001 - never let this break the forecast
            _LOGGER.warning("Couldn't read heat pump statistics for daily COP: %s", err)
            return
        days: dict[str, list[float]] = {}
        for idx, eid in enumerate((heat_id, elec_id)):
            for r in stats.get(eid, []):
                if r.get("mean") is None:
                    continue
                d = dt_util.as_local(dt_util.utc_from_timestamp(r["start"])).date().isoformat()
                days.setdefault(d, [0.0, 0.0, 0, 0])
                days[d][idx] += max(0.0, r["mean"])
                days[d][2 + idx] += 1
        out = []
        today = dt_util.now().date().isoformat()
        for d in sorted(days):
            heat, elec, nh, ne = days[d]
            out.append({
                "date": d,
                "heat_kwh": round(heat, 1),
                "elec_kwh": round(elec, 1),
                "cop": round(heat / elec, 2) if elec >= 0.2 and nh and ne else None,
                "hours": min(nh, ne),
                "today": d == today,
            })
        self._daily_cop = out[-8:]
        past = [d for d in out if not d["today"]]

        def total(n: int) -> dict:
            span = past[-n:]
            heat = sum(d["heat_kwh"] for d in span)
            elec = sum(d["elec_kwh"] for d in span)
            return {"heat_kwh": round(heat, 1), "elec_kwh": round(elec, 1),
                    "cop": round(heat / elec, 2) if elec >= 0.2 else None,
                    "days": len(span), "hours": sum(d["hours"] for d in span),
                    "from": span[0]["date"] if span else None}
        self._cop_totals = {"last_7_days": total(7), "last_30_days": total(30)}
        self._daily_cop_at = now

    async def _async_maybe_learn_flow(self) -> None:
        o = self.config_entry.options
        missing = [name for key, name in (
            (CONF_HP_FLOW, "flow temperature"), (CONF_HP_OUTDOOR, "outdoor temperature"),
        ) if not o.get(key)]
        if not (o.get(CONF_HP_ROOM) or o.get(CONF_INDOOR)):
            missing.append("room temperature")
        if missing:
            self._flow_status = ("set the heat pump's " + ", ".join(missing)
                                 + " sensor in Flow temperature planning")
            return
        if "recorder" not in self.hass.config.components:
            self._flow_status = "needs the recorder"
            return
        if self._flow_learned_at and dt_util.utcnow() - self._flow_learned_at < timedelta(
                hours=LEARN_EVERY_HOURS):
            return
        try:
            self._flow_learned = await self._async_learn_flow()
            self._flow_learned_at = dt_util.utcnow()
            if self._flow_learned:
                _LOGGER.info("Learned from the heat pump: %s", self._flow_learned.as_dict())
            if self._flow_house:
                _LOGGER.info("Learned the flow curve from history: %s", self._flow_house.as_dict())
        except Exception as err:  # noqa: BLE001 - never let learning break the forecast
            self._flow_status = f"failed: {err}"
            _LOGGER.warning("Couldn't learn from the heat pump readings: %s", err)

    async def _async_learn_flow(self) -> flowlaw.Learned | None:
        """Half-hourly heat pump readings from statistics, then fit K, H, COP."""
        from homeassistant.components.recorder.statistics import statistics_during_period
        from homeassistant.helpers.recorder import get_instance

        o = {**FLOW_DEFAULTS, **self.config_entry.options}
        ids = {
            "heat": o.get(CONF_HP_HEAT), "elec": o.get(CONF_HP_POWER),
            "flow": o.get(CONF_HP_FLOW), "ret": o.get(CONF_HP_RETURN),
            "room": o.get(CONF_HP_ROOM) or o.get(CONF_INDOOR),
            "out": o.get(CONF_HP_OUTDOOR),
        }
        ids = {k: v for k, v in ids.items() if v}
        end = align_down(dt_util.now(), 30)
        start = end - timedelta(days=int(o[CONF_HP_LEARN_DAYS]))
        rec = get_instance(self.hass)

        def fetch(period: str) -> dict:
            return statistics_during_period(
                self.hass, dt_util.as_utc(start), dt_util.as_utc(end), set(ids.values()),
                period, {"power": "kW", "temperature": "°C"}, {"mean"},
            )

        five = await rec.async_add_executor_job(fetch, "5minute")
        hourly = await rec.async_add_executor_job(fetch, "hour")
        series = {}
        for key, eid in ids.items():
            series[key] = half_hour_means(
                [(dt_util.as_local(dt_util.utc_from_timestamp(r["start"])), r["mean"])
                 for r in five.get(eid, []) if r.get("mean") is not None],
                start, end,
            )
            # Older half-hours that only have hourly statistics.
            for r in hourly.get(eid, []):
                if r.get("mean") is None:
                    continue
                t = dt_util.as_local(dt_util.utc_from_timestamp(r["start"]))
                for half in (t, t + timedelta(minutes=30)):
                    if start <= half < end:
                        series[key].setdefault(half, r["mean"])
        empty = [ids[k] for k in ("flow", "room", "out") if not series.get(k)]
        if empty:
            self._flow_house = None
            self._flow_status = ("no history for " + ", ".join(empty)
                                 + " (the sensor needs state_class: measurement)")
            return None
        nan = float("nan")
        samples = {}
        for t, flow in series["flow"].items():
            room, out = series["room"].get(t), series["out"].get(t)
            if room is None or out is None:
                continue
            g = lambda k: series.get(k, {}).get(t)  # noqa: E731
            samples[t] = flowlaw.Sample(
                heat_kw=g("heat") if g("heat") is not None else nan,
                elec_kw=g("elec") if g("elec") is not None else 0.0,
                flow=flow, ret=g("ret") if g("ret") is not None else nan, room=room, out=out,
            )

        all_samples = samples
        samples = {t: s for t, s in samples.items()
                   if flowlaw.is_finite(s.heat_kw, s.ret)}
        learned = flowlaw.Learned()
        fit = flowlaw.fit_emitter(samples.values(), float(o[CONF_EMITTER_N]))
        if fit:
            learned.k, learned.k_samples = fit
        with_out = samples
        if with_out:
            hl = flowlaw.fit_heat_loss(
                flowlaw.runs_of(with_out),
                float(self.config_entry.options.get(CONF_GAINS, 400)) / 1000,
                float(self.config_entry.options.get(CONF_CAPACITY, 10)),
            )
            if hl:
                learned.heat_loss_w_per_k, learned.heat_loss_hours = hl
            if "elec" in series:
                cop = flowlaw.fit_cop(with_out.values())
                if cop:
                    learned.cop, learned.cop_samples = cop

        # The flow curve from history (flow, room, outdoor): the level from
        # history; the slope too if it agrees with the radiator and heat loss
        # figures (learned from the heat meter where possible).
        samples = all_samples
        h_ref = learned.heat_loss_w_per_k or float(o.get(CONF_HEAT_LOSS, 200))
        k_ref = learned.k or float(o[CONF_EMITTER_K])
        ref_from = "the heat meter" if learned.k and learned.heat_loss_w_per_k else "the settings"
        gains = float(o.get(CONF_GAINS, 400)) / 1000
        outs = [s.out for s in samples.values()]
        s_ref = flowlaw.model_slope(
            h_ref, gains, 21.0, k_ref, float(o[CONF_EMITTER_N]),
            float(o[CONF_FLOW_LPM]), sum(outs) / len(outs) if outs else 5.0)
        self._flow_house = flowlaw.fit_house(samples, s_ref)
        hours = len(samples) / 2
        if self._flow_house:
            self._flow_status = (f"learned from {self._flow_house.hours:.0f} h of history"
                                 + (f" (slope from {ref_from}, level from history)"
                                    if self._flow_house.mode == "anchored" else ""))
        else:
            self._flow_status = f"only {hours:.0f} h of usable history so far; needs about a day"
        return learned

    def _carried_tin(self, when: datetime) -> float | None:
        """Previous run's modelled indoor temperature at `when`, if it covers it."""
        pts = self._last_tin
        if len(pts) < 2 or not pts[0][0] <= when <= pts[-1][0]:
            return None
        for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
            if t0 <= when <= t1:
                span = (t1 - t0).total_seconds()
                return v0 if span <= 0 else v0 + (v1 - v0) * (when - t0).total_seconds() / span
        return None

    # ---------------------------------------------------------------- battery

    def _solar_slots(self, field: str = "pv_estimate") -> tuple[list[tuple[datetime, float]], bool]:
        """Solcast-style half-hour slots (start, kW) from today/tomorrow sensors.

        `field` picks the estimate; if a slot lacks it, the median is used.
        """
        slots, found, _ = self._solar_slots_with(field)
        return slots, found

    def _solar_slots_with(self, field: str) -> tuple[list[tuple[datetime, float]], bool, bool]:
        """As `_solar_slots`, plus whether any slot actually had `field`."""
        slots: list[tuple[datetime, float]] = []
        found = has_field = False
        for key in (CONF_SOLAR_TODAY, CONF_SOLAR_TOMORROW):
            entity_id = self.config_entry.options.get(key)
            state = self.hass.states.get(entity_id) if entity_id else None
            items = (state.attributes.get("detailedForecast") if state else None) or []
            for item in items:
                start = item.get("period_start")
                when = start if isinstance(start, datetime) else dt_util.parse_datetime(str(start))
                if when is None:
                    continue
                try:
                    kw = float(item.get(field, item.get("pv_estimate", 0)) or 0)
                except (TypeError, ValueError):
                    continue
                slots.append((dt_util.as_utc(when), kw))
                found = True
                has_field = has_field or field in item
        return slots, found, has_field

    async def _async_maybe_learn(self) -> None:
        """Relearn the baseload profile if it's missing or stale."""
        o = self.config_entry.options
        if not o.get(CONF_HOUSE_LOAD) or "recorder" not in self.hass.config.components:
            return
        if self._profile and dt_util.utcnow() - self._profile[2] < timedelta(hours=LEARN_EVERY_HOURS):
            return
        try:
            learned = await self._async_learn_profile()
        except Exception as err:  # noqa: BLE001 - never let learning break the plan
            _LOGGER.warning("Couldn't learn the house load profile: %s", err)
            learned = None
        if learned:
            self._profile = (learned[0], learned[1], dt_util.utcnow())
            p = learned[0]
            _LOGGER.info(
                "Learned house baseload from %.1f days of %s: average %.2f kW, "
                "17:00-19:00 %.2f kW, 02:00-05:00 %.2f kW",
                learned[1], o[CONF_HOUSE_LOAD], sum(p) / len(p),
                sum(p[34:38]) / 4, sum(p[4:10]) / 6,
            )

    async def _async_learn_profile(self) -> tuple[list[float], float] | None:
        """House load history minus modelled heat pump use, by half-hour of day."""
        from homeassistant.components.recorder.history import state_changes_during_period
        from homeassistant.components.recorder.statistics import statistics_during_period
        from homeassistant.helpers.recorder import get_instance

        o = {**BATTERY_DEFAULTS, **self.config_entry.options}
        load_id = o[CONF_HOUSE_LOAD]
        weather_id = o[CONF_WEATHER]
        end = align_down(dt_util.now(), 30)
        start = end - timedelta(days=int(o[CONF_LEARN_DAYS]))
        rec = get_instance(self.hass)

        def fetch(period: str) -> list:
            rows = statistics_during_period(
                self.hass, dt_util.as_utc(start), dt_util.as_utc(end), {load_id},
                period, {"power": "kW"}, {"mean"},
            )
            return rows.get(load_id, [])

        five = await rec.async_add_executor_job(fetch, "5minute")
        hourly = await rec.async_add_executor_job(fetch, "hour")
        house = half_hour_means(
            [(dt_util.as_local(dt_util.utc_from_timestamp(r["start"])), r["mean"])
             for r in five if r.get("mean") is not None],
            start, end,
        )
        # Older half-hours that only have hourly statistics.
        for r in hourly:
            if r.get("mean") is None:
                continue
            t = dt_util.as_local(dt_util.utc_from_timestamp(r["start"]))
            for half in (t, t + timedelta(minutes=30)):
                if start <= half < end:
                    house.setdefault(half, r["mean"])
        if not house:
            return None

        changes = await rec.async_add_executor_job(
            state_changes_during_period, self.hass, dt_util.as_utc(start), dt_util.as_utc(end),
            weather_id, False, False, None, True,
        )
        unit = self.hass.config.units.temperature_unit
        temps = []
        for st in changes.get(weather_id, []):
            t = st.attributes.get("temperature")
            if t is None:
                continue
            try:
                temps.append((st.last_updated, _to_c(float(t), st.attributes.get("temperature_unit", unit))))
            except (TypeError, ValueError):
                continue
        since = None
        if o.get(CONF_HP_SINCE):
            parsed = dt_util.parse_datetime(str(o[CONF_HP_SINCE]))
            if parsed is None:
                d = dt_util.parse_date(str(o[CONF_HP_SINCE]))
                parsed = datetime(d.year, d.month, d.day) if d else None
            if parsed is not None:
                since = dt_util.as_local(
                    parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_util.get_default_time_zone())
                )

        heat: dict[datetime, float] = {}
        if len(temps) >= 2:
            schedule = self.schedule

            def target(when: datetime) -> float:
                return schedule_temp(schedule, dt_util.as_local(when))

            start_utc = dt_util.as_utc(start)
            past = simulate(
                start=start_utc,
                periods=int((end - start).total_seconds() // 1800),
                period_minutes=30,
                outdoor_temp=forecast_interpolator(temps),
                target_temp=target,
                t_in_start=target(start_utc),
                params=self._params(),
            )
            heat = {dt_util.as_local(r.start): r.elec_kwh * 2 for r in past}
        elif since is None:
            _LOGGER.info("Not enough outdoor temperature history in %s to learn yet", weather_id)
            return None
        return base_profile(house, heat, heat_pump_since=since, min_days=1.0)

    def _baseload_kwh(self, starts: list[datetime], o: dict) -> tuple[list[float], str]:
        dt_h = self.period / 60
        if self._profile:
            prof, days, _ = self._profile
            return [prof[slot_of(t)] * dt_h for t in starts], f"learned from {days:.1f} days"
        return [float(o[CONF_BASELOAD]) * dt_h for _ in starts], f"fixed {float(o[CONF_BASELOAD]):.2f} kW"

    def _daily_money(self, plan, starts, price_in, price_out, now_local) -> list[dict]:
        """Per local day: grid import (kWh, £), export (kWh, £) and the net
        (export income less import cost; standing charges left out). Today
        is actual so far (if the grid energy totals are set) plus the plan
        for the rest. `complete` is false where a price or the forecast is
        missing for part of the day."""
        dt = timedelta(minutes=self.period)
        now_u = dt_util.utcnow()
        day_periods = int(24 * 60 / self.period)
        by: dict = {}
        for i, ((t, gi), (_, go)) in enumerate(zip(plan.grid_import, plan.grid_export)):
            lt = dt_util.as_local(t)
            d = by.setdefault(lt.date(), {"import_kwh": 0.0, "import_cost": 0.0, "export_kwh": 0.0,
                                          "export_income": 0.0, "periods": 0, "priced": True})
            # The current period has partly gone: count only what's left.
            frac = 1.0
            if t < now_u:
                frac = max(0.0, min(1.0, ((t + dt) - now_u) / dt))
            gi, go = gi * frac, go * frac
            d["import_kwh"] += gi
            d["export_kwh"] += go
            d["periods"] += 1
            pi = price_in[i] if price_in else None
            po = price_out[i] if price_out else None
            if pi is None and gi > 0.001:
                d["priced"] = False
            if po is None and go > 0.001 and self.config_entry.options.get(CONF_EXPORT_RATES_TODAY):
                d["priced"] = False
            d["import_cost"] += gi * (pi or 0.0)
            d["export_income"] += go * (po or 0.0)
        today = now_local.date()
        actual = getattr(self, "_grid_today", None)
        out = []
        for day in sorted(by):
            d = by[day]
            first_local = dt_util.start_of_local_day(day)
            complete = d["priced"] and (d["periods"] >= day_periods or (
                day == today and actual is not None))
            if day == today and actual is not None:
                for k, money in (("import", "import_cost"), ("export", "export_income")):
                    if actual.get(f"{k}_kwh") is not None:
                        d[f"{k}_kwh"] += actual[f"{k}_kwh"]
                        if actual.get(f"{k}_money") is None:
                            complete = False
                        else:
                            d[money] += actual[f"{k}_money"]
            elif day == today:
                complete = False                 # only from now on
            out.append({
                "date": day.isoformat(),
                "import_kwh": round(d["import_kwh"], 2),
                "import_cost": round(d["import_cost"], 2),
                "export_kwh": round(d["export_kwh"], 2),
                "export_income": round(d["export_income"], 2),
                "net": round(d["export_income"] - d["import_cost"], 2),
                "complete": bool(complete),
                "actual_until": actual["upto"].isoformat() if day == today and actual and actual.get("upto") else None,
                "from": None if day != today or actual else now_local.isoformat(),
                "starts": first_local.isoformat(),
            })
        return out

    def _rates(self, keys=(CONF_RATES_TODAY, CONF_RATES_TOMORROW)) -> list[tuple[datetime, datetime, float]]:
        """(start, end, price) periods from Octopus Energy rate event entities."""
        out: list[tuple[datetime, datetime, float]] = []
        for key in keys:
            entity_id = self.config_entry.options.get(key)
            if entity_id and "_gas_" in entity_id:
                # Gas is priced far below electricity: it would make the whole
                # day look cheap. Ignore it.
                if entity_id not in self._warned_gas:
                    self._warned_gas.add(entity_id)
                    _LOGGER.warning(
                        "Ignoring %s for cheap windows: it's a gas tariff. Set the "
                        "electricity rates event instead.", entity_id)
                continue
            state = self.hass.states.get(entity_id) if entity_id else None
            for r in (state.attributes.get("rates") if state else None) or []:
                try:
                    start, end = (
                        v if isinstance(v, datetime) else dt_util.parse_datetime(str(v))
                        for v in (r["start"], r["end"])
                    )
                    price = float(r["value_inc_vat"])
                except (KeyError, TypeError, ValueError):
                    continue
                if start and end:
                    out.append((dt_util.as_local(start), dt_util.as_local(end), price))
        return sorted(set(out), key=lambda r: dt_util.as_utc(r[0]))

    def _charge_ranges(
        self, o: dict, first: datetime, last: datetime
    ) -> tuple[list[tuple[datetime, datetime]] | None, str]:
        """Cheap windows from the tariff, with the fixed windows beyond its rates."""
        rates = self._rates()
        if not rates:
            return None, "fixed"
        ranges = cheap_ranges(rates, float(o[CONF_CHEAP_TOLERANCE]))
        covered_until = max(e for _, e, _ in rates)
        if covered_until < last:
            fixed = occurrences(parse_windows(o[CONF_CHEAP_WINDOWS]), "charge", first, last)
            ranges += [(f.start, f.end) for f in fixed if f.start >= covered_until]
        return ranges, "tariff"

    def _plan_battery(self, results: list, now_local: datetime) -> dict[str, Any]:
        o = {**BATTERY_DEFAULTS, **self.config_entry.options}
        soc_state = self.hass.states.get(o.get(CONF_SOC_ENTITY) or "")
        try:
            soc_now = float(soc_state.state) if soc_state else None
        except ValueError:
            soc_now = None
        if soc_now is None:
            error = (
                f"battery SOC from {o.get(CONF_SOC_ENTITY)} is "
                f"{soc_state.state if soc_state else 'missing'}; the plan will "
                "be made as soon as it reports a number"
            )
            if error != self._battery_error:
                _LOGGER.warning("Battery plan unavailable: %s", error)
            self._battery_error = error
            return {"error": error}
        if self._battery_error:
            _LOGGER.info("Battery plan available again")
        self._battery_error = None

        dt_h = self.period / 60
        starts = [dt_util.as_local(r.start) for r in results]
        base, base_source = self._baseload_kwh(starts, o)
        load = [r.elec_kwh + b for r, b in zip(results, base)]
        utc_starts = [dt_util.as_utc(t) for t in starts]
        slots, solar_ok = self._solar_slots()
        pv = solar_per_period(utc_starts, self.period, slots)
        field = SOLAR_CONFIDENCE_FIELD.get(o[CONF_SOLAR_CONFIDENCE], "pv_estimate")
        low_slots, _ = self._solar_slots(field)
        pv_low = solar_per_period(utc_starts, self.period, low_slots)
        # The room the storage mode keeps free for the peak: on the expected
        # forecast plus headroom (default; the plan reruns every 15 minutes, so
        # a sunnier day switches to Feed-in in time), or on Solcast's
        # optimistic estimate, which exports more on an ordinary day.
        pv_high = None
        if o.get(CONF_ROOM_FORECAST, "expected") == "optimistic":
            high_slots, _, has_high = self._solar_slots_with(SOLAR_HIGH_FIELD)
            pv_high = solar_per_period(utc_starts, self.period, high_slots) if has_high else None
        charge_ranges, charge_source = self._charge_ranges(
            o, starts[0], dt_util.as_local(utc_starts[-1] + timedelta(minutes=self.period))
        )
        params = BatteryParams(
            capacity_kwh=float(o[CONF_BATTERY_KWH]),
            min_soc=float(o[CONF_MIN_SOC]),
            reserve_soc=float(o[CONF_RESERVE_SOC]),
            export_limit_kw=float(o[CONF_EXPORT_LIMIT]),
            charge_power_kw=float(o[CONF_CHARGE_KW]),
            discharge_power_kw=float(o[CONF_DISCHARGE_KW]),
            discharge_threshold_soc=float(o[CONF_DISCHARGE_THRESHOLD]),
            solar_headroom_kwh=float(o[CONF_SOLAR_HEADROOM]),
            load_margin_pct=float(o[CONF_LOAD_MARGIN]),
            fill_cheap_windows=o.get(CONF_CHARGE_STRATEGY, "fill") != "minimum",
            export_margin=float(o.get(CONF_EXPORT_MARGIN, 3.0)) / 100,
            round_trip_efficiency=float(o.get(CONF_ROUND_TRIP, 90)) / 100,
        )
        # Each period's prices (£/kWh): for the daily costs, and (with an
        # export tariff) for selling from the battery.
        def per_period(rates):
            out = []
            for t in starts:
                tu = dt_util.as_utc(t)
                out.append(next((p_ for a_, b_, p_ in rates
                                 if dt_util.as_utc(a_) <= tu < dt_util.as_utc(b_)), None))
            return out
        price_in = per_period(self._rates())
        price_out = per_period(self._rates((CONF_EXPORT_RATES_TODAY, CONF_EXPORT_RATES_TOMORROW))) \
            if o.get(CONF_EXPORT_RATES_TODAY) else [None] * len(starts)
        import_price = export_price = None
        if any(v is not None for v in price_out) and any(v is not None for v in price_in):
            import_price, export_price = price_in, price_out
        plan = make_plan(
            starts=starts,
            period_minutes=self.period,
            load_kwh=load,
            pv_kwh=pv,
            pv_low_kwh=pv_low,
            pv_high_kwh=pv_high,
            soc_now=soc_now,
            params=params,
            charge_windows=parse_windows(o[CONF_CHEAP_WINDOWS]),
            discharge_windows=parse_windows(o[CONF_DISCHARGE_WINDOWS]),
            charge_ranges=charge_ranges,
            import_price=import_price,
            export_price=export_price,
        )
        # Everything the planner saw, for "Download planning data" on the card.
        self.plan_inputs = {
            "version": VERSION,
            "made_at": now_local.isoformat(),
            "time_zone": str(self.hass.config.time_zone),
            "period_minutes": self.period,
            "starts": [t.isoformat() for t in starts],
            "heat_kwh": [round(r.elec_kwh, 4) for r in results],
            "base_kwh": [round(b, 4) for b in base],
            "baseload_from": base_source,
            "load_kwh": [round(x, 4) for x in load],
            "pv_kwh": [round(x, 4) for x in pv],
            "pv_low_kwh": [round(x, 4) for x in pv_low],
            "solar_field_low": field,
            "pv_high_kwh": [round(x, 4) for x in pv_high] if pv_high is not None else None,
            "solar_slots": [(t.isoformat(), kw) for t, kw in slots],
            "soc_now": soc_now,
            "params": asdict(params),
            "cheap_windows": o[CONF_CHEAP_WINDOWS],
            "discharge_windows": o[CONF_DISCHARGE_WINDOWS],
            "charge_ranges": [(a.isoformat(), b.isoformat()) for a, b in charge_ranges]
            if charge_ranges is not None else None,
            "charge_windows_from": charge_source,
            "import_price": import_price,
            "export_price": export_price,
            "options": {k: v for k, v in o.items() if isinstance(v, (str, int, float, bool)) or v is None},
            "plan": {
                "windows": [w.as_dict() for w in plan.windows],
                "soc": [(t.isoformat(), round(v, 2)) for t, v in plan.soc],
                "modes": [(t.isoformat(), m) for t, m in plan.modes],
                "clipped": [(t.isoformat(), round(c, 3)) for t, c in plan.clipped],
            },
        }
        days = self._daily_money(plan, starts, price_in, price_out, now_local)
        # The plan is in UTC; from here on, times are for people: local.
        tz = now_local.tzinfo
        windows = [w.as_dict(tz) for w in plan.windows if w.end > now_local]
        # The next occurrence of each slot, keyed like "charge_1", "discharge_1".
        slots_next: dict[str, dict] = {}
        for w in windows:
            slots_next.setdefault(f"{w['kind']}_{w['slot']}", w)
        upcoming = [w for w in windows if w["enabled"]]
        nxt = upcoming[0] if upcoming else None
        if nxt:
            verb = "Charge" if nxt["kind"] == "charge" else "Discharge"
            when = dt_util.parse_datetime(nxt["start"])
            summary = f"{verb} to {nxt['target_soc']}% at {when:%H:%M}"
        else:
            summary = "No charging needed"
        # When the inverter next needs updating: shortly before the next window.
        lead = timedelta(minutes=WRITE_LEAD_MINUTES)
        writes = sorted(
            (dt_util.as_local(w.start - lead), f"{w.kind}_{w.slot}") for w in plan.windows
            if w.start - lead > now_local
        )
        next_write = writes[0][0] if writes else None
        next_write_slots = [k for t, k in writes if t == next_write]
        socs = [v for _, v in plan.soc]
        # Solar expected to be lost above the export limit with the battery
        # full, today and over the next 24 h: zero unless it can't be avoided.
        clip_today = sum(c for t, c in plan.clipped if dt_util.as_local(t).date() == now_local.date())
        clip_24h = sum(c for _, c in plan.clipped[: int(24 / dt_h)])
        modes = [(dt_util.as_local(t), m) for t, m in plan.modes]
        storage_mode = modes[0][1] if modes else "Self-Use"
        today = now_local.date()
        self_use_from = next(
            (t.isoformat() for t, m in modes if t.date() == today and m == "Self-Use"
             and all(m2 == "Self-Use" for t2, m2 in modes if t <= t2 and t2.date() == today)),
            None,
        )
        return {
            "summary": summary,
            "storage_mode": storage_mode,
            "charge_windows_from": charge_source,
            "baseload_from": base_source,
            "baseload_profile": [round(v, 3) for v in self._profile[0]] if self._profile else None,
            "next_write": next_write.isoformat() if next_write else None,
            "next_write_slots": next_write_slots,
            "self_use_from": self_use_from,
            "clipping_today_kwh": round(clip_today, 2),
            "clipping_24h_kwh": round(clip_24h, 2),
            "soc_now": soc_now,
            "solar_forecast": solar_ok,
            "days": days,
            "windows": windows,
            "slots": slots_next,
            "next": nxt,
            "min_soc_24h": round(min(socs[: int(24 / dt_h)]), 1) if socs else None,
            "soc_forecast": [
                {"time": dt_util.as_local(t).isoformat(), "soc": round(v, 1)} for t, v in plan.soc
            ],
            # For the card only (not exposed as sensor attributes).
            "mode_runs": _mode_runs(modes, timedelta(minutes=self.period)),
            "solar": [
                {"start": t.isoformat(), "kwh": round(k, 3)} for t, k in zip(starts, pv)
            ] if solar_ok else [],
        }


def _mode_runs(modes: list[tuple[datetime, str]], dt: timedelta) -> list[dict]:
    """Collapse per-period storage modes into runs: [{start, end, mode}]."""
    runs: list[dict] = []
    for t, m in modes:
        if runs and runs[-1]["mode"] == m:
            runs[-1]["end"] = _later(t, dt).isoformat()
        else:
            runs.append({"start": t.isoformat(), "end": _later(t, dt).isoformat(), "mode": m})
    return runs


def solar_per_period(
    starts_utc: list[datetime], period_minutes: int, slots: list[tuple[datetime, float]]
) -> list[float]:
    """Solar energy (kWh) in each period from half-hour (start, kW) slots."""
    out = []
    span = timedelta(minutes=period_minutes)
    half = timedelta(minutes=30)
    for a in starts_utc:
        b = a + span
        kwh = 0.0
        for s, kw in slots:
            overlap = (min(b, s + half) - max(a, s)).total_seconds()
            if overlap > 0:
                kwh += kw * overlap / 3600
        out.append(kwh)
    return out


def summarise(results: list, now_local: datetime, period: int, measured_start: bool) -> dict:
    """Totals the sensors expose, from a list of PeriodResult."""
    today = now_local.date()
    tomorrow = today + timedelta(days=1)
    in_24h = dt_util.as_utc(now_local) + timedelta(hours=24)
    rows = []
    rest_today = tomorrow_kwh = next_24h = 0.0
    peak_kw = 0.0
    tomorrow_periods = 0
    for r in results:
        day = dt_util.as_local(r.start).date()
        if day == today:
            rest_today += r.elec_kwh
        elif day == tomorrow:
            tomorrow_kwh += r.elec_kwh
            tomorrow_periods += 1
        if r.start < in_24h:
            next_24h += r.elec_kwh
            peak_kw = max(peak_kw, r.elec_kwh * 60 / period)
        row = r.as_dict()
        row["start"] = dt_util.as_local(r.start).isoformat()
        row.pop("end")
        rows.append(row)
    return {
        "periods": rows,
        "period_minutes": period,
        "current_kwh": results[0].elec_kwh if results else None,
        "rest_of_today_kwh": rest_today,
        "tomorrow_kwh": tomorrow_kwh,
        "tomorrow_complete": tomorrow_periods >= (24 * 60) // period - 1,
        "next_24h_kwh": next_24h,
        "peak_kw_24h": peak_kw,
        "start_temp_measured": measured_start,
        "updated": dt_util.utcnow().isoformat(),
    }
