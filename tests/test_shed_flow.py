"""Options flow for switched loads: add, edit, reorder, remove."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from test_config_flow import _add_entities, _run_flow

from custom_components.fuse_guard.const import CONF_LOADS, switched_loads

LIMITS = {
    "min_draw_w": 500,
    "min_off_min": 10,
    "max_off_min": 30,
    "protect_min": 15,
    "min_on_min": 10,
    "keep_off": False,
    "limit_count": 2,
    "limit_window_min": 60,
    "limit_day": 6,
}


def _add_load_entities(hass: HomeAssistant) -> None:
    power = {"unit_of_measurement": "W", "device_class": "power"}
    hass.states.async_set("switch.dishwasher", "on")
    hass.states.async_set("sensor.dishwasher_power", "0", power)
    hass.states.async_set("button.washer_pause", "unknown")
    hass.states.async_set("button.washer_resume", "unknown")
    hass.states.async_set("sensor.washer_state", "run")
    hass.states.async_set("sensor.washer_power", "0", power)


async def _entry(hass: HomeAssistant):
    _add_entities(hass)
    _add_load_entities(hass)
    return (await _run_flow(hass, target_w=6000))["result"]


async def _open(hass: HomeAssistant, entry, step: str) -> dict:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "shedding"}
    )
    assert result["type"] is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def _add(hass: HomeAssistant, entry, method: str, values: dict) -> dict:
    result = await _open(hass, entry, "shed_add")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"method": method}
    )
    assert result["step_id"] == "shed_load"
    return await hass.config_entries.options.async_configure(result["flow_id"], values)


DISHWASHER = {
    "name": "Dishwasher",
    "load_phases": "l3",
    "control_entity": "switch.dishwasher",
    "power_entity": "sensor.dishwasher_power",
    "position": 1,
    "limits": {**LIMITS, "min_off_min": 15, "limit_count": 1, "limit_window_min": 120},
}
WASHER = {
    "name": "Washer",
    "load_phases": "l3",
    "control_entity": "button.washer_pause",
    "resume_entity": "button.washer_resume",
    "run_entity": "sensor.washer_state",
    "run_state": "run",
    "paused_state": "pause",
    "power_entity": "sensor.washer_power",
    "position": 1,
    "limits": LIMITS,
}


async def test_add_edit_reorder_remove(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    result = await _add(hass, entry, "switch", DISHWASHER)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    loads = switched_loads(entry.options)
    assert [x["name"] for x in loads] == ["Dishwasher"]
    assert loads[0]["method"] == "switch"
    assert loads[0]["limit_count"] == 1 and isinstance(loads[0]["limit_count"], int)
    assert entry.options[CONF_LOADS][0]["target_w"] == 6000  # the battery load is kept

    # A new load at position 1 goes before the dishwasher.
    result = await _add(hass, entry, "buttons", WASHER)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert [x["name"] for x in switched_loads(entry.options)] == ["Washer", "Dishwasher"]

    # Edit keeps the id and the method; moving it to 2 reorders.
    washer_id = switched_loads(entry.options)[0]["id"]
    result = await _open(hass, entry, "shed_edit")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"load": washer_id}
    )
    assert result["step_id"] == "shed_load"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**WASHER, "name": "Washing machine", "position": 2}
    )
    loads = switched_loads(entry.options)
    assert [x["name"] for x in loads] == ["Dishwasher", "Washing machine"]
    assert loads[1]["id"] == washer_id
    assert loads[1]["method"] == "buttons"

    result = await _open(hass, entry, "shed_remove")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"load": [washer_id]}
    )
    assert [x["name"] for x in switched_loads(entry.options)] == ["Dishwasher"]


async def test_max_off_must_exceed_min_off(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    values = {**DISHWASHER, "limits": {**LIMITS, "min_off_min": 30, "max_off_min": 30}}
    result = await _add(hass, entry, "switch", values)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "max_off_too_short"}


async def test_power_sensor_must_be_watts(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    hass.states.async_set("sensor.dishwasher_power", "0", {"unit_of_measurement": "kW"})
    result = await _add(hass, entry, "switch", DISHWASHER)
    assert result["errors"] == {"power_entity": "power_not_watts"}


async def test_load_edit_keeps_switched_loads(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    await _add(hass, entry, "switch", DISHWASHER)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "load"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"setpoint_entity": "number.battery_power", "load_phases": "all", "target_w": 5000},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "save"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_LOADS][0]["target_w"] == 5000
    assert [x["name"] for x in switched_loads(entry.options)] == ["Dishwasher"]


# The phase, from Phase Finder (github.com/ulfben/phase-finder).


def _finder(hass: HomeAssistant, phase: str, certain: bool = True) -> None:
    hass.states.async_set(
        "sensor.dishwasher_power_phase",
        phase,
        {
            "source_entity_id": "sensor.dishwasher_power",
            "certain": certain,
            "confidence": 0.95 if certain else 0.6,
            "votes": {phase: 20},
        },
    )


def _without_phase() -> dict:
    return {k: v for k, v in DISHWASHER.items() if k != "load_phases"}


async def test_an_empty_phase_comes_from_phase_finder(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    _finder(hass, "L2")
    result = await _add(hass, entry, "switch", _without_phase())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert switched_loads(entry.options)[0]["load_phases"] == "l2"


async def test_a_load_on_every_phase_is_all(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    _finder(hass, "L1+L2+L3")
    await _add(hass, entry, "switch", _without_phase())
    assert switched_loads(entry.options)[0]["load_phases"] == "all"


async def test_a_picked_phase_wins_over_phase_finder(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    _finder(hass, "L2")
    await _add(hass, entry, "switch", DISHWASHER)
    assert switched_loads(entry.options)[0]["load_phases"] == "l3"


async def test_no_phase_and_no_answer_asks_for_it(hass: HomeAssistant) -> None:
    entry = await _entry(hass)
    result = await _add(hass, entry, "switch", _without_phase())
    assert result["errors"] == {"load_phases": "phase_unknown"}
    _finder(hass, "L3", certain=False)
    result = await hass.config_entries.options.async_configure(result["flow_id"], _without_phase())
    assert result["errors"] == {"load_phases": "phase_not_certain"}
    _finder(hass, "L1+L3")
    result = await hass.config_entries.options.async_configure(result["flow_id"], _without_phase())
    assert result["errors"] == {"load_phases": "phase_two_phases"}
    _finder(hass, "L3")
    result = await hass.config_entries.options.async_configure(result["flow_id"], _without_phase())
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert switched_loads(entry.options)[0]["load_phases"] == "l3"
