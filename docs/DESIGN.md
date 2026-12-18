# Fuse Guard: design

Status: draft, 2026-11-03. Ported from a Home Assistant automation ("Fuse
Guard, proportional soft landing") that protects a 16 A main fuse at the
reference installation: a 3-phase house with a home battery controlled by evcc.

## 1. What it does

Fuse Guard keeps every phase of the main fuse under its rating by turning down
one controllable load: any Home Assistant `number` entity that sets the
power of that load (battery forced-charge power, heat pump power limit, and
so on). When a phase goes over the limit it cuts the setpoint in proportion to the
overload; when there is headroom again it gives the power back in steps.

It never switches the load off through any other path, never changes the
load's mode, and only writes while the load is active. That makes it safe to run
next to a scheduler like evcc that owns the load's mode.

### Non-goals (v1)

- On/off loads behind smart plugs, and several loads with priorities. Both are planned
  for v2 (section 11). The config already stores loads as a list, so v2 needs no
  migration.
- Export limiting.
- Being the sole Modbus writer for a device.
- Setpoints in amps (EV chargers). Planned for v1.1 (section 10).

### Prior art checked (2026-11-03)

- EVSE Load Balancer: per-phase, but EV chargers only and slow restore
  (15 min). Ideas borrowed for later: breaker-curve tolerance of short spikes,
  longer restore when usage is unstable.
- AvoidBlackout: total power only, on/off shedding.
- SolaX phase envelope protection: SolaX X3 only.

## 2. Configuration (UI)

Setup is a three-step config flow. Everything can be changed later from
**Configure** (options flow), which also has an **Advanced** step with the
timing constants.

### Step 1: Fuse

| Field | Type | Default | Notes |
|---|---|---|---|
| Name | text | "Fuse Guard" | Device and entity name prefix |
| Main fuse | A, 6–80 | 16 | |
| Phases | 1 or 3 | 3 | |
| Safety margin | A, 0–5 | 0.6 | Threshold = fuse − margin |
| Nominal voltage | V, 100–260 | 230 | Used to convert A to W |

### Step 2: Phase current sensors

One multi-entity picker per phase (`sensor`, device class `current`). A phase
reads as the **highest fresh value** among its sensors. "Fresh" means numeric,
≥ 0, not restored, and *reported* (not just changed) within the freshness
timeout, so a meter that keeps sending the same value stays fresh.

| Field | Default | Notes |
|---|---|---|
| L1 / L2 / L3 sensors | – | At least one per phase; unit must be A |
| Freshness timeout | 60 s | Per reading |

Phase mapping is the user's job: they pick whichever sensors measure
physical L1, L2, and L3, so inverters that label phases A/B/C need no extra option.

### Step 3: Controllable load

| Field | Required | Notes |
|---|---|---|
| Setpoint | yes | `number` entity in W. Becomes the entry's unique id, so two guards can't fight over one load |
| Target power | one of | Fixed W value **or** an entity (e.g. `input_number`, a sensor fed by evcc) giving the power the load *wants* |
| Active indicator | no | `binary_sensor` / `input_boolean` / `switch`. When set, the guard only writes while it is `on`. Without it the load counts as always active |
| Setpoint readback | no | Sensor that reports the value the device actually holds. Defaults to the number entity's own state |
| Actual power | no | Sensor of the load's real power, used to check the load follows the command before giving more |
| Actual power sign | no | "Positive while consuming" or "Negative while consuming" (Sungrow battery power is negative while charging) |
| Load phases | yes | "All phases" or one of L1/L2/L3. A single-phase load only reacts to its own phase |

Validation:
- margin < fuse;
- every phase has at least one sensor, with unit A;
- the number entity has unit W and a max ≥ step size;
- fixed target ≤ the number's max.

### Advanced (options only)

Defaults are the values the automation runs with today.

| Setting | Default | Meaning |
|---|---|---|
| Evaluation interval | 10 s | Watchdog tick (state changes also trigger evaluation) |
| Minimum overload | 0.2 A | Over-threshold amount that counts as real |
| Base cut | 310 W | Fixed part of each cut |
| Cut interval | 10 s | Minimum time between cuts |
| Response time | 8 s | A further cut needs a phase reading taken at least this long after the previous cut |
| Cooldown | 60 s | No recovery for this long after a cut |
| Settling time | 30 s | Setpoint must be unchanged this long before recovery |
| Recovery interval | 60 s | Minimum time between recovery steps |
| Recovery gain | 0.6 | Share of measured headroom given back per step |
| Step size | 100 W | Setpoint granularity |
| Startup hold | 60 s | After start or reload, data must be this old before the guard trusts it |
| On missing data | Pause load (0 W) | Or "Hold current setpoint". Only applies while the load is active |

## 3. Entities

All entities belong to one device per entry ("Fuse Guard – <name>").

| Entity | Type | State / purpose |
|---|---|---|
| Mode | `select` | `off` / `shadow` / `active`. Shadow computes and logs everything but never writes. Default after setup: **shadow** |
| Status | `sensor` (enum) | `off`, `startup`, `fail_safe`, `inactive`, `zero_request`, `paused`, `limiting`, `holding`, `recovering`, `full_rate`. The status names a phase that lasts many evaluations: `limiting` from a cut (or a start into an overload) through the wait for a fresh reading and the cooldown; a start with room goes straight to `recovering`, `recovering` while giving power back including the waits between steps, `holding` below target for any other reason (load not following, no room, startup cooldown). Attributes: `reason` (as today's status text), `summary` (plain-language line for dashboards), `ceiling_w`, `requested_w`, `readback_w` |
| Ceiling | `sensor` W | Current safe limit (restored across restarts) |
| Phase L1/L2/L3 current | `sensor` A | Highest fresh reading. Attributes: `source_entity`, `sample_timestamp`, `fresh_sources`, `total_sources`, `spread` |
| Highest phase current | `sensor` A | Max of the phases; this replaces `sensor.main_fuse_current_max` |
| Headroom | `sensor` A | Threshold − highest phase (negative when over) |
| Limiting | `binary_sensor` | On while ceiling < target |
| Cuts / Limited starts / Time over limit / Peak phase current (24 h) | `sensor` | Rolling 24 hours in per-minute buckets (`stats.py`), persisted with the guard's state. Rolling, not reset at midnight: a night of charging spans midnight. Over-limit time counts the gaps after readings at or over the guard's limit plus the minimum overload, ignoring gaps over 30 s (restarts). Within the minimum overload the guard holds rather than cuts, so a house load drifting a tenth of an amp over isn't counted (2026.11.10; on the night of 2026-11-09, 25 of the 27 counted minutes were at 16.0–16.2 A). It uses each phase's newest reading, not the highest fresh one the guard decides on, which would keep a slow meter's spike "over" for up to the freshness window (2026.11.6); the peak stays the highest fresh reading. Added in 2026.11.5 so "how did last night go?" doesn't need a recorder query |
| Target power | `number` W | Only created when the target is a fixed value, so it can be changed from dashboards |

Every write fires a `fuse_guard_action` event and writes a logbook entry with
the same text as today's `input_text.sg_fuse_guard_msg`. The status sensor's
history replaces the input_text log.

Diagnostics download (`diagnostics.py`) dumps:
- the config;
- the last 50 decisions (ring buffer);
- the current phase sources.

## 4. Controller

### Structure

- `controller.py`: pure Python, with no Home Assistant imports. It defines:
  - `Settings`;
  - `PhaseSample(current, timestamp, source)`;
  - `Inputs` (phase samples, target, readback, actual power, active, now);
  - `GuardState` (ceiling, last cut time, last change time, last recovery
    time, startup time);
  - `Decision` (new ceiling, write value or None, status, reason, state
    updates).

  The main function is `decide(settings, inputs, state) -> Decision`, which
  is deterministic and unit-tested.
- `sources.py`: picks the highest fresh reading per phase from HA states (also pure,
  given state snapshots).
- `guard.py`: the HA glue. It:
  - subscribes to state changes of every source, the target, the readback, the
    actual power and the active indicator, plus a 10 s timer;
  - serialises evaluations with an `asyncio.Lock`;
  - builds `Inputs`, calls `decide`, calls `number.set_value` when needed, and
    updates the entities;
  - persists `GuardState` with `Store`, so the ceiling and cut clock survive
    restarts.

### Decision order (unchanged from the automation)

1. **Fail safe:** inputs invalid (a phase has no fresh reading, settings
   invalid, readback stale, or inside the startup hold). While active →
   0 W (or hold, per option); while inactive → keep the ceiling.
2. **Inactive:** load not active → keep the ceiling, write nothing.
3. **Zero request:** target ≤ 0 → ceiling 0.
3a. **Start:** the load is active now but wasn't at the last evaluation (or
   the guard just started, or inputs were invalid) → ceiling = min(target,
   room_A × W_per_A × gain), where room_A = headroom + the load's own draw ÷
   W_per_A (the start is seen through polled sensors, so the load may already
   be drawing). The ceiling from the last run is ignored: the house may be much
   busier now, and a scheduler starting the load writes its full power. A
   start into an overload stamps the cut clock, so the next cut waits for a
   reading taken after the load responded. Added in 2026.11.2 after the night of
   2026-11-05, when evcc twice restarted charging at 7000 W into a busy house
   and the phase reached 22 A for about 14 s before the first cut.
4. **Throttle:** overload is real (≥ minimum overload) **and** the cut
   interval has passed **and** a phase reading taken at least the response time
   after the last cut is over the limit (or there is no previous cut) →
   ceiling = baseline − (base cut + overload_A × W_per_A).
5. **Hold, waiting for a reading:** overload is real but no post-cut reading
   yet.
6. **Hold, cooldown:** within the cooldown after the last cut.
7. **Full rate:** baseline ≥ target.
8. **Hold, not following:** the actual power is below baseline −
   max(300 W, 15 %), when baseline ≥ 1000 W.
9. **Recover:** room ≥ step, settled (or baseline 0), recovery interval
   passed (or baseline 0) → ceiling = min(target, baseline +
   min(max(step, headroom_A × W_per_A × gain), room)), where room =
   headroom_A × W_per_A rounded down to whole steps. A step never takes more
   than the headroom: with whole steps only, the last one near the limit
   tipped the phases to 0–0.2 A over it, inside the min-over tolerance, until
   the house got busier and a cut followed (a sawtooth just above the limit,
   seen on 2026-11-08 with no margin).
10. Otherwise **hold**: `recovering` between steps while there is room,
    `holding` ("HOLD: at the limit") when there is none.

Definitions:
- baseline = min(ceiling, readback, target);
- W_per_A = nominal voltage × number of phases of the load (690 W for a 3-phase
  load at 230 V);
- written value = min(target, ceiling), rounded down to the step size.

A write only happens when the load is active, the mode is `active`, and the
value differs from the readback by at least one step (or is 0 while the readback isn't).

### Differences from the automation (deliberate)

- **Recovery cadence** is "at most once per recovery interval since the last
  change". The automation's `:00/:30` wall-clock ticks plus 30 s settling worked
  out to about one step per minute, so the default is 60 s.
- **The ceiling is internal state** persisted with `Store`, not an `input_number`.
  The last-cut timestamp is internal state too, not an `input_datetime`.
- **The startup hold** counts from integration setup, not from the automation's
  `last_changed`.
- **The overload trigger is native:** any state change of a phase source runs an
  evaluation, so no separate "over-limit" sensor is needed. The evaluation runs
  0.5 s after the first change of a burst (`BURST_WAIT_S`), so one meter's
  phases arrive together: a P1 reader updates its entities one by one within
  ~25 ms, and on 2026-11-07 a cut was sized from L2 while L3's higher reading
  was 2 ms away. An inverter polled per register spreads its phases over
  ~0.3 s typically and up to ~2.5 s; the wait covers nine bursts in ten.
- **The guard trusts its own write while it settles.** For `settling_s` after a write, it
  uses the value it wrote instead of the readback. The guard evaluates on every
  phase sample, often within a second of a write, before the device reports the new value.
  Otherwise it would undo its own recovery steps. The replay of 01:10 showed this.
- **A second cut is judged and sized on readings taken after the battery responded.**
  Each phase carries all of its fresh readings. A higher reading from before the last cut
  (e.g. DSMR, which reports about every 40 s) still counts as fresh, but it neither
  triggers nor sizes a cut. In the automation that one stale reading could hide a newer one
  that was still over the limit, and it made cuts deeper than needed.
- **Overload amounts are rounded to 0.01 A before comparing.** 15.6 − 15.4 is
  0.1999… in floating point.

### Replay results (tests/test_replay.py)

The replay simulates the battery responding to the controller's own commands, using
the recorded house load (section 7).

| Event | Old automation | Controller |
|---|---|---|
| 01:10 | 2 cuts, down to 5000 W | 1 cut to 5500 W, full rate again after 3 min |
| 03:18 | 1 cut to 5300 W | 1 cut to 5300 W, full rate after 1 min |
| 04:39 | 3 cuts, down to 3000 W | 1 cut to 5000 W, full rate after 1 min |

In every case no reading taken after the battery responded reached 16 A.

## 5. Package layout

```
custom_components/fuse_guard/
  __init__.py        setup/unload, forwards platforms, update listener
  manifest.json
  const.py           keys and defaults
  config_flow.py     config + options flow
  controller.py      pure decision logic
  sources.py         fresh-reading selection
  guard.py           HA runtime (subscriptions, timer, writes, Store)
  entity.py          base entity / device info
  sensor.py  binary_sensor.py  select.py  number.py
  diagnostics.py
  strings.json  translations/en.json
tests/
  test_controller.py  scenario tests, including replays of 2026-11-02 night
  test_sources.py
  test_config_flow.py
hacs.json  README.md  .github/workflows/{validate,tests}.yml
```

## 6. Migration at the reference installation

1. Install via HACS (custom repository) and configure:
   - phase sensors: Tibber, DSMR and Sungrow (B→L1, C→L2, A→L3);
   - setpoint: `number.battery_forced_charge_discharge_power_inv_1`;
   - readback: `sensor.battery_forced_charge_discharge_power_inv_1`;
   - actual: `sensor.battery_power_inv_1`, negative while consuming;
   - target: `input_number.sg_desired_charge_power`;
   - active: a new template binary sensor (EMS mode 2 and command 170).
2. Leave it in **shadow** mode for several charge windows. Compare its status
   history with `input_text.sg_fuse_guard_msg`.
3. Switch the automation off and the mode to **active**. Keep the automation
   (disabled) as a fallback for a few weeks.
4. Then retire the automation, the helpers it owned and the duplicated template
   sensors. Point the dashboard at the new entities.

## 7. Testing

- Controller unit tests cover every branch in the decision order.
- Replays use the 01:10, 03:18 and 04:39 events of the night of 2026-11-03,
  exported from the recorder as CSV fixtures. The replay closes the loop:
  - house load = recorded phase current − recorded battery draw at that
    sample's time;
  - a simulated battery follows the controller's writes (readback after 2 s,
    power after 8 s).

  This assumes the house doesn't react to the battery, which holds at night.
- Config flow tests use `pytest-homeassistant-custom-component`.
- CI runs:
  - hassfest;
  - HACS validation;
  - ruff;
  - pytest.

## 8. Release

- **Name:** "Fuse Guard" / `fuse_guard`. Checked 2026-11-04: no clash in the HACS
  default list, in Home Assistant core, or in home-assistant/brands.
- **Versioning:** CalVer `YYYY.MM.PATCH`, like Home Assistant itself. The first
  release is `2026.11.0`. Fixes in the same month bump the patch; a new month starts
  at `.0`. Each release is a `vYYYY.MM.PATCH` tag with a GitHub release, which is
  what HACS offers as updates. `manifest.json` carries the same version.

## 9. Open questions

- Should spike tolerance modelled on breaker curves (EVSE Load Balancer's "optimised" mode)
  be an option? It is out of scope for v1.

## 10. Later versions

- v1.1: setpoints in A, with a minimum setpoint (EV chargers below 6 A → 0).
- v2: load shedding for house loads the battery throttle can't fix. Designed in
  section 11.

## 11. v2: load shedding (built 2026-12-18)

### Why

The throttle only helps while the battery force-charges. On 2026-12-14 between
21:41 and 22:41 L3 sat at about 23 A for 483, 191, 282 and 554 s with the
battery empty and idle. The dishwasher (1.9 kW), the washing machine (1.9 kW)
and the heat pump (~0.7 kW of its 2.2 kW on L3) were heating at the same time.
The Sungrow meter (`meter_phase_a`, which is L3) and the HAN meter agree.

Recorder, 2026-12-07 04:14 to 2026-12-18 (about 11 days), L3 at or over
16.2 A while importing:

| | Episodes | Of which ≥ 60 s | Time over |
|---|---|---|---|
| Battery force-charging | 34 | 0 | 7 min (the throttle cut every one within seconds) |
| No charging | 25 | 8 | 83 min |

The 17 short no-charge episodes last 10–30 s: compressor starts, a kettle,
appliance heaters switching on. The 8 sustained ones:

| Start | Over | Peak | On L3 at the time | Sheddable? |
|---|---|---|---|---|
| 12-08 11:41 | 23 min | 17.6 A | ~3 kW not on any plug (lunchtime, probably cooking) | no |
| 12-08 12:06 | 11 min | 17.4 A | same | no |
| 12-09 05:35 | 9 min | 17.6 A | heat pump at 9.4 kW, 3.3 kW on L3 (immersion heater) | no |
| 12-13 20:30 | 11 min | 19.9 A | dishwasher 1.95 kW + heat pump 3.7 kW | dishwasher |
| 12-14 21:41 | 8 min | 23.6 A | dishwasher + washer + heat pump | both |
| 12-14 22:03 | 3 min | 22.9 A | dishwasher + washer | both |
| 12-14 22:24 | 5 min | 23.2 A | dishwasher + washer + heat pump | both |
| 12-14 22:32 | 9 min | 23.2 A | dishwasher + washer + heat pump | both |

Shedding either appliance (about 8.3 A) would have brought every 12-14 episode
under 16 A, and the dishwasher alone the 12-13 one. The three others have
nothing on a plug; shedding can only log them (see Logging).

**Moving the washing machine to L1 first.** At the reference installation the
dishwasher, washer and FTX are all on L3, while L1 and L2 carry 1–5 A in the
evenings. This is a wiring change for an electrician, not a guard feature. It is
simulated from the recorder by subtracting the washer's power ÷ 230 V from L3 and
adding it to the other phase. The peaks are the highest level held for 60 s, so
spikes are ignored:

| Washer run | L3 now | L3 without washer | L1 with washer | L2 with washer |
|---|---|---|---|---|
| 12-14 21:26 (with dishwasher) | 22.8 A | 14.9 A | 11.9 A | 14.9 A |
| 12-11 21:48 | 10.6 A | 5.8 A | 9.2 A | 13.8 A |
| 12-10 17:42 | 15.2 A | 14.9 A | 6.3 A | 10.0 A |

L1 is the better target: it has the most room and L2 carries the LN35. With the
washer on L1, all of 12-14 stays under 16 A except one 5 s spike. Shedding is
still needed for the dishwasher with the heat pump (12-13, 19.9 A) and for
whatever else shares L3. If the washer moves, it stays configured as a
shedding candidate on its new phase, and only matters there if L1 runs over.

How urgent this is: a 16 A gG fuse (IEC 60269) must carry 1.25 × In = 20 A for
an hour without blowing and must blow within an hour at 1.6 × In = 25.6 A.
23 A for 17 minutes is between the two. That is not an instant trip, but it
is not safe either. So shedding can wait a minute to ignore short spikes, but
should not let an overload run on for tens of minutes.

### Loads at the reference installation

| Load | Phase | Shed by | Power sensor (update gap) | Draw |
|---|---|---|---|---|
| Washing machine (Bosch, Home Connect) | L3 (L1 if moved) | pause/resume: `button.washing_machine_pause_program` / `resume_program`, run indicator `sensor.washing_machine_operation_state` = `run` | `sensor.power_to_laundry_machine_active_power` (5 s) | 1.9–2.0 kW heating for 7–38 min; 3 runs in 11 days |
| Air-to-air heat pump (Mitsubishi LN35, ESPHome CN105) | L2 | soft stop: `climate.livingroom_mitsubishi_ln35` → `off`, restore the previous HVAC mode | `sensor.llvp_power_measure_power` (the Shelly; the unit's own power reading is not trusted) | median 190 W, 95th percentile 600 W, max 1.8 kW |
| Dishwasher | L3 | plug cut: `switch.dishwasher` (Shelly Plug S gen1, 10 A relay). **Last resort** | `sensor.dishwasher_power` (8 s) | 1.9–2.0 kW heating for 4–17 min, about three per 100-minute run; 11 runs in 11 days |
| Dehumidifier | L2 | plug (Lumi) | `sensor.lumi_lumi_plug_maeu01_active_power_4` | ~280 W. Not worth configuring |

Never shed:
- **The Easee charger.** evcc owns it and already limits it on its Main circuit.
- **The CTC heat pump** (the Shelly Pro 3EM). It has no switch, and its compressor
  takes 3–4 A on its busiest phase.

The phase comes from the phase finder (`sensor.*_phase`; the washer and
dishwasher are L3 with high confidence).

**Resume.** The user confirms that the dishwasher resumes after a power
failure. However, frequent power cycling is likely bad for it, so it is the
last resort, with a tight cycle limit (below). The washing machine and the LN35
can both be paused or soft-stopped through their own controls, so they go
first. Neither needs a power cut. The washing machine reports
`remote_control: on` and `operation_state: run` for its whole run (checked
2026-12-14). The washer plug is not used as a fallback, for the same reason as
the dishwasher.

The LN35's relief is small (0.8 A at its median draw). It only matters
for an L2 overload, and only when it is working hard, so its minimum draw is
set at 500 W. Its compressor has its own restart delay. Its night-fan
experiment automation only sets the fan mode, so it doesn't fight an `off`.
The guard does not restore the LN35 if someone changes its mode while it is
shed (ownership, below).

### Shed methods

A switched load has one method:

- **Switch:** `switch.turn_off` / `switch.turn_on` on a plug.
- **Pause/resume:** press one `button` to shed and another to restore, with an
  optional *run indicator* (entity + state, e.g.
  `sensor.washing_machine_operation_state` = `run`). The load is only eligible
  while the indicator matches and both buttons are available.

- **Climate soft stop:** set a `climate` entity's HVAC mode to `off`, and on
  restore set the mode it had before. The guard stores that mode with the shed
  record.

Home Connect is a cloud service, so pauses can lag or fail. A shed has taken
when the load's **own state** says so (paused, off, plug off), not when its
power drops: a separate power sensor can lag, and whether the shed was enough
is the meters' business. If the load still runs after the shedding response
time (default 30 s), the attempt is logged as failed, counts against its cycle
limit, and the load is protected for its protection time while the guard moves
on to the next load. The record stays until the minimum off time: a pause that
lands late is still the guard's, and is resumed like any other. There is no
fallback switch.

### Trigger

- A phase is **over** when it reads at or above threshold + minimum overload,
  the same test the throttle uses.
- Shedding needs a **sustained** overload: the phase's newest reading was over
  in every evaluation, and the newest reading was **taken** at least the
  **shed delay** (default 60 s) after the first over one. One reading that is
  never updated is not a sustained overload, however long it stays fresh. In
  the data above, this skips all 17 short spikes (≤ 30 s) and catches all 8
  sustained ones (≥ 150 s).
- Only loads on the over phase, or 3-phase loads, are candidates. If two phases
  are over, the worse one picks first; if it has nothing to shed, the next one
  does.

### Order with the battery throttle

The battery comes first. Moving a charge is cheap and fast, and an appliance's
program should be interrupted only when it has to be. So a switched load is shed
only when the phase is still over after the shed delay **and** the throttle has
no relief left:

- the adjustable load is inactive; **or**
- its setpoint is 0, it no longer draws (under 100 W), and its last
  **reduction** has shown in the meters: the shedding response time has passed
  since the setpoint last went down, and every phase has a reading taken after
  that. A cut that re-stamps a setpoint already at 0 is not a reduction: the
  throttle keeps cutting while the phase is over, so counting those would hold
  shedding off for as long as the overload lasted.

When charging, the battery's relief (up to 8.7 A per phase at 6 kW) is used up
in two or three cuts. It never takes 60 s, so in practice "battery first" adds no delay.

While a switched load is shed, the throttle's recovery **reserves room** for
it. Recovery uses headroom − (expected power ÷ V + the restore margin, for each
shed load on that phase) instead of the full headroom. The room stays reserved
until the restored load runs again and every one of its phases has a reading
taken at least the response time after that, so the meters show its draw
before the battery may take more. Otherwise the battery would take back the
room the dishwasher needs, and the dishwasher would stay off until its maximum
off time.

Putting a switched load *before* the battery (shed the dishwasher rather than
slow the charge) is possible but left out of v2: the shed delay and the cycle
limit make it a worse trade.

### Choosing what to shed

The guard sheds one load at a time, the first eligible one in the configured
order. A load is eligible when:

- shedding is enabled for it (a per-load switch entity);
- it is drawing at least the **minimum draw** (default 500 W). The dishwasher
  between heating blocks draws 60–80 W, and cutting it then gains nothing;
- it is on (switch) or running (pause indicator);
- its cycle limit has room, and it isn't protected: after a forced restore or
  a failed shed (protection time), or after it ran again (minimum on time).

Predicted relief = its measured power ÷ V (single-phase). After a shed, the next
load is only considered once a phase reading taken at least the response
time after the shed is still over. This is the same rule as the second cut.

If nothing is eligible, the guard logs **overload, nothing to shed** once per
episode, with the reason for each load (e.g. "dishwasher idle (64 W)",
"washer: cycle limit 2/h used").

### Off time and restore

| Setting | Default | Why |
|---|---|---|
| Minimum off | 10 min (plug cut: 15 min) | Per load, from when the load reported off (a pause can land minutes late); see Cycle limit. Shorter just moves the overload a few minutes |
| Restore when | headroom on its phase ≥ expected power ÷ V + 0.5 A, held for 30 s | Expected power = what it drew just before the shed |
| Maximum off | 30 min | From when it reported off. Then restore anyway; see below |
| Protected after forced restore or failed shed | 15 min | Not shed again; the guard moves to the next load. After a forced restore, at least the minimum on time |
| Minimum on | 10 min | After it runs again, restored by the guard or by someone else. Without it the washer could be paused again 80 s after a restore |
| At maximum off | Restore | Per load: or keep it off, log "overdue" once, and wait for room |

At maximum off the load goes back on even without room, unless it is set to
stay off. A cooled-down wash or a stalled program is a real cost, and the fuse
carried 23 A for 17 minutes. The protection window and the cycle limit then
stop the guard from cycling the same load. Each load's maximum off time runs on
its own clock.

If several loads are off, the one off longest is restored first, one at a
time, with the same post-response-time reading rule: the room must show in a
reading taken at least the response time after the last action, and hold for
30 s by reading time. A load whose entities are unavailable is skipped, so it
never holds up the others.

**Ownership.** The guard restores only loads it shed. Each shed record is a
small state machine, kept in its `Store` through every stage:

```mermaid
stateDiagram-v2
    [*] --> Shedding: record saved, then the command
    Shedding --> Off: load reports off/paused
    Shedding --> Shedding: still running after 30 s, failed, protected
    Shedding --> [*]: still running at minimum off
    Off --> Restoring: room, maximum off, or bring everything back
    Restoring --> Off: still off after 5 min, restored again by the same rules
    Restoring --> Restored: load runs again, minimum on time starts
    Restored --> [*]: a reading after the response time
    Off --> [*]: someone else turned it on, or program ended
```

The record is written to disk **before** the shed command goes out, with how
to undo it and how to see that it worked: method, the entities (control,
resume, run indicator with its run and paused states, power), HVAC mode,
phases and name. So a crash right after a shed still restores it. While the
guard owns a load, it watches and restores the appliance in the record, not
the one in the config: if you point a load at another plug, the new plug being
on doesn't count as the old one back on. A load removed from the config is
restored at once, whatever the room, and then goes through the same stages as
any other until it runs again.

A restore is only done when the load runs again; until then the record stays
and its room stays reserved. If it still hasn't run after 5 minutes, it goes
back to Off and is restored again by the same rules as the first time: once
there is room, at the maximum off time, or when everything is brought back.
So a load set to stay off at its maximum isn't pushed back onto a phase that
has filled up meanwhile. It gives a load up without acting ("released" in the
logbook) when:
- the load runs again after the shed had taken: someone turned the plug on,
  pressed resume or picked another HVAC mode;
- the program ends or is cancelled (the run indicator is neither the run nor
  the paused state).

A load whose entities are unavailable keeps its record and is restored once it
is back.

**Restarts and mode changes.** On start, every load still recorded as off is
restored, one per evaluation, before anything is shed: HA was down for an
unknown time. A load whose program ended meanwhile, or that someone turned
back on, is released instead. Unloading the entry (every options change
reloads it) checks each load first, the same way: one running again or whose
program ended is released, one that can't be read is left for the next start,
and the rest get a restore. The records stay, so the next start checks each
one runs. So a finished wash isn't resumed, and an LN35 switched to cooling
by hand isn't put back on heating. Switching shedding to `off` or `shadow`
keeps the real records too, and keeps restoring them, in that mode, until each
load runs again. Any mode change also forgets when the current overload
started: in the new mode it must last the full shed delay again. A Home Connect button that was never pressed is `unknown`,
which counts as available. If HA dies while a load is off, it stays off. A Shelly gen1 plug can set
"auto on after N s" in its own web UI, set to the maximum off time, as a
hardware fallback (it also applies to manual offs). The Home Connect pause
and the LN35 soft stop have no such timer. A washer left paused, or an LN35 left
off, waits for HA to come back and restore it at startup. Appliance Guard on the
dishwasher already reports a missing run.

### Cycle limit

Per load, in rolling windows. Every shed counts, including failed ones. When a
load's limit is used up it is skipped and logged. Shadow sheds are counted in a
separate shadow history, so a night in shadow doesn't use up the real limits.

| Load | Limit | Minimum off |
|---|---|---|
| Pause / soft stop (washer, LN35) | 2 per 60 min, 6 per 24 h | 10 min |
| Plug cut (dishwasher) | 1 per 2 h, 2 per 24 h | 15 min |

The dishwasher gets one power cut per run at most (a run is about 100 min). The
15 minutes covers nearly all of its heating blocks (4–17 min), so one cut usually
moves a whole block. On 12-14 its blocks started at 21:41, 21:58 and 22:24.
Pausing the washer would have covered all three; the dishwasher would only
have been cut if the washer had been idle or used up.

### Modes

Shedding gets its own **Shedding mode** select (`off` / `shadow` / `active`,
default `shadow`), separate from the throttle's mode. That way the battery stays
Active while shedding is validated. In shadow the guard runs the full logic,
including simulated off-times, and logs "would shed / would restore" without
touching anything. Shadow keeps its own state and history; the real records
are never touched by it.

### Logging and entities

- Every shed, restore, forced restore, skip and "nothing to shed" fires
  `fuse_guard_action` and writes a logbook entry. The entry gives the phase, its
  reading, the load's power, the predicted relief and the reason, e.g. "Shed
  dishwasher: L3 23.4 A for 60 s, battery idle, −8.3 A expected".
- Per load: a **status** sensor (`ready`, `idle`, `shed`, `protected`,
  `limit_reached`, `unavailable`, `disabled`) with attributes `off_since` (when
  the load itself reported off, falling back to the command), `expected_w`,
  `sheds_1h`, `sheds_24h` and `last_reason` (why it was last shed; the
  sensor's `reason` says what it is doing now). Also an **allow shedding**
  switch.
- Rolling 24 h stats next to the existing ones: **sheds**, **shed minutes**,
  and **time over with nothing to shed**. The last one measures what shedding
  can't fix (12-08, 12-09). Time over the limit while the battery can still
  give relief counts as **neither** shed **nor** nothing to shed: the throttle
  is still working, and is meant to stay out of both.
- Diagnostics add the shed records and the per-load decisions.
- The card adds a Load shedding section when there are loads to shed: the
  shedding mode switch, each load in shedding order with its status and
  reason ("Would be off" in Shadow), and the sheds over 24 h.
- **The phase, from Phase Finder.** A load's phase can be left empty in the
  form. The guard then reads Phase Finder's sensor for the load's power sensor
  (`sensor.<power>_phase`, or any sensor whose `source_entity_id` is that power
  sensor), and uses its state only when `certain` is true: one phase, or all
  three as `all`. Two phases, an unsure answer or none: the form asks. It is
  read once, when the load is saved, not followed live: a phase that changes
  under a running guard would move reservations and restores mid-shed.

### Structure

- `shedder.py`: pure, no HA imports, deterministic. It defines
  `ShedSettings`, `ShedLoadSettings`, `LoadSnapshot` (power, running /
  stopped / gone, enabled), `ShedInputs` (phases, loads, whether the throttle
  can still give relief, shadow) and `ShedState` (shed records, shed times,
  protection, per-phase over-since). The main function is
  `decide_shed(settings, inputs, state) -> ShedDecision`, which returns at most
  one action per evaluation: shed, restore, forced restore, retry, failed,
  released, overdue or nothing to shed. Each record has a `Stage`
  (shedding, off, restoring, restored).
- A record keeps what the guard needs while it owns the load. `owed` marks a
  load that was still off when Home Assistant started: it is due a restore
  whatever its room and keep-off setting, and that survives the 5-minute
  retries. `blocked` marks one only a person can restore (a climate load with
  no saved mode): it stays OFF, warns once and is never retried. The record
  also saves the phases and the timing it was shed under, so editing or
  removing the load cannot move a restore to another phase or shorten the
  window for a late pause. The removed, owed, restore-all and room-based
  paths pick from one `restorable()` list, and `ShedDecision` no longer
  carries the unused `reserved_a`.
- Over-since uses each phase's **newest** reading, not the highest fresh one:
  a 10 s spike seen by a meter that reports every 40 s would otherwise stay
  "over" for 40 s and defeat the shedding delay.
- `controller.decide()` gains one input, `reserved_a` per phase. A start and a
  recovery step take the headroom less that. Nothing else in it changes.
- `shed_runtime.py` (the HA side) reads the loads, runs `decide_shed` after
  the throttle on the same phase snapshot, calls the services, and persists
  its state with the guard's `Store`: a real state and a shadow state. Relief is
  "the throttle is active, its load is active, and it requests more than 0 W,
  still draws over 100 W, or cut less than the response time ago".
- `shed_flow.py`: the options-flow steps. Config: switched loads go in the
  same `loads` list with `kind: switched`, after the setpoint load, in
  shedding order. `kind` was already stored, so there is no migration. Fields:
  name, phase (L1/L2/L3/all), method, control entity, resume button, run
  entity with its run and paused states, power sensor (required), place in the
  order, and the limits. The shedding delay, response time, restore margin and
  restore hold are under Advanced.
- Tests: `test_shedder.py` (every rule), `test_shedding_runtime.py` (service
  calls, restart, release), `test_shed_flow.py`, and `test_shed_replay.py`.
  The replay runs 2026-12-14 21:20–01:00 with each appliance's program
  advancing only while it runs. L3 time at or over 16.2 A drops from 28 min to
  6 min 40 s: the 60 s delay of each overload, spikes, and 3 minutes when the
  washer had just come back (minimum on time) and the dishwasher was between
  heating blocks. The washer is paused twice and finishes 26 minutes later;
  the dishwasher's power is never cut.

### Open questions

1. Order (decided 2026-12-18): pause and soft stop first, power cuts last.
   On L3 that means the washer, then the dishwasher; on L2, the LN35. If the
   washer moves to L1, the dishwasher is the only L3 candidate.
2. At maximum off: restore anyway by default; each load can be set to stay
   off and wait for room instead.
3. Notifications: none built in. Every action fires `fuse_guard_action` with
   `shed_action` (`shed`, `restore`, `forced_restore`, `retry`, `failed`,
   `released`, `overdue`, `nothing`), `load`, `phase`, `current_a`, `power_w` and
   `message`, so a notification is an automation on that event.
4. Not built yet: the dashboard card doesn't list shed loads yet.
5. A climate record with no saved HVAC mode (decided 2026-12-18): no safe
   mode can be guessed, so the record stays OFF, is marked `blocked`, and a
   warning is logged once for a person to resolve. It is never retried.
6. Restarts (decided 2026-12-18): every load still off when Home Assistant
   starts is owed a restore, whatever its room or keep-off setting. A load
   that cannot be read is skipped and does not hold up shedding elsewhere.
