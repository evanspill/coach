---
name: design-session
description: Session craft. Builds one session from an intent (stimulus, time domain, location, equipment, readiness rungs, skill levels) - warm-up, primer, main work, accessories, conditioning (metcon/Hyrox design with intended stimulus and scaling), cool-down and expected length. Shared by every skill that creates or changes a session so the session rules live in one place.
---

# design-session

**When:** called by `plan-week`, `adjust-day`, `replan`, `compete`, or a chat request like "swap today's pressing".

**Context:** `coach context --week` (rungs, e1RMs, skills, zones), `athlete/config/exercises.yaml` (tags, equipment,
regressions, deload swaps), `athlete/config/equipment.yaml` (what's available at the location), `athlete/config/skills.yaml`,
active joint flags from `coach readiness`.

## Session rules (enforced by `coach validate`)
- Structure: **warm-up -> (skill primer) -> speed/power -> heavy strength -> hypertrophy -> conditioning ->
  (mobility) -> cool-down**. Warm-up first, cool-down last, always.
- Warm-ups and cool-downs come from `athlete/config/training.yaml` (`warmups`, `cooldowns`); lower-body days must include
  everything in `rules.required_warmup.lower_body`. Prefer the athlete's session templates (`sessions`) as the
  starting point and change them with a reason.
- Exercises only from `athlete/config/exercises.yaml`, at or below the current rung (and its RIR cap), never with tags
  restricted by an active joint flag (use the exercise's `regressions`), only equipment available at the location.
- Skill work (Olympic lifts, gymnastics) 10-12 min while fresh, 1-3 reps/set, <= 70% effort; **never in a metcon
  or after fatiguing work until `skills.yaml` marks it competent**. Shoulder rules: no fatigued high-rep overhead
  snatching.
- Deload weeks: swap eccentric-heavy / high-impact work (`deload_swap`), cut volume ~40-50%, keep intensity.
- Metcons state the **intended stimulus**, format, time cap and scaling; Hyrox pieces state run pace and stations.
- **Metcon names are their Hevy exercise** (`Metcon: <name>`, DECISIONS 112), so scores line up over time. If the
  workout matches an established one as written, use its official name: CrossFit benchmarks (Fran, Grace, Helen,
  Cindy, Murph, the CrossFit 15 benchmarks) or past Open workouts ("Open 24.2"). A scaled or modified version gets a
  qualified name ("Fran (scaled: 65 lb, ring rows)"), never the bare benchmark name. Otherwise give a short, specific
  name and reuse it exactly whenever the same workout repeats. Pick `score_type` for the box it is logged in:
  `time` (for time; capped = cap + reps in notes), `rounds_reps` (AMRAP/intervals: total reps), `load` (weight box).
- **Size the work to fit the cap**: the planned rounds, including any running between stations, must be finishable
  inside `time_cap_min` at the intended stimulus (2026-12-05: 4 Hyrox rounds with 1.6 km of running each could not
  fit 20 min).
- Main lifts: 1-3 RIR (people misjudge RIR by about one rep, so 0 RIR is for tests only). `coach` adds
  warm-up sets to every strength exercise (full ramp for main lifts, fewer for later or isolation work; none for
  holds, jumps, core/prehab or metcon movements, which the warm-up block covers). Don't write warm-up sets yourself.
- Per-side work: set `per_side: true`; the library's `sides` decides how it's logged (`split`: one side then the
  other; `alternating`: alternate within the set). Only for `sides: either` exercises (lunges, step-ups) choose
  `alternating: true` (metcon-style, walking) or leave it unset (one side at a time, for strength).
- Item `notes` carry only what is specific to this session; the library how-to and video are added by `coach push`.
- Prescribe sets, reps, RIR (strength) and zones (runs). **Leave `load_kg` and paces empty**: `coach` fills them.
- Set `expected_minutes` to the session's purpose and the athlete's current capacity (shorter on Yellow/deload).

## Output
`Session` objects (see `src/coach/models/plans.py`). Example: `examples/lower_force_session.json`,
`examples/metcon_block.json`.

## Never
- Use an exercise that isn't in the library, above a rung, or restricted by a flag.
- Put an unmastered skill inside a metcon.
- Type loads or paces yourself.
