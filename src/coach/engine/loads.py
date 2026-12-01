"""Training loads: e1RM, target loads from RIR, rounding to available implements, progression."""

import datetime as dt
import math
import statistics
from dataclasses import dataclass

from coach.engine.units import kg_to_lb, lb_to_kg
from coach.models import Exercise, SessionRecord


def e1rm(weight_kg: float, reps: int, rir: float = 0.0) -> float:
    """Epley with reps-in-reserve: a 5 @ 2 RIR counts as a 7-rep effort."""
    effective = reps + max(0.0, rir)
    if effective <= 1:
        return weight_kg
    return weight_kg * (1 + effective / 30.0)


def load_for(e1rm_kg: float, reps: int, rir: float) -> float:
    """Inverse Epley: load that leaves `rir` in the tank for `reps`."""
    return e1rm_kg / (1 + (reps + rir) / 30.0)


# (planned_session_id, exercise_id) -> the RIR that session prescribed for the exercise (0 for a test's max sets).
PlannedRIR = dict[tuple[str, str], float]
# (planned_session_id, exercise_id) -> the reps that session prescribed per set (test blocks excluded).
PlannedReps = dict[tuple[str, str], int]


def missed_reps(s: SessionRecord, st, planned_reps: PlannedReps | None) -> bool:
    """True when a work set fell short of the reps its planned session prescribed (DECISIONS 108)."""
    if not planned_reps or not s.planned_session_id:
        return False
    target = planned_reps.get((s.planned_session_id, st.exercise_id))
    return bool(target and st.reps is not None and st.reps < target)


def set_rir(
    s: SessionRecord, st, planned: PlannedRIR | None, planned_reps: PlannedReps | None = None
) -> float | None:
    """A set's RIR: as logged, else 0 when it missed the prescribed reps (a set stopped short had nothing left:
    DECISIONS 108), else what its planned session prescribed (an athlete who did the prescribed work without
    logging RIR did it at about that effort), else None (unknown). DECISIONS 107."""
    if st.rir is not None:
        return st.rir
    if missed_reps(s, st, planned_reps):
        return 0.0
    if planned and s.planned_session_id:
        return planned.get((s.planned_session_id, st.exercise_id))
    return None


@dataclass
class Rounded:
    load_kg: float | None
    load_lb: float | None
    note: str


BAR_IMPLEMENTS = {"barbell", "trap_bar", "open_trap_bar", "safety_squat_bar", "smith_machine", "landmine"}
WARMUP_STEP_LB_PER_SIDE = 5.0  # warm-ups in whole-plate jumps: no fractional plates before the work sets


def round_load(
    target_kg: float, implement: str, loading: dict, down: bool = False, step_lb_per_side: float | None = None
) -> Rounded:
    """Round to what the gym actually has (lb plates, 1.25 lb fractional per side, DB 5 lb steps, KB sizes).
    `down`: bar loads round down, never above the RIR target (DECISIONS 107). `step_lb_per_side` overrides the
    smallest plate step (warm-ups use whole plates)."""
    lb = kg_to_lb(target_kg)
    if implement in BAR_IMPLEMENTS:
        spec = loading.get(implement, loading["barbell"])
        bar = float(spec["bar_lb"])
        step = 2 * float(step_lb_per_side or spec["smallest_step_lb_per_side"])
        plates = max(0.0, lb - bar)
        n = math.floor(plates / step + 1e-9) if down else round(plates / step)
        rounded = bar + n * step
        note = f"{rounded:g} lb" + (" on the sleeve" if implement == "landmine" else "")
        return Rounded(round(lb_to_kg(rounded), 1), rounded, note)
    if implement == "dumbbell":
        spec = loading["dumbbells_lb"]
        r = min(spec["max"], max(spec["min"], round(lb / spec["step"]) * spec["step"]))
        note = f"{r:g} lb DBs" + (" (rack max)" if lb > spec["max"] + spec["step"] / 2 else "")
        return Rounded(round(lb_to_kg(r), 1), float(r), note)
    if implement == "kettlebell":
        sizes = sorted(loading["kettlebells_lb"])
        if lb > sizes[-1] + 5:
            return Rounded(None, None, f"needs > {sizes[-1]} lb: swap to dumbbells")
        r = min(sizes, key=lambda s: abs(s - lb))
        return Rounded(round(lb_to_kg(r), 1), float(r), f"{r} lb KB")
    return Rounded(None, None, "by RIR (start from last used weight in Hevy)")


def cap_load(cap_kg: float, implement: str, loading: dict) -> Rounded:
    """The heaviest real load at or below `cap_kg` (a readiness or bar-speed cap never rounds up, whatever the
    implement). With no real load under the cap, or an implement with no size table, the cap itself, in kg and lb."""
    lb = kg_to_lb(cap_kg)
    exact = Rounded(round(cap_kg, 1), round(lb, 1), f"{round(lb, 1):g} lb (capped)")
    if implement in BAR_IMPLEMENTS:
        r = round_load(cap_kg, implement, loading, down=True)
        return r if r.load_lb is not None and r.load_lb <= lb + 1e-6 else exact  # a cap below the empty bar
    if implement == "dumbbell":
        spec = loading["dumbbells_lb"]
        r = math.floor(lb / spec["step"] + 1e-9) * spec["step"]
        if r < spec["min"]:
            return exact
        r = min(r, spec["max"])
        return Rounded(round(lb_to_kg(r), 1), float(r), f"{r:g} lb DBs")
    if implement == "kettlebell":
        under = [x for x in sorted(loading["kettlebells_lb"]) if x <= lb + 1e-9]
        if not under:
            return exact
        return Rounded(round(lb_to_kg(under[-1]), 1), float(under[-1]), f"{under[-1]} lb KB")
    return exact


def kb_for_effort(level: str, loading: dict) -> Rounded:
    sizes = sorted(loading["kettlebells_lb"])
    idx = {"light": 0, "moderate": 1, "heavy": 2, "max": len(sizes) - 1}.get(level, 1)
    lb = sizes[min(idx, len(sizes) - 1)]
    return Rounded(round(lb_to_kg(lb), 1), float(lb), f"{lb} lb KB")


def best_recent_e1rm(
    history: list[SessionRecord],
    exercise_id: str,
    today: dt.date,
    weeks: int = 6,
    planned: PlannedRIR | None = None,
    planned_reps: PlannedReps | None = None,
) -> float | None:
    since = today - dt.timedelta(weeks=weeks)
    best = None
    for s in history:
        if not (since <= s.date < today):
            continue
        for st in s.sets:
            if st.exercise_id != exercise_id or st.set_type == "warmup" or not st.weight_kg or not st.reps:
                continue
            v = e1rm(st.weight_kg, st.reps, set_rir(s, st, planned, planned_reps) or 0.0)
            best = v if best is None else max(best, v)
    return best


def current_e1rm(
    history: list[SessionRecord],
    exercise_id: str,
    today: dt.date,
    recent_days: int = 21,
    layoff_factor: float = 0.95,
    planned: PlannedRIR | None = None,
    planned_reps: PlannedReps | None = None,
) -> tuple[float | None, str]:
    """What the athlete can do now, not their best ever: the top set of the most recent exposure within
    `recent_days`; after a longer gap, the best of the last 8 weeks reduced by `layoff_factor` (detraining).
    When that exposure missed prescribed reps on any set, the average over its work sets instead (missed sets at
    0 RIR): the top set was the freshest, and the load has to fit every set of the scheme (DECISIONS 108)."""
    sessions = sorted((s for s in history if s.date < today), key=lambda s: s.date, reverse=True)
    for s in sessions:
        work = [
            st
            for st in s.sets
            if st.exercise_id == exercise_id and st.set_type != "warmup" and st.weight_kg and st.reps
        ]
        if not work:
            continue
        per_set = [e1rm(st.weight_kg, st.reps, set_rir(s, st, planned, planned_reps) or 0.0) for st in work]  # type: ignore[arg-type]
        missed = any(missed_reps(s, st, planned_reps) for st in work)
        value = statistics.fmean(per_set) if missed else max(per_set)
        if (today - s.date).days <= recent_days:
            how = "average of work sets (reps missed)" if missed else "top set"
            return value, f"latest exposure {s.date}, {how}"
        break
    best = best_recent_e1rm(history, exercise_id, today, weeks=8, planned=planned, planned_reps=planned_reps)
    if best is None:
        return None, "no history"
    return best * layoff_factor, f"best of 8 weeks x {layoff_factor:g} (no exposure in {recent_days} days)"


# Warm-up sets by tier: (fraction of the working weight, reps). "full" is the primary-lift ramp; "build" is for the
# first loaded compound of a muscle group; "feeler" is one lighter set for isolation work or muscles already warm.
WARMUP_STEPS: dict[str, tuple[tuple[float, int], ...]] = {
    "full": ((0.5, 5), (0.7, 3), (0.85, 1)),
    "build": ((0.5, 5), (0.75, 3)),
    "feeler": ((0.6, 5),),
}
STACK_IMPLEMENTS = {"machine", "cable"}  # pin-loaded stacks: warm-ups rounded to 5 lb


def round_warmup(target_kg: float, implement: str, loading: dict) -> tuple[float | None, float | None]:
    """A warm-up load in real increments (machine/cable stacks in 5 lb steps; everything else as round_load)."""
    if implement in STACK_IMPLEMENTS:
        lb = round(kg_to_lb(target_kg) / 5) * 5
        return (round(lb_to_kg(lb), 1), float(lb)) if lb >= 5 else (None, None)
    r = round_load(target_kg, implement, loading, step_lb_per_side=WARMUP_STEP_LB_PER_SIDE)
    return r.load_kg, r.load_lb


def ramp_sets(
    work_kg: float, implement: str, loading: dict, reps: int, tier: str = "full"
) -> list[tuple[int, float, float | None]]:
    """Warm-up ramp to a working weight: (reps, load_kg, load_lb). Empty for light loads or unloadable implements."""
    out: list[tuple[int, float, float | None]] = []
    for pct, r in WARMUP_STEPS[tier]:
        kg, lb = round_warmup(work_kg * pct, implement, loading)
        if kg is None or kg >= work_kg:
            continue
        if out and kg <= out[-1][1]:
            continue
        out.append((min(r, reps), kg, lb))
    return out


def bodyweight_warmup_reps(reps: int | None) -> int:
    """One easy set before bodyweight strength work: about a third of the target (2 before a max-reps set)."""
    return 2 if reps is None else max(1, min(3, round(reps / 3)))


def logged_lb(load_kg: float) -> float:
    """A logged weight back in the pounds it was entered in (Hevy stores kg; the athlete logs lb), to the nearest
    0.5 lb so a microplate load such as 202.5 lb survives while float noise (145.06) does not."""
    return round(kg_to_lb(load_kg) * 2) / 2


def last_used(history: list[SessionRecord], exercise_id: str, today: dt.date) -> float | None:
    for s in sorted(history, key=lambda r: r.date, reverse=True):
        if s.date >= today:
            continue
        work = [
            st for st in s.sets if st.exercise_id == exercise_id and st.set_type != "warmup" and st.weight_kg
        ]
        if work:
            return max(st.weight_kg for st in work)  # type: ignore[type-var]
    return None


@dataclass
class ProgressionDecision:
    factor: float
    reason: str


def progression(
    history: list[SessionRecord],
    exercise_id: str,
    target_reps: int,
    target_rir: float,
    today: dt.date,
    planned: PlannedRIR | None = None,
    planned_reps: PlannedReps | None = None,
) -> ProgressionDecision:
    """Add load when all target reps were hit at >= target RIR last time; hold/reduce after two misses.
    A set logged without RPE/RIR takes the RIR its session prescribed (`planned`; 0 for a test's max sets, so a
    test is never also counted as a hit: DECISIONS 107); with no plan link it is judged on reps alone."""

    def work(s: SessionRecord) -> list:
        return [st for st in s.sets if st.exercise_id == exercise_id and st.set_type != "warmup"]

    sessions = sorted((s for s in history if s.date < today and work(s)), key=lambda s: s.date)
    if not sessions:
        return ProgressionDecision(1.0, "no history: load from e1RM")

    def hit(s: SessionRecord) -> bool:
        def ok(st) -> bool:
            r = set_rir(s, st, planned, planned_reps)
            return (st.reps or 0) >= target_reps and (r is None or r >= target_rir - 0.5)

        return all(ok(st) for st in work(s))

    last = sessions[-1]
    if hit(last):
        return ProgressionDecision(1.025, "all reps hit at target RIR last time: +2.5%")
    if len(sessions) >= 2 and not hit(sessions[-2]):
        return ProgressionDecision(0.95, "missed targets two sessions running: -5%")
    return ProgressionDecision(1.0, "missed targets once: hold")


def apply_eccentric_rule(load_kg: float) -> float:
    """Pain rule after a next-morning stiffness rise: -15% load, 3 s eccentric for 2 weeks."""
    return load_kg * 0.85


def implement_for(ex: Exercise) -> str:
    return ex.implement
