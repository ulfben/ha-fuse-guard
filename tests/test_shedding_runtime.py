"""Load shedding inside Home Assistant: from states to service calls."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_mock_service,
)
from test_guard import COMMAND, EMS_MODE, OPTIONS, SETPOINT, no_burst_wait, set_phases  # noqa: F401

from custom_components.fuse_guard.const import (
    CONF_CONTROL_ENTITY,
    CONF_KEEP_OFF,
    CONF_KIND,
    CONF_LOAD_ID,
    CONF_LOAD_PHASES,
    CONF_LOADS,
    CONF_METHOD,
    CONF_NAME,
    CONF_POWER_ENTITY,
    CONF_RESUME_ENTITY,
    CONF_RUN_ENTITY,
    DEFAULT_SHED_LOAD,
    DEFAULT_SHED_LOAD_SWITCH,
    DOMAIN,
    EVENT_ACTION,
    KIND_SWITCHED,
    METHOD_BUTTONS,
    METHOD_CLIMATE,
    METHOD_SWITCH,
)
from custom_components.fuse_guard.guard import STORAGE_VERSION
from custom_components.fuse_guard.logbook import async_describe_events
from custom_components.fuse_guard.shed_runtime import Shedding
from custom_components.fuse_guard.shedder import ShedRecord, ShedState, Stage
from custom_components.fuse_guard.sources import PhaseSample

WASHER = {
    CONF_KIND: KIND_SWITCHED,
    CONF_LOAD_ID: "washer",
    CONF_NAME: "Washer",
    CONF_METHOD: METHOD_BUTTONS,
    CONF_LOAD_PHASES: "l3",
    CONF_CONTROL_ENTITY: "button.washer_pause",
    CONF_RESUME_ENTITY: "button.washer_resume",
    CONF_RUN_ENTITY: "sensor.washer_state",
    CONF_POWER_ENTITY: "sensor.washer_power",
    **DEFAULT_SHED_LOAD,
}
DISHWASHER = {
    CONF_KIND: KIND_SWITCHED,
    CONF_LOAD_ID: "dishwasher",
    CONF_NAME: "Dishwasher",
    CONF_METHOD: METHOD_SWITCH,
    CONF_LOAD_PHASES: "l3",
    CONF_CONTROL_ENTITY: "switch.dishwasher",
    CONF_POWER_ENTITY: "sensor.dishwasher_power",
    **DEFAULT_SHED_LOAD_SWITCH,
}
LN35 = {
    CONF_KIND: KIND_SWITCHED,
    CONF_LOAD_ID: "ln35",
    CONF_NAME: "LN35",
    CONF_METHOD: METHOD_CLIMATE,
    CONF_LOAD_PHASES: "l2",
    CONF_CONTROL_ENTITY: "climate.ln35",
    CONF_POWER_ENTITY: "sensor.ln35_power",
    **DEFAULT_SHED_LOAD,
}
SHED_OPTIONS = {**OPTIONS, CONF_LOADS: [*OPTIONS[CONF_LOADS], WASHER, DISHWASHER, LN35]}


async def seed(hass: HomeAssistant, entry: MockConfigEntry, data: dict) -> None:
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_save(data)


def set_loads(
    hass: HomeAssistant,
    washer: float = 1900,
    washer_state: str = "run",
    dishwasher: float = 1900,
    dishwasher_switch: str = "on",
    ln35: float = 200,
    ln35_mode: str = "heat",
) -> None:
    power = {"unit_of_measurement": "W", "device_class": "power"}
    hass.states.async_set("sensor.washer_power", str(washer), power)
    hass.states.async_set("sensor.washer_state", washer_state)
    hass.states.async_set("button.washer_pause", "unknown")
    hass.states.async_set("button.washer_resume", "unknown")
    hass.states.async_set("sensor.dishwasher_power", str(dishwasher), power)
    hass.states.async_set("switch.dishwasher", dishwasher_switch)
    hass.states.async_set("sensor.ln35_power", str(ln35), power)
    hass.states.async_set("climate.ln35", ln35_mode, {"hvac_modes": ["off", "heat", "cool"]})


@pytest.fixture
async def setup(hass: HomeAssistant):
    """A guard whose battery is idle (not grid charging), with three loads to shed."""
    set_phases(hass, 3, 3, 3, other_l3=3)
    set_loads(hass)
    hass.states.async_set(SETPOINT, "6000", {"unit_of_measurement": "W", "max": 10000})
    hass.states.async_set(EMS_MODE, "0")
    hass.states.async_set(COMMAND, "204")
    entry = MockConfigEntry(
        domain=DOMAIN, title="House", unique_id=SETPOINT, data={}, options=SHED_OPTIONS
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calls = {
        name: async_mock_service(hass, *name.split("."))
        for name in (
            "button.press",
            "switch.turn_off",
            "switch.turn_on",
            "climate.set_hvac_mode",
        )
    }
    events: list = []
    hass.bus.async_listen(EVENT_ACTION, events.append)
    return entry, calls, events


async def advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: int, **phases: float
) -> None:
    """Let time pass in 10 s steps, the meters reporting at every step."""
    for _ in range(seconds // 10):
        freezer.tick(timedelta(seconds=10))
        set_phases(hass, **phases)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


async def set_shed_mode(hass: HomeAssistant, mode: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.house_shedding_mode", "option": mode},
        blocking=True,
    )
    await hass.async_block_till_done()


def shed_events(events: list) -> list[tuple[str, str | None]]:
    return [(e.data["shed_action"], e.data["load"]) for e in events if e.data.get("shed_action")]


async def test_entities(hass: HomeAssistant, setup) -> None:
    assert hass.states.get("select.house_shedding_mode").state == "shadow"
    status = hass.states.get("sensor.house_washer_shedding")
    assert status.state == "ready"
    assert hass.states.get("sensor.house_ln35_shedding").state == "idle"  # 200 W
    assert hass.states.get("switch.house_shed_dishwasher").state == "on"
    assert hass.states.get("sensor.house_sheds_24_h").state == "0"


async def test_shadow_logs_but_touches_nothing(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    await advance(hass, freezer, 120, l3=25)
    assert shed_events(events)[:2] == [("shed", "Washer"), ("shed", "Dishwasher")]
    assert all(not c for c in calls.values())
    described = {}
    async_describe_events(hass, lambda domain, event, fn: described.update({event: fn}))
    first = next(e for e in events if e.data.get("shed_action"))
    assert described[EVENT_ACTION](first)["message"].startswith("would shed Washer: L3 25.0 A")
    assert hass.states.get("sensor.house_washer_shedding").state == "shed"


async def test_short_spike_sheds_nothing(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 40, l3=25)
    await advance(hass, freezer, 120, l3=10)
    assert shed_events(events) == []


async def test_washer_is_paused_and_resumed(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert [c.data for c in calls["button.press"]] == [{"entity_id": "button.washer_pause"}]
    set_loads(hass, washer=5, washer_state="pause")
    # 20 - 8.3 = 11.7 A: 4.3 A of room, not enough for the washer's 8.3 + 0.5 A.
    await advance(hass, freezer, 15 * 60, l3=11.7)
    assert len(calls["button.press"]) == 1
    assert hass.states.get("sensor.house_washer_shedding").state == "shed"
    await advance(hass, freezer, 60, l3=6)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}
    assert shed_events(events) == [("shed", "Washer"), ("restore", "Washer")]
    assert hass.states.get("sensor.house_sheds_24_h").state == "1"


async def test_plug_cut_when_the_washer_is_idle(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, _ = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert [c.data for c in calls["switch.turn_off"]] == [{"entity_id": "switch.dishwasher"}]
    assert calls["button.press"] == []


async def test_climate_soft_stop_restores_its_mode(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, _ = setup
    set_loads(hass, ln35=900, ln35_mode="cool")
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l2=18)
    assert calls["climate.set_hvac_mode"][0].data == {
        "entity_id": "climate.ln35",
        "hvac_mode": "off",
    }
    set_loads(hass, ln35=12, ln35_mode="off")
    await advance(hass, freezer, 11 * 60, l2=5)
    assert calls["climate.set_hvac_mode"][-1].data == {
        "entity_id": "climate.ln35",
        "hvac_mode": "cool",
    }


async def test_disabled_load_is_skipped(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, _ = setup
    # switch.turn_off is mocked here, so go to the guard directly.
    await entry.runtime_data.async_set_shed_enabled("washer", False)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert calls["button.press"] == []
    assert [c.data for c in calls["switch.turn_off"]] == [{"entity_id": "switch.dishwasher"}]
    assert hass.states.get("sensor.house_washer_shedding").state == "disabled"


async def test_a_restart_brings_back_what_was_shed(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert len(calls["switch.turn_off"]) == 1
    hass.states.async_set("switch.dishwasher", "off")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data for c in calls["switch.turn_on"]] == [{"entity_id": "switch.dishwasher"}]
    assert hass.states.get("select.house_shedding_mode").state == "active"
    assert shed_events(events)[-1] == ("restore", "Dishwasher")


async def test_switching_shedding_off_restores(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, _ = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    hass.states.async_set("switch.dishwasher", "off")
    await set_shed_mode(hass, "shadow")
    assert [c.data for c in calls["switch.turn_on"]] == [{"entity_id": "switch.dishwasher"}]


async def test_someone_turning_it_back_on_releases_it(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    set_loads(hass, washer=60, dishwasher=0, dishwasher_switch="off")
    await advance(hass, freezer, 40, l3=12)
    set_loads(hass, washer=60, dishwasher=1900, dishwasher_switch="on")
    await advance(hass, freezer, 10, l3=20)
    assert shed_events(events)[-1] == ("released", "Dishwasher")
    assert calls["switch.turn_on"] == []


# Review of PR #1: nothing is ever left off.


async def shed_washer(hass: HomeAssistant, freezer: FrozenDateTimeFactory, calls) -> None:
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_pause"}
    set_loads(hass, washer=5, washer_state="pause")
    await advance(hass, freezer, 10, l3=12)


async def test_switching_off_keeps_a_washer_it_cannot_resume_yet(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    await shed_washer(hass, freezer, calls)
    hass.states.async_set("button.washer_resume", "unavailable")
    await set_shed_mode(hass, "off")
    await advance(hass, freezer, 60, l3=12)
    assert len(calls["button.press"]) == 1  # nothing to press yet
    assert "washer" in entry.runtime_data.shedding.state.shed
    assert hass.states.get("sensor.house_washer_shedding").state == "shed"
    hass.states.async_set("button.washer_resume", "unknown")  # back, never pressed
    await advance(hass, freezer, 10, l3=12)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}
    set_loads(hass, washer=1900, washer_state="run")
    await advance(hass, freezer, 40, l3=20)
    assert "washer" not in entry.runtime_data.shedding.state.shed
    assert ("restore", "Washer") in shed_events(events)


async def test_a_resume_that_does_not_take_is_sent_again(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    await shed_washer(hass, freezer, calls)
    await advance(hass, freezer, 11 * 60, l3=6)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}
    await advance(hass, freezer, 5 * 60, l3=6)  # still paused
    assert shed_events(events)[-1] == ("retry", "Washer")
    assert len(calls["button.press"]) == 3


async def test_a_restart_resumes_with_a_never_pressed_button(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    await shed_washer(hass, freezer, calls)
    assert hass.states.get("button.washer_resume").state == "unknown"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}


async def test_a_restart_after_the_program_ended_sends_nothing(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    await shed_washer(hass, freezer, calls)
    hass.states.async_set("button.washer_resume", "unavailable")  # HA stopping
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    set_loads(hass, washer=0, washer_state="finished")  # someone ended it meanwhile
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 20, l3=6)
    assert len(calls["button.press"]) == 1
    assert shed_events(events)[-1] == ("released", "Washer")
    assert entry.runtime_data.shedding.state.shed == {}


async def test_the_record_is_saved_before_the_load_is_touched(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory, hass_storage
) -> None:
    entry, _, _ = setup
    seen: list = []

    async def pause(call) -> None:
        stored = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["shed_state"]["shed"]
        seen.append(stored.get("washer"))

    hass.services.async_register("button", "press", pause)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert seen and seen[0]["restore_entity"] == "button.washer_resume"


async def test_a_removed_load_is_still_restored(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, _ = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    hass.states.async_set("switch.dishwasher", "off")
    loads = [load for load in SHED_OPTIONS[CONF_LOADS] if load.get(CONF_LOAD_ID) != "dishwasher"]
    hass.config_entries.async_update_entry(entry, options={**SHED_OPTIONS, CONF_LOADS: loads})
    await hass.async_block_till_done()
    await advance(hass, freezer, 10, l3=12)
    assert [c.data for c in calls["switch.turn_on"]] == [{"entity_id": "switch.dishwasher"}]
    # Owned until the dishwasher it shed shows on again.
    assert "dishwasher" in entry.runtime_data.shedding.state.shed
    await advance(hass, freezer, 6 * 60, l3=12)  # the turn_on didn't take: sent again
    assert len(calls["switch.turn_on"]) == 2
    hass.states.async_set("switch.dishwasher", "on")
    await advance(hass, freezer, 60, l3=20)
    assert entry.runtime_data.shedding.state.shed == {}


async def test_shadow_sheds_do_not_use_up_real_limits(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    set_loads(hass, washer=60)
    await advance(hass, freezer, 120, l3=20)  # shadow: "would cut" the dishwasher
    assert ("shed", "Dishwasher") in shed_events(events)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert [c.data for c in calls["switch.turn_off"]] == [{"entity_id": "switch.dishwasher"}]


# Second review of PR #1.


async def test_a_battery_already_at_zero_does_not_hold_up_shedding(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, events = setup
    written: list[float] = []

    async def set_value(call) -> None:
        written.append(call.data["value"])
        hass.states.async_set(SETPOINT, str(call.data["value"]), {"unit_of_measurement": "W"})

    hass.services.async_register("number", "set_value", set_value)
    hass.states.async_set(EMS_MODE, "2")  # grid charging
    hass.states.async_set(COMMAND, "170")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": "select.house_mode", "option": "active"}, True
    )
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 4 * 60, l3=24)  # 24 A: the battery goes to 0 and stays there
    assert written and written[-1] == 0
    assert ("shed", "Washer") in shed_events(events)
    assert calls["button.press"][0].data == {"entity_id": "button.washer_pause"}


async def test_an_edited_load_is_watched_and_restored_as_it_was_shed(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert [c.data for c in calls["switch.turn_off"]] == [{"entity_id": "switch.dishwasher"}]
    hass.states.async_set("switch.dishwasher", "off")
    hass.states.async_set("switch.new_plug", "on")
    loads = [
        {**load, CONF_CONTROL_ENTITY: "switch.new_plug"}
        if load.get(CONF_LOAD_ID) == "dishwasher"
        else load
        for load in SHED_OPTIONS[CONF_LOADS]
    ]
    hass.config_entries.async_update_entry(entry, options={**SHED_OPTIONS, CONF_LOADS: loads})
    await hass.async_block_till_done()
    # The reload restored the plug it cut, not the new one.
    assert [c.data for c in calls["switch.turn_on"]] == [{"entity_id": "switch.dishwasher"}]
    await advance(hass, freezer, 30, l3=20)
    # The new plug being on is not the old one back on: still waiting for it.
    assert ("released", "Dishwasher") not in shed_events(events)
    assert entry.runtime_data.shedding.state.shed["dishwasher"].stage.value == "restoring"
    hass.states.async_set("switch.dishwasher", "on")
    await advance(hass, freezer, 60, l3=20)
    assert "dishwasher" not in entry.runtime_data.shedding.state.shed


async def test_a_load_removed_while_restoring_is_still_seen_back_on(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, _ = setup
    await shed_washer(hass, freezer, calls)
    await advance(hass, freezer, 11 * 60, l3=6)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}
    loads = [load for load in SHED_OPTIONS[CONF_LOADS] if load.get(CONF_LOAD_ID) != "washer"]
    hass.config_entries.async_update_entry(entry, options={**SHED_OPTIONS, CONF_LOADS: loads})
    await hass.async_block_till_done()
    await advance(hass, freezer, 6 * 60, l3=6)  # still paused: resumed again
    assert [c.data for c in calls["button.press"]][-1] == {"entity_id": "button.washer_resume"}
    assert len(calls["button.press"]) == 3
    set_loads(hass, washer=1900, washer_state="run")
    await advance(hass, freezer, 60, l3=14)
    assert entry.runtime_data.shedding.state.shed == {}


async def test_stopping_does_not_resume_a_finished_program(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    await shed_washer(hass, freezer, calls)
    set_loads(hass, washer=0, washer_state="finished")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls["button.press"]) == 1
    assert shed_events(events)[-1] == ("released", "Washer")


async def test_stopping_keeps_a_mode_set_by_hand(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, events = setup
    set_loads(hass, washer=60, dishwasher=60, ln35=900)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l2=24)
    assert [c.data for c in calls["climate.set_hvac_mode"]] == [
        {"entity_id": "climate.ln35", "hvac_mode": "off"}
    ]
    hass.states.async_set("climate.ln35", "off", {"hvac_modes": ["off", "heat", "cool"]})
    await advance(hass, freezer, 10, l2=20)
    hass.states.async_set("climate.ln35", "cool", {"hvac_modes": ["off", "heat", "cool"]})
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert len(calls["climate.set_hvac_mode"]) == 1
    assert shed_events(events)[-1] == ("released", "LN35")


async def test_an_overload_is_timed_afresh_after_a_mode_change(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    _, calls, _ = setup
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 50, l3=20)
    await set_shed_mode(hass, "off")
    await advance(hass, freezer, 60, l3=20)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 50, l3=20)
    assert calls["button.press"] == []
    await advance(hass, freezer, 20, l3=20)
    assert calls["button.press"][0].data == {"entity_id": "button.washer_pause"}


async def test_a_stale_reading_does_not_start_the_clock_after_a_mode_change(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A reading taken before Active was switched on must not count the overload."""
    _, calls, _ = setup
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 50, l3=20)
    await set_shed_mode(hass, "off")
    await advance(hass, freezer, 60, l3=20)
    # No meter report for 55 s, then Active is switched on and the first
    # fresh reading arrives 5 s later.
    freezer.tick(timedelta(seconds=55))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await set_shed_mode(hass, "active")
    assert calls["button.press"] == []
    await advance(hass, freezer, 10, l3=20)
    assert calls["button.press"] == []
    await advance(hass, freezer, 50, l3=20)
    assert calls["button.press"][0].data == {"entity_id": "button.washer_pause"}


async def test_an_unavailable_load_at_startup_does_not_stop_all_shedding(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """An owed restore that can't be read is skipped, not a global stop."""
    entry, calls, _ = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert [c.data for c in calls["switch.turn_off"]] == [{"entity_id": "switch.dishwasher"}]
    hass.states.async_set("switch.dishwasher", "off")
    await advance(hass, freezer, 10, l3=20)
    # HA restarts while the plug is offline: the owed record cannot be read.
    hass.states.async_set("switch.dishwasher", "unavailable")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    # The washer is running and L3 is over: it must still be paused.
    set_loads(hass, washer=1900, dishwasher=0, dishwasher_switch="unavailable")
    await advance(hass, freezer, 5 * 60, l3=20)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_pause"}


async def test_a_load_restoring_at_startup_is_owed_a_restore(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    """A record that was waiting for a restore when HA restarted is still owed
    one, even when its maximum off time has passed and it is set to stay off."""
    entry, calls, _ = setup
    # Stop it first, so setting up again reads the record we seed, not the
    # one the guard saves on its way out.
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    now = dt_util.utcnow().timestamp()
    record = {
        "since": now - 40 * 60,
        "expected_w": 1900,
        "stage": "restoring",
        "stage_ts": now - 40 * 60,
        "off_since": now - 40 * 60,
        "method": METHOD_SWITCH,
        "restore_entity": "switch.dishwasher",
        "control_entity": "switch.dishwasher",
        "name": "Dishwasher",
        "phases": ["l3"],
    }
    loads = [
        {**load, CONF_KEEP_OFF: True} if load.get(CONF_LOAD_ID) == "dishwasher" else load
        for load in SHED_OPTIONS[CONF_LOADS]
    ]
    hass.config_entries.async_update_entry(entry, options={**SHED_OPTIONS, CONF_LOADS: loads})
    await seed(
        hass,
        entry,
        {
            "mode": "active",
            "shed_mode": "active",
            "shed_state": {
                "shed": {"dishwasher": record},
                "history": {"dishwasher": [now - 40 * 60]},
                "protected_until": {},
                "last_action_ts": None,
            },
            "shed_shadow_state": {},
        },
    )
    hass.states.async_set("switch.dishwasher", "off")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 20, l3=3)
    assert calls["switch.turn_on"][-1].data == {"entity_id": "switch.dishwasher"}


async def test_an_edited_load_keeps_the_phase_it_was_shed_on(hass: HomeAssistant, setup) -> None:
    """Moving a shed load's config to another phase must not move its restore."""
    entry, calls, _ = setup
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    loads = [
        {**load, CONF_LOAD_PHASES: "l2"} if load.get(CONF_LOAD_ID) == "dishwasher" else load
        for load in SHED_OPTIONS[CONF_LOADS]
    ]
    shedding = Shedding(
        hass,
        {**SHED_OPTIONS, CONF_LOADS: loads},
        ("l1", "l2", "l3"),
        lambda action, mode: None,
        lambda: hass.async_create_task(hass.async_block_till_done()),
    )
    now = dt_util.utcnow().timestamp()
    shedding.state = ShedState(
        shed={
            "dishwasher": ShedRecord(
                since=now - 20 * 60,
                expected_w=1900,
                stage=Stage.OFF,
                off_since=now - 20 * 60,
                method=METHOD_SWITCH,
                restore_entity="switch.dishwasher",
                control_entity="switch.dishwasher",
                name="Dishwasher",
                phases=("l3",),
            )
        }
    )
    shedding.mode = "active"
    hass.states.async_set("switch.dishwasher", "off")
    phases = {
        "l1": PhaseSample(3, "meter", now, 1, None),
        "l2": PhaseSample(5, "meter", now, 1, None),
        "l3": PhaseSample(24, "meter", now, 1, None),
    }
    await shedding.evaluate(now, phases, False)
    # L2 is empty, but the dishwasher is really on L3, which is full.
    assert calls["switch.turn_on"] == []
    assert "dishwasher" in shedding.state.shed
    assert shedding.reserved_a() == {"l3": 1900 / 230 + 0.5}


async def test_removing_a_load_keeps_its_record_for_a_late_pause(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, _ = setup
    set_loads(hass, washer=1900, dishwasher=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_pause"}
    # The pause has not taken yet: it is a failed shed, still watched.
    await advance(hass, freezer, 30, l3=20)
    assert entry.runtime_data.shedding.state.shed["washer"].failed
    loads = [load for load in SHED_OPTIONS[CONF_LOADS] if load.get(CONF_LOAD_ID) != "washer"]
    hass.config_entries.async_update_entry(entry, options={**SHED_OPTIONS, CONF_LOADS: loads})
    await hass.async_block_till_done()
    await advance(hass, freezer, 10, l3=20)
    assert "washer" in entry.runtime_data.shedding.state.shed
    # The cloud gets there 51 s after the command: the record is still ours.
    set_loads(hass, washer=5, washer_state="pause")
    await advance(hass, freezer, 20, l3=20)
    assert calls["button.press"][-1].data == {"entity_id": "button.washer_resume"}


async def test_a_record_from_the_first_version_is_still_restored(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A load left off by the first build (record without method/entities) must
    come back; the config still says how to restore it."""
    set_phases(hass, 3, 3, 3, other_l3=3)
    set_loads(hass, washer=60, dishwasher=0, dishwasher_switch="off")
    hass.states.async_set(SETPOINT, "6000", {"unit_of_measurement": "W", "max": 10000})
    hass.states.async_set(EMS_MODE, "0")
    hass.states.async_set(COMMAND, "204")
    entry = MockConfigEntry(
        domain=DOMAIN, title="House", unique_id=SETPOINT, data={}, options=SHED_OPTIONS
    )
    entry.add_to_hass(hass)
    now = dt_util.utcnow().timestamp()
    await seed(
        hass,
        entry,
        {
            "mode": "active",
            "shed_mode": "active",
            "shed_state": {
                "shed": {
                    "dishwasher": {
                        "since": now - 60,
                        "expected_w": 1900,
                        "confirmed": True,
                    }
                },
                "history": {"dishwasher": [now - 60]},
                "protected_until": {},
                "last_action_ts": None,
            },
            "shed_shadow_state": {},
        },
    )
    # The plug is offline at startup, so the restore waits for it.
    hass.states.async_set("switch.dishwasher", "unavailable")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    calls = {"switch.turn_on": async_mock_service(hass, "switch", "turn_on")}
    set_loads(hass, washer=60, dishwasher=0, dishwasher_switch="off")
    await advance(hass, freezer, 10, l3=3)
    assert [c.data for c in calls["switch.turn_on"]] == [{"entity_id": "switch.dishwasher"}]
    assert entry.runtime_data.shedding.state.shed["dishwasher"].stage is Stage.RESTORING


async def test_an_unwatchable_removed_record_is_released_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A record with no entities and no config can never be restored: say so
    once and stop reserving its room."""
    set_phases(hass, 3, 3, 3, other_l3=3)
    set_loads(hass)
    hass.states.async_set(SETPOINT, "6000", {"unit_of_measurement": "W", "max": 10000})
    hass.states.async_set(EMS_MODE, "0")
    hass.states.async_set(COMMAND, "204")
    entry = MockConfigEntry(
        domain=DOMAIN, title="House", unique_id=SETPOINT, data={}, options=SHED_OPTIONS
    )
    entry.add_to_hass(hass)
    now = dt_util.utcnow().timestamp()
    await seed(
        hass,
        entry,
        {
            "mode": "active",
            "shed_mode": "active",
            "shed_state": {
                "shed": {
                    "gone": {
                        "since": now - 60,
                        "expected_w": 1900,
                        "confirmed": True,
                    }
                },
                "history": {"gone": [now - 60]},
                "protected_until": {},
                "last_action_ts": None,
            },
            "shed_shadow_state": {},
        },
    )
    caplog.set_level(logging.WARNING, logger="custom_components.fuse_guard.shed_runtime")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.shedding.state.shed == {}
    await advance(hass, freezer, 60, l3=3)
    assert sum("no saved entities" in record.message for record in caplog.records) == 1


async def test_stopping_keeps_the_minimum_on_time_of_a_load_resumed_by_hand(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, calls, _ = setup
    set_loads(hass, washer=60, dishwasher=60, ln35=900)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l2=24)
    assert [c.data for c in calls["climate.set_hvac_mode"]] == [
        {"entity_id": "climate.ln35", "hvac_mode": "off"}
    ]
    hass.states.async_set("climate.ln35", "off", {"hvac_modes": ["off", "heat", "cool"]})
    await advance(hass, freezer, 10, l2=20)
    hass.states.async_set("climate.ln35", "cool", {"hvac_modes": ["off", "heat", "cool"]})
    now = dt_util.utcnow().timestamp()
    shedding = entry.runtime_data.shedding
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    until = shedding.state.protected_until["ln35"]
    assert until >= now + 10 * 60 - 1
    assert "ln35" not in shedding.state.shed
    # The protection survives the reload that follows every options change.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.shedding.state.protected_until["ln35"] == pytest.approx(until, abs=1)


async def test_status_attributes_show_the_off_time_and_recent_sheds(
    hass: HomeAssistant, setup, freezer: FrozenDateTimeFactory
) -> None:
    entry, _, _ = setup
    set_loads(hass, washer=60)
    await set_shed_mode(hass, "active")
    await advance(hass, freezer, 70, l3=20)
    set_loads(hass, washer=60, dishwasher=0, dishwasher_switch="off")
    await advance(hass, freezer, 10, l3=20)
    record = entry.runtime_data.shedding.state.shed["dishwasher"]
    attributes = hass.states.get("sensor.house_dishwasher_shedding").attributes
    assert record.off_since is not None
    assert attributes["off_since"] == record.off_since
    assert attributes["off_since"] != record.since
    assert attributes["sheds_1h"] == 1
    assert attributes["sheds_24h"] == 1
    assert attributes["last_reason"].startswith("shed Dishwasher")
    assert attributes["reason"]


async def test_a_climate_record_with_no_saved_mode_is_left_for_a_person(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    set_phases(hass, 3, 3, 3, other_l3=3)
    set_loads(hass, washer=60, dishwasher=60, ln35=0, ln35_mode="off")
    hass.states.async_set(SETPOINT, "6000", {"unit_of_measurement": "W", "max": 10000})
    hass.states.async_set(EMS_MODE, "0")
    hass.states.async_set(COMMAND, "204")
    entry = MockConfigEntry(
        domain=DOMAIN, title="House", unique_id=SETPOINT, data={}, options=SHED_OPTIONS
    )
    entry.add_to_hass(hass)
    now = dt_util.utcnow().timestamp()
    await seed(
        hass,
        entry,
        {
            "mode": "active",
            "shed_mode": "active",
            "shed_state": {
                "shed": {
                    "ln35": {
                        "since": now - 20 * 60,
                        "expected_w": 900,
                        "stage": "off",
                        "stage_ts": now - 20 * 60,
                        "off_since": now - 20 * 60,
                        "method": METHOD_CLIMATE,
                        "restore_entity": "climate.ln35",
                        "control_entity": "climate.ln35",
                        "name": "LN35",
                        "phases": ["l2"],
                    }
                },
                "history": {"ln35": [now - 20 * 60]},
                "protected_until": {},
                "last_action_ts": None,
            },
            "shed_shadow_state": {},
        },
    )
    calls = {"climate.set_hvac_mode": async_mock_service(hass, "climate", "set_hvac_mode")}
    caplog.set_level(logging.WARNING, logger="custom_components.fuse_guard.shed_runtime")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 60, l2=3)
    record = entry.runtime_data.shedding.state.shed["ln35"]
    assert record.stage is Stage.OFF
    assert calls["climate.set_hvac_mode"] == []
    assert sum("No safe way to restore" in item.message for item in caplog.records) == 1


async def test_the_status_names_the_load_and_its_place(hass: HomeAssistant, setup) -> None:
    attrs = hass.states.get("sensor.house_dishwasher_shedding").attributes
    assert (attrs["load"], attrs["order"]) == ("Dishwasher", 2)
