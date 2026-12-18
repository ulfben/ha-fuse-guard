"""Constants for Fuse Guard."""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "fuse_guard"

# Fuse
CONF_NAME: Final = "name"
CONF_FUSE_A: Final = "fuse_a"
CONF_PHASES: Final = "phases"
CONF_MARGIN_A: Final = "margin_a"
CONF_VOLTAGE: Final = "voltage"

# Phase sources
CONF_PHASE_SENSORS: Final = "phase_sensors"  # {"l1": [entity_id, ...], ...}
CONF_FRESHNESS_S: Final = "freshness_s"
PHASE_KEYS: Final = ("l1", "l2", "l3")

# Loads. Stored as a list so v2 can add more loads (and switched loads)
# without migrating existing entries.
CONF_LOADS: Final = "loads"
CONF_KIND: Final = "kind"
KIND_SETPOINT: Final = "setpoint"
CONF_SETPOINT_ENTITY: Final = "setpoint_entity"
CONF_TARGET_ENTITY: Final = "target_entity"
CONF_TARGET_W: Final = "target_w"
CONF_ACTIVE_CONDITIONS: Final = "active_conditions"  # HA condition configs, ANDed
CONF_READBACK_ENTITY: Final = "readback_entity"
CONF_ACTUAL_ENTITY: Final = "actual_entity"
CONF_ACTUAL_SIGN: Final = "actual_sign"
SIGN_POSITIVE: Final = "positive"  # positive while consuming
SIGN_NEGATIVE: Final = "negative"  # negative while consuming (e.g. Sungrow battery)
CONF_LOAD_PHASES: Final = "load_phases"
LOAD_PHASES_ALL: Final = "all"

# Switched loads (load shedding, docs/DESIGN.md section 11). Kept in the same
# list as the setpoint load, in shedding order.
KIND_SWITCHED: Final = "switched"
CONF_LOAD_ID: Final = "id"  # stable key for entity unique ids and the store
CONF_METHOD: Final = "method"
METHOD_SWITCH: Final = "switch"  # switch.turn_off / turn_on (a smart plug)
METHOD_BUTTONS: Final = "buttons"  # press pause / press resume
METHOD_CLIMATE: Final = "climate"  # HVAC mode off / back to what it was
SHED_METHODS: Final = (METHOD_BUTTONS, METHOD_CLIMATE, METHOD_SWITCH)
CONF_CONTROL_ENTITY: Final = "control_entity"  # the switch, climate or pause button
CONF_RESUME_ENTITY: Final = "resume_entity"  # buttons only
CONF_RUN_ENTITY: Final = "run_entity"  # buttons only: shows whether it runs
CONF_RUN_STATE: Final = "run_state"
CONF_PAUSED_STATE: Final = "paused_state"
CONF_POWER_ENTITY: Final = "power_entity"
CONF_MIN_DRAW_W: Final = "min_draw_w"
CONF_MIN_OFF_MIN: Final = "min_off_min"
CONF_MAX_OFF_MIN: Final = "max_off_min"
CONF_PROTECT_MIN: Final = "protect_min"
CONF_LIMIT_COUNT: Final = "limit_count"
CONF_LIMIT_WINDOW_MIN: Final = "limit_window_min"
CONF_LIMIT_DAY: Final = "limit_day"
CONF_MIN_ON_MIN: Final = "min_on_min"
CONF_KEEP_OFF: Final = "keep_off"

DEFAULT_RUN_STATE: Final = "run"
DEFAULT_PAUSED_STATE: Final = "pause"
# A pause or soft stop is what the appliance is made for; a power cut is not,
# so a plug gets fewer and longer cuts.
DEFAULT_SHED_LOAD: Final = {
    CONF_MIN_DRAW_W: 500,
    CONF_MIN_OFF_MIN: 10,
    CONF_MAX_OFF_MIN: 30,
    CONF_PROTECT_MIN: 15,
    CONF_MIN_ON_MIN: 10,
    CONF_KEEP_OFF: False,
    CONF_LIMIT_COUNT: 2,
    CONF_LIMIT_WINDOW_MIN: 60,
    CONF_LIMIT_DAY: 6,
}
DEFAULT_SHED_LOAD_SWITCH: Final = {
    **DEFAULT_SHED_LOAD,
    CONF_MIN_OFF_MIN: 15,
    CONF_LIMIT_COUNT: 1,
    CONF_LIMIT_WINDOW_MIN: 120,
    CONF_LIMIT_DAY: 2,
}

# Advanced (options only). Defaults match the automation this replaces.
CONF_INTERVAL_S: Final = "interval_s"
CONF_MIN_OVER_A: Final = "min_over_a"
CONF_BASE_DROP_W: Final = "base_drop_w"
CONF_CUT_INTERVAL_S: Final = "cut_interval_s"
CONF_RESPONSE_S: Final = "response_s"
CONF_COOLDOWN_S: Final = "cooldown_s"
CONF_SETTLING_S: Final = "settling_s"
CONF_RECOVERY_INTERVAL_S: Final = "recovery_interval_s"
CONF_RECOVERY_GAIN: Final = "recovery_gain"
CONF_STEP_W: Final = "step_w"
CONF_STARTUP_HOLD_S: Final = "startup_hold_s"
CONF_ON_MISSING_DATA: Final = "on_missing_data"
CONF_SHED_DELAY_S: Final = "shed_delay_s"
CONF_SHED_RESPONSE_S: Final = "shed_response_s"
CONF_RESTORE_MARGIN_A: Final = "restore_margin_a"
CONF_RESTORE_HOLD_S: Final = "restore_hold_s"
MISSING_PAUSE: Final = "pause"
MISSING_HOLD: Final = "hold"

DEFAULT_NAME: Final = "Fuse Guard"
DEFAULT_FUSE_A: Final = 16
DEFAULT_PHASES: Final = 3
DEFAULT_MARGIN_A: Final = 0.6
DEFAULT_VOLTAGE: Final = 230
DEFAULT_FRESHNESS_S: Final = 60

DEFAULT_ADVANCED: Final = {
    CONF_INTERVAL_S: 10,
    CONF_MIN_OVER_A: 0.2,
    CONF_BASE_DROP_W: 310,
    CONF_CUT_INTERVAL_S: 10,
    CONF_RESPONSE_S: 8,
    CONF_COOLDOWN_S: 60,
    CONF_SETTLING_S: 30,
    CONF_RECOVERY_INTERVAL_S: 60,
    CONF_RECOVERY_GAIN: 0.6,
    CONF_STEP_W: 100,
    CONF_STARTUP_HOLD_S: 60,
    CONF_ON_MISSING_DATA: MISSING_PAUSE,
    # Load shedding. 60 s skips the 10-30 s spikes of compressor and heater
    # starts; every sustained overload in the reference data lasted >= 150 s.
    CONF_SHED_DELAY_S: 60,
    # A cloud pause plus a plug's power report plus an inverter meter poll.
    CONF_SHED_RESPONSE_S: 30,
    CONF_RESTORE_MARGIN_A: 0.5,
    CONF_RESTORE_HOLD_S: 30,
}

# Fired on every write (and, in shadow mode, every would-be write).
EVENT_ACTION: Final = "fuse_guard_action"

# Guard modes (select entity)
MODE_OFF: Final = "off"
MODE_SHADOW: Final = "shadow"
MODE_ACTIVE: Final = "active"


def setpoint_load(options: dict) -> dict:
    """The throttled load: the first one that isn't switched."""
    return next(load for load in options[CONF_LOADS] if load.get(CONF_KIND) != KIND_SWITCHED)


def switched_loads(options: dict) -> list[dict]:
    """The loads that can be shed, in shedding order."""
    return [load for load in options.get(CONF_LOADS, []) if load.get(CONF_KIND) == KIND_SWITCHED]
