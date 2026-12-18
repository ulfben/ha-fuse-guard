"""Unit tests for load shedding (docs/DESIGN.md, section 11)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from test_controller import SETTINGS as THROTTLE_SETTINGS

from custom_components.fuse_guard.controller import GuardState, Inputs, decide
from custom_components.fuse_guard.shedder import (
    ActionKind,
    LoadSnapshot,
    LoadStatus,
    Running,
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
from custom_components.fuse_guard.sources import PhaseSample

T0 = 1_000_000.0
MIN = 60.0

WASHER = ShedLoadSettings(
    key="washer",
    name="Washer",
    phases=("l3",),
    min_draw_w=500,
    min_off_s=10 * MIN,
    max_off_s=30 * MIN,
    protect_s=15 * MIN,
    limit_count=2,
    limit_window_s=60 * MIN,
    limit_day=6,
)
DISHWASHER = replace(
    WASHER,
    key="dishwasher",
    name="Dishwasher",
    min_off_s=15 * MIN,
    limit_count=1,
    limit_window_s=120 * MIN,
    limit_day=2,
)
LN35 = replace(WASHER, key="ln35", name="LN35", phases=("l2",))

SETTINGS = ShedSettings(
    threshold_a=16.0,
    min_over_a=0.2,
    voltage=230,
    shed_delay_s=60,
    response_s=30,
    restore_margin_a=0.5,
    restore_hold_s=30,
    loads=(WASHER, DISHWASHER, LN35),
)


def sample(value: float, ts: float) -> PhaseSample:
    return PhaseSample(value, "sensor.meter", ts, 1, None, ((value, ts),))


@dataclass
class Sim:
    """A house whose shed loads respond to the guard's actions.

    `house` is the load per phase without the shedding candidates; each
    candidate adds its power to its phase while it runs. Steps are 10 s, the
    pace of the inverter meter.
    """

    house: dict[str, float] = field(default_factory=lambda: {"l1": 3, "l2": 3, "l3": 13})
    power: dict[str, float] = field(
        default_factory=lambda: {"washer": 1900, "dishwasher": 1900, "ln35": 200}
    )
    running: dict[str, Running] = field(
        default_factory=lambda: {
            "washer": Running.RUNNING,
            "dishwasher": Running.RUNNING,
            "ln35": Running.RUNNING,
        }
    )
    obey: bool = True  # loads follow the guard's commands
    obey_restore: bool = True  # loads follow restores too
    stale_power: set[str] = field(default_factory=set)  # power reading stuck at running
    simulate: bool = False
    throttle_relief: bool = False
    settings: ShedSettings = SETTINGS
    now: float = T0
    state: ShedState = field(default_factory=ShedState)
    actions: list = field(default_factory=list)
    last: ShedDecision | None = None

    def draw(self, key: str) -> float:
        return self.power[key] if self.running[key] is Running.RUNNING else 0.0

    def currents(self) -> dict[str, float]:
        amps = dict(self.house)
        for load in self.settings.loads:
            amps[load.phases[0]] += self.draw(load.key) / 230
        return amps

    def step(self, **inputs) -> ShedDecision:
        phases = {p: sample(v, self.now) for p, v in self.currents().items()}
        loads = {
            key: LoadSnapshot(
                power_w=self.power[key] if key in self.stale_power else self.draw(key),
                running=self.running[key],
            )
            for key in self.power
        }
        d = decide_shed(
            self.settings,
            ShedInputs(
                now=self.now,
                phases=phases,
                loads=loads,
                throttle_relief=self.throttle_relief,
                simulate=self.simulate,
                **inputs,
            ),
            self.state,
        )
        self.state, self.last = d.state, d
        if d.action is not None:
            self.actions.append((self.now - T0, d.action.kind, d.action.load))
            if self.obey and not self.simulate and d.action.load:
                if d.action.kind is ActionKind.SHED:
                    self.running[d.action.load] = Running.STOPPED
                elif self.obey_restore and d.action.kind in (
                    ActionKind.RESTORE,
                    ActionKind.FORCED_RESTORE,
                    ActionKind.RETRY,
                ):
                    self.running[d.action.load] = Running.RUNNING
        self.now += 10
        return d

    def run(self, seconds: float) -> None:
        for _ in range(int(seconds // 10)):
            self.step()

    def kinds(self) -> list[tuple[ActionKind, str | None]]:
        return [(kind, load) for _, kind, load in self.actions]

    def kept(self) -> dict[str, float]:
        """Room the throttle must leave for what is still ours."""
        if self.last is None or self.simulate:
            return {}  # shadow sheds are pretend: the real battery keeps its room
        return reserved_amps(self.settings, self.last.state)


def test_a_short_spike_is_ignored() -> None:
    sim = Sim()
    sim.run(50)  # 13 + 8.3 + 8.3 A on L3 for 50 s
    sim.running.update(washer=Running.GONE, dishwasher=Running.GONE)
    sim.run(120)
    assert sim.actions == []


def test_a_sustained_overload_sheds_the_first_load_in_order() -> None:
    sim = Sim()
    sim.run(120)
    assert sim.actions[0] == (60, ActionKind.SHED, "washer")
    assert sim.last.status["washer"][0] is LoadStatus.SHED
    # 13 + 8.3 = 21.3 A is still over: the dishwasher follows once the
    # washer's shed has shown in a reading taken after the response time.
    assert sim.actions[1] == (90, ActionKind.SHED, "dishwasher")


def test_one_shed_enough_sheds_one() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6})  # 6 + 16.5 = 22.5 A
    sim.run(300)
    assert sim.kinds() == [(ActionKind.SHED, "washer")]
    assert sim.kept() == {"l3": 1900 / 230 + 0.5}  # its current plus the margin


def test_the_throttle_goes_first() -> None:
    sim = Sim(throttle_relief=True)
    sim.run(300)
    assert sim.actions == []


def test_an_idle_load_is_skipped() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 15})
    sim.power["washer"] = 64  # between heating blocks
    sim.run(70)
    assert sim.kinds() == [(ActionKind.SHED, "dishwasher")]


def test_nothing_to_shed_is_reported_once_per_episode() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 18})
    sim.power.update(washer=64, dishwasher=70)
    sim.run(300)
    assert sim.kinds() == [(ActionKind.NOTHING, None)]
    reason = sim.last.state.reported
    assert reason == frozenset({"l3"})
    assert sim.last.nothing_to_shed
    sim.house["l3"] = 5
    sim.run(20)
    sim.house["l3"] = 18
    sim.run(70)
    assert sim.kinds() == [(ActionKind.NOTHING, None)] * 2


def test_nothing_to_shed_names_each_load() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 18})
    sim.power.update(washer=64, dishwasher=70)
    decisions = [sim.step() for _ in range(7)]
    action = decisions[-1].action
    assert action.kind is ActionKind.NOTHING
    assert "Washer: idle (64 W)" in action.reason
    assert "Dishwasher: idle (70 W)" in action.reason


def test_only_loads_on_the_over_phase() -> None:
    sim = Sim(house={"l1": 3, "l2": 17, "l3": 2})
    sim.power["ln35"] = 900
    sim.run(70)
    assert sim.kinds() == [(ActionKind.SHED, "ln35")]


def test_restore_waits_for_minimum_off_and_room() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6})
    sim.run(70)
    assert sim.kinds() == [(ActionKind.SHED, "washer")]
    # 6 + 8.3 (dishwasher) = 14.3 A: room is 1.7 A, the washer needs 8.8 A.
    sim.run(20 * MIN)
    assert len(sim.actions) == 1
    sim.running["dishwasher"] = Running.GONE  # dishwasher finished
    sim.run(20)
    assert len(sim.actions) == 1  # the room has to hold for 30 s
    sim.run(30)
    assert sim.actions[-1][1:] == (ActionKind.RESTORE, "washer")


def test_restore_not_before_minimum_off() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6})
    sim.run(70)
    sim.running["dishwasher"] = Running.GONE  # plenty of room straight away
    sim.run(9 * MIN)
    assert len(sim.actions) == 1
    sim.run(2 * MIN)
    assert sim.actions[-1][1:] == (ActionKind.RESTORE, "washer")
    assert 10 * MIN <= sim.actions[-1][0] - sim.actions[0][0] <= 11 * MIN


def test_forced_restore_at_maximum_off_then_protected() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 13})
    sim.run(32 * MIN)
    forced = [a for a in sim.actions if a[1] is ActionKind.FORCED_RESTORE]
    assert forced[0][2] == "washer"
    assert sim.last.status["washer"][0] in (LoadStatus.PROTECTED, LoadStatus.SHED)
    # Protected: not shed again within 15 minutes.
    sheds = [a for a in sim.actions if a[1] is ActionKind.SHED and a[2] == "washer"]
    assert len(sheds) == 1


def test_cycle_limit_skips_the_load() -> None:
    state = ShedState(history={"dishwasher": (T0 - 3600,)})
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 15}, state=state)
    sim.power["washer"] = 64
    sim.run(70)
    assert sim.kinds() == [(ActionKind.NOTHING, None)]
    assert sim.last.status["dishwasher"] == (LoadStatus.LIMIT_REACHED, "cycle limit 1/120 min used")


def test_daily_cycle_limit() -> None:
    state = ShedState(history={"washer": tuple(T0 - h * 3600 for h in range(2, 8))})
    sim = Sim(state=state)
    sim.step()
    assert sim.last.status["washer"] == (LoadStatus.LIMIT_REACHED, "cycle limit 6/day used")


def test_old_sheds_leave_the_day() -> None:
    state = ShedState(history={"washer": (T0 - 25 * 3600,)})
    sim = Sim(state=state)
    sim.step()
    assert sim.last.state.history["washer"] == ()


def test_a_shed_that_does_not_take_fails_and_moves_on() -> None:
    sim = Sim(obey=False)
    sim.run(150)
    assert sim.kinds()[:3] == [
        (ActionKind.SHED, "washer"),
        (ActionKind.FAILED, "washer"),
        (ActionKind.SHED, "dishwasher"),
    ]


def test_someone_else_turning_it_on_releases_it() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6})
    sim.run(120)
    sim.running["washer"] = Running.RUNNING
    sim.step()
    assert sim.actions[-1][1:] == (ActionKind.RELEASED, "washer")
    assert "washer" not in sim.state.shed


def test_a_finished_program_is_released_not_resumed() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6})
    sim.run(120)
    sim.running["washer"] = Running.GONE
    sim.step()
    assert sim.actions[-1][1:] == (ActionKind.RELEASED, "washer")


def test_unavailable_load_keeps_its_record() -> None:
    record = ShedRecord(since=T0 - 40 * MIN, expected_w=1900, stage=Stage.OFF)
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 2}, state=ShedState(shed={"washer": record}))
    sim.running["washer"] = Running.STOPPED
    loads = {"washer": LoadSnapshot(None, None)}
    d = decide_shed(
        SETTINGS,
        ShedInputs(T0, {"l3": sample(2, T0)}, loads, throttle_relief=False),
        sim.state,
    )
    assert d.action is None
    assert "washer" in d.state.shed


def test_shadow_plays_out_without_touching_anything() -> None:
    sim = Sim(simulate=True)  # 13 + 8.3 + 8.3 = 29.5 A
    sim.run(120)
    # Taking the washer's 8.3 A off leaves 21.3 A, so the dishwasher follows,
    # without waiting for a meter that will never show the relief.
    assert sim.kinds() == [(ActionKind.SHED, "washer"), (ActionKind.SHED, "dishwasher")]
    assert sim.running["washer"] is Running.RUNNING
    assert sim.kept() == {}  # the real battery keeps its room in shadow
    # 13 A with both "off": restore needs 16 - 13 = 3 A >= 8.8 A: never.
    sim.run(31 * MIN)
    assert [k for k, _ in sim.kinds()].count(ActionKind.FORCED_RESTORE) >= 1


def test_a_removed_load_is_restored_and_watched_until_it_runs() -> None:
    gone = replace(WASHER, key="gone", name="Gone", removed=True)
    settings = replace(SETTINGS, loads=(*SETTINGS.loads, gone))
    record = ShedRecord(since=T0, expected_w=1000, stage=Stage.OFF, off_since=T0)
    sim = Sim(settings=settings, house={"l1": 3, "l2": 3, "l3": 22})
    sim.state = ShedState(shed={"gone": record}, history={"gone": (T0,)})
    sim.power["gone"] = 1000
    sim.running["gone"] = Running.STOPPED
    sim.obey_restore = False
    sim.step()
    # No room on L3, and it was off for no time: restored anyway.
    assert sim.kinds() == [(ActionKind.RESTORE, "gone")]
    assert sim.state.shed["gone"].stage is Stage.RESTORING
    assert "gone" not in sim.state.history
    sim.run(5 * MIN + 10)  # still off: sent again
    assert (ActionKind.RETRY, "gone") in sim.kinds()
    sim.running["gone"] = Running.RUNNING
    sim.run(60)
    assert "gone" not in sim.state.shed
    assert all(key != "gone" for kind, key in sim.kinds() if kind is ActionKind.SHED)


def test_disabled_load_is_skipped() -> None:
    loads = {
        "washer": LoadSnapshot(1900, Running.RUNNING, enabled=False),
        "dishwasher": LoadSnapshot(1900, Running.RUNNING),
    }
    st = ShedState(over_since={"l3": T0 - 120})
    d = decide_shed(SETTINGS, ShedInputs(T0, {"l3": sample(30, T0)}, loads, False), st)
    assert d.action.load == "dishwasher"
    assert d.status["washer"][0] is LoadStatus.DISABLED


# Review of PR #1: ownership through every stage.


def test_a_pause_with_a_lagging_power_reading_still_counts() -> None:
    # The washer reports paused; its power sensor still says 1900 W.
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6}, stale_power={"washer"})
    sim.run(150)
    assert sim.kinds() == [(ActionKind.SHED, "washer")]
    assert sim.state.shed["washer"].stage is Stage.OFF


def test_a_late_pause_is_still_ours() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6}, obey=False)
    sim.run(100)
    assert sim.kinds() == [(ActionKind.SHED, "washer"), (ActionKind.FAILED, "washer")]
    assert sim.kept() == {}  # it's running: nothing to keep room for
    sim.running["washer"] = Running.STOPPED  # the cloud got there in the end
    sim.step()
    assert sim.state.shed["washer"].stage is Stage.OFF
    sim.running["dishwasher"] = Running.GONE
    sim.run(11 * MIN)
    assert sim.kinds()[-1] == (ActionKind.RESTORE, "washer")


def test_a_pause_that_never_comes_is_dropped() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6}, obey=False)
    sim.run(12 * MIN)
    assert "washer" not in sim.state.shed
    assert sim.last.status["washer"][0] is LoadStatus.PROTECTED


def test_a_restore_is_owned_until_the_load_runs() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6}, obey_restore=False)
    sim.run(70)
    sim.running["dishwasher"] = Running.GONE
    sim.run(11 * MIN)
    assert sim.kinds()[-1] == (ActionKind.RESTORE, "washer")
    record = sim.state.shed["washer"]
    assert record.stage is Stage.RESTORING
    assert sim.kept() == {"l3": 1900 / 230 + 0.5}  # room still kept
    sim.run(5 * MIN)
    assert sim.kinds()[-1] == (ActionKind.RETRY, "washer")
    sim.running["washer"] = Running.RUNNING
    sim.step()
    assert sim.state.shed["washer"].stage is Stage.RESTORED
    assert sim.kept() == {"l3": 1900 / 230 + 0.5}  # until the meters show it
    sim.run(30)
    assert "washer" not in sim.state.shed
    assert sim.kept() == {}
    assert sim.last.status["washer"][0] is LoadStatus.PROTECTED  # minimum on time


def test_an_unavailable_load_does_not_hold_up_the_others() -> None:
    state = ShedState(
        shed={
            "washer": ShedRecord(since=T0 - 40 * MIN, expected_w=1900, stage=Stage.OFF),
            "dishwasher": ShedRecord(since=T0 - 35 * MIN, expected_w=1900, stage=Stage.OFF),
        }
    )
    loads = {
        "washer": LoadSnapshot(None, None),
        "dishwasher": LoadSnapshot(0, Running.STOPPED),
    }
    d = decide_shed(SETTINGS, ShedInputs(T0, {"l3": sample(20, T0)}, loads, False), state)
    assert (d.action.kind, d.action.load) == (ActionKind.FORCED_RESTORE, "dishwasher")
    assert d.state.shed["washer"].stage is Stage.OFF


def test_after_a_restore_the_load_runs_its_minimum_on_time() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 10})  # 10 + 8.3 + 0.3 = 18.6 A
    sim.power["dishwasher"] = 64  # between heating blocks: not worth shedding
    sim.run(70)
    sim.house["l3"] = 2
    sim.run(11 * MIN)
    restored = next(t for t, kind, _ in sim.actions if kind is ActionKind.RESTORE)
    sim.house["l3"] = 10  # over again, and the washer is the only candidate
    sim.run(15 * MIN)
    sheds = [t for t, kind, key in sim.actions if kind is ActionKind.SHED and key == "washer"]
    assert len(sheds) == 2
    assert sheds[1] - restored >= 10 * MIN
    assert (ActionKind.NOTHING, None) in sim.kinds()


def test_one_reading_that_is_never_updated_sheds_nothing() -> None:
    loads = {key: LoadSnapshot(1900, Running.RUNNING) for key in ("washer", "dishwasher")}
    state = ShedState()
    for n in range(20):
        d = decide_shed(
            SETTINGS, ShedInputs(T0 + 10 * n, {"l3": sample(24, T0)}, loads, False), state
        )
        state = d.state
        assert d.action is None


def test_a_phase_with_nothing_to_shed_does_not_block_another() -> None:
    sim = Sim(house={"l1": 25, "l2": 18, "l3": 2})
    sim.power.update(ln35=900, washer=0, dishwasher=0)
    sim.run(70)
    assert sim.kinds() == [(ActionKind.SHED, "ln35")]


def test_keep_off_at_the_maximum_waits_for_room() -> None:
    loads = (replace(WASHER, keep_off=True), replace(DISHWASHER, keep_off=True), LN35)
    sim = Sim(settings=replace(SETTINGS, loads=loads))
    sim.run(40 * MIN)
    kinds = sim.kinds()
    assert (ActionKind.FORCED_RESTORE, "washer") not in kinds
    assert kinds.count((ActionKind.OVERDUE, "washer")) == 1
    sim.house["l3"] = 2
    sim.run(2 * MIN)
    assert (ActionKind.RESTORE, "washer") in sim.kinds()


def test_restore_all_brings_each_back_and_sheds_nothing() -> None:
    state = ShedState(
        shed={
            "washer": ShedRecord(since=T0 - 60, expected_w=1900, stage=Stage.OFF),
            "dishwasher": ShedRecord(since=T0 - 50, expected_w=1900, stage=Stage.OFF),
        }
    )
    sim = Sim(state=state)
    sim.running.update(washer=Running.STOPPED, dishwasher=Running.STOPPED)
    for _ in range(12):
        sim.step(restore_all=True, restore_reason="restart")
    assert sim.kinds() == [(ActionKind.RESTORE, "washer"), (ActionKind.RESTORE, "dishwasher")]
    assert sim.actions[1][0] - sim.actions[0][0] == 10  # one per evaluation


# Second review of PR #1: timing.


def test_restored_room_is_kept_until_a_reading_could_show_it() -> None:
    record = ShedRecord(since=T0 - 900, expected_w=1900, stage=Stage.RESTORED, stage_ts=T0 - 60)
    loads = {"washer": LoadSnapshot(1900, Running.RUNNING)}
    state = ShedState(shed={"washer": record})
    old = decide_shed(SETTINGS, ShedInputs(T0, {"l3": sample(12, T0 - 50)}, loads, False), state)
    assert "washer" in old.state.shed
    assert reserved_amps(SETTINGS, old.state) == {"l3": 1900 / 230 + 0.5}
    new = decide_shed(SETTINGS, ShedInputs(T0, {"l3": sample(20, T0)}, loads, False), state)
    assert "washer" not in new.state.shed


def test_a_retry_waits_for_room_like_a_restore() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 6}, obey_restore=False)
    sim.run(70)
    sim.running["dishwasher"] = Running.GONE
    sim.run(11 * MIN)
    assert sim.kinds()[-1] == (ActionKind.RESTORE, "washer")
    sim.house["l3"] = 24  # no room any more
    sim.run(10 * MIN)
    assert (ActionKind.RETRY, "washer") not in sim.kinds()
    record = sim.state.shed["washer"]
    assert (record.stage, record.retry) == (Stage.OFF, True)
    assert sim.last.status["washer"][0] is LoadStatus.SHED
    sim.house["l3"] = 6
    sim.run(MIN)
    assert sim.kinds()[-1] == (ActionKind.RETRY, "washer")


def test_minimum_off_time_counts_from_the_pause() -> None:
    sim = Sim(house={"l1": 3, "l2": 3, "l3": 10}, obey=False)
    sim.power["dishwasher"] = 0
    sim.run(70)
    assert sim.kinds() == [(ActionKind.SHED, "washer")]
    sim.run(8 * MIN)  # still running: failed, but watched for a late pause
    assert sim.state.shed["washer"].failed
    sim.running["washer"] = Running.STOPPED
    paused = sim.now - T0
    sim.house["l3"] = 2
    sim.run(20 * MIN)
    restored = next(t for t, kind, _ in sim.actions if kind is ActionKind.RESTORE)
    assert restored - paused >= 10 * MIN


def test_a_forced_restore_gets_at_least_the_minimum_on_time() -> None:
    loads = (replace(WASHER, protect_s=MIN), DISHWASHER, LN35)
    sim = Sim(settings=replace(SETTINGS, loads=loads), house={"l1": 3, "l2": 3, "l3": 16})
    sim.power["dishwasher"] = 0
    sim.run(31 * MIN + 70)
    forced = next(t for t, kind, _ in sim.actions if kind is ActionKind.FORCED_RESTORE)
    assert sim.state.protected_until["washer"] >= T0 + forced + 10 * MIN


# The throttle's side: room kept for shed loads.


def test_recovery_keeps_room_for_shed_loads() -> None:
    phases = {key: PhaseSample(5.0, "s", T0, 1, None) for key in ("l1", "l2", "l3")}
    base = Inputs(
        now=T0,
        phases=phases,
        target_w=6000,
        readback_w=2000,
        actual_w=2000,
        active=True,
        command_changed_ts=T0 - 600,
    )
    st = GuardState(ceiling_w=2000, started_ts=T0 - 7200, last_cut_ts=T0 - 3000, was_active=True)
    free = decide(THROTTLE_SETTINGS, base, st)
    kept = decide(THROTTLE_SETTINGS, replace(base, reserved_a={"l3": 8.3}), st)
    # Headroom 10.4 A: 0.6 x 10.4 x 690 = 4300 W, capped at the target.
    assert free.ceiling_w == 6000
    # With 8.3 A kept on L3 only 2.1 A is free: 0.6 x 2.1 x 690 = 869 W, one step at a time.
    assert kept.ceiling_w == 2800
    full = decide(THROTTLE_SETTINGS, replace(base, reserved_a={"l3": 11}), st)
    assert full.ceiling_w == 2000
