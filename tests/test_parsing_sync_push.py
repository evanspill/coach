import datetime as dt
import hashlib

import pytest

from coach.engine.parsing import classify_illness, detect_red_flags, parse_checkin_tag, parse_metcon_result
from coach.integrations.mock import MockWorld, mock_sources
from coach.integrations.sync import merge_sessions, sync
from coach.models import SessionRecord
from coach.store import Store


def test_checkin_from_hevy_notes():
    assert parse_checkin_tag("back 2 shoulder 3") == {"joints": {"back": 2, "shoulders": 3}}
    t = parse_checkin_tag("Felt ok. back:1 knee 2 rpe 7.5 enjoy 4 bar speed 0.62")
    assert (
        t["joints"]["back"] == 1
        and t["joints"]["knees_achilles"] == 2
        and t["session_rpe"] == 7.5
        and t["enjoyment"] == 4
        and t["bar_speed_mps"] == 0.62
    )
    assert parse_checkin_tag("") == {}
    assert parse_checkin_tag("Shoulder hurt during pressing, about 3/10")["session_pain"] == {"press": 3.0}


def test_metcon_result_parsing():
    r = parse_metcon_result(
        "Finished the Hyrox sim: 4 rounds in 26:40, sled heavy on round 3, wall balls unbroken, RPE 8.5"
    )
    assert r["kind"] == "hyrox_sim" and r["time_s"] == 1600 and r["rounds"] == 4 and r["rpe"] == 8.5
    assert {"movement": "sled", "note": "heavy", "round": 3} in r["movement_notes"]
    r2 = parse_metcon_result("amrap 12: 6 rounds + 4 reps rpe 9")
    assert r2["rounds"] == 6 and r2["extra_reps"] == 4 and r2["score_type"] == "rounds_reps"
    assert parse_metcon_result("metcon felt rough")["missing"][0] == "score"


def test_red_flags_and_neck_check():
    assert detect_red_flags("had chest pain on the run") == ["chest pain"]
    assert "possible rhabdomyolysis" in detect_red_flags("dark urine after yesterday's session")
    assert detect_red_flags("legs sore after squats") == []
    assert classify_illness("fever and chest congestion") == "below_neck"
    assert classify_illness("runny nose and a sore throat") == "above_neck"


def test_sync_is_idempotent(home):
    st = Store(home / "athlete" / "data")
    world = MockWorld.load()
    d = dt.date(2026, 11, 20)
    import os

    os.environ["COACH_TODAY"] = d.isoformat()
    sync(mock_sources(world), st, d)

    def digest():
        return hashlib.md5(
            b"".join(p.read_bytes() for p in sorted((home / "athlete" / "data" / "metrics").glob("*.jsonl")))
        ).hexdigest()

    a = digest()
    r = sync(mock_sources(world), st, d)
    assert r["changed_files"] == 0 and digest() == a
    assert st.daily_metrics()[-1].date == d


def test_merge_sessions_no_double_count():
    t = dt.datetime(2026, 12, 1, 9, 35)
    whoop = SessionRecord(
        id="w",
        date=t.date(),
        start=t + dt.timedelta(minutes=4),
        sport="run",
        title="Running",
        duration_min=40,
        avg_hr=150,
        strain=12,
        sources=["whoop"],
    )
    iv = SessionRecord(
        id="i",
        date=t.date(),
        start=t,
        sport="run",
        title="Run",
        duration_min=39,
        distance_mi=4.0,
        avg_hr=148,
        sources=["intervals"],
    )
    lift_w = SessionRecord(
        id="w2",
        date=t.date(),
        start=t + dt.timedelta(hours=3),
        sport="strength",
        title="Weightlifting",
        duration_min=60,
        avg_hr=115,
        sources=["whoop"],
    )
    out = merge_sessions([whoop, lift_w], [iv], 170)
    runs = [s for s in out if s.sport == "run"]
    assert len(runs) == 1 and runs[0].avg_hr == 150 and runs[0].distance_mi == 4.0 and runs[0].strain == 12
    assert len(out) == 2  # unmatched Whoop session kept on its own


def test_push_refuses_invalid_plans(b1):
    from coach.integrations.push import PushRefused, push_day, push_week

    ctx, plan, _ = b1
    good = plan.model_copy(deep=True)
    good.approval = "approved"
    res = push_week(good, ctx, None, dry_run=True)
    assert res["dry_run"] and res["hevy"] and res["intervals"]
    bad = good.model_copy(deep=True)
    bad.sessions[0].blocks[2].items[0].exercise_id = "conventional_deadlift"
    with pytest.raises(PushRefused):
        push_week(bad, ctx, None, dry_run=True)
    with pytest.raises(PushRefused):
        push_day(bad.sessions[0], ctx, None, bad, dry_run=True)


def test_hevy_and_intervals_payloads(b1):
    from coach.integrations.push import hevy_routine, intervals_event

    ctx, plan, _ = b1
    r = hevy_routine(plan.sessions[1], ctx)
    assert any(e["notes"].startswith("METCON") and "Stimulus" in e["notes"] for e in r["exercises"])
    run = next(s for s in plan.sessions if s.type == "run_long")
    ev = intervals_event(run, ctx)
    assert (
        ev["category"] == "WORKOUT"
        and "/mi Pace" in ev["description"]
        and ev["external_id"].startswith("coach-")
    )


def test_machine_segments_go_to_hevy_as_timed_exercises(b1):
    """A Z2 bike after the lifting is a run-block segment: Intervals.icu takes only runs, so Hevy must carry it."""
    from coach.integrations.push import RUN_TYPES, hevy_routine, intervals_event
    from coach.models.plans import RunSegment, SessionBlock

    ctx, plan, _ = b1
    lift = next(s for s in plan.sessions if s.location == "gym" and s.type not in RUN_TYPES)
    s = lift.model_copy(deep=True)
    s.blocks.append(
        SessionBlock(
            kind="run",
            title="Erg top-up",
            notes="conversational effort",
            run=[
                RunSegment(label="Z2 bike", zone="Z2", duration_min=25, modality="bike", hr_bpm=(137, 152)),
                RunSegment(label="Row", zone="Z3", duration_min=4, reps=3, recovery_min=2, modality="row"),
                RunSegment(label="Cool walk", zone="Z1", duration_min=5, modality="walk"),
                RunSegment(label="Ski", zone="Z2", distance_mi=1, modality="ski"),
            ],
        )
    )
    before = len(hevy_routine(lift, ctx)["exercises"])
    r = hevy_routine(s, ctx)
    bike, row, ski = r["exercises"][before:]  # the walk has no machine: left out
    assert (
        ski["sets"] == [{"type": "normal"}] and "1 mi" in ski["notes"]
    )  # timed exercise: distance in the note
    assert bike["sets"] == [{"type": "normal", "duration_seconds": 1500}]
    assert "Z2 by HR 137-152 bpm" in bike["notes"] and "25:00" in bike["notes"]
    assert "conversational effort" in bike["notes"]
    assert len(row["sets"]) == 3 and row["rest_seconds"] == 120 and "3 x 4:00" in row["notes"]
    assert intervals_event(s, ctx) is None  # still no run segment: nothing for Intervals


def test_a_z2_bike_day_reaches_hevy_through_the_push(b1):
    """Bike days are typed run_easy: the run-type filter must not keep them out of Hevy (review of decision 111)."""
    from coach.integrations.push import _push_sessions
    from coach.models import Session
    from coach.models.plans import RunSegment, SessionBlock

    ctx, plan, _ = b1
    bike = Session(
        id="2026-12-05-z2-bike",
        date=dt.date(2026, 12, 5),
        type="run_easy",
        title="Zone 2 bike",
        intent="Zero-impact aerobic",
        location="gym",
        expected_minutes=45,
        blocks=[
            SessionBlock(
                kind="run", run=[RunSegment(label="BikeErg Z2", zone="Z2", duration_min=45, modality="bike")]
            )
        ],
    )
    run = bike.model_copy(
        update={
            "id": "2026-12-06-run",
            "blocks": [SessionBlock(kind="run", run=[RunSegment(label="Easy", zone="Z2", duration_min=30)])],
        }
    )
    long_run = run.model_copy(
        update={
            "id": "2026-12-06-long",
            "type": "run_long",
            "location": "outdoor",
            "blocks": [
                SessionBlock(
                    kind="run",
                    run=[
                        RunSegment(label="Long", zone="Z2", duration_min=60),
                        RunSegment(label="Z2 bike", zone="Z2", duration_min=20, modality="bike"),
                    ],
                )
            ],
        }
    )
    out = _push_sessions([bike, run, long_run], ctx, None, dry_run=True)
    # a pure run still skips Hevy; an outdoor long run's bike extension reaches it
    assert [h["session"] for h in out["hevy"]] == ["2026-12-05-z2-bike", "2026-12-06-long"]
    assert out["hevy"][1]["exercises"] == 1
    assert [e["session"] for e in out["intervals"]] == ["coach-2026-12-06-run", "coach-2026-12-06-long"]


def test_one_machine_per_segment_modality():
    from coach.config import check_config_consistency, load_config

    cfg = load_config()
    assert cfg.library.machine_for("bike").id == "bike_erg" and cfg.library.machine_for("walk") is None
    cfg.library.exercises["echo_bike"].segment_modality = "bike"
    with pytest.raises(ValueError, match="one machine per modality"):
        check_config_consistency(cfg)


def test_every_cli_command_is_registered():
    from coach.cli import COMMANDS, build_parser

    sub = next(a for a in build_parser()._actions if a.dest == "cmd")
    assert set(COMMANDS) == set(sub.choices)


def test_live_requests_send_a_user_agent(monkeypatch):
    """Intervals.icu's Cloudflare front rejects urllib's default agent (error 1010), so every call names one."""
    from coach.integrations import live

    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"[]"

    def fake_urlopen(req, timeout):
        seen.update({k.lower(): v for k, v in req.header_items()})
        return Resp()

    monkeypatch.setattr(live.urllib.request, "urlopen", fake_urlopen)
    assert (
        live._request("GET", "https://intervals.icu/api/v1/athlete/0/gear", {"Authorization": "Basic x"})
        == []
    )
    assert seen["user-agent"] == live.USER_AGENT and not seen["user-agent"].startswith("Python-urllib")
    assert seen["authorization"] == "Basic x"


WHOOP_FIELDS = {"recovery_score", "hrv_rmssd_ms", "rhr_bpm", "sleep_hours", "sleep_performance", "day_strain"}


def test_whoop_data_is_never_committed(home):
    """Whoop numbers live only in the git-ignored cache; readers still see them merged in (DECISIONS 73)."""
    import json
    import os

    data = home / "athlete" / "data"
    st = Store(data)
    d = dt.date(2026, 11, 20)
    os.environ["COACH_TODAY"] = d.isoformat()
    sync(mock_sources(MockWorld.load()), st, d)

    committed = [
        json.loads(line) for p in (data / "metrics").glob("*.jsonl") for line in p.read_text().splitlines()
    ]
    assert committed
    for r in committed:
        assert not WHOOP_FIELDS & set(r["data"]), r
        assert "whoop" not in r["data"].get("sources", []), r
        if r["kind"] == "session" and r["data"].get("avg_hr"):
            assert r["data"]["sport"] in {"run", "row", "bike"}  # Garmin HR via Intervals, not Whoop
    assert (data / ".cache" / "whoop" / "metrics").is_dir()
    merged = st.daily_metrics(d - dt.timedelta(days=60), d)
    assert sum(m.recovery_score is not None for m in merged) >= 55
    assert any("whoop" in s.sources for s in st.sessions(d - dt.timedelta(days=30), d))
    assert any(m.weight_kg for m in merged)  # weigh-ins now come from Intervals wellness


def test_fresh_container_refetches_the_whoop_window(home):
    """Committed state survives, the cache doesn't: the next sync refetches 75 days so baselines are whole."""
    import os
    import shutil

    from coach.integrations.sync import WHOOP_WINDOW_DAYS

    data = home / "athlete" / "data"
    st = Store(data)
    d = dt.date(2026, 11, 20)
    os.environ["COACH_TODAY"] = d.isoformat()
    sync(mock_sources(MockWorld.load()), st, d)
    shutil.rmtree(data / ".cache")  # new container: git checkout without the cache
    assert not any(m.recovery_score for m in st.daily_metrics())
    nxt = d + dt.timedelta(days=1)
    os.environ["COACH_TODAY"] = nxt.isoformat()
    sync(mock_sources(MockWorld.load()), st, nxt)
    since, through = st.whoop_cache_coverage()
    assert since == nxt - dt.timedelta(days=WHOOP_WINDOW_DAYS) and through == nxt
    assert sum(m.recovery_score is not None for m in st.daily_metrics(since, nxt)) >= 60


def test_day_records_are_stored_without_whoop_numbers(home):
    from coach.models import DayRecord
    from coach.models.records import HrvTrend, Readiness

    st = Store(home / "athlete" / "data")
    d = dt.date(2026, 11, 20)
    r = Readiness(
        date=d,
        state="green",
        reasons=["recovery >= 67"],
        recovery_score=81,
        rhr_delta=-1.2,
        hrv=HrvTrend(mean7_ln=4.1),
    )
    rec = DayRecord(date=d, status="complete", generated_by="fallback", readiness=r)
    st.put("day_records", rec)
    assert rec.readiness.recovery_score == 81  # the caller's copy (used for today's call) is untouched
    back = st.day_record(d)
    assert back.readiness.state == "green" and back.readiness.reasons == ["recovery >= 67"]
    assert back.readiness.recovery_score is None and back.readiness.rhr_delta is None
    assert back.readiness.hrv.mean7_ln is None


def _offline_whoop_sources():
    import dataclasses

    from coach.integrations.base import WhoopSource

    class OfflineWhoop(WhoopSource):
        def daily(self, start, end):
            raise RuntimeError("broker down")

        def workouts(self, start, end):
            raise RuntimeError("broker down")

    return dataclasses.replace(mock_sources(MockWorld.load()), whoop=OfflineWhoop())


@pytest.mark.parametrize("setting", ["none", "intervals"])
def test_intervals_whoop_backup_fills_missing_days_without_committing(home, setting):
    """Direct Whoop down: with whoop_backup=intervals, Intervals.icu wellness HRV/RHR fill the cache (never git)."""
    import json
    import os

    from coach.config import load_config

    data = home / "athlete" / "data"
    st = Store(data)
    d = dt.date(2026, 11, 20)
    os.environ["COACH_TODAY"] = d.isoformat()
    cfg = load_config()
    cfg.settings.whoop_backup = setting
    r = sync(_offline_whoop_sources(), st, d, cfg)
    ms = st.daily_metrics(d - dt.timedelta(days=60), d)
    filled = [m for m in ms if m.hrv_rmssd_ms is not None]
    if setting == "none":
        assert not filled and "whoop_backup_days" not in r["counts"]
    else:
        assert len(filled) >= 55 and all("intervals_whoop" in m.sources for m in filled)
        assert r["counts"]["whoop_backup_days"] >= 55
    for p in (data / "metrics").glob("*.jsonl"):
        for line in p.read_text().splitlines():
            assert not WHOOP_FIELDS & set(json.loads(line)["data"])


def test_direct_whoop_wins_over_the_backup(home):
    import os

    from coach.config import load_config

    st = Store(home / "athlete" / "data")
    d = dt.date(2026, 11, 20)
    os.environ["COACH_TODAY"] = d.isoformat()
    cfg = load_config()
    cfg.settings.whoop_backup = "intervals"
    r = sync(mock_sources(MockWorld.load()), st, d, cfg)
    assert r["counts"].get("whoop_backup_days", 0) == 0  # direct covered every day that had a score
    assert all("intervals_whoop" not in m.sources for m in st.daily_metrics() if m.recovery_score is not None)


def test_jitter_waits_only_for_live_scheduled_runs(monkeypatch):
    import argparse

    from coach import cli

    slept = []
    monkeypatch.setattr("time.sleep", lambda s: slept.append(s))
    monkeypatch.setenv("COACH_MOCK", "0")
    cli._jitter(argparse.Namespace(jitter=90))
    assert len(slept) == 1 and 0 <= slept[0] <= 90
    cli._jitter(argparse.Namespace(jitter=0))
    monkeypatch.setenv("COACH_MOCK", "1")
    cli._jitter(argparse.Namespace(jitter=90))
    assert len(slept) == 1


@pytest.mark.parametrize(
    "name,sport",
    [
        ("weightlifting_msk", "strength"),  # live Whoop v2 name
        ("Weightlifting", "strength"),
        ("functional_fitness", "metcon"),
        ("functional fitness", "metcon"),
        ("running", "run"),
        ("golf", "other"),
        ("activity", "other"),
        (None, "other"),
    ],
)
def test_whoop_sport_names(name, sport):
    from coach.integrations.normalize import whoop_sport

    assert whoop_sport(name) == sport


def test_whoop_workouts_skip_unscored_recovery_activities():
    from coach.integrations.normalize import whoop_workouts

    base = {"start": "2026-11-07T14:00:00.000Z", "end": "2026-11-07T15:00:00.000Z", "score_state": "SCORED"}
    raw = [
        {**base, "id": "a", "sport_name": "air-compression-normatec", "score": None},  # live shape
        {
            **base,
            "id": "b",
            "sport_name": "weightlifting_msk",
            "score": {
                "strain": 9.1,
                "average_heart_rate": 120,
                "max_heart_rate": 160,
                "kilojoule": 1200.0,
                "zone_durations": None,
            },
        },
    ]
    out = whoop_workouts(raw)
    assert [s.sport for s in out] == ["strength"] and out[0].avg_hr == 120


def test_carried_forward_weight_is_not_a_weigh_in():
    """Intervals.icu repeats the last weight on days without a weigh-in; only new readings count."""
    from coach.integrations.normalize import intervals_wellness

    raw = [
        {"id": "2026-11-10", "weight": 96.512, "bodyFat": 18.1},
        {"id": "2026-11-11", "weight": 96.512},  # carried forward
        {"id": "2026-11-12", "weight": 96.512},  # carried forward
        {"id": "2026-11-13", "weight": 96.204, "bodyFat": 17.9},
        {"id": "2026-11-14", "weight": 96.204, "bodyFat": 18.0},  # same value but a real reading (body fat)
    ]
    ms, _ = intervals_wellness(raw)
    assert [m.weight_kg for m in ms] == [96.512, None, None, 96.204, 96.204]


def test_hevy_routines_carry_template_ids_and_match_the_schema(b1):
    """Hevy needs exercise_template_id per exercise and accepts only its own fields; missing titles become customs."""
    from coach.integrations.push import TemplateResolver, hevy_routine

    ctx, plan, _ = b1
    world = MockWorld.load()
    src = mock_sources(world)
    world.templates = {k: v for k, v in src.hevy.template_ids().items() if k not in {"broad jump", "metcon"}}
    res = TemplateResolver(src.hevy)
    allowed_ex = {"exercise_template_id", "superset_id", "rest_seconds", "notes", "sets"}
    allowed_set = {
        "type",
        "weight_kg",
        "reps",
        "distance_meters",
        "duration_seconds",
        "custom_metric",
        "rep_range",
    }
    for s in plan.sessions:
        r = hevy_routine(s, ctx, res)
        if not r:
            continue
        assert set(r) == {"title", "folder_id", "notes", "exercises"}
        for ex in r["exercises"]:
            assert ex["exercise_template_id"] and set(ex) <= allowed_ex
            assert all(set(st) <= allowed_set for st in ex["sets"])
    assert len(res.created) == len(set(res.created))  # each custom created once


def test_generic_hevy_titles_map_back_to_nothing():
    from coach.config import load_config

    lib = load_config().library
    lib.exercises["couch_stretch"].hevy_title = "Stretching"
    lib.exercises["foam_roll"].hevy_title = "Stretching"
    assert lib.by_hevy_title("Stretching") is None
    assert lib.by_hevy_title("Dead Hang").id == "dead_hang"


def test_custom_exercise_type_follows_the_test_scoring():
    from coach.config import load_config
    from coach.integrations.push import _custom_spec
    from coach.models import Prescription

    cfg = load_config()
    lib, tests = cfg.library, cfg.tests.tests
    jump = _custom_spec(lib.get("broad_jump"), Prescription(exercise_id="broad_jump", sets=3, reps=1), tests)
    hold = _custom_spec(
        lib.get("sorensen_hold"), Prescription(exercise_id="sorensen_hold", sets=1, reps=1), tests
    )
    assert jump[0] == "short_distance_weight" and hold[0] == "duration"


def test_hevy_notes_name_the_variant_and_keep_reps(b1):
    """Seen in the app: 'Deadlift (Trap bar)' hid 'high handle', and Warm Up items lost their reps."""
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models import Session
    from coach.models.plans import Prescription
    from coach.models.plans import SessionBlock as Block

    ctx, _, _ = b1
    lib = ctx.cfg.library
    lib.exercises["tib_raise"].hevy_title = "Warm Up"
    lib.exercises["trap_bar_deadlift_high"].hevy_title = "Deadlift (Trap bar)"
    s = Session(
        id="t",
        date=dt.date(2026, 12, 1),
        type="test",
        title="t",
        intent="i",
        expected_minutes=60,
        blocks=[
            Block(
                kind="warmup",
                title="w",
                items=[Prescription(exercise_id="tib_raise", sets=1, reps=15, load_note="bodyweight")],
            ),
            Block(
                kind="test",
                title="h",
                test_id="hinge_rm",
                items=[Prescription(exercise_id="trap_bar_deadlift_high", sets=5, reps=5, rir=2)],
            ),
        ],
    )
    world = MockWorld.load()
    ex = hevy_routine(s, ctx, TemplateResolver(mock_sources(world).hevy))["exercises"]
    assert ex[0]["notes"].startswith(lib.get("tib_raise").name) and "15 reps" in ex[0]["notes"]
    assert "bodyweight" not in ex[0]["notes"]
    assert ex[1]["notes"].startswith(lib.get("trap_bar_deadlift_high").name) and "RPE 9" in ex[1]["notes"]


def test_cold_weather_is_not_an_illness_and_amrap_with_a_time_is_rounds_reps():
    assert classify_illness("ran in the cold this morning") is None
    assert classify_illness("I think I have a cold") == "above_neck"
    r = parse_metcon_result("AMRAP 20:00: 5 rounds + 3 reps, rpe 8")
    assert r["score_type"] == "rounds_reps"
    assert parse_metcon_result("4 rounds in 26:40")["score_type"] == "time"


def test_stiffness_fallback_region_is_deterministic():
    out = parse_checkin_tag("more stiff today")
    assert out["stiffness_up"] == parse_checkin_tag("more stiff today")["stiffness_up"]
    assert len(out["stiffness_up"]) == 1


@pytest.mark.parametrize(
    "text",
    [
        "I have a cold",
        "have cold",
        "cold symptoms today",
        "cold and cough",
        "caught the cold going around",
        "bad cough",
    ],
)
def test_cold_phrases_still_trigger_the_neck_check(text):
    assert classify_illness(text) == "above_neck"


def test_flu_is_below_the_neck():
    assert classify_illness("think it's the flu") == "below_neck"


def test_a_failed_hevy_fetch_keeps_committed_sessions(home):
    """Hevy down while Intervals answers: committed Hevy sessions stay and the window isn't advanced past them."""
    import dataclasses
    import os

    from coach.integrations.base import HevySource

    class OfflineHevy(HevySource):
        def workouts(self, start, end):
            raise RuntimeError("hevy down")

        def upsert_routine(self, routine, routine_id=None):
            raise RuntimeError("hevy down")

        def template_ids(self):
            return {}

        def create_template(self, title, exercise_type, equipment, muscle):
            raise RuntimeError("hevy down")

    st = Store(home / "athlete" / "data")
    d = dt.date(2026, 11, 14)  # Hevy fixture has a workout on Nov 13
    os.environ["COACH_TODAY"] = d.isoformat()
    sync(mock_sources(MockWorld.load()), st, d)
    window = (d - dt.timedelta(days=2), d)  # inside the next sync's overlap, so a replace would hit it
    before = [s.id for s in st.sessions(*window) if "hevy" in s.sources]
    assert before
    nxt = d + dt.timedelta(days=1)
    os.environ["COACH_TODAY"] = nxt.isoformat()
    world = MockWorld.load()
    new_run = {**world.intervals["activities"][-1], "id": "i-new", "start_date_local": f"{d}T21:30:00"}
    world.intervals["activities"].append(new_run)  # Intervals still answers: its new run is written
    r = sync(dataclasses.replace(mock_sources(world), hevy=OfflineHevy()), st, nxt)
    assert "hevy" in r["errors"] and r["window_held_by"] == ["hevy"] and r["sessions_partial"] == ["hevy"]
    late = [s for s in st.sessions(d, d) if s.start.hour == 21 and s.start.minute == 30]
    assert late and "intervals" in late[0].sources
    assert [s.id for s in st.sessions(*window) if "hevy" in s.sources] == before
    assert st.get("sync_state").last_sync == d
    # a source that never recovers can't grow the window past a first sync's
    far = d + dt.timedelta(days=200)
    os.environ["COACH_TODAY"] = far.isoformat()
    r = sync(dataclasses.replace(mock_sources(MockWorld.load()), hevy=OfflineHevy()), st, far)
    assert r["window"][0] == (far - dt.timedelta(days=75)).isoformat()


def test_live_hevy_recreates_a_routine_deleted_in_the_app(monkeypatch):
    import io
    import urllib.error

    from coach.integrations import live

    calls = []

    def fake_request(method, url, headers=None, body=None, raw_text=False):
        calls.append(method)
        if method == "PUT":
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b""))  # type: ignore[arg-type]
        return {"routine": [{"id": "new-1"}]}

    monkeypatch.setattr(live, "_request", fake_request)
    assert live.LiveHevy().upsert_routine({"title": "x"}, "gone-1") == "new-1"
    assert calls == ["PUT", "POST"]

    def fail(method, url, headers=None, body=None, raw_text=False):
        raise urllib.error.HTTPError(url, 500, "boom", {}, io.BytesIO(b""))  # type: ignore[arg-type]

    monkeypatch.setattr(live, "_request", fail)
    with pytest.raises(urllib.error.HTTPError):
        live.LiveHevy().upsert_routine({"title": "x"}, "r-1")


def test_twin_merge_keeps_both_halves():
    t = dt.datetime(2026, 12, 1, 6, 0)
    iv = SessionRecord(
        id="i",
        date=t.date(),
        start=t,
        sport="strength",
        title="Strength",
        duration_min=60,
        training_load=55,
        notes_untrusted="garmin",
        sources=["intervals"],
    )
    hv = SessionRecord(
        id="h",
        date=t.date(),
        start=t + dt.timedelta(minutes=5),
        sport="strength",
        title="Lower",
        duration_min=55,
        notes_untrusted="back 2",
        sources=["hevy"],
    )
    (m,) = merge_sessions([], [hv, iv], None)
    assert m.training_load == 55 and m.sources == ["hevy", "intervals"]
    assert "back 2" in m.notes_untrusted and "garmin" in m.notes_untrusted


def test_laps_without_hr_or_distance_are_skipped():
    from coach.integrations import normalize as N

    a = {
        "id": "i-x",
        "start_date_local": "2026-12-01T07:00:00",
        "type": "Run",
        "name": "Run",
        "moving_time": 2400,
        "distance": 6400,
        "average_heartrate": 150,
        "laps": [
            {"start_offset_s": 700, "moving_time": 300, "distance": 1000, "average_heartrate": None},
            {"start_offset_s": 1000, "moving_time": 300, "distance": 0, "average_heartrate": 150},
            {"start_offset_s": 1300, "moving_time": 600, "distance": 1609.344, "average_heartrate": 160},
        ],
    }
    (rec,) = N.intervals_activities([a])
    assert rec.last20_avg_hr == 160 and round(rec.last20_pace_s_per_mi) == 600


def test_whoop_strain_only_from_a_finished_cycle():
    from coach.integrations import normalize as N

    w = MockWorld.load().whoop
    rec, sleep, cyc = w["recovery"][0], w["sleep"], w["cycles"][0]
    assert N.whoop_daily([rec], sleep, [cyc])[0].day_strain == cyc["score"]["strain"]
    assert N.whoop_daily([rec], sleep, [{**cyc, "end": None}])[0].day_strain is None


def test_whoop_next_token_is_url_encoded(monkeypatch):
    from coach.integrations import live

    urls = []

    def fake_request(method, url, headers=None, body=None, raw_text=False):
        urls.append(url)
        return {"records": [], "next_token": "a+b/c=" if len(urls) == 1 else None}

    monkeypatch.setenv("WHOOP_BROKER_URL", "https://broker.example")
    monkeypatch.setattr(live, "_request", fake_request)
    live.LiveWhoop()._get("/v2/cycle", dt.date(2026, 12, 1), dt.date(2026, 12, 2))
    assert "nextToken=a%2Bb%2Fc%3D" in urls[1]


def test_nutrition_contributes_only_kcal_and_macros():
    from coach.integrations.sync import _nutrition_only
    from coach.models import DailyMetrics

    m = DailyMetrics(
        date=dt.date(2026, 12, 1), kcal=2500, protein_g=180, weight_kg=82.0, sources=["intervals"]
    )
    out = _nutrition_only(m)
    assert out.kcal == 2500 and out.protein_g == 180 and out.weight_kg is None


def test_push_keeps_routine_ids_when_a_later_routine_fails(b1):
    import dataclasses

    from coach.integrations.mock import MockHevy
    from coach.integrations.push import _push_sessions

    ctx, plan, _ = b1

    class FlakyHevy(MockHevy):
        calls = 0

        def upsert_routine(self, routine, routine_id=None):
            FlakyHevy.calls += 1
            if FlakyHevy.calls > 1:
                raise RuntimeError("429")
            return "r-1"

    world = MockWorld.load()
    src = dataclasses.replace(mock_sources(world), hevy=FlakyHevy(world))
    before = dict(ctx.state.get("push_ids") or {})
    try:
        with pytest.raises(RuntimeError):
            _push_sessions(plan.sessions, ctx, src, dry_run=False)
        ids = ctx.state.get("push_ids") or {}
        assert "r-1" in ids.values()
    finally:
        ctx.state.put("push_ids", before)


def _one_block_session(kind, items, test_id=None):
    from coach.models import Session
    from coach.models.plans import SessionBlock as Block

    block = Block(kind=kind, title="b", test_id=test_id, items=items)
    return Session(
        id="t",
        date=dt.date(2026, 12, 1),
        type="test",
        title="t",
        intent="i",
        expected_minutes=60,
        blocks=[block],
    )


def test_per_side_work_is_a_left_right_superset_and_maps_back(b1):
    """Hevy has no per-side sets: 'X (Left)' and 'X (Right)' in one superset, and sync reads the side back."""
    from coach.integrations.normalize import hevy_workouts
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    s = _one_block_session(
        "warmup",
        [
            Prescription(exercise_id="side_plank", sets=1, duration_s=20, per_side=True),
            Prescription(exercise_id="dead_hang", sets=2, duration_s=30),
        ],
    )
    res = TemplateResolver(mock_sources(MockWorld.load()).hevy)
    ex = hevy_routine(s, ctx, res)["exercises"]
    name = lib.get("side_plank").hevy_name()
    assert [res._ids()[f"{name} ({x})".lower()] for x in ("Left", "Right")] == [
        ex[0]["exercise_template_id"],
        ex[1]["exercise_template_id"],
    ]
    assert ex[0]["superset_id"] == ex[1]["superset_id"] == 0 and "superset_id" not in ex[2]
    assert "per side" not in ex[0]["notes"] and ex[1]["notes"].startswith("Right side")
    assert ex[1]["notes"] == ex[0]["notes"].replace("Left side.", "Right side.", 1)  # same cues both sides
    raw = [
        {
            "id": "w",
            "title": "t",
            "start_time": "2026-12-01T14:00:00Z",
            "end_time": "2026-12-01T15:00:00Z",
            "exercises": [
                {"title": f"{name} (Left)", "sets": [{"type": "normal", "duration_seconds": 70}]},
                {"title": f"{name} (Right)", "sets": [{"type": "normal", "duration_seconds": 62}]},
            ],
        }
    ]
    sets = hevy_workouts(raw, lib)[0].sets
    assert [(st.exercise_id, st.side, st.duration_s) for st in sets] == [
        ("side_plank", "left", 70),
        ("side_plank", "right", 62),
    ]


def test_inch_logged_jumps_use_the_reps_box_and_convert_back(b1):
    """Hevy's API returns distances in whole metres (a 2.13 m jump came back as 2): jumps are logged in inches."""
    from coach.integrations.normalize import hevy_workouts
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    lib.exercises["broad_jump"].hevy_log = "inches"
    try:
        s = _one_block_session(
            "test", [Prescription(exercise_id="broad_jump", sets=3, reps=1, rest_s=90)], test_id="broad_jump"
        )
        world = MockWorld.load()
        res = TemplateResolver(mock_sources(world).hevy)
        res._ids().pop(f"{lib.get('broad_jump').name} (in)".lower(), None)
        created = []
        res.hevy.create_template = lambda title, kind, eq, mu: created.append((title, kind)) or "tpl-in"
        ex = hevy_routine(s, ctx, res)["exercises"][0]
        assert created == [(f"{lib.get('broad_jump').name} (in)", "reps_only")]
        assert all("reps" not in st and "distance_meters" not in st for st in ex["sets"])
        assert "inches" in ex["notes"]
        raw = [
            {
                "id": "w",
                "title": "t",
                "start_time": "2026-12-01T14:00:00Z",
                "end_time": "2026-12-01T15:00:00Z",
                "exercises": [
                    {"title": f"{lib.get('broad_jump').name} (in)", "sets": [{"type": "normal", "reps": 84}]}
                ],
            }
        ]
        st = hevy_workouts(raw, lib)[0].sets[0]
        assert st.exercise_id == "broad_jump" and st.reps is None and round(st.distance_m * 100) == 213
    finally:
        lib.exercises["broad_jump"].hevy_log = "default"


def test_calorie_efforts_use_the_reps_box_and_score_back(b1, monkeypatch):
    """Hevy has no calories field (the Echo bike is a timed exercise): calorie tests are logged as reps in a
    reps-only '<name> (cal)' exercise and scored from the calories."""
    from coach.coaching.skills.assess import extract_raw
    from coach.integrations.normalize import hevy_workouts
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    tid = next(k for k, t in ctx.cfg.tests.tests.items() if t.unit == "cal" and t.scoring == "max_reps")
    t = ctx.cfg.tests.tests[tid]
    ex_id = t.session["exercise"]
    title = f"{lib.get(ex_id).name} (cal)"
    s = _one_block_session(
        "test",
        [Prescription(exercise_id=ex_id, sets=1, duration_s=t.session.get("duration_s", 600))],
        test_id=tid,
    )
    world = MockWorld.load()
    res = TemplateResolver(mock_sources(world).hevy)
    res._ids().pop(title.lower(), None)
    created = []
    res.hevy.create_template = lambda ttl, kind, eq, mu: created.append((ttl, kind)) or "tpl-cal"
    ex = hevy_routine(s, ctx, res)["exercises"][0]
    assert created == [(title, "reps_only")] and ex["exercise_template_id"] == "tpl-cal"
    assert all("reps" not in st and "duration_seconds" not in st for st in ex["sets"])
    assert "Log calories in the reps box" in ex["notes"]
    raw = [
        {
            "id": "w",
            "title": "t",
            "start_time": "2026-12-01T14:00:00Z",
            "end_time": "2026-12-01T15:00:00Z",
            "exercises": [
                {"title": lib.get(ex_id).hevy_name(), "sets": [{"type": "warmup", "duration_seconds": 300}]},
                {"title": title, "sets": [{"type": "normal", "reps": 119}]},
            ],
        }
    ]
    session = hevy_workouts(raw, lib)[0]
    st = session.sets[-1]
    assert st.exercise_id == ex_id and st.reps is None and st.calories == 119
    monkeypatch.setattr(ctx.state, "sessions", lambda a, b: [session])
    assert extract_raw(tid, dt.date(2026, 12, 1), ctx) == {"reps": 119}


def test_calorie_titles_with_sides_and_timed_only_logs(b1, monkeypatch):
    """'(cal)' resolves with a side suffix too; a calorie test logged the old way (timed only) is not scored."""
    from coach.coaching.skills.assess import extract_raw
    from coach.integrations.normalize import hevy_workouts
    from coach.models.library import is_calorie_title

    ctx, _, _ = b1
    lib = ctx.cfg.library
    tid = next(k for k, t in ctx.cfg.tests.tests.items() if t.unit == "cal" and t.scoring == "max_reps")
    ex = lib.get(ctx.cfg.tests.tests[tid].session["exercise"])
    assert is_calorie_title(f"{ex.name} (cal) (Left)") and not is_calorie_title(f"{ex.name} (Left)")
    assert lib.parse_hevy_title(f"{ex.name} (cal) (Right)") == (ex, "right")
    assert not is_calorie_title(ex.hevy_name())
    raw = [
        {
            "id": "w",
            "title": "t",
            "start_time": "2026-12-01T14:00:00Z",
            "end_time": "2026-12-01T15:00:00Z",
            "exercises": [{"title": ex.hevy_name(), "sets": [{"type": "normal", "duration_seconds": 600}]}],
        }
    ]
    session = hevy_workouts(raw, lib)[0]
    assert session.sets[0].calories is None
    monkeypatch.setattr(ctx.state, "sessions", lambda a, b: [session])
    assert extract_raw(tid, dt.date(2026, 12, 1), ctx) is None  # reported in chat instead (--result)


def test_calorie_prescriptions_prefill_the_target(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    ex_id = next(k for k, e in lib.exercises.items() if k in {"echo_bike", "row_erg", "bike_erg"})
    s = _one_block_session("conditioning", [Prescription(exercise_id=ex_id, sets=4, calories=15, rest_s=60)])
    res = TemplateResolver(mock_sources(MockWorld.load()).hevy)
    res.hevy.create_template = lambda ttl, kind, eq, mu: "tpl-cal"
    ex = hevy_routine(s, ctx, res)["exercises"][0]
    assert [st.get("reps") for st in ex["sets"]] == [15] * 4
    assert "Log calories in the reps box" in ex["notes"]


def test_dumps_serialises_nested_models():
    from coach.models.records import ThresholdZones
    from coach.store.files import dumps

    z = ThresholdZones(lthr=165, threshold_pace_s_per_mi=640, source="x")
    assert '"threshold_pace_s_per_mi": 640' in dumps({"zones": z})


def test_routine_notes_carry_the_how_to_and_video(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    ex = ctx.cfg.library.exercises["tib_raise"]
    ex.description, ex.video_url = "Toes up, lower slowly.", "https://www.youtube.com/watch?v=abc"
    try:
        s = _one_block_session("warmup", [Prescription(exercise_id="tib_raise", sets=1, reps=15)])
        note = hevy_routine(s, ctx, TemplateResolver(mock_sources(MockWorld.load()).hevy))["exercises"][0][
            "notes"
        ]
        assert note.endswith("Toes up, lower slowly. Video: https://www.youtube.com/watch?v=abc")
    finally:
        ex.description = ex.video_url = None


def test_side_bridge_test_ignores_warmup_planks_and_reads_sides():
    """The 20 s warm-up side planks are not test attempts; logged sides beat logged order."""
    import types

    from coach.coaching.skills.assess import extract_raw
    from coach.config import load_config
    from coach.models import SetRecord

    cfg = load_config()
    day = dt.date(2026, 11, 17)
    sets = [
        SetRecord(exercise_id="side_plank", exercise_name="x", set_type="warmup", duration_s=20, side="left"),
        SetRecord(
            exercise_id="side_plank", exercise_name="x", set_type="warmup", duration_s=20, side="right"
        ),
        SetRecord(exercise_id="side_plank", exercise_name="x", duration_s=62, side="right"),
        SetRecord(exercise_id="side_plank", exercise_name="x", duration_s=70, side="left"),
    ]
    session = SessionRecord(
        id="s",
        date=day,
        start=dt.datetime(2026, 11, 17, 9),
        sport="strength",
        title="t",
        duration_min=60,
        sets=sets,
    )
    ctx = types.SimpleNamespace(cfg=cfg, state=types.SimpleNamespace(sessions=lambda a, b: [session]))
    tid = next(t for t, d in cfg.tests.tests.items() if d.scoring == "max_hold" and d.session.get("per_side"))
    assert extract_raw(tid, day, ctx) == {"holds_s": [70, 62]}


def test_every_exercise_gets_a_rest_and_the_left_side_only_a_switch(b1):
    from coach.coaching.fill import Filler
    from coach.engine.prescribe import rest_for
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    rules = ctx.cfg.training.rules.model_copy(deep=True)
    rules.rest_s = {"default": 60, "warmup": 15, "strength": 150}
    rules.rest_primary_s = {"strength": 180}
    rules.side_switch_s = 10
    lib = ctx.cfg.library
    primary = next(e for e in lib.exercises.values() if "primary" in e.tags and e.family == "hinge")
    s = _one_block_session(
        "strength",
        [
            Prescription(exercise_id=primary.id, sets=3, reps=5, rir=2),
            Prescription(exercise_id="dead_hang", sets=2, duration_s=30, rest_s=45),
            Prescription(exercise_id="side_plank", sets=1, duration_s=20, per_side=True),
        ],
    )
    Filler(lib, ctx.cfg.equipment.loading, [], ctx.zones, ctx.today, rules).fill(s)
    assert [it.rest_s for it in s.blocks[0].items] == [180, 45, 150]
    assert rest_for("mobility", None, Prescription(exercise_id="x", sets=1), rules) == 60
    old = ctx.cfg.training.rules
    ctx.cfg.training.rules = rules
    try:
        ex = hevy_routine(s, ctx, TemplateResolver(mock_sources(MockWorld.load()).hevy))["exercises"]
    finally:
        ctx.cfg.training.rules = old
    assert [e["rest_seconds"] for e in ex] == [180, 45, 10, 150]
    assert "Rest 3:00" in ex[0]["notes"]


def test_belt_only_on_heavy_spine_loaded_primary_sets():
    from coach.config import load_config
    from coach.engine.prescribe import belt_for
    from coach.models.plans import Prescription
    from coach.models.season import BeltRule, TrainingRules

    lib = load_config().library
    rules = TrainingRules(belt=BeltRule(tags_all=["primary", "spine_load"], test_sets=2))
    hinge = next(e for e in lib.exercises.values() if {"primary", "spine_load"} <= set(e.tags))
    heavy = Prescription(exercise_id=hinge.id, sets=4, reps=5, rir=2)
    light = Prescription(exercise_id=hinge.id, sets=3, reps=10, rir=3)
    assert belt_for("strength", hinge, heavy, rules).startswith("all work sets")
    assert belt_for("strength", hinge, light, rules) is None
    assert belt_for("test", hinge, light, rules) == "last 2 (heaviest) sets"
    assert belt_for("warmup", hinge, heavy, rules) is None
    assert belt_for("strength", lib.get("dead_hang"), heavy, rules) is None
    assert belt_for("strength", hinge, heavy, TrainingRules()) is None  # no rule configured: never


def test_dumbbell_pairs_are_logged_as_the_total_and_stored_per_hand(b1):
    from coach.integrations.normalize import hevy_workouts
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    ex = lib.exercises["db_bench_press_neutral"]
    old = (ex.implements, ctx.cfg.settings.pair_weight_logging)
    ex.implements, ctx.cfg.settings.pair_weight_logging = 2, "total"
    try:
        it = Prescription(exercise_id=ex.id, sets=2, reps=5, rir=2, load_kg=36.3, load_lb=80)
        s = _one_block_session("strength", [it])
        r = hevy_routine(s, ctx, TemplateResolver(mock_sources(MockWorld.load()).hevy))["exercises"][0]
        assert [round(st["weight_kg"] / 0.45359237, 3) for st in r["sets"]] == [160, 160]  # whole lb in Hevy
        assert "log 160 lb total (2 x 80)" in r["notes"]
        raw = [
            {
                "id": "w",
                "title": "t",
                "start_time": "2026-12-01T14:00:00Z",
                "end_time": "2026-12-01T15:00:00Z",
                "exercises": [
                    {"title": ex.hevy_name(), "sets": [{"type": "normal", "weight_kg": 72.6, "reps": 5}]}
                ],
            }
        ]
        assert hevy_workouts(raw, lib, pair_total=True)[0].sets[0].weight_kg == 36.3
        assert hevy_workouts(raw, lib)[0].sets[0].weight_kg == 72.6
    finally:
        ex.implements, ctx.cfg.settings.pair_weight_logging = old


def test_several_per_side_items_get_their_own_supersets(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    s = _one_block_session(
        "warmup",
        [
            Prescription(exercise_id="side_plank", sets=1, duration_s=20, per_side=True, notes="brace"),
            Prescription(exercise_id="dead_hang", sets=1, duration_s=30),
            Prescription(exercise_id="couch_stretch", sets=1, duration_s=45, per_side=True),
        ],
    )
    ex = hevy_routine(s, ctx, TemplateResolver(mock_sources(MockWorld.load()).hevy))["exercises"]
    assert [e.get("superset_id") for e in ex] == [0, 0, None, 1, 1]
    assert "brace" in ex[1]["notes"] and ex[1]["notes"].startswith("Right side.")


def test_one_sided_side_bridge_is_not_scored():
    import types

    from coach.coaching.skills.assess import extract_raw
    from coach.config import load_config
    from coach.models import SetRecord

    cfg = load_config()
    day = dt.date(2026, 11, 17)
    sets = [
        SetRecord(exercise_id="side_plank", exercise_name="x", duration_s=70, side="left"),
        SetRecord(exercise_id="side_plank", exercise_name="x", duration_s=65, side="left"),
    ]
    session = SessionRecord(
        id="s",
        date=day,
        start=dt.datetime(2026, 11, 17, 9),
        sport="strength",
        title="t",
        duration_min=60,
        sets=sets,
    )
    ctx = types.SimpleNamespace(cfg=cfg, state=types.SimpleNamespace(sessions=lambda a, b: [session]))
    tid = next(t for t, d in cfg.tests.tests.items() if d.scoring == "max_hold" and d.session.get("per_side"))
    assert extract_raw(tid, day, ctx) is None


def test_a_library_title_ending_in_a_side_maps_as_is():
    from coach.config import load_config

    lib = load_config().library
    lib.exercises["bird_dog"].hevy_title = "Bird Dog (Left)"
    try:
        assert lib.parse_hevy_title("Bird Dog (Left)") == (lib.get("bird_dog"), None)
        assert lib.parse_hevy_title("Side Plank (Right)")[1] == "right"
    finally:
        lib.exercises["bird_dog"].hevy_title = "Bird Dog"


def test_pair_totals_only_from_the_switch_date():
    from coach.config import load_config
    from coach.integrations.normalize import hevy_workouts
    from coach.models.profile import CoachSettings

    lib = load_config().library
    ex = lib.exercises["db_bench_press_neutral"]
    old = ex.implements
    ex.implements = 2
    settings = CoachSettings(pair_weight_logging="total", pair_weight_total_since=dt.date(2026, 11, 16))

    def workout(day):
        return {
            "id": day,
            "title": "t",
            "start_time": f"{day}T14:00:00Z",
            "end_time": f"{day}T15:00:00Z",
            "exercises": [
                {"title": ex.hevy_name(), "sets": [{"type": "normal", "weight_kg": 72.6, "reps": 5}]}
            ],
        }

    try:
        before, after = hevy_workouts(
            [workout("2026-11-10"), workout("2026-11-16")], lib, settings.pair_total_on
        )
        assert before.sets[0].weight_kg == 72.6 and after.sets[0].weight_kg == 36.3
    finally:
        ex.implements = old


def test_alternating_per_side_work_is_one_exercise_with_a_clear_cue(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    lib = ctx.cfg.library
    assert lib.get("hip_90_90").sides == "alternating" and lib.get("side_plank").sides == "split"
    s = _one_block_session(
        "warmup",
        [
            Prescription(exercise_id="hip_90_90", sets=1, reps=8, per_side=True),
            Prescription(exercise_id="side_plank", sets=1, duration_s=20, per_side=True),
        ],
    )
    ex = hevy_routine(s, ctx, TemplateResolver(mock_sources(MockWorld.load()).hevy))["exercises"]
    assert len(ex) == 3 and "superset_id" not in ex[0]  # 90/90 is one entry; the side plank splits
    assert "Alternate sides each rep: 8 reps per side" in ex[0]["notes"]
    assert "Left side" not in ex[0]["notes"] and ex[1]["notes"].startswith("Left side.")
    assert "One side at a time" in ex[1]["notes"]


def test_either_sided_exercises_follow_the_prescription(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    ex_def = ctx.cfg.library.get("reverse_lunge_db")
    assert ex_def.sides == "either"
    assert ex_def.alternates(None) is False and ex_def.alternates(True) is True
    res = TemplateResolver(mock_sources(MockWorld.load()).hevy)

    def entries(alt):
        s = _one_block_session(
            "warmup",
            [Prescription(exercise_id="reverse_lunge_db", sets=1, reps=6, per_side=True, alternating=alt)],
        )
        return hevy_routine(s, ctx, res)["exercises"]

    assert len(entries(None)) == 2 and len(entries(True)) == 1


def test_the_how_to_is_not_printed_twice(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine
    from coach.models.plans import Prescription

    ctx, _, _ = b1
    ex_def = ctx.cfg.library.get("hip_90_90")
    old = ex_def.description, ex_def.video_url
    ex_def.description, ex_def.video_url = "Library how-to for the switches.", "https://example.com/v"
    try:
        res = TemplateResolver(mock_sources(MockWorld.load()).hevy)
        own = "REDO: careful. My own how-to. Video: https://example.com/v"
        s = _one_block_session("warmup", [Prescription(exercise_id="hip_90_90", sets=1, reps=8, notes=own)])
        note = hevy_routine(s, ctx, res)["exercises"][0]["notes"]
        assert note.count("https://example.com/v") == 1 and "Library how-to" not in note
        s = _one_block_session(
            "warmup", [Prescription(exercise_id="hip_90_90", sets=1, reps=8, notes="slow")]
        )
        assert (
            "Library how-to" in hevy_routine(s, ctx, res)["exercises"][0]["notes"]
        )  # kept when not duplicated
    finally:
        ex_def.description, ex_def.video_url = old


def test_week_push_organises_routines_in_folders(b1):
    """DECISIONS 103: the current week sits in 'This week (coach)'; earlier weeks move to their block's archive
    folder (today's routine stays); standing routines aren't touched; nothing is deleted; re-pushes are idempotent."""
    from coach.integrations.mock import MockWorld, mock_sources
    from coach.integrations.push import FOLDER_THIS_WEEK, push_week

    ctx, plan, _ = b1  # today is Sunday 2026-11-29, the plan starts Monday 2026-11-30
    world = MockWorld.load()
    src = mock_sources(world)
    for rid in ("r-old", "r-today", "r-standing"):
        world.routines[rid] = {"title": rid, "folder_id": None}
    ctx.state.put(
        "push_ids",
        {
            "hevy:2026-11-23-lower-force": "r-old",
            "hevy:2026-11-22-recovery": "r-gone",  # deleted in the Hevy app
            "hevy:2026-11-29-recovery": "r-today",
            "hevy:routine-evening_mobility": "r-standing",
        },
    )
    good = plan.model_copy(deep=True)
    good.approval = "approved"
    dry = push_week(good, ctx, src, dry_run=True)
    assert not world.folders and FOLDER_THIS_WEEK in dry["hevy_folders_needed"]
    assert {m["session"] for m in dry["hevy_archived"]} == {"2026-11-23-lower-force", "2026-11-22-recovery"}

    res = push_week(good, ctx, src, dry_run=False)
    this_week, archive = world.folders[FOLDER_THIS_WEEK], world.folders["Block 1 (coach)"]
    assert str(world.routines["r-old"]["folder_id"]) == archive  # the API takes numeric folder ids
    assert world.routines["r-today"]["folder_id"] is None  # today's routine stays where it is
    assert world.routines["r-standing"]["folder_id"] is None
    new = [h["routine_id"] for h in res["hevy"]]
    assert new and all(str(world.routines[r]["folder_id"]) == this_week for r in new)
    ids = ctx.state.get("push_ids")
    assert ids["hevy-archived:2026-11-23-lower-force"] == "Block 1 (coach)"
    assert ids["hevy-archived:2026-11-22-recovery"].startswith("gone")
    n_folders, n_routines = len(world.folders), len(world.routines)
    again = push_week(good, ctx, src, dry_run=False)
    assert (
        "hevy_archived" not in again and len(world.folders) == n_folders and len(world.routines) == n_routines
    )


def test_live_move_routine_rebuilds_the_put_body(monkeypatch):
    import urllib.error

    from coach.integrations import live

    calls = []
    got = {
        "routine": {
            "id": "r1",
            "title": "Mon: Lower",
            "folder_id": None,
            "notes": "n",
            "updated_at": "x",
            "exercises": [
                {
                    "index": 0,
                    "title": "Squat",
                    "notes": "Rest 3:00",
                    "exercise_template_id": "t1",
                    "superset_id": None,
                    "rest_seconds": 180,
                    "sets": [{"index": 0, "type": "normal", "weight_kg": 100, "reps": 5}],
                }
            ],
        }
    }

    def fake(method, url, headers, body=None, **_k):
        calls.append((method, url, body))
        if url.endswith("/gone"):
            raise urllib.error.HTTPError(url, 404, "nf", {}, None)
        return got

    monkeypatch.setattr(live, "_request", fake)
    h = live.LiveHevy()
    assert h.move_routine("r1", "42") is True
    method, url, body = calls[-1]
    assert method == "PUT" and url.endswith("/routines/r1")
    r = body["routine"]
    assert r["folder_id"] == 42 and r["title"] == "Mon: Lower"
    ex = r["exercises"][0]
    assert set(ex) == {"exercise_template_id", "superset_id", "rest_seconds", "notes", "sets"}
    assert ex["sets"] == [{"type": "normal", "weight_kg": 100, "reps": 5}]
    assert h.move_routine("gone", "42") is False


def test_archive_failures_never_block_the_push_and_repush_unarchives(b1):
    """Review of #19: a failed housekeeping move is reported and retried next push; today's routines still go out.
    A session pushed again after being archived is archived again later; push_day archives too."""
    from coach.integrations.mock import MockWorld, mock_sources
    from coach.integrations.push import archive_folder_title, push_day, push_week

    ctx, plan, _ = b1
    world = MockWorld.load()
    src = mock_sources(world)
    world.routines["r-old"] = {"title": "old", "folder_id": None}
    ctx.state.put("push_ids", {"hevy:2026-11-23-lower-force": "r-old"})
    good = plan.model_copy(deep=True)
    good.approval = "approved"

    def boom(rid, fid):
        raise RuntimeError("HTTP 429")

    real_move = src.hevy.move_routine
    src.hevy.move_routine = boom  # type: ignore[method-assign]
    res = push_week(good, ctx, src, dry_run=False)
    assert res["hevy"] and res["hevy_archive_errors"][0]["session"] == "2026-11-23-lower-force"
    assert "hevy-archived:2026-11-23-lower-force" not in ctx.state.get("push_ids")
    src.hevy.move_routine = real_move  # type: ignore[method-assign]
    res = push_week(good, ctx, src, dry_run=False)  # retried and done
    assert res["hevy_archived"][0]["folder"] == "Block 1 (coach)" and "hevy_archive_errors" not in res

    # re-pushing an archived session clears its mark (it's back in the current-week folder)
    s = good.sessions[0]
    ids = ctx.state.get("push_ids")
    ids[f"hevy-archived:{s.id}"] = "Block 1 (coach)"
    ctx.state.put("push_ids", ids)
    push_day(s, ctx, src, good, dry_run=False)
    assert f"hevy-archived:{s.id}" not in ctx.state.get("push_ids")

    # folder names: baseline week, a block, outside the season
    m = ctx.macro
    assert archive_folder_title(ctx, m.baseline_start) == "Baseline (coach)"
    assert archive_folder_title(ctx, m.blocks[0].start) == "Block 1 (coach)"
    assert archive_folder_title(ctx, m.baseline_start - dt.timedelta(days=30)) == "Other (coach)"


def test_push_day_archives_earlier_weeks(b1):
    from coach.integrations.mock import MockWorld, mock_sources
    from coach.integrations.push import push_day

    ctx, plan, _ = b1
    world = MockWorld.load()
    src = mock_sources(world)
    world.routines["r-old"] = {"title": "old", "folder_id": None}
    ctx.state.put("push_ids", {"hevy:2026-11-23-lower-force": "r-old"})
    good = plan.model_copy(deep=True)
    good.approval = "approved"
    res = push_day(good.sessions[0], ctx, src, good, dry_run=False)
    assert res["hevy_archived"] and world.routines["r-old"]["folder_id"] is not None


def test_each_metcon_is_its_own_hevy_exercise_scored_in_the_right_box(b1):
    from coach.integrations.push import TemplateResolver, hevy_routine, metcon_score_note, metcon_title
    from coach.models import Metcon, Prescription

    ctx, plan, _ = b1
    resolver, registry = TemplateResolver(), {}
    s = next(s for s in plan.sessions if any(b.metcon for b in s.blocks))
    mc_plan = next(b.metcon for b in s.blocks if b.metcon)
    r = hevy_routine(s, ctx, resolver, metcons=registry)
    ex = next(e for e in r["exercises"] if e["notes"].startswith("METCON"))
    assert ex["sets"] == [{"type": "normal"}]  # empty: the score is typed in
    assert f"Metcon: {mc_plan.name}" in resolver.would_create and "SCORE" in ex["notes"]

    def mc(score_type="rounds_reps", reps=10, name="Hyrox intervals"):
        return Metcon(
            name=name,
            format="intervals",
            time_cap_min=20,
            rounds=4,
            movements=[
                Prescription(exercise_id="burpee_broad_jump", sets=1, reps=reps),
                Prescription(exercise_id="row_erg", sets=1, distance_m=500),
                Prescription(exercise_id="echo_bike", sets=1, calories=15),
            ],
            stimulus="threshold",
            score_type=score_type,
        )

    # same workout -> same exercise; a different workout under the same name -> its own numbered exercise
    reg: dict = {}
    assert metcon_title(mc(), reg) == "Metcon: Hyrox intervals"
    assert metcon_title(mc(), reg) == "Metcon: Hyrox intervals"
    assert metcon_title(mc(reps=12), reg) == "Metcon: Hyrox intervals 2"
    assert metcon_title(mc(score_type="time"), reg) == "Metcon: Hyrox intervals 3"
    assert metcon_title(mc(reps=12), reg) == "Metcon: Hyrox intervals 2"

    reps = metcon_score_note(mc())
    assert "total reps completed, in the reps box" in reps
    # 10 burpee broad jumps + 500 m row (50 reps at 10 m = 1) + 15 cal
    assert "One round = 75 reps; all 4 rounds = 300" in reps and "(1 round + 10 more = 85)" in reps
    assert "every 10 m = 1 rep, rounded down" in reps
    timed = metcon_score_note(mc(score_type="time"))
    assert "finish time, in the time box" in timed and "capped + N reps" in timed
    assert "weight box" in metcon_score_note(mc(score_type="load"))

    # the exercise type follows the score: a time box for time-scored pieces
    from coach.integrations.push import METCON_EXERCISE_TYPE

    assert METCON_EXERCISE_TYPE["time"] == "duration" and METCON_EXERCISE_TYPE.get("rounds_reps") is None

    assert metcon_score_note(mc(score_type="none")).startswith("Not scored")


def test_metcon_title_registry_is_saved_by_a_live_push_only(b1):
    from coach.integrations.push import _push_sessions

    ctx, plan, _ = b1
    s = next(s for s in plan.sessions if any(b.metcon for b in s.blocks))
    before = ctx.state.get("push_ids")
    try:
        ctx.state.put("push_ids", {})
        world = MockWorld.load()
        out = _push_sessions([s], ctx, mock_sources(world), dry_run=True)
        assert not any(k.startswith("hevy-metcon:") for k in ctx.state.get("push_ids") or {})
        assert any(t.startswith("Metcon: ") for t in out.get("hevy_custom_exercises_needed", []))
        _push_sessions([s], ctx, mock_sources(world), dry_run=False)
        saved = {k: v for k, v in ctx.state.get("push_ids").items() if k.startswith("hevy-metcon:")}
        assert saved and all(v.startswith("Metcon: ") for v in saved.values())
        # pushing the same session again reuses the exercise: no new custom exercise
        again = _push_sessions([s], ctx, mock_sources(world), dry_run=False)
        assert not any(t.startswith("Metcon: ") for t in again.get("hevy_custom_exercises_created", []))
    finally:
        ctx.state.put("push_ids", before or {})


def test_sync_reads_metcon_scores_back_from_their_hevy_exercise():
    from coach.integrations.sync import metcon_results
    from coach.models import SessionRecord

    s = SessionRecord.model_validate(
        {
            "id": "hevy:x",
            "date": "2026-12-05",
            "start": "2026-12-05T12:00:00",
            "sport": "metcon",
            "title": "Squat + Hyrox",
            "duration_min": 90,
            "notes_untrusted": "rpe 8",
            "sets": [
                {"exercise_name": "Metcon: Hyrox intervals", "reps": 85},
                {"exercise_name": "Metcon: Fran", "duration_s": 312},
                {"exercise_name": "Metcon: Grace", "weight_kg": 61.2, "reps": 30},
                {"exercise_name": "Metcon: Cindy"},  # not scored: skipped
                {"exercise_name": "Back Squat", "reps": 5, "weight_kg": 100},
            ],
        }
    )
    got = {r.name: r for r in metcon_results(s)}
    assert set(got) == {"Hyrox intervals", "Fran", "Grace"}
    assert got["Hyrox intervals"].total_reps == 85 and got["Hyrox intervals"].kind == "hyrox_sim"
    assert got["Fran"].score_type == "time" and got["Fran"].time_s == 312
    assert got["Grace"].score_type == "load" and got["Grace"].load_kg == 61.2
    assert all(r.source == "hevy" and r.rpe == 8 for r in got.values())


def test_sync_stores_hevy_metcon_scores_idempotently(home):
    from coach.integrations.sync import _store_metcon_results
    from coach.models import SessionRecord
    from coach.models.journal import MetconLog, MetconResult
    from coach.store import Store

    st = Store()
    day = dt.date(2026, 12, 5)
    st.put("metcon_logs", MetconLog(date=day, results=[MetconResult(score_type="rounds_reps", rounds=1)]))
    s = SessionRecord.model_validate(
        {
            "id": "hevy:x",
            "date": "2026-12-05",
            "start": "2026-12-05T12:00:00",
            "sport": "metcon",
            "title": "t",
            "duration_min": 60,
            "sets": [{"exercise_name": "Metcon: Hyrox intervals", "reps": 85}],
        }
    )
    window = (dt.date(2026, 12, 3), dt.date(2026, 12, 6))
    assert _store_metcon_results(st, [s], *window) == 1
    _store_metcon_results(st, [s], *window)
    res = st.get("metcon_logs", "2026-12-05").results
    assert [r.source for r in res] == ["chat", "hevy"] and res[1].total_reps == 85
    # the score cleared in Hevy (or the workout deleted): the Hevy-read result goes, the chat one stays
    _store_metcon_results(st, [], *window)
    assert [r.source for r in st.get("metcon_logs", "2026-12-05").results] == ["chat"]


def test_a_capped_for_time_score_keeps_its_reps():
    from coach.integrations.sync import metcon_results
    from coach.models import SessionRecord

    def rec(notes):
        return SessionRecord.model_validate(
            {
                "id": "hevy:x",
                "date": "2026-12-05",
                "start": "2026-12-05T12:00:00",
                "sport": "metcon",
                "title": "t",
                "duration_min": 30,
                "notes_untrusted": notes,
                "sets": [{"exercise_name": "Metcon: Fran", "duration_s": 600}],
            }
        )

    r = metcon_results(rec("capped + 37 reps, rpe 9"))[0]
    assert r.score_type == "time_capped" and r.total_reps == 37 and r.time_s == 600 and r.rpe == 9
    r = metcon_results(rec("Capped, rpe 8"))[0]  # reps not given: flagged, the RPE is not taken as reps
    assert r.score_type == "time_capped" and r.total_reps is None and r.missing == ["total_reps"]
    assert metcon_results(rec("felt good rpe 8"))[0].score_type == "time"
    assert metcon_results(rec("not capped, 9:58"))[0].score_type == "time"
    for n in ("didn't get capped", "isn't capped", "couldn't be capped", "wasnt capped"):
        assert metcon_results(rec(n))[0].score_type == "time", n
    two = rec("capped + 37 reps")
    two.sets.append(two.sets[0].model_copy(update={"exercise_name": "Metcon: Grace"}))
    assert [r.total_reps for r in metcon_results(two)] == [None, None]  # can't tell whose reps


def test_a_cleared_hevy_only_day_leaves_no_empty_record(home):
    from coach.integrations.sync import _store_metcon_results
    from coach.models.journal import MetconLog, MetconResult
    from coach.store import Store

    st = Store()
    day = dt.date(2026, 12, 5)
    st.put("metcon_logs", MetconLog(date=day, results=[MetconResult(source="hevy", total_reps=85)]))
    _store_metcon_results(st, [], day, day)
    assert st.get("metcon_logs", "2026-12-05") is None


def test_a_replaced_session_edits_the_routine_and_event_already_pushed_for_its_day(b1):
    from coach.integrations.push import _push_sessions

    ctx, plan, _ = b1
    lift = next(s for s in plan.sessions if any(b.kind == "strength" for b in s.blocks))
    run = next(s for s in plan.sessions if s.type in {"run_easy", "run_long"} and s.location == "outdoor")
    before = ctx.state.get("push_ids")
    try:
        ctx.state.put("push_ids", {})
        world = MockWorld.load()
        src = mock_sources(world)
        first = _push_sessions([lift], ctx, src, dry_run=False)
        rid = first["hevy"][0]["routine_id"]
        n_routines = len(world.routines)
        # a swap on the same day under a new session id: the same routine is edited, nothing new appears
        swap = lift.model_copy(update={"id": f"{lift.date}-swap", "title": "Swapped"})
        assert _push_sessions([swap], ctx, src, dry_run=True)["hevy"]  # dry run only reports...
        assert f"hevy:{lift.id}" in ctx.state.get("push_ids")  # ...and hands nothing over
        out = _push_sessions([swap], ctx, src, dry_run=False)
        ids = ctx.state.get("push_ids")
        assert out["hevy"][0]["routine_id"] == rid and len(world.routines) == n_routines
        assert "Swapped" in world.routines[rid]["title"]
        assert f"hevy:{lift.id}" not in ids and ids[f"hevy:{swap.id}"] == rid and "stale" not in out
        # the same for an Intervals run: the new session keeps the old event's external id
        r1 = run.model_copy(update={"date": lift.date, "id": f"{lift.date}-run"})
        out = _push_sessions([r1], ctx, src, dry_run=False)
        ext = ctx.state.get("push_ids")[f"intervals-ext:{r1.id}"]
        assert out["intervals"] == [ext] == [f"coach-{r1.id}"]
        # ...the swapped lift had a routine the outdoor run can't reuse: reported for deleting in the app
        assert out["stale"] == [
            {"session": swap.id, "hevy_routine_id": rid, "action": "delete it in the Hevy app"}
        ]
        r2 = r1.model_copy(update={"id": f"{lift.date}-run-2", "title": "Make-up run"})
        n_events = len(world.events)
        out = _push_sessions([r2], ctx, src, dry_run=False)
        assert out["intervals"] == [ext] and len(world.events) == n_events
        assert world.events[ext]["name"] == "Make-up run"
        # two sessions pushed together for one day never take each other's routine
        a = lift.model_copy(update={"id": f"{lift.date}-am"})
        b = lift.model_copy(update={"id": f"{lift.date}-pm"})
        out = _push_sessions([a, b], ctx, src, dry_run=False)
        assert len({h["routine_id"] for h in out["hevy"]}) == 2
    finally:
        ctx.state.put("push_ids", before or {})


def test_replacement_handles_legacy_events_partial_pushes_and_failed_edits(b1, monkeypatch):
    import dataclasses
    from types import SimpleNamespace as NS

    from coach.integrations.mock import MockHevy
    from coach.integrations.push import _push_sessions

    ctx, plan, _ = b1
    lift = next(s for s in plan.sessions if any(b.kind == "strength" for b in s.blocks))
    run = next(s for s in plan.sessions if s.type in {"run_easy", "run_long"} and s.location == "outdoor")
    day = lift.date
    before = ctx.state.get("push_ids")
    rec = {"rec": None}
    monkeypatch.setattr(ctx.state, "day_record", lambda d: rec["rec"])
    try:
        world = MockWorld.load()
        src = mock_sources(world)
        # legacy, run -> run: nothing tracked, only the day record knows the planned run (event `coach-<id>`)
        ctx.state.put("push_ids", {})
        old = run.model_copy(update={"date": day, "id": f"{day}-old-run"})
        new = run.model_copy(update={"date": day, "id": f"{day}-new-run"})
        rec["rec"] = NS(session=new, planned_session=old)
        out = _push_sessions([new], ctx, src, dry_run=False)
        assert out["intervals"] == [f"coach-{old.id}"]
        # legacy lift (with a run part) -> run: found by its Hevy key; its untracked event id is passed on
        ctx.state.put("push_ids", {f"hevy:{day}-legacy-lift": "r-legacy"})
        rec["rec"] = None
        r2 = run.model_copy(update={"date": day, "id": f"{day}-run-2"})
        out = _push_sessions([r2], ctx, src, dry_run=False)
        assert out["intervals"] == [f"coach-{day}-legacy-lift"]
        assert out["stale"][0]["hevy_routine_id"] == "r-legacy"
        # a partial push never takes the session the day record still holds (a two-a-day pushed one at a time)
        am = lift.model_copy(update={"id": f"{day}-am"})
        pm = lift.model_copy(update={"id": f"{day}-pm"})
        ctx.state.put("push_ids", {f"hevy:{am.id}": "r-am"})
        rec["rec"] = NS(session=am, planned_session=am)
        out = _push_sessions([pm], ctx, src, dry_run=False)
        ids = ctx.state.get("push_ids")
        assert ids[f"hevy:{am.id}"] == "r-am" and ids[f"hevy:{pm.id}"] != "r-am" and "stale" not in out
        # a failed edit keeps the old routine id, so the next push edits it instead of duplicating it

        class DownHevy(MockHevy):
            def upsert_routine(self, routine, routine_id=None):
                raise RuntimeError("500")

        ctx.state.put("push_ids", {f"hevy:{lift.id}": "r-old"})
        rec["rec"] = None
        swap = lift.model_copy(update={"id": f"{day}-swap"})
        with pytest.raises(RuntimeError):
            _push_sessions([swap], ctx, dataclasses.replace(src, hevy=DownHevy(world)), dry_run=False)
        assert ctx.state.get("push_ids")[f"hevy:{lift.id}"] == "r-old"
        out = _push_sessions([swap], ctx, src, dry_run=False)
        assert out["hevy"][0]["routine_id"] == "r-old"
    finally:
        ctx.state.put("push_ids", before or {})


def test_sync_keeps_details_chat_added_until_the_hevy_score_changes(home):
    from coach.integrations.sync import _store_metcon_results
    from coach.models import SessionRecord
    from coach.models.journal import MetconLog, MetconResult
    from coach.store import Store

    st = Store()
    day = dt.date(2026, 12, 23)

    def synced(notes="", **box):
        s = SessionRecord.model_validate(
            {
                "id": "hevy:x",
                "date": "2026-12-23",
                "start": "2026-12-23T12:00:00",
                "sport": "metcon",
                "title": "t",
                "duration_min": 60,
                "notes_untrusted": notes,
                "sets": [{"exercise_name": "Metcon: AMRAP 6", **box}],
            }
        )
        _store_metcon_results(st, [s], day, day)
        return st.get("metcon_logs", day.isoformat()).results

    def stored(**kw):
        res = MetconResult(source="hevy", name="AMRAP 6", movement_notes=[{"note": "35 lb DBs"}], **kw)
        st.put("metcon_logs", MetconLog(date=day, results=[res]))
        return res

    res = stored(score_type="rounds_reps", total_reps=75, rounds=3, extra_reps=0, rpe=7)
    assert synced(reps=75) == [res]
    assert synced("rpe 8", reps=75) == [res.model_copy(update={"rpe": 8})]  # Hevy's RPE wins when given
    got = synced(reps=80)  # corrected in Hevy: the old split no longer describes the score
    assert len(got) == 1 and got[0].total_reps == 80
    assert got[0].score_type == "total_reps" and got[0].rounds is None and not got[0].movement_notes

    res = stored(score_type="time_capped", time_s=600, total_reps=37)  # reps given in chat
    assert synced("capped", duration_s=600) == [res]
    assert synced("capped + 40 reps", duration_s=600)[0].total_reps == 40
    assert synced("not capped", duration_s=600)[0].score_type == "time"
