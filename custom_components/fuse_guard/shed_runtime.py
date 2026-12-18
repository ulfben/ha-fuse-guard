"""Home Assistant side of load shedding: reads the loads, runs decide_shed, acts.

Owned by the FuseGuard, which calls `evaluate` after each throttle decision.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from homeassistant.const import (
    ATTR_ENTITY_ID,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_CONTROL_ENTITY,
    CONF_FUSE_A,
    CONF_LIMIT_COUNT,
    CONF_LIMIT_DAY,
    CONF_LIMIT_WINDOW_MIN,
    CONF_LOAD_ID,
    CONF_LOAD_PHASES,
    CONF_MARGIN_A,
    CONF_MAX_OFF_MIN,
    CONF_METHOD,
    CONF_MIN_DRAW_W,
    CONF_MIN_OFF_MIN,
    CONF_MIN_OVER_A,
    CONF_NAME,
    CONF_PAUSED_STATE,
    CONF_POWER_ENTITY,
    CONF_PROTECT_MIN,
    CONF_RESTORE_HOLD_S,
    CONF_RESTORE_MARGIN_A,
    CONF_RESUME_ENTITY,
    CONF_RUN_ENTITY,
    CONF_RUN_STATE,
    CONF_SHED_DELAY_S,
    CONF_SHED_RESPONSE_S,
    CONF_VOLTAGE,
    DEFAULT_PAUSED_STATE,
    DEFAULT_RUN_STATE,
    LOAD_PHASES_ALL,
    METHOD_BUTTONS,
    METHOD_CLIMATE,
    MODE_ACTIVE,
    MODE_OFF,
    MODE_SHADOW,
    switched_loads,
)
from .shedder import (
    ActionKind,
    LoadSnapshot,
    LoadStatus,
    Running,
    ShedAction,
    ShedDecision,
    ShedInputs,
    ShedLoadSettings,
    ShedRecord,
    ShedSettings,
    ShedState,
    decide_shed,
    reserved_amps,
)
from .sources import PhaseSample

_LOGGER = logging.getLogger(__name__)
_GONE_STATES = (STATE_UNAVAILABLE, STATE_UNKNOWN)


def _number(state: State | None) -> float | None:
    if state is None:
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def state_from_store(stored: dict[str, Any] | None) -> ShedState:
    stored = stored or {}
    shed = {}
    for key, row in (stored.get("shed") or {}).items():
        try:
            shed[key] = ShedRecord(
                since=float(row["since"]),
                expected_w=float(row["expected_w"]),
                restore_value=row.get("restore_value"),
                confirmed=bool(row.get("confirmed", True)),
            )
        except (KeyError, TypeError, ValueError):
            continue
    return ShedState(
        shed=shed,
        history={k: tuple(float(t) for t in v) for k, v in (stored.get("history") or {}).items()},
        protected_until={k: float(v) for k, v in (stored.get("protected_until") or {}).items()},
        last_action_ts=stored.get("last_action_ts"),
    )


def state_to_store(state: ShedState) -> dict[str, Any]:
    return {
        "shed": {k: {**asdict(r), "room_since": None} for k, r in state.shed.items()},
        "history": {k: list(v) for k, v in state.history.items() if v},
        "protected_until": dict(state.protected_until),
        "last_action_ts": state.last_action_ts,
    }


class Shedding:
    """The switched loads of one guard."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: dict[str, Any],
        phase_keys: tuple[str, ...],
        on_action: Callable[[ShedAction, str], None],
    ) -> None:
        self.hass = hass
        self.loads = switched_loads(options)
        self.by_key = {load[CONF_LOAD_ID]: load for load in self.loads}
        self.mode = MODE_SHADOW
        self.enabled: dict[str, bool] = {key: True for key in self.by_key}
        self.state = ShedState()
        self.decision: ShedDecision | None = None
        self._on_action = on_action
        self._restore_pending = False
        o = options
        self.settings = ShedSettings(
            threshold_a=o[CONF_FUSE_A] - o[CONF_MARGIN_A],
            min_over_a=o[CONF_MIN_OVER_A],
            voltage=o[CONF_VOLTAGE],
            shed_delay_s=o[CONF_SHED_DELAY_S],
            response_s=o[CONF_SHED_RESPONSE_S],
            restore_margin_a=o[CONF_RESTORE_MARGIN_A],
            restore_hold_s=o[CONF_RESTORE_HOLD_S],
            loads=tuple(
                ShedLoadSettings(
                    key=load[CONF_LOAD_ID],
                    name=load[CONF_NAME],
                    phases=(
                        phase_keys
                        if load[CONF_LOAD_PHASES] == LOAD_PHASES_ALL
                        else (load[CONF_LOAD_PHASES],)
                    ),
                    min_draw_w=load[CONF_MIN_DRAW_W],
                    min_off_s=load[CONF_MIN_OFF_MIN] * 60,
                    max_off_s=load[CONF_MAX_OFF_MIN] * 60,
                    protect_s=load[CONF_PROTECT_MIN] * 60,
                    limit_count=load[CONF_LIMIT_COUNT],
                    limit_window_s=load[CONF_LIMIT_WINDOW_MIN] * 60,
                    limit_day=load[CONF_LIMIT_DAY],
                )
                for load in self.loads
            ),
        )

    @property
    def configured(self) -> bool:
        return bool(self.loads)

    # Store

    def load_stored(self, stored: dict[str, Any]) -> None:
        self.mode = stored.get("shed_mode", MODE_SHADOW)
        self.enabled.update(
            {k: bool(v) for k, v in (stored.get("shed_enabled") or {}).items() if k in self.by_key}
        )
        state = state_from_store(stored.get("shed_state"))
        if self.mode != MODE_ACTIVE:
            # Shadow records are pretend: nothing to restore.
            state = replace(state, shed={}, last_action_ts=None)
        self.state = state
        self._restore_pending = bool(state.shed)

    def stored(self) -> dict[str, Any]:
        return {
            "shed_mode": self.mode,
            "shed_enabled": dict(self.enabled),
            "shed_state": state_to_store(self.state),
        }

    # Reading the loads

    def watched_entities(self) -> list[str]:
        keys = (CONF_CONTROL_ENTITY, CONF_RUN_ENTITY, CONF_POWER_ENTITY, CONF_RESUME_ENTITY)
        return [load[k] for load in self.loads for k in keys if load.get(k)]

    def _running(self, load: dict[str, Any]) -> Running | None:
        owned = load[CONF_LOAD_ID] in self.state.shed
        method = load[CONF_METHOD]
        if method == METHOD_BUTTONS:
            run = self.hass.states.get(load[CONF_RUN_ENTITY])
            buttons = [
                self.hass.states.get(load[k]) for k in (CONF_CONTROL_ENTITY, CONF_RESUME_ENTITY)
            ]
            if run is None or run.state in _GONE_STATES:
                # A machine that's switched off drops off the network. If we
                # paused it, wait for it; otherwise it just isn't running.
                return None if owned else Running.GONE
            if run.state == load.get(CONF_RUN_STATE, DEFAULT_RUN_STATE):
                if any(b is None or b.state == STATE_UNAVAILABLE for b in buttons):
                    return None
                return Running.RUNNING
            if run.state == load.get(CONF_PAUSED_STATE, DEFAULT_PAUSED_STATE):
                return Running.STOPPED
            return Running.GONE
        control = self.hass.states.get(load[CONF_CONTROL_ENTITY])
        if control is None or control.state in _GONE_STATES:
            return None
        if method == METHOD_CLIMATE:
            return Running.STOPPED if control.state == STATE_OFF else Running.RUNNING
        if control.state == STATE_ON:
            return Running.RUNNING
        return Running.STOPPED if control.state == STATE_OFF else None

    def _snapshot(self, load: dict[str, Any]) -> LoadSnapshot:
        power_state = self.hass.states.get(load[CONF_POWER_ENTITY])
        power = None if power_state is None else _number(power_state)
        return LoadSnapshot(
            power_w=power,
            running=self._running(load),
            enabled=self.enabled.get(load[CONF_LOAD_ID], True),
        )

    def reserved_a(self) -> dict[str, float]:
        """Room the throttle must leave for loads we shed (real ones only)."""
        if self.mode != MODE_ACTIVE:
            return {}
        return reserved_amps(self.settings, self.state)

    # Deciding and acting

    async def evaluate(
        self, now: float, phases: dict[str, PhaseSample], throttle_relief: bool
    ) -> None:
        if not self.configured or self.mode == MODE_OFF:
            self.decision = None
            return
        if self._restore_pending:
            # After a restart everything we shed comes back first: HA was down
            # for an unknown time.
            if not await self.restore_all():
                return
            self._restore_pending = False
        decision = decide_shed(
            self.settings,
            ShedInputs(
                now=now,
                phases=phases,
                loads={load[CONF_LOAD_ID]: self._snapshot(load) for load in self.loads},
                throttle_relief=throttle_relief,
                simulate=self.mode == MODE_SHADOW,
            ),
            self.state,
        )
        await self._apply(decision)

    async def restore_all(self) -> bool:
        """Bring back everything we shed (startup, shedding stopped, unload).

        A load whose control is unavailable keeps its record and is tried again
        on the next call. Returns True when nothing is left shed."""
        for key, record in sorted(self.state.shed.items(), key=lambda item: item[1].since):
            load = self.by_key.get(key)
            if load is None:
                continue
            control = self.hass.states.get(
                load[
                    CONF_RESUME_ENTITY
                    if load[CONF_METHOD] == METHOD_BUTTONS
                    else CONF_CONTROL_ENTITY
                ]
            )
            if control is None or control.state in _GONE_STATES:
                continue
            if self.mode == MODE_ACTIVE and not await self._restore(load, record):
                continue
            self.state = replace(
                self.state, shed={k: r for k, r in self.state.shed.items() if k != key}
            )
            self._on_action(
                ShedAction(ActionKind.RESTORE, key, f"restore {load[CONF_NAME]}: shedding stopped"),
                self.mode,
            )
        return not self.state.shed

    async def _apply(self, decision: ShedDecision) -> None:
        previous = self.state
        self.decision = decision
        self.state = decision.state
        action = decision.action
        if action is None:
            return
        if self.mode == MODE_ACTIVE and action.load is not None:
            load = self.by_key[action.load]
            if action.kind is ActionKind.SHED:
                restore_value = self._restore_value(load)
                ok = await self._shed(load)
                record = self.state.shed.get(action.load)
                if record is not None and restore_value is not None:
                    self.state = replace(
                        self.state,
                        shed={
                            **self.state.shed,
                            action.load: replace(record, restore_value=restore_value),
                        },
                    )
                if not ok:
                    _LOGGER.warning("Could not shed %s", load[CONF_NAME])
            elif action.kind in (ActionKind.RESTORE, ActionKind.FORCED_RESTORE):
                record = previous.shed.get(action.load)
                if not await self._restore(load, record):
                    # Keep owning it, or it would stay off for good.
                    if record is not None:
                        self.state = replace(
                            self.state, shed={**self.state.shed, action.load: record}
                        )
        self._on_action(action, self.mode)

    def _restore_value(self, load: dict[str, Any]) -> str | None:
        if load[CONF_METHOD] != METHOD_CLIMATE:
            return None
        state = self.hass.states.get(load[CONF_CONTROL_ENTITY])
        return state.state if state is not None and state.state not in _GONE_STATES else None

    async def _call(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("%s.%s on %s failed: %s", domain, service, data, err)
            return False
        return True

    async def _shed(self, load: dict[str, Any]) -> bool:
        entity = load[CONF_CONTROL_ENTITY]
        if load[CONF_METHOD] == METHOD_BUTTONS:
            return await self._call("button", "press", {ATTR_ENTITY_ID: entity})
        if load[CONF_METHOD] == METHOD_CLIMATE:
            return await self._call(
                "climate", "set_hvac_mode", {ATTR_ENTITY_ID: entity, "hvac_mode": "off"}
            )
        return await self._call("switch", "turn_off", {ATTR_ENTITY_ID: entity})

    async def _restore(self, load: dict[str, Any], record: ShedRecord | None) -> bool:
        if load[CONF_METHOD] == METHOD_BUTTONS:
            return await self._call("button", "press", {ATTR_ENTITY_ID: load[CONF_RESUME_ENTITY]})
        if load[CONF_METHOD] == METHOD_CLIMATE:
            mode = record.restore_value if record and record.restore_value else None
            if mode is None:
                _LOGGER.warning("No HVAC mode saved for %s; leaving it off", load[CONF_NAME])
                return True
            return await self._call(
                "climate",
                "set_hvac_mode",
                {ATTR_ENTITY_ID: load[CONF_CONTROL_ENTITY], "hvac_mode": mode},
            )
        return await self._call("switch", "turn_on", {ATTR_ENTITY_ID: load[CONF_CONTROL_ENTITY]})

    async def set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        if self.mode == MODE_ACTIVE:
            await self.restore_all()
        # Pretend records from shadow are dropped, real ones were just restored.
        self.state = replace(self.state, shed={}, last_action_ts=None)
        self.mode = mode

    # Presentation

    def status(self, key: str) -> tuple[LoadStatus, str]:
        if self.mode == MODE_OFF or self.decision is None:
            return LoadStatus.DISABLED if not self.enabled.get(key, True) else LoadStatus.IDLE, (
                "shedding off" if self.mode == MODE_OFF else "starting"
            )
        return self.decision.status.get(key, (LoadStatus.UNAVAILABLE, "unknown"))

    def attributes(self, key: str) -> dict[str, Any]:
        record = self.state.shed.get(key)
        _, reason = self.status(key)
        return {
            "reason": reason,
            "mode": self.mode,
            "off_since": record.since if record else None,
            "expected_w": record.expected_w if record else None,
            "sheds_24h": len(self.state.history.get(key, ())),
            "entity_id": self.by_key[key][CONF_CONTROL_ENTITY],
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "enabled": dict(self.enabled),
            "state": state_to_store(self.state),
            "status": {
                k: [s.value, r]
                for k, (s, r) in (self.decision.status if self.decision else {}).items()
            },
        }
