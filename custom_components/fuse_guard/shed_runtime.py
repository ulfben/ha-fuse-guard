"""Home Assistant side of load shedding: reads the loads, runs decide_shed, acts.

Owned by the FuseGuard, which calls `evaluate` after each throttle decision.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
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
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CONTROL_ENTITY,
    CONF_FUSE_A,
    CONF_KEEP_OFF,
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
    CONF_MIN_ON_MIN,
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
    DEFAULT_SHED_LOAD,
    LOAD_PHASES_ALL,
    METHOD_BUTTONS,
    METHOD_CLIMATE,
    METHOD_SWITCH,
    MODE_ACTIVE,
    MODE_OFF,
    MODE_SHADOW,
    switched_loads,
)
from .shedder import (
    OFF_STAGES,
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
    Stage,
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


def _record_from_store(row: dict[str, Any]) -> ShedRecord:
    stage = row.get("stage")
    if stage is None:  # stored before stages: "confirmed" meant off
        stage = Stage.OFF if row.get("confirmed", True) else Stage.SHEDDING
    return ShedRecord(
        since=float(row["since"]),
        expected_w=float(row["expected_w"]),
        stage=Stage(stage),
        stage_ts=row.get("stage_ts"),
        failed=bool(row.get("failed", False)),
        forced=bool(row.get("forced", False)),
        overdue=bool(row.get("overdue", False)),
        restore_value=row.get("restore_value"),
        method=row.get("method"),
        restore_entity=row.get("restore_entity"),
        name=row.get("name"),
    )


def state_from_store(stored: dict[str, Any] | None) -> ShedState:
    stored = stored or {}
    shed = {}
    for key, row in (stored.get("shed") or {}).items():
        try:
            shed[key] = _record_from_store(row)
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
        "shed": {
            k: {**asdict(r), "stage": r.stage.value, "room_since": None}
            for k, r in state.shed.items()
        },
        "history": {k: list(v) for k, v in state.history.items() if v},
        "protected_until": dict(state.protected_until),
        "last_action_ts": state.last_action_ts,
    }


class Shedding:
    """The switched loads of one guard.

    Two states: the real one, whose records are loads the guard really turned
    off, and the shadow one, which only plays out what would happen. Shadow
    sheds never use up a real cycle limit, and real records are kept, and
    restored, whatever the mode."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: dict[str, Any],
        phase_keys: tuple[str, ...],
        on_action: Callable[[ShedAction, str], None],
        persist: Callable[[], Awaitable[None]],
    ) -> None:
        self.hass = hass
        self.loads = switched_loads(options)
        self.by_key = {load[CONF_LOAD_ID]: load for load in self.loads}
        self.mode = MODE_SHADOW
        self.enabled: dict[str, bool] = {key: True for key in self.by_key}
        self.state = ShedState()  # real
        self.shadow_state = ShedState()
        self.decision: ShedDecision | None = None
        self._on_action = on_action
        self._persist = persist
        self._startup_restore = False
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
                    min_on_s=load.get(CONF_MIN_ON_MIN, DEFAULT_SHED_LOAD[CONF_MIN_ON_MIN]) * 60,
                    keep_off=bool(load.get(CONF_KEEP_OFF, False)),
                )
                for load in self.loads
            ),
        )

    @property
    def configured(self) -> bool:
        return bool(self.loads) or bool(self.state.shed)

    # Store

    def load_stored(self, stored: dict[str, Any]) -> None:
        self.mode = stored.get("shed_mode", MODE_SHADOW)
        self.enabled.update(
            {k: bool(v) for k, v in (stored.get("shed_enabled") or {}).items() if k in self.by_key}
        )
        self.state = state_from_store(stored.get("shed_state"))
        # Shadow records are pretend: nothing to restore. Its history stays.
        shadow = state_from_store(stored.get("shed_shadow_state"))
        self.shadow_state = replace(shadow, shed={}, last_action_ts=None)
        # HA was down for an unknown time: everything still off comes back.
        self._startup_restore = any(r.stage in OFF_STAGES for r in self.state.shed.values())

    def stored(self) -> dict[str, Any]:
        return {
            "shed_mode": self.mode,
            "shed_enabled": dict(self.enabled),
            "shed_state": state_to_store(self.state),
            "shed_shadow_state": state_to_store(replace(self.shadow_state, shed={})),
        }

    # Reading the loads

    def watched_entities(self) -> list[str]:
        keys = (CONF_CONTROL_ENTITY, CONF_RUN_ENTITY, CONF_POWER_ENTITY, CONF_RESUME_ENTITY)
        return [load[k] for load in self.loads for k in keys if load.get(k)]

    def _available(self, entity_id: str | None, button: bool = False) -> bool:
        """A button that was never pressed is "unknown", and still works."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return False
        return state.state != STATE_UNAVAILABLE if button else state.state not in _GONE_STATES

    def _running(self, load: dict[str, Any]) -> Running | None:
        owned = load[CONF_LOAD_ID] in self.state.shed
        method = load[CONF_METHOD]
        if method == METHOD_BUTTONS:
            run = self.hass.states.get(load[CONF_RUN_ENTITY])
            if run is None or run.state in _GONE_STATES:
                # A machine that's switched off drops off the network. If we
                # paused it, wait for it; otherwise it just isn't running.
                return None if owned else Running.GONE
            if run.state == load.get(CONF_RUN_STATE, DEFAULT_RUN_STATE):
                if not self._available(load[CONF_CONTROL_ENTITY], button=True):
                    return None  # can't pause it now
                return Running.RUNNING
            if run.state == load.get(CONF_PAUSED_STATE, DEFAULT_PAUSED_STATE):
                if owned and not self._available(load[CONF_RESUME_ENTITY], button=True):
                    return None  # can't resume it now: wait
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
        """Room the throttle must leave for loads we really shed, in any mode."""
        return reserved_amps(self.settings, self.state)

    # Deciding and acting

    async def evaluate(
        self, now: float, phases: dict[str, PhaseSample], throttle_relief: bool
    ) -> None:
        if not self.configured:
            self.decision = None
            return
        await self._restore_orphans()
        loads = {load[CONF_LOAD_ID]: self._snapshot(load) for load in self.loads}

        def inputs(**extra: Any) -> ShedInputs:
            return ShedInputs(
                now=now, phases=phases, loads=loads, throttle_relief=throttle_relief, **extra
            )

        if self.mode == MODE_ACTIVE:
            if self._startup_restore and not any(
                r.stage in OFF_STAGES for r in self.state.shed.values()
            ):
                self._startup_restore = False
            decision = decide_shed(
                self.settings,
                inputs(restore_all=self._startup_restore, restore_reason="restart"),
                self.state,
            )
            await self._apply(decision, real=True)
            self.decision = decision
            return
        if self.state.shed:
            # Shedding is off or shadow, but loads we really turned off are
            # still ours: bring them back, and see each one running again.
            reason = "shedding switched off" if self.mode == MODE_OFF else "shedding in shadow"
            decision = decide_shed(
                self.settings, inputs(restore_all=True, restore_reason=reason), self.state
            )
            await self._apply(decision, real=True)
        if self.mode == MODE_SHADOW:
            decision = decide_shed(self.settings, inputs(simulate=True), self.shadow_state)
            await self._apply(decision, real=False)
            self.decision = decision
        else:
            self.decision = None

    async def _restore_orphans(self) -> None:
        """Loads removed from the config while we had them off."""
        for key, record in list(self.state.shed.items()):
            if key in self.by_key:
                continue
            if record.stage in OFF_STAGES and not await self._restore(record):
                continue  # not reachable now; try again next time
            self.state = replace(
                self.state, shed={k: r for k, r in self.state.shed.items() if k != key}
            )
            await self._persist()
            if record.stage in OFF_STAGES:
                self._on_action(
                    ShedAction(
                        ActionKind.RESTORE,
                        key,
                        f"restore {record.name or key}: removed from load shedding",
                    ),
                    MODE_ACTIVE,
                )

    async def restore_all(self) -> None:
        """Send a restore for everything still off (the guard is stopping).

        Records stay, now restoring, so the next start sees each load running
        again, or tries once more."""
        self.shadow_state = replace(self.shadow_state, shed={})
        changed = False
        for key, record in sorted(self.state.shed.items(), key=lambda item: item[1].since):
            if record.stage not in OFF_STAGES or not await self._restore(record):
                continue
            now = self._now()
            self.state = replace(
                self.state,
                shed={
                    **self.state.shed,
                    key: replace(record, stage=Stage.RESTORING, stage_ts=now),
                },
            )
            changed = True
            self._on_action(
                ShedAction(
                    ActionKind.RESTORE, key, f"restore {record.name or key}: guard stopping"
                ),
                MODE_ACTIVE,
            )
        if changed:
            await self._persist()

    @staticmethod
    def _now() -> float:
        return dt_util.utcnow().timestamp()

    async def _apply(self, decision: ShedDecision, real: bool) -> None:
        previous = self.state if real else self.shadow_state
        if real:
            self.state = decision.state
        else:
            self.shadow_state = decision.state
        action = decision.action
        if real and action is not None and action.load is not None:
            load = self.by_key[action.load]
            if action.kind is ActionKind.SHED:
                # Write down how to bring it back before it goes off.
                record = replace(
                    self.state.shed[action.load],
                    restore_value=self._restore_value(load),
                    method=load[CONF_METHOD],
                    restore_entity=load[
                        CONF_RESUME_ENTITY
                        if load[CONF_METHOD] == METHOD_BUTTONS
                        else CONF_CONTROL_ENTITY
                    ],
                    name=load[CONF_NAME],
                )
                self.state = replace(self.state, shed={**self.state.shed, action.load: record})
                await self._persist()
                if not await self._shed(load):
                    _LOGGER.warning("Could not shed %s", load[CONF_NAME])
            elif action.kind in (
                ActionKind.RESTORE,
                ActionKind.FORCED_RESTORE,
                ActionKind.RETRY,
            ):
                record = self.state.shed.get(action.load)
                if record is not None:
                    # A failed call is sent again after the retry time; the
                    # record stays until the load runs again.
                    await self._restore(record)
        if real and decision.state.shed != previous.shed:
            await self._persist()
        if action is not None:
            self._on_action(action, MODE_ACTIVE if real else MODE_SHADOW)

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

    async def _restore(self, record: ShedRecord) -> bool:
        """Undo a shed the way the record says, whatever the config says now."""
        entity, method = record.restore_entity, record.method
        if entity is None or method is None:
            return False
        if not self._available(entity, button=method == METHOD_BUTTONS):
            return False
        if method == METHOD_BUTTONS:
            return await self._call("button", "press", {ATTR_ENTITY_ID: entity})
        if method == METHOD_CLIMATE:
            if record.restore_value is None:
                _LOGGER.warning("No HVAC mode saved for %s; leaving it off", record.name)
                return True
            return await self._call(
                "climate",
                "set_hvac_mode",
                {ATTR_ENTITY_ID: entity, "hvac_mode": record.restore_value},
            )
        if method == METHOD_SWITCH:
            return await self._call("switch", "turn_on", {ATTR_ENTITY_ID: entity})
        return False

    async def set_mode(self, mode: str) -> None:
        if mode == self.mode:
            return
        # Real records stay: the next evaluation restores them in any mode.
        # Pretend ones go; shadow history stays, apart from the real one.
        self.shadow_state = replace(self.shadow_state, shed={}, last_action_ts=None)
        self.mode = mode

    # Presentation

    @property
    def anything_shed(self) -> bool:
        return any(r.stage is not Stage.RESTORED for r in self._view().shed.values()) or any(
            r.stage is not Stage.RESTORED for r in self.state.shed.values()
        )

    def _view(self) -> ShedState:
        return self.state if self.mode == MODE_ACTIVE else self.shadow_state

    def status(self, key: str) -> tuple[LoadStatus, str]:
        real = self.state.shed.get(key)
        if real is not None and self.mode != MODE_ACTIVE and real.stage is not Stage.RESTORED:
            return LoadStatus.SHED, "being restored"
        if self.mode == MODE_OFF or self.decision is None:
            return LoadStatus.DISABLED if not self.enabled.get(key, True) else LoadStatus.IDLE, (
                "shedding off" if self.mode == MODE_OFF else "starting"
            )
        return self.decision.status.get(key, (LoadStatus.UNAVAILABLE, "unknown"))

    def attributes(self, key: str) -> dict[str, Any]:
        view = self._view()
        record = self.state.shed.get(key) or view.shed.get(key)
        _, reason = self.status(key)
        return {
            "reason": reason,
            "mode": self.mode,
            "stage": record.stage.value if record else None,
            "off_since": record.since if record else None,
            "expected_w": record.expected_w if record else None,
            "sheds_24h": len(view.history.get(key, ())),
            "entity_id": self.by_key[key][CONF_CONTROL_ENTITY],
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "enabled": dict(self.enabled),
            "state": state_to_store(self.state),
            "shadow_state": state_to_store(self.shadow_state),
            "status": {
                k: [s.value, r]
                for k, (s, r) in (self.decision.status if self.decision else {}).items()
            },
        }
