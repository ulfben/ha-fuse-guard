"""Options flow steps for switched loads (load shedding).

Mixed into the options flow, which provides `_data`, `_pending` and
`async_step_save`. A switched load is added in two steps: pick how it is shed,
then its entities and limits.
"""

from __future__ import annotations

import uuid
from typing import Any

import voluptuous as vol
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfElectricCurrent, UnitOfPower
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_CONTROL_ENTITY,
    CONF_KEEP_OFF,
    CONF_KIND,
    CONF_LIMIT_COUNT,
    CONF_LIMIT_DAY,
    CONF_LIMIT_WINDOW_MIN,
    CONF_LOAD_ID,
    CONF_LOAD_PHASES,
    CONF_LOADS,
    CONF_MAX_OFF_MIN,
    CONF_METHOD,
    CONF_MIN_DRAW_W,
    CONF_MIN_OFF_MIN,
    CONF_MIN_ON_MIN,
    CONF_NAME,
    CONF_PAUSED_STATE,
    CONF_PHASES,
    CONF_POWER_ENTITY,
    CONF_PROTECT_MIN,
    CONF_RESTORE_HOLD_S,
    CONF_RESTORE_MARGIN_A,
    CONF_RESUME_ENTITY,
    CONF_RUN_ENTITY,
    CONF_RUN_STATE,
    CONF_SHED_DELAY_S,
    CONF_SHED_RESPONSE_S,
    DEFAULT_PAUSED_STATE,
    DEFAULT_RUN_STATE,
    DEFAULT_SHED_LOAD,
    DEFAULT_SHED_LOAD_SWITCH,
    KIND_SWITCHED,
    LOAD_PHASES_ALL,
    METHOD_BUTTONS,
    METHOD_CLIMATE,
    METHOD_SWITCH,
    PHASE_KEYS,
    SHED_METHODS,
    switched_loads,
)

CONF_LOAD_PICK = "load"  # flow-only: which load to edit or remove
CONF_POSITION = "position"  # flow-only: place in the shedding order
SECTION_LIMITS = "limits"  # flow-only: the collapsible limits section
_LIMIT_KEYS = tuple(DEFAULT_SHED_LOAD)
_CONTROL_DOMAIN = {METHOD_SWITCH: "switch", METHOD_BUTTONS: "button", METHOD_CLIMATE: "climate"}


def finder_phase(hass: HomeAssistant, power_entity: str) -> State | None:
    """Phase Finder's sensor for a power sensor, if it has one.

    Phase Finder (github.com/ulfben/phase-finder) names it after the power
    sensor plus `_phase` and says which sensor it is about in
    `source_entity_id`."""
    candidate = hass.states.get(f"sensor.{power_entity.partition('.')[2]}_phase")
    if candidate is not None and candidate.attributes.get("source_entity_id") == power_entity:
        return candidate
    return next(
        (
            state
            for state in hass.states.async_all("sensor")
            if state.attributes.get("source_entity_id") == power_entity
            and "votes" in state.attributes
        ),
        None,
    )


def _phase_from_finder(
    hass: HomeAssistant, power_entity: str, phases: int
) -> tuple[str | None, str | None]:
    """The load's phase as a load_phases value, or the error to show."""
    state = finder_phase(hass, power_entity)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
        return None, "phase_unknown"
    if not state.attributes.get("certain", False):
        return None, "phase_not_certain"
    found = [p.strip().lower() for p in state.state.split("+")]
    allowed = PHASE_KEYS[:phases]
    if len(found) == 1 and found[0] in allowed:
        return found[0], None
    if sorted(found) == sorted(allowed):
        return LOAD_PHASES_ALL, None
    return None, "phase_two_phases"


def _number(minimum: float, maximum: float, step: float, unit: str | None = None):
    config = selector.NumberSelectorConfig(
        min=minimum, max=maximum, step=step, mode=selector.NumberSelectorMode.BOX
    )
    if unit is not None:
        config["unit_of_measurement"] = unit
    return selector.NumberSelector(config)


def _select(options: list[str], key: str) -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options, translation_key=key, mode=selector.SelectSelectorMode.DROPDOWN
        )
    )


def shed_advanced_fields() -> dict[Any, Any]:
    """Load-shedding timing, shown on the Advanced page."""
    return {
        vol.Required(CONF_SHED_DELAY_S): _number(10, 600, 1, "s"),
        vol.Required(CONF_SHED_RESPONSE_S): _number(5, 300, 1, "s"),
        vol.Required(CONF_RESTORE_MARGIN_A): _number(0, 5, 0.1, UnitOfElectricCurrent.AMPERE),
        vol.Required(CONF_RESTORE_HOLD_S): _number(0, 600, 1, "s"),
    }


def _load_schema(method: str, phases: int, count: int) -> vol.Schema:
    domain = _CONTROL_DOMAIN[method]
    fields: dict[Any, Any] = {
        vol.Required(CONF_NAME): selector.TextSelector(),
        vol.Optional(CONF_LOAD_PHASES): _select(
            [*PHASE_KEYS[:phases], LOAD_PHASES_ALL], "shed_load_phases"
        ),
        vol.Required(CONF_CONTROL_ENTITY): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=domain)
        ),
    }
    if method == METHOD_BUTTONS:
        fields[vol.Required(CONF_RESUME_ENTITY)] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain="button")
        )
        fields[vol.Required(CONF_RUN_ENTITY)] = selector.EntitySelector()
        fields[vol.Required(CONF_RUN_STATE, default=DEFAULT_RUN_STATE)] = selector.TextSelector()
        fields[vol.Required(CONF_PAUSED_STATE, default=DEFAULT_PAUSED_STATE)] = (
            selector.TextSelector()
        )
    fields[vol.Required(CONF_POWER_ENTITY)] = selector.EntitySelector(
        selector.EntitySelectorConfig(domain="sensor", device_class="power")
    )
    fields[vol.Required(CONF_POSITION)] = _number(1, max(count, 1), 1)
    limits = vol.Schema(
        {
            vol.Required(CONF_MIN_DRAW_W): _number(0, 10000, 10, UnitOfPower.WATT),
            vol.Required(CONF_MIN_OFF_MIN): _number(1, 240, 1, "min"),
            vol.Required(CONF_MAX_OFF_MIN): _number(2, 480, 1, "min"),
            vol.Required(CONF_KEEP_OFF): selector.BooleanSelector(),
            vol.Required(CONF_PROTECT_MIN): _number(0, 240, 1, "min"),
            vol.Required(CONF_MIN_ON_MIN): _number(0, 240, 1, "min"),
            vol.Required(CONF_LIMIT_COUNT): _number(1, 20, 1),
            vol.Required(CONF_LIMIT_WINDOW_MIN): _number(10, 1440, 1, "min"),
            vol.Required(CONF_LIMIT_DAY): _number(1, 50, 1),
        }
    )
    fields[vol.Required(SECTION_LIMITS)] = section(limits, {"collapsed": True})
    return vol.Schema(fields)


def _validate(hass: HomeAssistant, method: str, values: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    for key in (CONF_CONTROL_ENTITY, CONF_RESUME_ENTITY, CONF_RUN_ENTITY, CONF_POWER_ENTITY):
        if (entity_id := values.get(key)) and hass.states.get(entity_id) is None:
            errors[key] = "entity_missing"
    power = hass.states.get(values[CONF_POWER_ENTITY])
    if power is not None and power.attributes.get("unit_of_measurement") not in (
        None,
        UnitOfPower.WATT,
    ):
        errors[CONF_POWER_ENTITY] = "power_not_watts"
    if values[CONF_MAX_OFF_MIN] <= values[CONF_MIN_OFF_MIN]:
        errors["base"] = "max_off_too_short"
    return errors


def _stored(values: dict[str, Any]) -> dict[str, Any]:
    """Whole numbers stay whole: the number selector returns floats."""
    stored = {k: v for k, v in values.items() if k not in (CONF_POSITION, SECTION_LIMITS)}
    stored.update(values.get(SECTION_LIMITS) or {})
    for key in _LIMIT_KEYS:
        if key == CONF_KEEP_OFF:
            stored[key] = bool(stored[key])
        else:
            stored[key] = int(stored[key]) if key != CONF_MIN_DRAW_W else float(stored[key])
    return stored


class ShedLoadSteps:
    """Add, edit and remove switched loads."""

    hass: HomeAssistant
    _pending: dict[str, Any]
    _shed_method: str | None = None
    _shed_editing: str | None = None  # id of the load being edited

    @property
    def _data(self) -> dict[str, Any]:
        raise NotImplementedError

    async def async_step_save(self, user_input: dict[str, Any] | None = None):
        raise NotImplementedError

    def _switched(self) -> list[dict[str, Any]]:
        return switched_loads(self._data)

    def _pick_options(self) -> list[selector.SelectOptionDict]:
        return [
            selector.SelectOptionDict(value=load[CONF_LOAD_ID], label=load[CONF_NAME])
            for load in self._switched()
        ]

    def _set_switched(self, loads: list[dict[str, Any]]) -> None:
        others = [load for load in self._data[CONF_LOADS] if load.get(CONF_KIND) != KIND_SWITCHED]
        self._pending[CONF_LOADS] = [*others, *loads]

    async def async_step_shedding(self, user_input: dict[str, Any] | None = None):
        options = ["shed_add"]
        if self._switched():
            options += ["shed_edit", "shed_remove"]
        names = ", ".join(load[CONF_NAME] for load in self._switched()) or "none"
        return self.async_show_menu(
            step_id="shedding", menu_options=options, description_placeholders={"loads": names}
        )

    async def async_step_shed_add(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            self._shed_method = user_input[CONF_METHOD]
            self._shed_editing = None
            return await self.async_step_shed_load()
        schema = vol.Schema({vol.Required(CONF_METHOD): _select(list(SHED_METHODS), CONF_METHOD)})
        return self.async_show_form(step_id="shed_add", data_schema=schema)

    async def async_step_shed_edit(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            load = next(
                load
                for load in self._switched()
                if load[CONF_LOAD_ID] == user_input[CONF_LOAD_PICK]
            )
            self._shed_method = load[CONF_METHOD]
            self._shed_editing = load[CONF_LOAD_ID]
            return await self.async_step_shed_load()
        schema = vol.Schema(
            {
                vol.Required(CONF_LOAD_PICK): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=self._pick_options())
                )
            }
        )
        return self.async_show_form(step_id="shed_edit", data_schema=schema)

    async def async_step_shed_remove(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            remove = set(user_input.get(CONF_LOAD_PICK) or [])
            self._set_switched([x for x in self._switched() if x[CONF_LOAD_ID] not in remove])
            return await self.async_step_save()
        schema = vol.Schema(
            {
                vol.Optional(CONF_LOAD_PICK, default=[]): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=self._pick_options(),
                        multiple=True,
                        mode=selector.SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(step_id="shed_remove", data_schema=schema)

    async def async_step_shed_load(self, user_input: dict[str, Any] | None = None):
        method = self._shed_method or METHOD_SWITCH
        loads = self._switched()
        current = next((x for x in loads if x[CONF_LOAD_ID] == self._shed_editing), None)
        others = [x for x in loads if x is not current]
        count = len(others) + 1
        errors: dict[str, str] = {}
        if user_input is not None:
            values = {**user_input, **(user_input.get(SECTION_LIMITS) or {})}
            errors = _validate(self.hass, method, values)
            if not errors and not user_input.get(CONF_LOAD_PHASES):
                # Left empty: take it from Phase Finder.
                phase, error = _phase_from_finder(
                    self.hass, user_input[CONF_POWER_ENTITY], self._data[CONF_PHASES]
                )
                if error:
                    errors[CONF_LOAD_PHASES] = error
                else:
                    user_input = {**user_input, CONF_LOAD_PHASES: phase}
            if not errors:
                load = {
                    CONF_KIND: KIND_SWITCHED,
                    CONF_LOAD_ID: current[CONF_LOAD_ID] if current else uuid.uuid4().hex[:8],
                    CONF_METHOD: method,
                    **_stored(user_input),
                }
                position = min(max(int(user_input[CONF_POSITION]), 1), count)
                others.insert(position - 1, load)
                self._set_switched(others)
                return await self.async_step_save()
        defaults = DEFAULT_SHED_LOAD_SWITCH if method == METHOD_SWITCH else DEFAULT_SHED_LOAD
        if user_input is not None:
            suggested = user_input
        else:
            base = {**defaults, **(current or {})}
            suggested = {k: v for k, v in base.items() if k not in _LIMIT_KEYS}
            suggested[SECTION_LIMITS] = {k: base[k] for k in _LIMIT_KEYS}
            suggested[CONF_POSITION] = loads.index(current) + 1 if current else count
        schema = self.add_suggested_values_to_schema(
            _load_schema(method, self._data[CONF_PHASES], count), suggested
        )
        return self.async_show_form(
            step_id="shed_load",
            data_schema=schema,
            errors=errors,
            description_placeholders={"method": method},
        )
