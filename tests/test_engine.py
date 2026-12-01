import datetime as dt
import math

import pytest

from coach.config import load_config
from coach.engine import deloads, loads, nutrition, paces, readiness, running, weather
from coach.engine import gear as G
from coach.models import Checkin, DailyMetrics, Gear

TH = load_config().profile.thresholds


def _metrics(today, rec_today, rec_y=72, hrv_drop=0.0, drop_days=0, rhr_add=0.0):
    out = []
    for i in range(70, -1, -1):
        d = today - dt.timedelta(days=i)
        ln = math.log(62) + (0.03 if i % 2 else -0.03) - (hrv_drop if i < drop_days else 0)
        rec = rec_today if i == 0 else rec_y if i == 1 else 72
        out.append(
            DailyMetrics(
                date=d, recovery_score=rec, hrv_rmssd_ms=math.exp(ln), rhr_bpm=50 + (rhr_add if i < 7 else 0)
            )
        )
    return out


D = dt.date(2027, 1, 10)


@pytest.mark.parametrize(
    "kw, checkins, expect",
    [
        (dict(rec_today=80), [], "green"),
        (dict(rec_today=50), [], "green"),  # 34-66 with HRV trend in band
        (dict(rec_today=50, hrv_drop=0.15, drop_days=1), [], "yellow"),  # 34-66 with HRV below band
        (dict(rec_today=30), [], "yellow"),  # single low day
        (dict(rec_today=80, rhr_add=4), [], "yellow"),
        (dict(rec_today=30, rec_y=25), [], "red"),  # two days <= 33
        (dict(rec_today=80, hrv_drop=0.2, drop_days=3), [], "red"),  # HRV below band 3 days
        (dict(rec_today=80, rhr_add=6), [], "red"),
        (
            dict(rec_today=90),
            [Checkin(date=D, joints={"shoulders": 4})],
            "red",
        ),  # joint >= 4 beats a great recovery
        (
            dict(rec_today=90),
            [Checkin(date=D - dt.timedelta(days=1), joints={"back": 3}), Checkin(date=D, joints={"back": 3})],
            "red",
        ),
        (dict(rec_today=90), [Checkin(date=D, joints={"knees_achilles": 3})], "yellow"),
    ],
)
def test_readiness_states_and_precedence(kw, checkins, expect):
    r = readiness.compute_readiness(D, _metrics(D, **kw), checkins, TH)
    assert r.state == expect, r.reasons
    assert r.reasons


def test_missing_recovery_is_unknown():
    ms = [m for m in _metrics(D, 80) if m.date != D]
    r = readiness.compute_readiness(D, ms, [], TH)
    assert r.state == "unknown" and "whoop_recovery" in r.data_missing


def test_joint_flag_sets_and_clears():
    restricted = load_config().progressions.joint_flags
    cis = [
        Checkin(date=D - dt.timedelta(days=3), joints={"shoulders": 3}),
        Checkin(date=D - dt.timedelta(days=2), joints={"shoulders": 3}),
    ]
    flags = readiness.joint_flags(cis, D, restricted, TH)
    assert flags and flags[0].region == "shoulders" and "overhead" in flags[0].restricted_tags
    cis += [
        Checkin(date=D - dt.timedelta(days=1), joints={"shoulders": 2}),
        Checkin(date=D, joints={"shoulders": 2}),
    ]
    assert not readiness.joint_flags(cis, D, restricted, TH)


def test_sustained_red_from_prior_states():
    prior = {D - dt.timedelta(days=1): "red", D - dt.timedelta(days=2): "red"}
    r = readiness.compute_readiness(D, _metrics(D, 30, 25), [], TH, prior_states=prior)
    assert r.sustained_red


def test_rpe_to_rir():
    assert readiness.rpe_to_rir(8) == 2
    assert readiness.rpe_to_rir(10) == 0
    assert readiness.rpe_to_rir(None) is None


def test_load_rounding():
    L = load_config().equipment.loading
    r = loads.round_load(100.0, "barbell", L)  # 220.5 lb -> 220 lb (45 bar + 2.5 lb steps)
    assert r.load_lb == 220.0
    r = loads.round_load(30.0, "dumbbell", L)  # 66 lb -> 65
    assert r.load_lb == 65
    assert loads.round_load(60.0, "dumbbell", L).load_lb == 100  # rack max
    assert loads.round_load(23.0, "kettlebell", L).load_lb == 53
    assert loads.round_load(40.0, "kettlebell", L).load_kg is None  # > 70 lb: swap to DBs
    assert loads.round_load(50, "machine", L).load_kg is None


def test_e1rm_and_inverse():
    e = loads.e1rm(100, 5, 2)
    assert e == pytest.approx(100 * (1 + 7 / 30))
    assert loads.load_for(e, 5, 2) == pytest.approx(100)


def test_progression_rules():
    from coach.models import SessionRecord, SetRecord

    def sess(day, reps, rir):
        return SessionRecord(
            id=str(day),
            date=day,
            start=dt.datetime(day.year, day.month, day.day, 9),
            sport="strength",
            title="x",
            duration_min=60,
            sets=[
                SetRecord(
                    exercise_id="trap_bar_deadlift_high", exercise_name="x", weight_kg=150, reps=reps, rir=rir
                )
            ],
        )

    today = dt.date(2026, 12, 20)
    hit = [sess(today - dt.timedelta(days=7), 5, 2)]
    assert loads.progression(hit, "trap_bar_deadlift_high", 5, 2, today).factor > 1
    miss2 = [sess(today - dt.timedelta(days=14), 4, 0), sess(today - dt.timedelta(days=7), 4, 0)]
    assert loads.progression(miss2, "trap_bar_deadlift_high", 5, 2, today).factor < 1
    miss1 = [sess(today - dt.timedelta(days=14), 5, 2), sess(today - dt.timedelta(days=7), 4, 0)]
    assert loads.progression(miss1, "trap_bar_deadlift_high", 5, 2, today).factor == 1


def test_zones_from_lthr():
    z = paces.Zones(lthr=170, threshold_pace_s_per_mi=450)
    lo, hi = z.hr("Z2")
    assert hi <= 0.85 * 170 and lo >= 0.74 * 170
    t_fast, t_slow = z.pace("T")
    assert t_fast <= 450 <= t_slow
    assert z.pace("Z2")[0] > 450


def test_weather_tiers_ice_and_daylight():
    rules = load_config().profile.weather
    day = dt.date(2027, 7, 15)

    def hours(temp_c, dew_c, precip=0.0, d=day):
        return [
            {
                "time": dt.datetime(d.year, d.month, d.day, h),
                "temp_c": temp_c,
                "dew_point_c": dew_c,
                "precip_mm": precip,
            }
            for h in range(24)
        ]

    assert weather.weather_call(day, hours(20, 10), rules, 41.8, -72.9).tier == "normal"  # 68 + 50 = 118
    w = weather.weather_call(day, hours(28, 18), rules, 41.8, -72.9)  # 82 + 64 = 146
    assert w.tier == "slow" and w.pace_adjust_s_per_mi == (15, 30)
    assert weather.weather_call(day, hours(33, 24), rules, 41.8, -72.9).tier == "indoor"  # 91 + 75
    winter = dt.date(2027, 1, 20)
    ice = hours(-3, -6, 0.5, winter)
    assert weather.weather_call(winter, ice, rules, 41.8, -72.9).icy
    assert (
        weather.weather_call(winter, hours(5, 0, 0, winter), rules, 41.8, -72.9, start="18:30").tier
        == "indoor"
    )  # dark
    rise, sset = weather.sun_times(dt.date(2026, 12, 21), 41.82, -72.9)
    assert 7 <= rise.hour <= 7 and 16 <= sset.hour <= 16


def test_calorie_neutral_carbs():
    rules = load_config().profile.nutrition
    start = dt.date(2026, 11, 30)
    tiers = {
        start + dt.timedelta(days=i): t
        for i, t in enumerate(["high", "moderate", "moderate", "high", "moderate", "high", "low"])
    }
    days = nutrition.distribute_week(3000 * 7, 95, tiers, rules)
    assert abs(sum(d.kcal for d in days) - 21000) <= 7
    assert all(d.fat_g >= 100 for d in days)
    assert days[0].carbs_g > days[6].carbs_g
    tight = nutrition.distribute_week(2100 * 7, 95, tiers, rules)
    assert all(d.scaled for d in tight) and abs(sum(d.kcal for d in tight) - 14700) <= 7
    assert tight[0].carbs_g / tight[6].carbs_g == pytest.approx(5.5 / 3.0, rel=0.02)


def test_deload_placement_counts_back_from_transition():
    assert deloads.plan_deloads(16, {13, 14, 15}) == [4, 8, 12]
    d = deloads.plan_deloads(15)
    assert d == [3, 7, 11]
    types = ["deload" if i in d else "training" for i in range(1, 15)] + ["transition"]
    assert deloads.max_run_without_deload(types) <= 4


def test_reactive_deload_shifts_rest_of_block():
    new = deloads.pull_forward([4, 8, 12], 7, 16, {13, 14, 15})
    assert new == [4, 7, 11]
    types = ["deload" if i in new else "training" for i in range(1, 16)] + ["transition"]
    assert deloads.max_run_without_deload(types) <= 4


def test_return_to_running_ramp():
    rules = running.RampRules(start_miles=(10, 12))
    types = ["training"] * 3 + ["deload"] + ["training"] * 4
    t = running.ramp_targets(8, types, 10, 15, rules)
    assert t[0] == 10
    assert t[3] < t[2]  # deload
    normal = [m for m, wt in zip(t, types, strict=True) if wt == "training"]  # deloads don't reset the ramp
    for a, b in zip(normal, normal[1:], strict=False):
        assert b <= a * 1.10 + 0.05
    assert max(t) <= 15
    assert running.allowed_increase_cap([10, 10, 10], rules) == 11
    assert running.allowed_increase_cap([], rules) == 12
    assert running.allowed_increase_cap([4, 4, 4], rules) == 10  # ramp start is a floor


def test_long_run_fraction():
    assert running.long_run_fraction_ok(4.0, 11.0, TH)[0]  # low volume: 40%
    assert not running.long_run_fraction_ok(9.0, 25.0, TH)[0]  # 36% > 30%


def test_shoe_alerts():
    gear = [
        Gear(id="a", name="Cushioned trainer", distance_mi=262),
        Gear(id="b", name="Firm trainer", distance_mi=40),
    ]
    alerts = G.shoe_alerts(gear, 250)
    assert len(alerts) == 1 and "Cushioned" in alerts[0]
    assert G.shoe_for("hyrox", gear) == "Firm trainer"
    assert G.shoe_for("run_long", gear) == "Cushioned trainer"


def test_progression_judges_unlogged_rir_on_reps_and_skips_warmup_only_sessions():
    from coach.models import SessionRecord, SetRecord

    def sess(day, reps, rir, set_type="normal"):
        return SessionRecord(
            id=str(day),
            date=day,
            start=dt.datetime(day.year, day.month, day.day, 9),
            sport="strength",
            title="x",
            duration_min=60,
            sets=[
                SetRecord(
                    exercise_id="trap_bar_deadlift_high",
                    exercise_name="x",
                    weight_kg=150,
                    reps=reps,
                    rir=rir,
                    set_type=set_type,
                )
            ],
        )

    today = dt.date(2026, 12, 20)
    no_rpe = [sess(today - dt.timedelta(days=14), 5, None), sess(today - dt.timedelta(days=7), 5, None)]
    assert loads.progression(no_rpe, "trap_bar_deadlift_high", 5, 2, today).factor > 1
    warm_only_last = [
        sess(today - dt.timedelta(days=14), 5, 2),
        sess(today - dt.timedelta(days=7), 5, None, set_type="warmup"),
    ]
    assert loads.progression(warm_only_last, "trap_bar_deadlift_high", 5, 2, today).factor > 1


def test_bar_loads_round_down_and_warmups_use_whole_plates():
    from coach.engine.units import lb_to_kg

    L = load_config().equipment.loading
    # 229 lb target on a 45 lb bar (2.5 lb steps): nearest is 230, down gives 227.5 (never above the RIR target)
    assert loads.round_load(lb_to_kg(229), "barbell", L).load_lb == 230
    assert loads.round_load(lb_to_kg(229), "barbell", L, down=True).load_lb == 227.5
    assert loads.round_load(lb_to_kg(230), "barbell", L, down=True).load_lb == 230  # exact stays put
    # warm-up at 50% of 235 lb = 117.5 lb would need fractional plates: whole plates (5 lb a side) give 115
    _, lb = loads.round_warmup(lb_to_kg(117.5), "barbell", L)
    assert lb == 115
    for _, _, rlb in loads.ramp_sets(lb_to_kg(235), "barbell", L, 4):
        assert rlb is not None and (rlb - 45) % 10 == 0


def _tb_session(day, kg, reps, plan_id, rir=None):
    from coach.models import SessionRecord, SetRecord

    return SessionRecord(
        id=str(day),
        date=day,
        start=dt.datetime(day.year, day.month, day.day, 9),
        sport="strength",
        title="x",
        duration_min=60,
        planned_session_id=plan_id,
        sets=[
            SetRecord(
                exercise_id="trap_bar_deadlift_high", exercise_name="x", weight_kg=kg, reps=reps, rir=rir
            )
            for _ in range(4)
        ],
    )


def test_no_progression_bump_after_an_unlogged_test_set():
    ex = "trap_bar_deadlift_high"
    today = dt.date(2026, 11, 23)
    test = _tb_session(dt.date(2026, 11, 16), 106.6, 5, "2026-11-16-test")
    planned = {("2026-11-16-test", ex): 0.0}  # a test's max sets
    e1rm, _ = loads.current_e1rm([test], ex, today, planned=planned)
    assert e1rm == pytest.approx(loads.e1rm(106.6, 5))
    assert loads.progression([test], ex, 4, 2, today, planned=planned).factor == 1.0
    # without the plan link the old rule (reps alone) still applies
    assert loads.progression([test], ex, 4, 2, today).factor > 1


def test_unlogged_sets_at_the_prescribed_load_keep_progressing():
    """Several weeks of 4x4 @ 2 RIR done as prescribed with no RIR logged: the load rises, never drifts down."""
    ex = "trap_bar_deadlift_high"
    hist, planned = [], {}
    load = 100.0
    day = dt.date(2026, 11, 23)
    for _ in range(4):
        pid = f"{day}-lower"
        planned[(pid, ex)] = 2.0
        hist.append(_tb_session(day, load, 4, pid))
        day += dt.timedelta(days=7)
        est, _ = loads.current_e1rm(hist, ex, day, planned=planned)
        nxt = loads.load_for(est, 4, 2) * loads.progression(hist, ex, 4, 2, day, planned=planned).factor
        assert nxt > load
        load = nxt


def test_planned_rir_reads_the_plan_as_written():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import planned_rir

    day = dt.date(2026, 11, 16)
    item = lambda ex, rir=None: NS(exercise_id=ex, rir=rir)  # noqa: E731
    plan = NS(
        id="2026-11-16-test",
        blocks=[
            NS(
                kind="test", items=[item("trap_bar_deadlift_high", 2.0)]
            ),  # "RPE 8" work-up: still read as max
            NS(kind="strength", items=[item("bulgarian_split_squat", 2.0), item("calf_raise")]),
        ],
    )
    state = NS(day_record=lambda d: NS(planned_session=plan) if d == day else None)
    linked = _tb_session(day, 106.6, 5, "2026-11-16-test")
    other = _tb_session(day, 100.0, 5, "2026-11-16-other")  # plan id doesn't match the day record
    assert planned_rir(state, [linked, other]) == {
        ("2026-11-16-test", "trap_bar_deadlift_high"): 0.0,
        ("2026-11-16-test", "bulgarian_split_squat"): 2.0,
    }


def test_hevy_weights_are_exact_pound_conversions():
    from coach.integrations.push import hevy_kg

    assert round(hevy_kg(106.6, 235.0) / 0.45359237, 4) == 235.0
    assert round(hevy_kg(20.4, 45.0, pair=2) / 0.45359237, 4) == 90.0
    assert hevy_kg(50.0, None) == 50.0


def test_logged_lb_recovers_entered_pounds():
    from coach.engine.loads import logged_lb

    assert logged_lb(145 * 0.45359237) == 145.0
    assert logged_lb(65.8) == 145.0  # kg rounded to 0.1 still maps back to the entered pounds
    assert logged_lb(202.5 * 0.45359237) == 202.5  # microplate loads survive


def _sets_session(day, ex, kg, reps_list, plan_id):
    from coach.models import SessionRecord, SetRecord

    return SessionRecord(
        id=f"{day}-{ex}",
        date=day,
        start=dt.datetime(day.year, day.month, day.day, 9),
        sport="strength",
        title="x",
        duration_min=60,
        planned_session_id=plan_id,
        sets=[SetRecord(exercise_id=ex, exercise_name="x", weight_kg=kg, reps=r) for r in reps_list],
    )


def test_missed_reps_count_as_zero_rir():
    ex = "incline_db_press"
    s = _sets_session(dt.date(2026, 11, 24), ex, 24.9, [10, 7, 6], "p")
    rir, reps = {("p", ex): 2.0}, {("p", ex): 10}
    assert [loads.set_rir(s, st, rir, reps) for st in s.sets] == [2.0, 0.0, 0.0]
    # a logged RIR still wins, and without the reps map the old reading holds
    logged = s.sets[1].model_copy(update={"rir": 1.0})
    assert loads.set_rir(s, logged, rir, reps) == 1.0
    assert loads.set_rir(s, s.sets[1], rir) == 2.0


def test_missed_reps_average_the_work_sets():
    """2026-11-24: incline DB press 3x10 @ 2 RIR at 55 lb went 10, 7, 6. The next load fits every set, not the
    fresh first one."""
    ex = "incline_db_press"
    today = dt.date(2026, 11, 30)
    s = _sets_session(dt.date(2026, 11, 24), ex, 24.9, [10, 7, 6], "p")
    rir, reps = {("p", ex): 2.0}, {("p", ex): 10}
    est, why = loads.current_e1rm([s], ex, today, planned=rir, planned_reps=reps)
    expected = (loads.e1rm(24.9, 10, 2) + loads.e1rm(24.9, 7, 0) + loads.e1rm(24.9, 6, 0)) / 3
    assert est == pytest.approx(expected)
    assert "reps missed" in why
    top, _ = loads.current_e1rm([s], ex, today, planned=rir)
    assert est < top
    assert loads.load_for(est, 10, 2) < 24.9  # below the load that missed
    assert loads.progression([s], ex, 10, 2, today, planned=rir, planned_reps=reps).factor == 1.0


def test_all_reps_hit_keeps_the_top_set():
    ex = "chest_supported_db_row"
    s = _sets_session(dt.date(2026, 11, 24), ex, 11.3, [10, 10, 10], "p")
    rir, reps = {("p", ex): 2.0}, {("p", ex): 10}
    est, why = loads.current_e1rm([s], ex, dt.date(2026, 11, 30), planned=rir, planned_reps=reps)
    assert est == pytest.approx(loads.e1rm(11.3, 10, 2))
    assert "top set" in why


def test_planned_reps_skip_test_blocks():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import planned_reps

    day = dt.date(2026, 11, 24)
    item = lambda ex, reps=None: NS(exercise_id=ex, reps=reps, rir=2.0)  # noqa: E731
    plan = NS(
        id="p",
        blocks=[
            NS(kind="test", items=[item("db_bench_press_neutral", 5)]),
            NS(kind="hypertrophy", items=[item("incline_db_press", 10), item("plank")]),
        ],
    )
    state = NS(day_record=lambda d: NS(planned_session=plan) if d == day else None)
    s = _sets_session(day, "incline_db_press", 24.9, [10], "p")
    assert planned_reps(state, [s]) == {("p", "incline_db_press"): 10}


def test_load_changes_lists_recalculated_loads():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import load_changes

    def sess(lb_bench, lb_row=None):
        items = [NS(exercise_id="db_bench_press_neutral", load_kg=lb_bench / 2.2046, load_lb=lb_bench)]
        if lb_row is not None:
            items.append(NS(exercise_id="chest_supported_db_row", load_kg=lb_row / 2.2046, load_lb=lb_row))
        return NS(blocks=[NS(items=items, metcon=None)])

    lib = NS(
        get=lambda ex_id: NS(name="Neutral-grip DB bench press") if ex_id.startswith("db_bench") else None
    )
    out = load_changes(sess(80.0, 60.0), sess(75.0, 60.0), lib)
    assert [c.what for c in out] == ["Neutral-grip DB bench press: 80 -> 75 lb"]
    assert load_changes(sess(80.0), sess(80.0, 25.0), lib) == []  # new exercise: not a recalculation
    assert load_changes(None, sess(75.0), lib) == []


def test_planned_reps_skip_exercises_with_mixed_rep_targets():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import planned_reps

    day = dt.date(2026, 11, 24)
    item = lambda ex, reps: NS(exercise_id=ex, reps=reps, rir=2.0)  # noqa: E731
    plan = NS(id="p", blocks=[NS(kind="strength", items=[item("back_squat", 5), item("back_squat", 8)])])
    state = NS(day_record=lambda d: NS(planned_session=plan) if d == day else None)
    s = _sets_session(day, "back_squat", 100.0, [5, 8, 8], "p")
    assert planned_reps(state, [s]) == {}  # top set + back-offs: no single target, never a miss


def test_load_changes_kg_fallback_metcons_and_listed():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import load_changes
    from coach.models import Change

    lib = NS(get=lambda ex_id: NS(name=ex_id.replace("_", " ").title()))

    def sess(kg, metcon_kg=None):
        items = [NS(exercise_id="sled_push", load_kg=kg, load_lb=None)]
        metcon = None
        if metcon_kg is not None:
            metcon = NS(movements=[NS(exercise_id="wall_ball", load_kg=metcon_kg, load_lb=None)])
        return NS(blocks=[NS(items=items, metcon=metcon)])

    out = load_changes(sess(100.0, 9.0), sess(90.0, 6.0), lib)
    assert [c.what for c in out] == ["Sled Push: 100 -> 90 kg", "Wall Ball: 9 -> 6 kg"]
    listed = [Change(what="sled push swapped for a lighter variation", why="coach")]
    assert [c.what for c in load_changes(sess(100.0, 9.0), sess(90.0, 6.0), lib, listed)] == [
        "Wall Ball: 9 -> 6 kg"
    ]


def test_cap_load_never_rounds_up():
    cfg = load_config()
    loading = cfg.equipment.loading
    lb = 2.2046
    for implement, cap_lb in [
        ("dumbbell", 77.0),
        ("dumbbell", 79.9),
        ("kettlebell", 60.0),
        ("barbell", 186.0),
    ]:
        r = loads.cap_load(cap_lb / lb, implement, loading)
        assert r.load_lb is not None and r.load_lb <= cap_lb + 1e-6
        assert r.load_kg == pytest.approx(r.load_lb / lb, abs=0.1)
    assert loads.cap_load(77.0 / lb, "dumbbell", loading).load_lb == 75.0
    # nothing real under the cap (below the lightest DB / the empty bar), or no size table: the cap itself, kg + lb
    for implement in ("dumbbell", "barbell", "machine"):
        r = loads.cap_load(1.0, implement, loading)
        assert r.load_kg == 1.0 and r.load_lb == pytest.approx(2.2)


def test_load_changes_listed_matches_whole_words():
    from types import SimpleNamespace as NS

    from coach.coaching.fill import load_changes
    from coach.models import Change

    lib = NS(get=lambda ex_id: NS(name="Row"))

    def sess(lb):
        return NS(blocks=[NS(items=[NS(exercise_id="row", load_kg=lb / 2.2046, load_lb=lb)], metcon=None)])

    rower = [Change(what="rower intervals swapped for bike", why="coach")]
    assert len(load_changes(sess(60.0), sess(50.0), lib, rower)) == 1  # "rower" doesn't name "Row"
    own = [Change(what="row: lighter today", why="coach")]
    assert load_changes(sess(60.0), sess(50.0), lib, own) == []
