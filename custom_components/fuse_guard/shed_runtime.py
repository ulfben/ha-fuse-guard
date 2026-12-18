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
    phases = row.get("phases")
    return ShedRecord(
        since=float(row["since"]),
        expected_w=float(row["expected_w"]),
        stage=Stage(stage),
        stage_ts=row.get("stage_ts"),
        failed=bool(row.get("failed", False)),
        forced=bool(row.get("forced", False)),
        overdue=bool(row.get("overdue", False)),
        off_since=row.get("off_since"),
        retry=bool(row.get("retry", False)),
        restore_value=row.get("restore_value"),
        owed=bool(row.get("owed", False)),
        blocked=bool(row.get("blocked", False)),
        min_off_s=row.get("min_off_s"),
        max_off_s=row.get("max_off_s"),
        protect_s=row.get("protect_s"),
        min_on_s=row.get("min_on_s"),
        keep_off=row.get("keep_off"),
        method=row.get("method"),
        restore_entity=row.get("restore_entity"),
        name=row.get("name"),
        control_entity=row.get("control_entity"),
        run_entity=row.get("run_entity"),
        run_state=row.get("run_state"),
        paused_state=row.get("paused_state"),
        power_entity=row.get("power_entity"),
        phases=tuple(phases) if phases else None,
    )


def _watch_from_record(record: ShedRecord) -> dict[str, Any] | None:
    """The entities of the load as it was shed, in the config's shape.

    None if the record is too old to say how to watch it."""
    method = record.method
    control = record.control_entity
    if control is None and method in (METHOD_SWITCH, METHOD_CLIMATE):
        control = record.restore_entity  # the same entity for these methods
    if method is None or control is None:
        return None
    if method == METHOD_BUTTONS and record.run_entity is None:
        return None
    return {
        CONF_METHOD: method,
        CONF_CONTROL_ENTITY: control,
        CONF_RESUME_ENTITY: record.restore_entity,
        CONF_RUN_ENTITY: record.run_entity,
        CONF_RUN_STATE: record.run_state or DEFAULT_RUN_STATE,
        CONF_PAUSED_STATE: record.paused_state or DEFAULT_PAUSED_STATE,
        CONF_POWER_ENTITY: record.power_entity,
    }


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
        last_reason={k: str(v) for k, v in (stored.get("last_reason") or {}).items()},
        protected_until={k: float(v) for k, v in (stored.get("protected_until") or {}).items()},
        last_action_ts=stored.get("last_action_ts"),
    )


def state_to_store(state: ShedState) -> dict[str, Any]:
    return {
        "shed": {
            k: {
                **asdict(r),
                "stage": r.stage.value,
                "room_since": None,
                "phases": list(r.phases) if r.phases else None,
            }
            for k, r in state.shed.items()
        },
        "history": {k: list(v) for k, v in state.history.items() if v},
        "last_reason": dict(state.last_reason),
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
        self._phase_keys = phase_keys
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
        # HA was down for an unknown time: everything still off is owed a
        # restore, whatever its room or keep-off setting, until it runs again
        # or is released. A restore that was already sent stays a restore in
        # flight: if it has had its retry time, this evaluation sends it again.
        shed = {}
        for key, record in self.state.shed.items():
            if record.stage is Stage.RESTORING:
                record = replace(record, owed=True, retry=True)
            elif record.stage in OFF_STAGES:
                record = replace(record, owed=True)
            else:
                record = replace(record, owed=False)
            shed[key] = record
        self.state = replace(self.state, shed=shed)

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
        watches = [
            *self.loads,
            *(w for w in map(_watch_from_record, self.state.shed.values()) if w),
        ]
        return list(dict.fromkeys(w[k] for w in watches for k in keys if w.get(k)))

    def _watch(self, key: str, state: ShedState | None = None) -> dict[str, Any] | None:
        """What to watch for a load: the load the guard shed while it owns
        it (even if it was edited or removed since), the config otherwise."""
        record = (self.state if state is None else state).shed.get(key)
        if record is not None and (watch := _watch_from_record(record)) is not None:
            return watch
        return self.by_key.get(key)

    def _available(self, entity_id: str | None, button: bool = False) -> bool:
        """A button that was never pressed is "unknown", and still works."""
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None:
            return False
        return state.state != STATE_UNAVAILABLE if button else state.state not in _GONE_STATES

    def _running(self, load: dict[str, Any], owned: bool) -> Running | None:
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

    def _snapshot(self, key: str, state: ShedState) -> LoadSnapshot:
        load = self._watch(key, state)
        if load is None:
            return LoadSnapshot(power_w=None, running=None)
        power_entity = load.get(CONF_POWER_ENTITY)
        power_state = self.hass.states.get(power_entity) if power_entity else None
        power = None if power_state is None else _number(power_state)
        return LoadSnapshot(
            power_w=power,
            running=self._running(load, key in state.shed),
            enabled=self.enabled.get(key, True),
        )

    def _settings_for(self, state: ShedState) -> ShedSettings:
        """The configured loads, plus each removed one the guard still owns.

        While the guard owns a load, its record decides the phases, name and
        timing: editing or removing the load must not move a restore to a
        different phase, or shorten the window for a late pause."""

        def owned(load: ShedLoadSettings) -> ShedLoadSettings:
            record = state.shed.get(load.key)
            if record is None or record.stage is Stage.RESTORED:
                return load
            return replace(
                load,
                name=record.name or load.name,
                phases=record.phases or load.phases,
                min_off_s=(record.min_off_s if record.min_off_s is not None else load.min_off_s),
                max_off_s=(record.max_off_s if record.max_off_s is not None else load.max_off_s),
                protect_s=(record.protect_s if record.protect_s is not None else load.protect_s),
                min_on_s=record.min_on_s if record.min_on_s is not None else load.min_on_s,
                keep_off=(record.keep_off if record.keep_off is not None else load.keep_off),
            )

        configured = [owned(load) for load in self.settings.loads]
        removed = [
            ShedLoadSettings(
                key=key,
                name=record.name or key,
                phases=record.phases or self._phase_keys,
                min_draw_w=0.0,
                min_off_s=record.min_off_s or 0.0,
                max_off_s=record.max_off_s or 0.0,
                protect_s=record.protect_s or 0.0,
                limit_count=0,
                limit_window_s=0.0,
                limit_day=0,
                min_on_s=record.min_on_s or 0.0,
                keep_off=bool(record.keep_off),
                removed=True,
            )
            for key, record in state.shed.items()
            if key not in self.by_key
        ]
        if not removed:
            return replace(self.settings, loads=tuple(configured))
        return replace(self.settings, loads=(*configured, *removed))

    def reserved_a(self) -> dict[str, float]:
        """Room the throttle must leave for loads we really shed, in any mode."""
        return reserved_amps(self._settings_for(self.state), self.state)

    # Deciding and acting

    async def evaluate(
        self, now: float, phases: dict[str, PhaseSample], throttle_relief: bool
    ) -> None:
        if not self.configured:
            self.decision = None
            return
        await self._release_unwatchable()
        # Shadow records of removed loads are pretend: they just go.
        self.shadow_state = replace(
            self.shadow_state,
            shed={k: r for k, r in self.shadow_state.shed.items() if k in self.by_key},
        )

        def inputs(state: ShedState, **extra: Any) -> ShedInputs:
            keys = {*self.by_key, *state.shed}
            return ShedInputs(
                now=now,
                phases=phases,
                loads={key: self._snapshot(key, state) for key in keys},
                throttle_relief=throttle_relief,
                **extra,
            )

        if self.mode == MODE_ACTIVE:
            decision = decide_shed(
                self._settings_for(self.state),
                inputs(self.state),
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
                self._settings_for(self.state),
                inputs(self.state, restore_all=True, restore_reason=reason),
                self.state,
            )
            await self._apply(decision, real=True)
        if self.mode == MODE_SHADOW:
            decision = decide_shed(
                self.settings, inputs(self.shadow_state, simulate=True), self.shadow_state
            )
            await self._apply(decision, real=False)
            self.decision = decision
        else:
            self.decision = None

    async def _release_unwatchable(self) -> None:
        """A removed load whose record predates watching: there is nothing to
        restore it to. Say so once and let the record go, instead of retrying
        and reserving its room for ever."""
        changed = False
        for key, record in list(self.state.shed.items()):
            if key in self.by_key or _watch_from_record(record) is not None:
                continue
            name = record.name or key
            _LOGGER.warning(
                "Cannot restore %s: no saved entities and it is no longer configured; "
                "releasing the record",
                name,
            )
            self.state = replace(
                self.state, shed={k: r for k, r in self.state.shed.items() if k != key}
            )
            changed = True
            self._on_action(
                ShedAction(
                    ActionKind.RELEASED,
                    key,
                    f"release {name}: no saved entities to restore it",
                ),
                MODE_ACTIVE,
            )
        if changed:
            await self._persist()

    async def restore_all(self) -> None:
        """Restore what the guard still has off (the guard is stopping).

        Each load is checked first, as in a normal evaluation: one that is
        running again (someone turned it on, or changed its mode) or whose
        program ended is let go, not restored. One that can't be read keeps
        its record for the next start. Restored ones stay, now restoring, so
        the next start sees each running again, or tries once more."""
        self.shadow_state = replace(self.shadow_state, shed={})
        changed = False
        now = self._now()
        owned = {load.key: load for load in self._settings_for(self.state).loads}
        for key, record in sorted(self.state.shed.items(), key=lambda item: item[1].since):
            if record.stage not in OFF_STAGES:
                continue
            if record.blocked:
                continue  # a person must decide; never retry it
            running = self._snapshot(key, self.state).running
            if running is None:
                continue  # can't tell: the next start decides
            name = record.name or key
            if running is Running.GONE:
                self.state = replace(
                    self.state, shed={k: r for k, r in self.state.shed.items() if k != key}
                )
                changed = True
                self._on_action(
                    ShedAction(ActionKind.RELEASED, key, f"release {name}: program ended"),
                    MODE_ACTIVE,
                )
                continue
            if running is Running.RUNNING:
                if record.stage is Stage.SHEDDING:
                    continue  # a shed that hasn't taken; the next start decides
                load = owned.get(key)
                after = (
                    0.0
                    if load is None
                    else (load.forced_protect_s if record.forced else load.min_on_s)
                )
                self.state = replace(
                    replace(
                        self.state,
                        shed={k: r for k, r in self.state.shed.items() if k != key},
                    ),
                    protected_until={**self.state.protected_until, key: now + after},
                )
                changed = True
                self._on_action(
                    ShedAction(
                        ActionKind.RELEASED,
                        key,
                        f"release {name}: turned back on by someone else",
                    ),
                    MODE_ACTIVE,
                )
                continue
            restored = await self._restore(key, record)
            if restored is None:
                if key in self.by_key:
                    self.state = replace(
                        self.state,
                        shed={
                            **self.state.shed,
                            key: replace(
                                record,
                                stage=Stage.OFF,
                                stage_ts=now,
                                room_since=None,
                                blocked=True,
                            ),
                        },
                    )
                    _LOGGER.warning("No safe way to restore %s; leaving it off for a person", name)
                else:
                    self.state = replace(
                        self.state,
                        shed={k: r for k, r in self.state.shed.items() if k != key},
                    )
                    _LOGGER.warning(
                        "Cannot restore %s: no saved entities and it is no longer "
                        "configured; releasing the record",
                        name,
                    )
                changed = True
                continue
            if not restored:
                continue  # not reachable now
            self.state = replace(
                self.state,
                shed={
                    **self.state.shed,
                    key: replace(record, stage=Stage.RESTORING, stage_ts=now),
                },
            )
            changed = True
            self._on_action(
                ShedAction(ActionKind.RESTORE, key, f"restore {name}: guard stopping"),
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
            if action.kind is ActionKind.SHED:
                load = self.by_key[action.load]
                buttons = load[CONF_METHOD] == METHOD_BUTTONS
                # Write down how to bring it back, and how to see that it
                # did, before it goes off.
                record = replace(
                    self.state.shed[action.load],
                    restore_value=self._restore_value(load),
                    method=load[CONF_METHOD],
                    restore_entity=load[CONF_RESUME_ENTITY if buttons else CONF_CONTROL_ENTITY],
                    name=load[CONF_NAME],
                    control_entity=load[CONF_CONTROL_ENTITY],
                    run_entity=load.get(CONF_RUN_ENTITY) if buttons else None,
                    run_state=load.get(CONF_RUN_STATE, DEFAULT_RUN_STATE) if buttons else None,
                    paused_state=(
                        load.get(CONF_PAUSED_STATE, DEFAULT_PAUSED_STATE) if buttons else None
                    ),
                    power_entity=load.get(CONF_POWER_ENTITY),
                    phases=next(x.phases for x in self.settings.loads if x.key == action.load),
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
                if record is not None and not record.blocked:
                    # A failed call is sent again after the retry time; the
                    # record stays until the load runs again.
                    restored = await self._restore(action.load, record)
                    if restored is None:
                        # No saved mode (a climate load) or no entity: a person
                        # must decide. Keep it off, and don't try again.
                        self.state = replace(
                            self.state,
                            shed={
                                **self.state.shed,
                                action.load: replace(
                                    record,
                                    stage=Stage.OFF,
                                    room_since=None,
                                    blocked=True,
                                ),
                            },
                        )
                        _LOGGER.warning(
                            "No safe way to restore %s; leaving it off for a person",
                            record.name or action.load,
                        )
                        action = None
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

    async def _restore(self, key: str, record: ShedRecord) -> bool | None:
        """Undo a shed the way the record says, whatever the config says now.

        Returns False when it can't be done now (not reachable), and None when
        it can't be done without a person: the load is gone and the record
        predates saved entities, or a climate record has no saved mode."""
        watch = _watch_from_record(record) or self.by_key.get(key)
        if watch is None:
            return None
        method = watch[CONF_METHOD]
        entity = (
            watch.get(CONF_RESUME_ENTITY)
            if method == METHOD_BUTTONS
            else watch.get(CONF_CONTROL_ENTITY)
        )
        if entity is None:
            return None
        if not self._available(entity, button=method == METHOD_BUTTONS):
            return False
        if method == METHOD_BUTTONS:
            return await self._call("button", "press", {ATTR_ENTITY_ID: entity})
        if method == METHOD_CLIMATE:
            if record.restore_value is None:
                return None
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
        # An overload is timed afresh in the new mode: a reading taken before
        # the change must not start the clock.
        now = self._now()
        self.shadow_state = replace(
            self.shadow_state,
            shed={},
            last_action_ts=None,
            over_since={p: now for p in self._phase_keys},
            reported=frozenset(),
        )
        self.state = replace(
            self.state,
            over_since={p: now for p in self._phase_keys},
            reported=frozenset(),
        )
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
        now = self._now()
        history = view.history.get(key, ())
        return {
            "load": self.by_key[key][CONF_NAME],
            "order": [load[CONF_LOAD_ID] for load in self.loads].index(key) + 1,
            "reason": reason,
            "mode": self.mode,
            "stage": record.stage.value if record else None,
            "off_since": (record.off_since or record.since) if record else None,
            "expected_w": record.expected_w if record else None,
            "sheds_1h": sum(1 for t in history if 0 <= now - t < 3600),
            "sheds_24h": len(history),
            "last_reason": view.last_reason.get(key) or self.state.last_reason.get(key),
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
