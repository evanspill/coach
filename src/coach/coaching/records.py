"""Submitting records the coach (Claude) writes. One path for every collection, so plans can't be saved without the
code-computed numbers and the guardrails:

  week_plans          fill loads/paces/minutes/carb tiers -> validate the week -> save -> summary -> approval proposal
  day_records         fill today's session -> validate it -> save
  block_outlines      validate the outline -> save
  block_goals         save as pending -> block_goal proposal (goals always need the athlete's OK)
  movement_readiness  validate the rung changes against the stored state -> save
  macrocycle          check gaps/overlaps -> save
  reports             save the markdown
  everything else     validate against the model -> save
"""

import datetime as dt
from typing import Any

from coach.coaching import proposals
from coach.config import Config
from coach.engine.validator import (
    Violation,
    validate_macrocycle,
    validate_movement_change,
    validate_outline,
    validate_session,
    validate_week,
)
from coach.store import Store


class SubmitRefused(Exception):
    def __init__(self, violations: list[Violation]):
        super().__init__("record refused: fails validation")
        self.violations = violations


def _settled_sessions(store: Store, sessions: list, today: dt.date) -> dict:
    """Stored sessions of the days a week revision must not refill: before today, or already under way (not just
    `planned`), when the draft keeps that day's session (same id). Refilling them from today's history would
    rewrite what was prescribed (DECISIONS 110). A new session for such a day (e.g. a missed day turned into rest)
    is filled as usual."""
    out = {}
    for s in sessions:
        rec = store.day_record(s.date)
        cur = rec.current_session() if rec is not None else None
        if (
            rec is not None
            and cur is not None
            and cur.id == s.id
            and (s.date < today or rec.status != "planned")
        ):
            out[s.date] = cur
    return out


# fields `coach` fills (loads, warm-up ramps, eccentric tempo, paces, HR, minutes, carb tier): a draft that leaves
# them out or carries older values hasn't edited the session
_FILLED = {
    "load_kg",
    "load_lb",
    "load_note",
    "ramp",
    "tempo",
    "pace_s_per_mi",
    "hr_bpm",
    "expected_minutes",
    "carb_tier",
}


def _authored(x: Any) -> Any:
    """A session dump without the code-filled fields: what the coach actually wrote."""
    if isinstance(x, dict):
        return {k: _authored(v) for k, v in x.items() if k not in _FILLED}
    if isinstance(x, list):
        return [_authored(v) for v in x]
    return x


def submit(
    store: Store, cfg: Config, collection: str, payload, today: dt.date, key: str | None = None
) -> dict:
    from coach.coaching.context import build
    from coach.coaching.daily import week_summary_md
    from coach.coaching.fill import load_changes
    from coach.coaching.skills.plan_week import finalize

    c = store.collection(collection)
    if c.kind == "report":
        store.save_report(collection, str(payload), key)
        return {"saved": store.ref(collection, key), "kind": "report"}
    obj: Any = c.model.model_validate(payload) if c.model is not None else payload
    actions: list[str] = []

    if collection == "week_plans":
        ctx = build(store, cfg, today)
        settled = _settled_sessions(store, obj.sessions, today)
        edited = [
            s.date
            for s in obj.sessions
            if s.date in settled
            and _authored(s.model_dump(mode="json")) != _authored(settled[s.date].model_dump(mode="json"))
        ]
        if edited:  # never let an edit vanish silently: the coach must not report a change that wasn't saved
            actions.append(
                "kept the stored session of "
                + ", ".join(map(str, edited))
                + " (already past or under way): the draft's changes to it were not saved; give it a new session id to"
                " replace it"
            )
        obj.sessions = [settled.get(s.date, s) for s in obj.sessions]
        finalize(ctx, [s for s in obj.sessions if s.date not in settled])
        actions.append("filled loads, paces, minutes and carb tiers")
        v = validate_week(obj, ctx.validation(obj))
        if v:
            raise SubmitRefused(v)
        if cfg.settings.approval.weekly_plan == "auto":
            obj.approval = "auto"
        elif obj.approval != "pending":
            # a draft can't approve itself. A revision of an approved week stays approved only if every session
            # keeps its date and type (a swap within a day); anything larger needs the athlete's OK again.
            stored = store.week_plan(obj.week_id)

            def shape(p) -> list:
                return sorted((s.date, s.type) for s in p.sessions)

            if stored is None or stored.approval == "pending" or shape(stored) != shape(obj):
                obj.approval = "pending"
        drafted = {s.date: s for s in obj.sessions}
        stopped = []  # red-flag stops the draft changes or leaves out: the store keeps them as they are
        for i in range(7):
            d = obj.start + dt.timedelta(days=i)
            r = store.day_record(d)
            if r is None or r.status != "stopped_red_flag":
                continue
            cur, new = r.current_session(), drafted.get(d)
            if new is None or cur is None or cur.model_dump(mode="json") != new.model_dump(mode="json"):
                stopped.append(d)
        store.put(collection, obj)
        if stopped:  # the store never overwrites a red-flag stop: say so instead of reporting a full save
            actions.append(
                "kept the red-flag stop on "
                + ", ".join(map(str, stopped))
                + " (only `coach health resolve` clears it)"
            )
        store.save_report("week_summaries", week_summary_md(ctx, obj), obj.week_id)
        if obj.approval == "pending":
            p = proposals.create(
                store,
                "baseline_battery" if obj.week_type == "baseline" else "weekly_plan",
                "plan-week",
                f"Week {obj.week_id} plan ({obj.week_type})",
                f"see {store.ref(collection, obj.week_id)}",
                obj.rationale,
                today,
                target=store.ref(collection, obj.week_id),
            )
            actions.append(f"proposal {p.id} waiting for approval")
    elif collection == "day_records":
        ctx = build(store, cfg, today)
        plan = ctx.week_plan(obj.date)
        if obj.session is not None:
            finalize(ctx, [obj.session])
            v = validate_session(
                obj.session, ctx.validation(plan), plan.week_type if plan else "training", plan
            )
            if v:
                raise SubmitRefused(v)
            actions.append("filled and validated today's session")
            fresh = load_changes(obj.planned_session, obj.session, cfg.library, obj.changes)
            obj.changes += fresh
            if fresh:
                actions.append("listed recalculated loads: " + "; ".join(c.what for c in fresh))
        store.put(collection, obj)
    elif collection == "block_outlines":
        v = validate_outline(obj)
        if v:
            raise SubmitRefused(v)
        store.put(collection, obj)
    elif collection == "block_goals":
        stored_goal = store.goal(obj.block_id)
        unchanged_approved = (
            stored_goal is not None
            and stored_goal.status == "approved"
            and stored_goal.model_dump(mode="json") == obj.model_dump(mode="json")
        )
        # block goals always need the athlete's OK: only an unchanged, already-approved goal stays approved
        obj.status = "approved" if unchanged_approved else "pending"
        store.put(collection, obj)
        if obj.status == "pending":
            p = proposals.create(
                store,
                "block_goal",
                "assess",
                f"Block goal for {obj.block_id}",
                f"{obj.primary.test_id}: {obj.primary.baseline_value} -> {obj.primary.target_value} {obj.primary.unit}",
                obj.rationale,
                today,
                after=obj.model_dump(mode="json"),
                target=store.ref(collection, obj.block_id),
            )
            actions.append(f"proposal {p.id} waiting for approval")
    elif collection == "movement_readiness":
        before = store.movement_readiness()
        if before is not None:
            v = validate_movement_change(before, obj, cfg)
            if v:
                raise SubmitRefused(v)
        store.put(collection, obj)
    elif collection == "macrocycle":
        v = validate_macrocycle(obj)
        if v:
            raise SubmitRefused(v)
        store.put(collection, obj)
    else:
        store.put(collection, obj, key)
    k = key if key or c.kind == "singleton" else store.key_of(collection, obj)
    return {
        "saved": store.ref(collection, k),
        "actions": actions,
        "record": obj.model_dump(mode="json", exclude_none=True) if hasattr(obj, "model_dump") else obj,
    }
