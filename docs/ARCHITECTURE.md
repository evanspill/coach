# Architecture

Diagrams from the build brief, updated where the implementation differs (noted under each).

## Architecture
```mermaid
flowchart TB
  subgraph Me["Me (iPad / iPhone)"]
    N[Push notification]
    S[Claude Code chat session]
  end
  subgraph Claude["Claude Code cloud"]
    T[Daily scheduled task 8:25 AM ET]
    E[Cloud environment: secrets + allowlist]
  end
  subgraph Repo["Private GitHub repo"]
    K[CLAUDE.md + skills]
    C[athlete/config/]
    P[coach package: engine + validator + push]
    ST[athlete/data/ = database]
  end
  subgraph APIs["External services"]
    W[Whoop]
    H[Hevy]
    I[Intervals.icu]
    G[Garmin watch]
    M[Open-Meteo]
    NU[Nutrition export]
  end
  T --> K
  S --> K
  K --> P
  P <--> ST
  C --> P
  P -- via E --> W & H & I & M & NU
  P -- validated plans --> H
  P -- validated workouts --> I
  I --> G
  G -- completed runs --> I
  T --> N
```
Whoop is reached through a small token broker (Phase 2) that holds its rotating refresh token. The broker is in `broker/` (Cloudflare Worker + KV; deploy steps in `broker/README.md`). Whoop numbers are never committed: each run refetches them into a git-ignored cache (`athlete/data/.cache/whoop/`, rolling 75 days) that readers merge in. Scale weigh-ins arrive in Intervals.icu wellness (Apple Health -> HealthFit).

## Daily run
```mermaid
flowchart TD
  A[Scheduled task starts] --> B[git pull]
  B --> C[coach sync]
  C --> D[coach status]
  D --> E{Paused?}
  E -- yes --> Z[Report only]
  E -- no --> RH[rehab: yesterday's exposures, pain, joint flags]
  RH --> MS{2+ missed sessions this week?}
  MS -- yes --> RP[replan: protect key sessions] --> F
  MS -- no --> F[Readiness + weather]
  F --> G[adjust-day + fuel + rehab swaps]
  G --> V1{validate}
  V1 -- fail, under 3 tries --> G
  V1 -- fail 3x --> FB[Fallback template]
  V1 -- pass --> P1[push today]
  FB --> P1
  P1 --> SR{Sustained Red or joint >= 4?}
  SR -- yes --> RD[replan: reactive deload proposal; auto if joint >= 4] --> H
  SR -- no --> H{Sunday?}
  H -- yes --> RV[review this week]
  RV --> X{Block transition due?}
  X -- yes --> R[assess: score tests -> review: block review -> audit: re-evaluate own rules -> assess: next goal -> approval -> plan-block]
  X -- no --> WK
  R --> WK[plan-week + design-session]
  WK --> V2{validate} --> AP{Approval mode}
  AP -- auto --> P2[push week]
  AP -- manual --> PEND[Mark pending proposal]
  H -- no --> SA
  P2 --> SA{First Wednesday of month?}
  PEND --> SA
  SA -- yes --> SCI[learn: science audit + calibration + top of the audit queue] --> CM
  SA -- no --> CM[Commit + push state]
  Z --> CM
  CM --> NT[Summary = push notification]
```
Differences from the brief: rehab runs before adjust-day (rung changes must be known before today's swaps);
the block transition runs *before* the Sunday plan-week, because the new block's first week needs its outline;
missed-session replans and reactive deloads are explicit steps.

## Planning layers
```mermaid
flowchart TD
  Y[Year: macrocycle from race dates] --> BL[Block: goal, guardrails, outline = per-week targets]
  BL --> WE[Week: type, targets, deviations, approval]
  WE -- writes each day's planned session --> DA[Day record: planned session + current session + changes]
  DA -- assembled into --> WE
  DA -. results .-> WE
  WE -. adherence + progress .-> BL
  BL -. review .-> Y
```

Each level owns its own facts and points down to the next; nothing is copied. A day's session lives only in its
day record (as planned, and as it stands after the day's adjustments). A week plan holds the week's own facts and is
assembled from its seven day records when loaded, so a change to a day is the week's change too. The block outline
holds per-week targets (not sessions) and finds its weeks by their start dates (DECISIONS 102).

## Block lifecycle
```mermaid
flowchart TD
  BW[Baseline week: full test battery] --> GO[Propose block goal + guardrails]
  GO --> OK{My approval}
  OK --> TW[Training weeks 3:1 with planned deloads]
  TW --> RD{Sustained Red or joint flag?}
  RD -- yes --> DL[Reactive deload, shift block] --> TW
  RD -- no --> TW
  TW --> TR[Transition week: deload, retest, next entry test]
  TR --> RV[Block review]
  RV --> GO
```

## Safety path
```mermaid
flowchart LR
  CL[Claude proposes plan] --> VA{coach validate}
  VA -- reasons --> CL
  VA -- pass --> PU[coach push]
  PU --> RV{re-validate inside push}
  RV -- fail --> STOP[Refuse + alert]
  RV -- pass --> EXT[Hevy / Intervals.icu / Garmin]
```

## Year timeline (as generated)
```mermaid
gantt
  dateFormat YYYY-MM-DD
  axisFormat %b
  section Testing
  Baseline week           :b0, 2026-11-16, 7d
  section Blocks
  Block 1 Strength to Open     :b1, 2026-11-23, 2027-03-14
  Block 2 Hypertrophy + run ramp :b2, 2027-03-15, 2027-06-27
  Block 3 Marathon + Hyrox     :b3, 2027-06-28, 2027-09-26
  Block 4 Taper race reset     :b4, 2027-09-27, 2027-10-31
  section Events
  CrossFit Open (reported) :milestone, 2027-02-18, 0d
  Marathon (placeholder)  :milestone, 2027-10-17, 0d
```
Block 1 ends one week after the last Open workout (`season.yaml` B1 `end_after_event.weeks_after: 1`), not two; see DECISIONS.md.

## Code map

One repo, three clearly separated concerns: **code** (`src/coach/`, `.claude/skills/`), **integrations**
(`src/coach/integrations/`), and **the athlete** (`athlete/config/` settings + `athlete/data/` records, the would-be
database). Data model and collections: `docs/DATA_MODEL.md`.

```
src/coach/
  models/        schemas (Pydantic, extra="forbid"): plans, metrics, journal, records, profile, season/training config
  store/         the only reader/writer of athlete/data (collection registry + file backend)
  config.py      loads + cross-checks athlete/config
  integrations/  base ABCs, normalize (raw -> models), mock, live, sync (in), push (out)
  engine/        calculations (readiness, loads, paces, weather, nutrition, macrocycle, deloads, running, testing,
                 movement, gear, parsing, goals) + validator; pure functions, no I/O
  coaching/      daily (coordinator), context, fill (loads/paces), records (submit pipeline), proposals, notify,
                 skills/ (deterministic stand-in per skill; templates.py builds sessions from training.yaml)
  sim/, demo/    simulated athlete + demo athlete config/fixtures for tests and `coach simulate`
  cli.py         `python -m coach ...`
```

| Module | Role |
|---|---|
| `coach/models/` | Row schemas for every collection; Claude-written JSON must parse into them |
| `coach/store/` | `Store`: typed access by collection (`get/put/query/keys/report`), metrics series, rendered views |
| `coach/integrations/sync.py` | Incremental, idempotent sync; merges Whoop + Hevy + Intervals into one session record |
| `coach/integrations/push.py` | Hevy routines (incl. bike/row/ski/stairs run-block segments as timed exercises, decision 111) + Intervals events (run segments); always re-validates; dry-run unless `push.enabled`; `--routine` keeps one standing Hevy routine per item set (decision 100) |
| `coach/engine/validator.py` | Every guardrail, with stable rule codes |
| `coach/engine/goals.py` | Long-term goal feasibility (age-graded standard, Riegel threshold <-> marathon, trend projection) |
| `coach/coaching/fill.py` | Fills loads (current e1RM -> rounded implement, + warm-up sets sized to the session, decision 96) and paces/HR (zones: LTHR or heart rate reserve, decision 99) into plans |
| `coach/coaching/records.py` | The one submit path for records Claude writes: fill -> validate -> save -> summary/proposal (`coach record add --file`) |
| `coach/coaching/proposals.py` | Proposals (targets are `collection/key` refs), approve/reject, config lock + changelog |
| `coach/coaching/skills/` | Deterministic stand-in for each skill (used after 3 failed validations and in simulation) |
| `coach/coaching/daily.py` | The coach-daily flow in deterministic mode (`coach daily --fallback`, simulation) |
| `coach/sim/` | Simulated athlete, 120-day replay, per-skill scenarios |

### Where the season and sessions come from
`athlete/config/season.yaml` blocks are laid out by `engine/macrocycle.py` (forward from the season start, backward
from the race-anchored last block, one `fill` block in between). `coaching/skills/plan_block.py` turns a block spec
into an outline; `coaching/skills/plan_week.py` picks the week template for the week type (then applies the
athlete's `availability`), and `coaching/skills/templates.py` builds each session from its template (fixed items
resolve to the current rung; generators size runs, pick metcons and skill drills).

### Data sources
- **Whoop (direct API via a token broker)**: recovery, HRV, RHR, sleep, day strain, and HR/strain for *every*
  session (it's worn 24/7; the Garmin only on runs). With `default_zones.hr_model: hrr` its max HR (body
  measurement) and resting-HR baseline also set the HR zones (decision 99).
- **Intervals.icu**: run detail from the Garmin (pace, Running Dynamics), training load, shoe mileage, custom
  check-in fields, and the route for planned run workouts onto the watch.
- **Hevy**: lifting sets and routines. **Scale** (Apple Health -> HealthFit -> Intervals.icu wellness): weight and body fat. **Open-Meteo**: weather.
