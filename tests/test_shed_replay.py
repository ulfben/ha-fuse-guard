"""Replay of 2026-12-14 21:20-01:00, when L3 sat at ~23 A with the battery idle.

The dishwasher (1.9 kW heating) and the washing machine (1.9 kW heating) ran
together with the heat pump, all on L3. Recorded: four overloads, 25 minutes
over in total. The replay closes the loop: the house without the two
appliances is the recorded L3 current minus their recorded power, and each
appliance's program only advances while it runs, so a shed delays the rest
of its program instead of skipping it.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path

from custom_components.fuse_guard.shedder import (
    ActionKind,
    LoadSnapshot,
    Running,
    ShedInputs,
    ShedLoadSettings,
    ShedSettings,
    ShedState,
    decide_shed,
)
from custom_components.fuse_guard.sources import PhaseSample

FIXTURE = Path(__file__).parent / "fixtures" / "shed_1214.csv"
STEP_S = 10
T0 = 1_797_000_000.0
LIMIT_A = 16.2  # fuse 16 A, margin 0, minimum overload 0.2 A (as configured)

WASHER = ShedLoadSettings(
    key="washer",
    name="Washer",
    phases=("l3",),
    min_draw_w=500,
    min_off_s=600,
    max_off_s=1800,
    protect_s=900,
    limit_count=2,
    limit_window_s=3600,
    limit_day=6,
)
DISHWASHER = ShedLoadSettings(
    key="dishwasher",
    name="Dishwasher",
    phases=("l3",),
    min_draw_w=500,
    min_off_s=900,
    max_off_s=1800,
    protect_s=900,
    limit_count=1,
    limit_window_s=7200,
    limit_day=2,
)
SETTINGS = ShedSettings(
    threshold_a=16.0,
    min_over_a=0.2,
    voltage=230,
    shed_delay_s=60,
    response_s=30,
    restore_margin_a=0.5,
    restore_hold_s=30,
    loads=(WASHER, DISHWASHER),
)


@dataclass
class Program:
    """An appliance's recorded power, played back only while it runs."""

    power: list[float]
    clock: int = 0  # index into power
    running: bool = True
    started: bool = False

    @property
    def done(self) -> bool:
        return self.clock >= len(self.power) or (
            self.started and all(p < 50 for p in self.power[self.clock :])
        )

    def draw(self) -> float:
        return self.power[self.clock] if self.running and not self.done else 0.0

    def tick(self) -> None:
        if self.running and not self.done:
            self.started = self.started or self.power[self.clock] > 50
            self.clock += 1


@dataclass
class Result:
    over_s: float = 0.0
    peak_a: float = 0.0
    actions: list = field(default_factory=list)
    finish: dict = field(default_factory=dict)  # load -> step when its program ended


def replay(settings: ShedSettings = SETTINGS) -> tuple[Result, Result]:
    with FIXTURE.open() as f:
        rows = [
            (float(r["l3_a"]), float(r["dishwasher_w"]), float(r["washer_w"]))
            for r in csv.DictReader(f)
        ]
    house = [l3 - (dw + wm) / 230 for l3, dw, wm in rows]
    recorded = Result()
    for l3, _, _ in rows:
        recorded.over_s += STEP_S if l3 >= LIMIT_A else 0
        recorded.peak_a = max(recorded.peak_a, l3)

    programs = {
        "dishwasher": Program([dw for _, dw, _ in rows]),
        "washer": Program([wm for _, _, wm in rows]),
    }
    result, state = Result(), ShedState()
    for n, base in enumerate(house):
        now = T0 + n * STEP_S
        l3 = base + sum(p.draw() for p in programs.values()) / 230
        result.over_s += STEP_S if l3 >= LIMIT_A else 0
        result.peak_a = max(result.peak_a, l3)
        loads = {}
        for key, p in programs.items():
            if p.done:
                running = Running.GONE
            else:
                running = Running.RUNNING if p.running else Running.STOPPED
            loads[key] = LoadSnapshot(p.draw(), running)
        sample = PhaseSample(l3, "meter", now, 1, None, ((l3, now),))
        d = decide_shed(settings, ShedInputs(now, {"l3": sample}, loads, False), state)
        state = d.state
        if d.action is not None:
            result.actions.append((n * STEP_S, d.action.kind, d.action.load))
            if d.action.load in programs:
                if d.action.kind is ActionKind.SHED:
                    programs[d.action.load].running = False
                elif d.action.kind in (
                    ActionKind.RESTORE,
                    ActionKind.FORCED_RESTORE,
                    ActionKind.RETRY,
                ):
                    programs[d.action.load].running = True
        for key, p in programs.items():
            p.tick()
            if p.done and key not in result.finish and p.started:
                result.finish[key] = n * STEP_S
    return recorded, result


def test_recorded_evening() -> None:
    recorded, _ = replay()
    assert recorded.peak_a > 23
    assert recorded.over_s > 20 * 60


def test_shedding_keeps_l3_under_the_fuse() -> None:
    recorded, result = replay()
    # 28 minutes over drops to about 6.5: the 60 s shedding delay of each new
    # overload, short spikes, and 3 minutes at 36 min with the washer just
    # back on (its minimum on time) and the dishwasher between heating blocks.
    # Recorded: 1680 s, replay: 390 s.
    assert result.over_s <= 7 * 60
    sheds = [a for a in result.actions if a[1] is ActionKind.SHED]
    assert sheds[0][2] == "washer"  # the pause goes first
    # The dishwasher's power is cut at most once (one per two hours).
    assert sum(1 for a in sheds if a[2] == "dishwasher") <= 1
    assert not [a for a in result.actions if a[1] is ActionKind.FAILED]


def test_both_programs_still_finish() -> None:
    _, result = replay()
    assert set(result.finish) == {"washer", "dishwasher"}
    # Recorded, the dishwasher ended at 23:08 and the washer at 23:41. A shed
    # moves the rest of a program later by the time it was off.
    assert result.finish["dishwasher"] <= (23 * 60 + 8 - 21 * 60 - 20 + 10) * 60
    assert result.finish["washer"] <= (23 * 60 + 41 - 21 * 60 - 20 + 45) * 60
