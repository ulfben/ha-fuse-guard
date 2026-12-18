"""Load shedding: switch off, pause or soft-stop loads the throttle can't reach.

Pure Python (no Home Assistant imports). `decide_shed` is deterministic, like
`controller.decide`, and returns at most one action per evaluation. The rules
are in docs/DESIGN.md, section 11.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum

from .sources import PhaseSample

DAY_S = 24 * 3600


class LoadStatus(StrEnum):
    """Values of a shed load's status sensor."""

    READY = "ready"  # running and drawing enough to be worth shedding
    IDLE = "idle"  # off, finished or drawing too little
    SHED = "shed"  # off or paused by the guard
    PROTECTED = "protected"  # forced back on; not shed again for a while
    LIMIT_REACHED = "limit_reached"  # cycle limit used up
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"  # shedding turned off for this load


class Running(StrEnum):
    """What the load's own entities say, translated by the runtime."""

    RUNNING = "running"  # switch on, program running, climate not off
    STOPPED = "stopped"  # switch off, program paused, climate off
    GONE = "gone"  # program ended or was cancelled: nothing left to resume


class ActionKind(StrEnum):
    SHED = "shed"
    RESTORE = "restore"
    FORCED_RESTORE = "forced_restore"  # restored at the maximum off time
    FAILED = "failed"  # shed, but the load kept drawing
    RELEASED = "released"  # someone else turned it back on, or the program ended
    NOTHING = "nothing"  # sustained overload, nothing eligible to shed


@dataclass(frozen=True)
class ShedLoadSettings:
    key: str
    name: str
    phases: tuple[str, ...]
    min_draw_w: float
    min_off_s: float
    max_off_s: float
    protect_s: float
    limit_count: int  # sheds allowed per limit_window_s
    limit_window_s: float
    limit_day: int  # sheds allowed per 24 h


@dataclass(frozen=True)
class ShedSettings:
    threshold_a: float
    min_over_a: float
    voltage: float
    shed_delay_s: float  # overload must last this long before shedding
    response_s: float  # time for a shed or restore to show in the meters
    restore_margin_a: float
    restore_hold_s: float  # the room must last this long before a restore
    loads: tuple[ShedLoadSettings, ...]

    def amps(self, load: ShedLoadSettings, power_w: float) -> float:
        """What a load's power adds to each of its phases."""
        return max(0.0, power_w) / (self.voltage * len(load.phases))


@dataclass(frozen=True)
class LoadSnapshot:
    power_w: float | None  # None: power sensor missing or stale
    running: Running | None  # None: control or indicator unavailable
    enabled: bool = True


@dataclass(frozen=True)
class ShedRecord:
    """A load the guard has shed (persisted: the guard must restore it)."""

    since: float
    expected_w: float  # what it drew just before the shed
    restore_value: str | None = None  # e.g. the HVAC mode to go back to
    confirmed: bool = False  # its power dropped after the shed
    room_since: float | None = None  # when the room to restore it appeared


@dataclass(frozen=True)
class ShedInputs:
    now: float
    phases: dict[str, PhaseSample]
    loads: dict[str, LoadSnapshot]
    # The throttle can still give relief: its load is active, the throttle is
    # writing (mode active) and its setpoint is above 0.
    throttle_relief: bool
    # Shadow: nothing is switched. Shed loads are assumed off, and their
    # expected power is taken off the phases so the decision plays out as if.
    simulate: bool = False


@dataclass(frozen=True)
class ShedState:
    shed: dict[str, ShedRecord] = field(default_factory=dict)
    history: dict[str, tuple[float, ...]] = field(default_factory=dict)  # shed times
    protected_until: dict[str, float] = field(default_factory=dict)
    over_since: dict[str, float] = field(default_factory=dict)  # per phase
    reported: frozenset[str] = frozenset()  # phases with "nothing to shed" logged
    last_action_ts: float | None = None


@dataclass(frozen=True)
class ShedAction:
    kind: ActionKind
    load: str | None  # None for NOTHING
    reason: str
    phase: str | None = None
    current_a: float | None = None
    power_w: float | None = None


@dataclass(frozen=True)
class ShedDecision:
    action: ShedAction | None
    state: ShedState
    status: dict[str, tuple[LoadStatus, str]]
    reserved_a: dict[str, float]  # per phase, room kept free for shed loads
    nothing_to_shed: bool  # a sustained overload with nothing eligible


def _phase_now(sample: PhaseSample | None) -> float | None:
    """The most recent reading. A spike from a slow meter stays the highest
    fresh reading for up to its freshness window; the newest one doesn't."""
    return sample.newest if sample is not None else None


def reserved_amps(s: ShedSettings, state: ShedState) -> dict[str, float]:
    """Expected amps per phase of every load currently shed."""
    relief: dict[str, float] = {}
    by_key = {load.key: load for load in s.loads}
    for key, record in state.shed.items():
        load = by_key.get(key)
        if load is None:
            continue
        for phase in load.phases:
            relief[phase] = relief.get(phase, 0.0) + s.amps(load, record.expected_w)
    return relief


def _shed_times(state: ShedState, key: str, now: float) -> tuple[float, ...]:
    return tuple(t for t in state.history.get(key, ()) if now - t < DAY_S)


def decide_shed(settings: ShedSettings, inputs: ShedInputs, state: ShedState) -> ShedDecision:
    """Return at most one action, the new state and each load's status."""
    s, i, now = settings, inputs, inputs.now
    by_key = {load.key: load for load in s.loads}
    # Forget records and history of loads that were removed from the config.
    shed = {k: r for k, r in state.shed.items() if k in by_key}
    history = {k: _shed_times(state, k, now) for k in by_key}
    protected = {k: t for k, t in state.protected_until.items() if k in by_key and t > now}
    state = replace(state, shed=shed, history=history, protected_until=protected)

    relief = reserved_amps(s, state)
    # Phase currents the decision works with. In shadow the shed loads are
    # still running, so their expected power comes off.
    current: dict[str, float | None] = {}
    for phase, sample in i.phases.items():
        value = _phase_now(sample)
        if value is not None and i.simulate:
            value -= relief.get(phase, 0.0)
        current[phase] = value

    limit_a = s.threshold_a + s.min_over_a
    over = {
        p: v is not None and round(v - s.threshold_a, 2) >= s.min_over_a for p, v in current.items()
    }
    over_since = {p: state.over_since.get(p, now) for p, is_over in over.items() if is_over}
    reported = frozenset(p for p in state.reported if over.get(p))
    state = replace(state, over_since=over_since, reported=reported)
    settled = state.last_action_ts is None or now - state.last_action_ts >= s.response_s

    action: ShedAction | None = None

    def act(kind: ActionKind, key: str | None, reason: str, **extra) -> None:
        nonlocal action, state
        action = ShedAction(kind, key, reason, **extra)
        if kind is not ActionKind.NOTHING:
            state = replace(state, last_action_ts=now)

    # 1. Follow up on what we shed: did it work, did someone take it back?
    for key, record in list(state.shed.items()):
        if action is not None:
            break
        snap = i.loads.get(key)
        load = by_key[key]
        if snap is None or snap.running is None:
            continue  # unavailable: keep the record, restore once it's back
        if snap.running is Running.GONE:
            state = replace(state, shed={k: r for k, r in state.shed.items() if k != key})
            act(ActionKind.RELEASED, key, f"release {load.name}: program ended")
            break
        if i.simulate:
            if not record.confirmed:
                state = _set_record(state, key, replace(record, confirmed=True))
            continue
        if not record.confirmed:
            if now - record.since < s.response_s:
                continue
            drawing = snap.power_w is not None and snap.power_w >= load.min_draw_w
            if drawing or snap.running is Running.RUNNING:
                # Don't try it again straight away; move on to the next load.
                state = replace(
                    state,
                    shed={k: r for k, r in state.shed.items() if k != key},
                    protected_until={**state.protected_until, key: now + load.protect_s},
                )
                act(
                    ActionKind.FAILED,
                    key,
                    f"{load.name} still drawing {int(snap.power_w or 0)} W after the shed",
                    power_w=snap.power_w,
                )
                break
            state = _set_record(state, key, replace(record, confirmed=True))
        elif snap.running is Running.RUNNING:
            state = replace(state, shed={k: r for k, r in state.shed.items() if k != key})
            act(ActionKind.RELEASED, key, f"release {load.name}: turned back on by someone else")
            break

    # 2. Restore: the load off longest first, once the last action has shown.
    if action is None and settled and state.shed:
        key = min(state.shed, key=lambda k: state.shed[k].since)
        record, load = state.shed[key], by_key[key]
        snap = i.loads.get(key)
        off_s = now - record.since
        available = snap is not None and snap.running is not None
        need_a = s.amps(load, record.expected_w) + s.restore_margin_a
        # Room on its phases, with itself still off (in shadow: taken off).
        rooms = [s.threshold_a - v for p in load.phases if (v := current.get(p)) is not None]
        has_room = len(rooms) == len(load.phases) and min(rooms) >= need_a
        room_since = (record.room_since or now) if has_room else None
        if room_since != record.room_since:
            state = _set_record(state, key, replace(record, room_since=room_since))
        if not available:
            pass
        elif off_s >= load.max_off_s:
            state = replace(
                state,
                shed={k: r for k, r in state.shed.items() if k != key},
                protected_until={**state.protected_until, key: now + load.protect_s},
            )
            act(
                ActionKind.FORCED_RESTORE,
                key,
                f"restore {load.name}: off for {int(off_s // 60)} min (maximum)",
            )
        elif (
            off_s >= load.min_off_s
            and room_since is not None
            and (now - room_since >= s.restore_hold_s)
        ):
            state = replace(state, shed={k: r for k, r in state.shed.items() if k != key})
            act(
                ActionKind.RESTORE,
                key,
                f"restore {load.name}: room for {need_a - s.restore_margin_a:.1f} A",
            )

    # 3. Shed: a sustained overload the throttle can't fix.
    nothing = False
    if action is None:
        due = [
            p
            for p, since in state.over_since.items()
            if now - since >= s.shed_delay_s
            # After a shed, the next one needs a reading taken after it showed.
            and (
                state.last_action_ts is None
                or i.simulate
                or (
                    (sample := i.phases.get(p)) is not None
                    and (after := sample.max_since(state.last_action_ts + s.response_s)) is not None
                    and after >= limit_a
                )
            )
        ]
        due.sort(key=lambda p: current.get(p) or 0.0, reverse=True)
        if due and settled and not i.throttle_relief:
            phase = due[0]
            key = next(
                (
                    load.key
                    for load in s.loads
                    if phase in load.phases
                    and _eligibility(load, i.loads.get(load.key), state, now)[0] is LoadStatus.READY
                ),
                None,
            )
            if key is not None:
                load, snap = by_key[key], i.loads[key]
                power = snap.power_w or 0.0
                state = replace(
                    state,
                    shed={**state.shed, key: ShedRecord(since=now, expected_w=power)},
                    history={**state.history, key: (*state.history.get(key, ()), now)},
                )
                act(
                    ActionKind.SHED,
                    key,
                    f"shed {load.name}: {phase.upper()} {current[phase]:.1f} A for "
                    f"{int(now - state.over_since[phase])} s, "
                    f"-{s.amps(load, power):.1f} A expected",
                    phase=phase,
                    current_a=current[phase],
                    power_w=power,
                )
            else:
                nothing = True
                if phase not in state.reported:
                    state = replace(state, reported=state.reported | {phase})
                    reasons = [
                        f"{load.name}: {_eligibility(load, i.loads.get(load.key), state, now)[1]}"
                        for load in s.loads
                        if phase in load.phases
                    ]
                    act(
                        ActionKind.NOTHING,
                        None,
                        f"{phase.upper()} {current[phase]:.1f} A for "
                        f"{int(now - state.over_since[phase])} s, nothing to shed"
                        + (f" ({'; '.join(reasons)})" if reasons else ""),
                        phase=phase,
                        current_a=current[phase],
                    )

    return _finish(s, i, state, action, nothing)


def _set_record(state: ShedState, key: str, record: ShedRecord) -> ShedState:
    return replace(state, shed={**state.shed, key: record})


def _eligibility(
    load: ShedLoadSettings, snap: LoadSnapshot | None, state: ShedState, now: float
) -> tuple[LoadStatus, str]:
    """Whether a load could be shed now, and why not."""
    if load.key in state.shed:
        record = state.shed[load.key]
        return LoadStatus.SHED, f"off for {int((now - record.since) // 60)} min"
    if snap is not None and not snap.enabled:
        return LoadStatus.DISABLED, "shedding disabled"
    if snap is None or snap.running is None:
        return LoadStatus.UNAVAILABLE, "unavailable"
    if (until := state.protected_until.get(load.key)) is not None and until > now:
        return LoadStatus.PROTECTED, f"protected for {int((until - now) // 60) + 1} min"
    times = state.history.get(load.key, ())
    in_window = sum(1 for t in times if now - t < load.limit_window_s)
    if in_window >= load.limit_count:
        window = f"{int(load.limit_window_s // 60)} min"
        return LoadStatus.LIMIT_REACHED, f"cycle limit {load.limit_count}/{window} used"
    if len(times) >= load.limit_day:
        return LoadStatus.LIMIT_REACHED, f"cycle limit {load.limit_day}/day used"
    if snap.running is not Running.RUNNING:
        return LoadStatus.IDLE, "not running"
    if snap.power_w is None:
        return LoadStatus.UNAVAILABLE, "no power reading"
    if snap.power_w < load.min_draw_w:
        return LoadStatus.IDLE, f"idle ({int(snap.power_w)} W)"
    return LoadStatus.READY, f"drawing {int(snap.power_w)} W"


def _finish(
    s: ShedSettings,
    i: ShedInputs,
    state: ShedState,
    action: ShedAction | None,
    nothing: bool,
) -> ShedDecision:
    status = {load.key: _eligibility(load, i.loads.get(load.key), state, i.now) for load in s.loads}
    reserved = {} if i.simulate else reserved_amps(s, state)
    return ShedDecision(action, state, status, reserved, nothing)
