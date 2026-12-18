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
    RETRY = "retry"  # a restore that hasn't shown yet, sent again
    FAILED = "failed"  # shed, but the load kept running
    RELEASED = "released"  # someone else turned it back on, or the program ended
    OVERDUE = "overdue"  # past its maximum off time, kept off: no room
    NOTHING = "nothing"  # sustained overload, nothing eligible to shed


class Stage(StrEnum):
    """Where a shed load is. The record is kept through every stage, so the
    guard always knows what it still has to bring back."""

    SHEDDING = "shedding"  # command sent; waiting for the load to report off
    OFF = "off"  # the load reports off or paused
    RESTORING = "restoring"  # restore sent; waiting for the load to run again
    RESTORED = "restored"  # running again; room kept until the meters show it


RESTORE_RETRY_S = 300.0  # a restore that hasn't shown is sent again this often


@dataclass(frozen=True)
class ShedLoadSettings:
    key: str
    name: str
    phases: tuple[str, ...]
    min_draw_w: float
    min_off_s: float
    max_off_s: float
    protect_s: float  # after a forced restore or a failed shed
    limit_count: int  # sheds allowed per limit_window_s
    limit_window_s: float
    limit_day: int  # sheds allowed per 24 h
    min_on_s: float = 600.0  # not shed again this soon after it runs again
    keep_off: bool = False  # at the maximum off time: keep it off until there's room
    removed: bool = False  # no longer configured: never shed, restored at once

    @property
    def forced_protect_s(self) -> float:
        """Left alone after a forced restore: at least its minimum on time."""
        return max(self.protect_s, self.min_on_s)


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
    """A load the guard has shed (persisted: the guard must restore it).

    The runtime fills in how to restore it (method, entity, value, name)
    before it sends the shed, so a load that is edited or removed meanwhile
    still comes back the way it went off."""

    since: float
    expected_w: float  # what it drew just before the shed
    stage: Stage = Stage.SHEDDING
    stage_ts: float | None = None  # when it entered the stage, or the last restore sent
    failed: bool = False  # reported failed; still watched for a late pause
    forced: bool = False  # restored at the maximum off time
    overdue: bool = False  # reported past its maximum off time
    room_since: float | None = None  # reading time the room to restore it appeared
    off_since: float | None = None  # when the load reported off: off times count from here
    retry: bool = False  # a restore that didn't take: the next one is a retry
    restore_value: str | None = None  # e.g. the HVAC mode to go back to
    # Every load still off when HA starts is owed a restore until it runs
    # again or is released. Unlike a normal restore this ignores the room and
    # the keep-off setting, and survives the retry time.
    owed: bool = False
    # A restore that cannot be done without a person (e.g. a climate load with
    # no saved mode): keep it off, warn once, and stop retrying.
    blocked: bool = False
    # The timing it was shed under, so editing or removing the load meanwhile
    # doesn't shorten the window for a late pause or a restore.
    min_off_s: float | None = None
    max_off_s: float | None = None
    protect_s: float | None = None
    min_on_s: float | None = None
    keep_off: bool | None = None
    # How to restore and watch the load the guard shed, whatever the config
    # says now (filled in by the runtime).
    method: str | None = None
    restore_entity: str | None = None
    name: str | None = None
    control_entity: str | None = None
    run_entity: str | None = None
    run_state: str | None = None
    paused_state: str | None = None
    power_entity: str | None = None
    phases: tuple[str, ...] | None = None

    @property
    def off_ts(self) -> float:
        return self.off_since if self.off_since is not None else self.since


@dataclass(frozen=True)
class ShedInputs:
    now: float
    phases: dict[str, PhaseSample]
    loads: dict[str, LoadSnapshot]
    # The throttle can still give relief: its load is active, the throttle is
    # writing (mode active), and its setpoint is above 0 or its last cut hasn't
    # shown yet.
    throttle_relief: bool
    # Shadow: nothing is switched. Shed loads are assumed off, and their
    # expected power is taken off the phases so the decision plays out as if.
    simulate: bool = False
    # Bring back everything (startup, shedding switched off): no sheds, and
    # every load still off is restored now, one per evaluation.
    restore_all: bool = False
    restore_reason: str = "shedding stopped"


@dataclass(frozen=True)
class ShedState:
    shed: dict[str, ShedRecord] = field(default_factory=dict)
    history: dict[str, tuple[float, ...]] = field(default_factory=dict)  # shed times
    last_reason: dict[str, str] = field(default_factory=dict)  # why each was last shed
    protected_until: dict[str, float] = field(default_factory=dict)
    over_since: dict[str, float] = field(default_factory=dict)  # per phase, reading time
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
    nothing_to_shed: bool  # a sustained overload with nothing eligible


# Restore commands go out for loads in these stages.
OFF_STAGES = (Stage.SHEDDING, Stage.OFF)


def _set_record(state: ShedState, key: str, record: ShedRecord) -> ShedState:
    return replace(state, shed={**state.shed, key: record})


def _drop(state: ShedState, key: str) -> ShedState:
    return replace(state, shed={k: r for k, r in state.shed.items() if k != key})


def _protect(state: ShedState, key: str, until: float) -> ShedState:
    until = max(until, state.protected_until.get(key, 0.0))
    return replace(state, protected_until={**state.protected_until, key: until})


def _eligibility(
    load: ShedLoadSettings, snap: LoadSnapshot | None, state: ShedState, now: float
) -> tuple[LoadStatus, str]:
    """Whether a load could be shed now, and why not."""
    record = state.shed.get(load.key)
    if record is not None and record.stage is not Stage.RESTORED:
        if record.stage is Stage.RESTORING:
            return LoadStatus.SHED, "being restored"
        if record.failed:
            return LoadStatus.SHED, "shed didn't take; watching for a late pause"
        return LoadStatus.SHED, f"off for {int((now - record.off_ts) // 60)} min"
    if load.removed:
        return LoadStatus.DISABLED, "removed from load shedding"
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
    return ShedDecision(action, state, status, nothing)


def _newest(sample: PhaseSample | None) -> tuple[float | None, float | None]:
    """The most recent reading of a phase and when it was taken."""
    if sample is None:
        return None, None
    if sample.readings:
        value, ts = max(sample.readings, key=lambda r: (r[1], r[0]))
        return value, ts
    return sample.current, sample.timestamp


def reserved_amps(s: ShedSettings, state: ShedState) -> dict[str, float]:
    """Room per phase to keep free for loads we shed, plus the restore margin.

    Kept until a restored load has had time to show in the meters, so the
    throttle can't take that room in between."""
    relief: dict[str, float] = {}
    by_key = {load.key: load for load in s.loads}
    for key, record in state.shed.items():
        load = by_key.get(key)
        if load is None or (record.stage is Stage.SHEDDING and record.failed):
            continue
        for phase in load.phases:
            amps = s.amps(load, record.expected_w) + s.restore_margin_a
            relief[phase] = relief.get(phase, 0.0) + amps
    return relief


def _shed_times(state: ShedState, key: str, now: float) -> tuple[float, ...]:
    return tuple(t for t in state.history.get(key, ()) if now - t < DAY_S)


def decide_shed(settings: ShedSettings, inputs: ShedInputs, state: ShedState) -> ShedDecision:
    """Return at most one action, the new state and each load's status."""
    s, i, now = settings, inputs, inputs.now
    by_key = {load.key: load for load in s.loads}
    # The runtime passes a removed load in while the guard still owns it.
    history = {k: _shed_times(state, k, now) for k, load in by_key.items() if not load.removed}
    protected = {k: t for k, t in state.protected_until.items() if k in by_key and t > now}
    state = replace(state, history=history, protected_until=protected)

    # Phase currents the decision works with. In shadow the shed loads are
    # still running, so their expected power comes off.
    sim_relief: dict[str, float] = {}
    if i.simulate:
        for key, record in state.shed.items():
            if (load := by_key.get(key)) is not None and record.stage in OFF_STAGES:
                for phase in load.phases:
                    sim_relief[phase] = sim_relief.get(phase, 0.0) + s.amps(load, record.expected_w)
    current: dict[str, float | None] = {}
    reading_ts: dict[str, float | None] = {}
    for phase, sample in i.phases.items():
        value, ts = _newest(sample)
        if value is not None:
            value -= sim_relief.get(phase, 0.0)
        current[phase], reading_ts[phase] = value, ts

    limit_a = s.threshold_a + s.min_over_a
    over = {
        p: v is not None and round(v - s.threshold_a, 2) >= s.min_over_a for p, v in current.items()
    }
    # When the overload started, by reading time: a lasting overload needs a
    # reading at least the shedding delay after the first one, not one
    # reading that is never updated.
    over_since = {
        p: state.over_since.get(p, reading_ts[p] or now) for p, is_over in over.items() if is_over
    }
    reported = frozenset(p for p in state.reported if over.get(p))
    state = replace(state, over_since=over_since, reported=reported)
    settled = state.last_action_ts is None or now - state.last_action_ts >= s.response_s

    def fresh_after(phases: tuple[str, ...], ts: float | None) -> bool:
        """Every phase has a reading taken at or after ts."""
        return ts is None or all((reading_ts.get(p) or 0.0) >= ts for p in phases)

    action: ShedAction | None = None

    def act(kind: ActionKind, key: str | None, reason: str, **extra) -> None:
        nonlocal action, state
        action = ShedAction(kind, key, reason, **extra)
        if kind not in (ActionKind.NOTHING, ActionKind.OVERDUE):
            state = replace(state, last_action_ts=now)
        if kind is ActionKind.SHED and key is not None:
            state = replace(state, last_reason={**state.last_reason, key: reason})

    def restoring(key: str, record: ShedRecord, **changes) -> None:
        """Move a record to RESTORING (in shadow: straight back on)."""
        nonlocal state
        load = by_key[key]
        if i.simulate:
            after = now + (load.forced_protect_s if changes.get("forced") else load.min_on_s)
            state = _protect(_drop(state, key), key, after)
        else:
            state = _set_record(
                state,
                key,
                replace(
                    record,
                    stage=Stage.RESTORING,
                    stage_ts=now,
                    room_since=None,
                    retry=False,
                    **changes,
                ),
            )

    records = sorted(
        ((k, r) for k, r in state.shed.items() if k in by_key), key=lambda kr: kr[1].since
    )

    # 1. Follow up on what we shed and restored: did it take, did someone
    #    take it back, is a restore overdue?
    for key, record in records:
        if action is not None:
            break
        snap, load = i.loads.get(key), by_key[key]
        if record.stage is Stage.RESTORED:
            # Keep its room until a reading taken after it could show.
            if record.stage_ts is None or fresh_after(load.phases, record.stage_ts + s.response_s):
                state = _drop(state, key)
            continue
        if snap is None or snap.running is None:
            continue  # unavailable: keep the record, act once it's back
        if snap.running is Running.GONE:
            state = _drop(state, key)
            act(ActionKind.RELEASED, key, f"release {load.name}: program ended")
            break
        if i.simulate:
            if record.stage is Stage.SHEDDING:
                state = _set_record(
                    state, key, replace(record, stage=Stage.OFF, stage_ts=now, off_since=now)
                )
            continue
        stopped = snap.running is Running.STOPPED
        if record.stage is Stage.SHEDDING:
            if stopped:
                # Taken. Its power reading may lag; the meters decide whether
                # it was enough, not this.
                record = replace(record, stage=Stage.OFF, stage_ts=now, off_since=now, failed=False)
                state = _set_record(state, key, record)
            elif not record.failed and now - record.since >= s.response_s:
                state = _protect(
                    _set_record(state, key, replace(record, failed=True)),
                    key,
                    now + load.protect_s,
                )
                act(
                    ActionKind.FAILED,
                    key,
                    f"{load.name} still running {s.response_s:.0f} s after the shed",
                    power_w=snap.power_w,
                )
            elif record.failed and now - record.since >= max(load.min_off_s, s.response_s):
                state = _drop(state, key)  # the pause never came
        elif record.stage is Stage.OFF:
            if not stopped:
                state = _protect(_drop(state, key), key, now + load.min_on_s)
                act(
                    ActionKind.RELEASED,
                    key,
                    f"release {load.name}: turned back on by someone else",
                )
        elif record.stage is Stage.RESTORING:
            if not stopped:
                after = now + (load.forced_protect_s if record.forced else load.min_on_s)
                state = _protect(
                    _set_record(state, key, replace(record, stage=Stage.RESTORED, stage_ts=now)),
                    key,
                    after,
                )
            elif record.stage_ts is None or now - record.stage_ts >= RESTORE_RETRY_S:
                # Still off: back to waiting for room (or the maximum, or a
                # restore_all), so a retry follows the same rules as a restore.
                state = _set_record(
                    state,
                    key,
                    replace(record, stage=Stage.OFF, stage_ts=now, room_since=None, retry=True),
                )

    def restore_kind(record: ShedRecord, kind: ActionKind) -> ActionKind:
        return ActionKind.RETRY if record.retry else kind

    def again(record: ShedRecord) -> str:
        return " (again: the last restore didn't take)" if record.retry else ""

    # 2. Restore. Every path picks from the same list of loads that can come
    #    back now, so the unconditional ones (removed, owed, restore-all) and
    #    the room-based one cannot drift apart.
    def off_and_reachable(key: str, record: ShedRecord) -> bool:
        snap = i.loads.get(key)
        return (
            key in by_key
            and record.stage is Stage.OFF
            and not record.blocked
            and snap is not None
            and snap.running is not None
        )

    def restorable() -> list[tuple[str, ShedRecord]]:
        return [
            (key, record)
            for key, record in sorted(state.shed.items(), key=lambda kr: kr[1].since)
            if off_and_reachable(key, record)
        ]

    def pick(*, removed: bool = False, owed: bool = False) -> tuple[str, ShedRecord] | None:
        return next(
            (
                (key, record)
                for key, record in restorable()
                if (not removed or by_key[key].removed)
                and (not owed or record.owed or i.restore_all)
            ),
            None,
        )

    if action is None:
        # A load removed from shedding, and any load still off from before a
        # restart, comes back now whatever the room (and an owed one whatever
        # its keep-off setting). An unreadable one is skipped here and does not
        # hold up shedding elsewhere.
        reason: str | None = None
        hit = pick(removed=True)
        if hit is not None:
            reason = f"restore {by_key[hit[0]].name}: removed from load shedding"
        else:
            hit = pick(owed=True)
            if hit is not None:
                tail = i.restore_reason if i.restore_all else "restart"
                reason = f"restore {by_key[hit[0]].name}: {tail}"
        if hit is not None and reason is not None:
            key, record = hit
            restoring(key, record)
            act(
                restore_kind(record, ActionKind.RESTORE),
                key,
                f"{reason}{again(record)}",
            )

    if action is None and not i.restore_all:
        # Rooms count what is already on its way back.
        pending: dict[str, float] = {}
        for key, record in state.shed.items():
            if (load := by_key.get(key)) is not None and record.stage in (
                Stage.RESTORING,
                Stage.RESTORED,
            ):
                for phase in load.phases:
                    pending[phase] = pending.get(phase, 0.0) + s.amps(load, record.expected_w)
        candidates = restorable()
        # Track the room of every load that is off, each on its own phases.
        for key, record in candidates:
            load = by_key[key]
            need_a = s.amps(load, record.expected_w) + s.restore_margin_a
            rooms = [
                s.threshold_a - v - pending.get(p, 0.0)
                for p in load.phases
                if (v := current.get(p)) is not None
            ]
            has_room = len(rooms) == len(load.phases) and min(rooms) >= need_a
            newest = min((reading_ts.get(p) or now) for p in load.phases)
            room_since = (record.room_since or newest) if has_room else None
            if room_since != record.room_since:
                state = _set_record(state, key, replace(record, room_since=room_since))
        candidates = restorable()
        # Past the maximum off time first, each load on its own clock.
        for key, record in candidates:
            load = by_key[key]
            off_s = now - record.off_ts
            if off_s < load.max_off_s or not settled:
                continue
            if not load.keep_off:
                restoring(key, record, forced=True)
                act(
                    restore_kind(record, ActionKind.FORCED_RESTORE),
                    key,
                    f"restore {load.name}: off for {int(off_s // 60)} min (maximum)"
                    + again(record),
                )
                break
            if not record.overdue:
                state = _set_record(state, key, replace(record, overdue=True))
                act(
                    ActionKind.OVERDUE,
                    key,
                    f"{load.name} off for {int(off_s // 60)} min (maximum): "
                    "kept off, no room to restore it",
                )
                break
        if action is None and settled:
            for key, record in candidates:
                load = by_key[key]
                newest = min((reading_ts.get(p) or 0.0) for p in load.phases)
                if (
                    now - record.off_ts >= load.min_off_s
                    and record.room_since is not None
                    and newest - record.room_since >= s.restore_hold_s
                    and fresh_after(
                        load.phases,
                        None
                        if state.last_action_ts is None
                        else state.last_action_ts + s.response_s,
                    )
                ):
                    need_a = s.amps(load, record.expected_w)
                    restoring(key, record)
                    act(
                        restore_kind(record, ActionKind.RESTORE),
                        key,
                        f"restore {load.name}: room for {need_a:.1f} A{again(record)}",
                    )
                    break

    # 3. Shed: a sustained overload the throttle can't fix.
    nothing = False
    if action is None and not i.restore_all:
        due = [
            p
            for p, since in state.over_since.items()
            if (reading_ts.get(p) or 0.0) - since >= s.shed_delay_s
            # After an action, the next shed needs a reading taken after it showed.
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
            # The worst phase first; if nothing there can go, the next one.
            found = next(
                (
                    (phase, load.key)
                    for phase in due
                    for load in s.loads
                    if phase in load.phases
                    and not load.removed
                    and _eligibility(load, i.loads.get(load.key), state, now)[0] is LoadStatus.READY
                ),
                None,
            )
            if found is not None:
                phase, key = found
                load, snap = by_key[key], i.loads[key]
                power = snap.power_w or 0.0
                stage = Stage.OFF if i.simulate else Stage.SHEDDING
                state = replace(
                    state,
                    shed={
                        **state.shed,
                        key: ShedRecord(
                            since=now,
                            expected_w=power,
                            stage=stage,
                            stage_ts=now,
                            off_since=now if i.simulate else None,
                            min_off_s=load.min_off_s,
                            max_off_s=load.max_off_s,
                            protect_s=load.protect_s,
                            min_on_s=load.min_on_s,
                            keep_off=load.keep_off,
                        ),
                    },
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
                phase = next((p for p in due if p not in state.reported), None)
                if phase is not None:
                    state = replace(state, reported=state.reported | {phase})
                    reasons = [
                        f"{load.name}: {_eligibility(load, i.loads.get(load.key), state, now)[1]}"
                        for load in s.loads
                        if phase in load.phases and not load.removed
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
