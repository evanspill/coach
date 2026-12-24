"""`coach sync`: incremental, idempotent fetch -> normalize -> merge -> state/metrics/."""

import datetime as dt
import re

from coach import clock
from coach.config import Config, load_config
from coach.engine.paces import Zones, build_zones, zone_minutes_from_hr
from coach.engine.parsing import parse_checkin_tag, parse_metcon_result
from coach.integrations.base import Sources
from coach.models import Checkin, DailyMetrics, SessionRecord
from coach.models.journal import MetconLog, MetconResult
from coach.models.records import SyncState
from coach.store import Store

OVERLAP_DAYS = 3  # re-fetch a few days so late uploads are merged
FIRST_SYNC_DAYS = 75  # enough history for the 60-day HRV/RHR baselines
WHOOP_WINDOW_DAYS = 75  # Whoop is refetched for this window when the cache is cold (fresh container)
# Recovery-type fields: never committed, whichever source they came from (DECISIONS 73, 75)
WHOOP_DAILY_FIELDS = (
    "recovery_score",
    "hrv_rmssd_ms",
    "rhr_bpm",
    "sleep_hours",
    "sleep_performance",
    "day_strain",
)


def _without_whoop(m: DailyMetrics) -> DailyMetrics:
    return m.model_copy(update=dict.fromkeys(WHOOP_DAILY_FIELDS))


def _whoop_part(m: DailyMetrics, source: str) -> DailyMetrics | None:
    vals = {f: getattr(m, f) for f in WHOOP_DAILY_FIELDS if getattr(m, f) is not None}
    return DailyMetrics(date=m.date, sources=[source], **vals) if vals else None


MATCH_MINUTES = 15
# identity fields a merged Hevy/Intervals twin keeps from whichever record started first
TWIN_KEEP = {"id", "date", "start", "sport", "title", "duration_min", "notes_untrusted", "sources"}
# sources whose records are committed: a failure here must not advance last_sync or rewrite sessions
COMMITTED_SOURCES = ("nutrition", "intervals_wellness", "hevy", "intervals_activities")
NUTRITION_FIELDS = ("kcal", "protein_g", "carbs_g", "fat_g")
COMPATIBLE = {
    "strength": {"strength", "metcon", "hiit", "other"},
    "metcon": {"strength", "metcon", "hiit", "other"},
    "hiit": {"strength", "metcon", "hiit", "other"},
    "other": {"strength", "metcon", "hiit", "other", "run", "row", "bike", "walk", "ski"},
    "run": {"run", "other"},
    "row": {"row", "other"},
    "bike": {"bike", "other"},
    "ski": {"ski", "other"},
    "walk": {"walk", "other"},
}


def merge_sessions(
    whoop: list[SessionRecord], detail: list[SessionRecord], lthr: int | None, zones: Zones | None = None
) -> list[SessionRecord]:
    """One Session per real workout: HR/strain from Whoop, sets from Hevy, pace/dynamics from Intervals.
    Matched by start time (+/- 15 min) and compatible activity type; nothing is double counted."""
    merged: list[SessionRecord] = []
    used_whoop: set[str] = set()
    for d in sorted(detail, key=lambda s: s.start):
        best = None
        for w in whoop:
            if w.id in used_whoop or w.date != d.date:
                continue
            gap = abs((w.start - d.start).total_seconds()) / 60
            if (
                gap <= MATCH_MINUTES
                and w.sport in COMPATIBLE.get(d.sport, set())
                and (best is None or gap < best[0])
            ):
                best = (gap, w)
        rec = d.model_copy(deep=True)
        if best:
            w = best[1]
            used_whoop.add(w.id)
            rec.avg_hr, rec.max_hr, rec.strain = w.avg_hr, w.max_hr, w.strain
            rec.kilojoule = w.kilojoule
            rec.whoop_zone_minutes = w.whoop_zone_minutes
            rec.sources = sorted(set(rec.sources) | {"whoop"})
        merged.append(rec)
    # a Hevy and an Intervals record of the same workout (e.g. treadmill logged twice) merge too
    final: list[SessionRecord] = []
    for rec in merged:
        twin = next(
            (
                f
                for f in final
                if f.date == rec.date
                and abs((f.start - rec.start).total_seconds()) <= MATCH_MINUTES * 60
                and {f.sources[0], rec.sources[0]} == {"hevy", "intervals"}
                and rec.sport in COMPATIBLE.get(f.sport, set())
            ),
            None,
        )
        if twin:  # keep both halves: Hevy's sets and the Garmin pace/dynamics/load, whichever started first
            for name in SessionRecord.model_fields:
                if name not in TWIN_KEEP and getattr(twin, name) in (None, []):
                    setattr(twin, name, getattr(rec, name))
            notes = [n for n in (twin.notes_untrusted, rec.notes_untrusted) if n]
            twin.notes_untrusted = " ".join(notes) or None
            twin.sources = sorted(set(twin.sources) | set(rec.sources))
        else:
            final.append(rec)
    for w in whoop:
        if w.id not in used_whoop:
            final.append(w.model_copy(deep=True))  # HR-only session (e.g. a walk recorded only on Whoop)
    for rec in final:
        if lthr and rec.avg_hr and rec.zone_minutes is None:
            rec.zone_minutes = zone_minutes_from_hr(rec.avg_hr, rec.duration_min, lthr, zones)
    return sorted(final, key=lambda s: s.start)


def _session_key(s: SessionRecord) -> str:
    prio = [src for src in ("hevy", "intervals", "whoop") if src in s.sources]
    return f"{prio[0] if prio else 'x'}:{s.start.isoformat()}"


def _nutrition_only(m: DailyMetrics) -> DailyMetrics:
    """Weight/body fat come from the wellness fetch (with its lead-in), never from the nutrition one."""
    vals = {f: getattr(m, f) for f in NUTRITION_FIELDS}
    return DailyMetrics(date=m.date, sources=m.sources, **vals)


def _plan_link(state: Store, s: SessionRecord, plans: dict | None = None) -> str | None:
    week = clock.iso_week_id(s.date)
    if plans is None:
        plans = {}
    if week not in plans:
        plans[week] = state.week_plan(week)
    plan = plans[week]
    if plan:
        ps = plan.session_on(s.date)
        if ps:
            return ps.id
    return None


METCON_PREFIX = "Metcon: "  # the per-metcon Hevy exercises (push.METCON_PREFIX, DECISIONS 112)
# a capped for-time piece: the time box holds the cap and the notes say 'capped + 37 reps' (push's score note)
_CAPPED = re.compile(r"\bcapped\b(?:\s*(?:\+|with|at|:)?\s*(\d+)\s*reps?\b)?", re.IGNORECASE)
_NOT_CAPPED = re.compile(
    r"\b(?:not|never|\w+n't|didnt|wasnt|isnt)\s+(?:get\s+|be\s+|been\s+)?capped\b", re.IGNORECASE
)


def metcon_results(s: SessionRecord) -> list[MetconResult]:
    """Scores the athlete typed into a session's 'Metcon: <name>' exercises (time box, weight box or reps box).
    RPE comes from the workout notes when given there. Empty sets (not scored) are skipped."""
    out = []
    notes = s.notes_untrusted or ""
    rpe = parse_metcon_result(notes).get("rpe") if notes else None
    capped = None if _NOT_CAPPED.search(notes) else _CAPPED.search(notes)
    timed = sum(1 for st in s.sets if st.exercise_name.startswith(METCON_PREFIX) and st.duration_s)
    for st in s.sets:
        if not st.exercise_name.startswith(METCON_PREFIX):
            continue
        name = st.exercise_name[len(METCON_PREFIX) :]
        if st.duration_s and capped:  # the time box holds the cap: the score is the reps (CrossFit)
            # one shared notes field: with two timed metcons the reps can't be told apart
            reps = int(capped.group(1)) if capped.group(1) and timed == 1 else None
            res = MetconResult(
                score_type="time_capped",
                time_s=int(st.duration_s),
                total_reps=reps,
                missing=[] if reps is not None else ["total_reps"],
            )
        elif st.duration_s:
            res = MetconResult(score_type="time", time_s=int(st.duration_s))
        elif st.weight_kg:
            res = MetconResult(score_type="load", load_kg=st.weight_kg, total_reps=st.reps)
        elif st.reps:
            res = MetconResult(score_type="total_reps", total_reps=st.reps)
        else:
            continue
        kind = "hyrox_sim" if "hyrox" in name.lower() else "metcon"
        out.append(res.model_copy(update={"name": name, "source": "hevy", "kind": kind, "rpe": rpe}))
    return out


def _same_score(old: MetconResult, new: MetconResult) -> bool:
    """Whether a stored Hevy result still holds the score Hevy has now. Chat may have detailed it: total reps
    split into rounds + reps, or the reps Hevy's notes left out of a capped piece."""
    detailed = old.score_type == "rounds_reps" and new.score_type == "total_reps"
    reps_ok = old.total_reps == new.total_reps or "total_reps" in new.missing
    return (
        old.source == "hevy"
        and old.name == new.name
        and (old.score_type == new.score_type or detailed)
        and (old.time_s, old.load_kg) == (new.time_s, new.load_kg)
        and reps_ok
    )


def _keep_details(old: list[MetconResult], new: list[MetconResult]) -> list[MetconResult]:
    """Hevy's results, each keeping the details chat added to it while its score is unchanged (RPE: Hevy's if given)."""
    left = list(old)
    out = []
    for n in new:
        o = next((x for x in left if _same_score(x, n)), None)
        if o is not None:
            left.remove(o)
            n = o.model_copy(update={"rpe": n.rpe if n.rpe is not None else o.rpe, "kind": n.kind})
        out.append(n)
    return out


def _store_metcon_results(state: Store, sessions: list[SessionRecord], start: dt.date, end: dt.date) -> int:
    """Hevy is the source of truth for its own scores: on every day of the synced window, that day's Hevy-read results
    are replaced by what Hevy holds now (none when a score was cleared or the workout deleted). Chat-logged results
    stay, and so do details chat added to a Hevy result whose score hasn't changed. Call only when Hevy answered, so a failed fetch never wipes scores."""
    by_day: dict[dt.date, list[MetconResult]] = {}
    for s in sessions:
        if res := metcon_results(s):
            by_day.setdefault(s.date, []).extend(res)
    day = start
    while day <= end:
        log = state.get("metcon_logs", day.isoformat())
        res = by_day.get(day, [])
        if log is not None or res:
            old = log.results if log else []
            new = [r for r in old if r.source != "hevy"] + _keep_details(old, res)
            if not new:  # nothing left (a Hevy-only day cleared): no empty record
                state.delete("metcon_logs", day.isoformat())
            elif new != old:
                state.put("metcon_logs", MetconLog(date=day, results=new))
        day += dt.timedelta(days=1)
    return sum(len(r) for r in by_day.values())


def sync(
    sources: Sources, state: Store | None = None, today: dt.date | None = None, cfg: Config | None = None
) -> dict:
    state = state or Store()
    cfg = cfg or load_config()
    today = today or clock.today()
    sync_state = state.get("sync_state") or SyncState()
    last = sync_state.last_sync
    start = (last - dt.timedelta(days=OVERLAP_DAYS)) if last else today - dt.timedelta(days=FIRST_SYNC_DAYS)
    # a source that keeps failing holds last_sync back; never let the window grow past a first sync's
    start = max(start, today - dt.timedelta(days=FIRST_SYNC_DAYS))
    report: dict = {"window": [start.isoformat(), today.isoformat()], "counts": {}, "stale": [], "errors": {}}
    items: list[tuple[str, str, dt.date, dict]] = []

    def run(name, fn):
        try:
            return fn()
        except Exception as e:  # a failing source must not block the others
            report["errors"][name] = f"{type(e).__name__}: {e}"
            return None

    # --- Whoop: never committed. Refetched into the git-ignored cache (DECISIONS 73) for a rolling window. ---
    cov = state.whoop_cache_coverage()
    window_start = today - dt.timedelta(days=WHOOP_WINDOW_DAYS)
    warm = cov is not None and cov[0] <= window_start and cov[1] >= start
    wstart = max(start, window_start) if warm else window_start

    whoop_daily = run("whoop", lambda: sources.whoop.daily(wstart, today))
    report["counts"]["whoop_daily"] = len(whoop_daily or [])
    # max HR for heart-rate-reserve zones (cache only, like all Whoop data); its own error key so a broker without
    # the body endpoint never reads as Whoop being offline
    body = run("whoop_body", sources.whoop.body) if whoop_daily is not None else None
    if body and body.get("max_heart_rate"):
        state.set_whoop_body({"max_heart_rate": int(body["max_heart_rate"]), "synced": today.isoformat()})
    if whoop_daily is not None:
        state.upsert_metrics(
            [
                ("daily", m.date.isoformat(), m.date, m.model_dump(mode="json", exclude_none=True))
                for m in whoop_daily
            ],
            cache=True,
        )

    daily: list[DailyMetrics] = []
    nutrition = run("nutrition", lambda: sources.nutrition.daily(start, today)) or []
    report["counts"]["nutrition_daily"] = len(nutrition)
    daily.extend(_nutrition_only(m) for m in nutrition)
    backup = cfg.settings.whoop_backup == "intervals"
    # a week of lead-in so the first day's weight can be told apart from Intervals.icu's carried-forward value
    wfrom = (min(start, wstart) if backup else start) - dt.timedelta(days=7)
    wellness = run("intervals_wellness", lambda: sources.intervals.wellness(wfrom, today))
    checkins: list[Checkin] = []
    if wellness:
        wm, wc = wellness
        daily.extend(
            _without_whoop(m)
            for m in wm
            if m.date >= start and any(v is not None for v in (m.ctl, m.atl, m.weight_kg, m.body_fat_pct))
        )
        checkins.extend(c for c in wc if c.date >= start)
        if backup:  # only days the direct API left without a recovery score; cache only
            have = {m.date for m in state.metric_records_daily_cached() if m.recovery_score is not None}
            fill = [p for m in wm if m.date not in have and (p := _whoop_part(m, "intervals_whoop"))]
            report["counts"]["whoop_backup_days"] = len(fill)
            state.upsert_metrics(
                [
                    ("daily", m.date.isoformat(), m.date, m.model_dump(mode="json", exclude_none=True))
                    for m in fill
                ],
                cache=True,
            )
    report["counts"]["weigh_ins"] = sum(1 for m in daily if m.weight_kg is not None)
    for m in daily:
        items.append(("daily", m.date.isoformat(), m.date, m.model_dump(mode="json", exclude_none=True)))

    hevy_w = run("hevy", lambda: sources.hevy.workouts(start, today))
    acts = run("intervals_activities", lambda: sources.intervals.activities(start, today))
    # sessions are re-merged from both sources and the window replaced. With one source missing, a replace would
    # delete the other's committed records, so the answered source's new sessions are only added: anything
    # starting within MATCH_MINUTES of a committed session is skipped (it may be the stored half of a twin).
    # last_sync is held, so the next sync where both answer replaces the window and tidies any twin.
    sessions_ok = hevy_w is not None and acts is not None
    zones = build_zones(cfg, state, today)  # HRR zones read the Whoop cache filled above
    lthr = zones.lthr  # the last test's LTHR, else the default
    plans: dict = {}
    detail = merge_sessions([], [*(hevy_w or []), *(acts or [])], lthr, zones)  # committed: no Whoop fields
    if not sessions_ok and detail:
        stored = [
            SessionRecord.model_validate(r["data"]).start
            for r in state.metric_records("session", start, today)
        ]
        detail = [
            s for s in detail if all(abs((s.start - t).total_seconds()) > MATCH_MINUTES * 60 for t in stored)
        ]
        report["sessions_partial"] = [n for n in ("hevy", "intervals_activities") if n in report["errors"]]
    for s in detail:
        s.planned_session_id = _plan_link(state, s, plans)
        items.append(("session", _session_key(s), s.date, s.model_dump(mode="json", exclude_none=True)))
    if hevy_w is not None:
        report["counts"]["metcon_scores"] = _store_metcon_results(state, hevy_w, start, today)
    for s in hevy_w or []:  # the tag is read from Hevy's own notes, never from a merged Garmin description
        tag = parse_checkin_tag(s.notes_untrusted)
        if tag:
            checkins.append(Checkin(date=s.date, source="hevy_notes", **tag))
    for c in checkins:
        items.append(
            (
                "checkin",
                f"{c.date.isoformat()}:{c.source}",
                c.date,
                c.model_dump(mode="json", exclude_none=True),
            )
        )
    gear = run("intervals_gear", sources.intervals.gear)
    if gear is not None:
        state.put("gear", [g.model_dump(mode="json") for g in gear])

    changed = state.upsert_metrics(
        items, replace_kinds_in={"session": (start, today)} if sessions_ok else None
    )
    report["changed_files"] = changed

    # Whoop HR/strain/zones merged onto the committed sessions of the window, kept only in the cache
    whoop_w = run("whoop_workouts", lambda: sources.whoop.workouts(wstart, today))
    if whoop_w is not None:
        committed = [
            SessionRecord.model_validate(r["data"]) for r in state.metric_records("session", wstart, today)
        ]
        overlay = [s for s in merge_sessions(whoop_w, committed, lthr, zones) if "whoop" in s.sources]
        for s in overlay:
            s.planned_session_id = s.planned_session_id or _plan_link(state, s, plans)
        state.upsert_metrics(
            [
                ("session", _session_key(s), s.date, s.model_dump(mode="json", exclude_none=True))
                for s in overlay
            ],
            replace_kinds_in={"session": (wstart, today)},
            cache=True,
        )
    else:  # don't let a stale cached copy hide a session that was just re-synced
        state.upsert_metrics([], replace_kinds_in={"session": (start, today)}, cache=True)
    report["counts"]["sessions"] = len(state.sessions(start, today))
    if (whoop_daily is not None and whoop_w is not None) or (backup and wellness):
        state.set_whoop_cache_coverage(window_start, today)
    state.prune_whoop_cache(window_start)

    # stale-source detection: report, never guess
    latest: dict[str, dt.date | None] = {k: None for k in ("whoop", "weight")}
    for m in state.daily_metrics(today - dt.timedelta(days=10), today):
        if m.recovery_score is not None:
            latest["whoop"] = m.date
        if m.weight_kg is not None:
            latest["weight"] = m.date
    if latest["whoop"] != today:
        report["stale"].append(
            "whoop: today's recovery not available yet"
            if latest["whoop"] == today - dt.timedelta(days=1)
            else (
                f"whoop: no recovery since {latest['whoop']}"
                if latest["whoop"]
                else "whoop: no recovery in the last 10 days"
            )
        )
    if latest["weight"] is None or (today - latest["weight"]).days > 3:
        report["stale"].append(
            f"weight: no weigh-in since {latest['weight']}"
            if latest["weight"]
            else "weight: no weigh-in in the last 10 days"
        )
    for name in report["errors"]:
        report["stale"].append(f"{name}: fetch failed")
    report["recovery_today"] = latest["whoop"] == today
    # Offline (not just late): the source failed, or nothing for 2+ days. Finishing later can't fix that, so
    # the daily run finalizes without a readiness score instead of waiting (never guesses one).
    report["whoop_offline"] = latest["whoop"] != today and (
        "whoop" in report["errors"] or latest["whoop"] is None or (today - latest["whoop"]).days >= 2
    )
    # a committed source that failed keeps the old window start, so its days are fetched again next time
    held = [name for name in COMMITTED_SOURCES if name in report["errors"]]
    if held:
        report["window_held_by"] = held
    else:
        sync_state.last_sync = today
    sync_state.last_report = report
    state.put("sync_state", sync_state)
    return report
