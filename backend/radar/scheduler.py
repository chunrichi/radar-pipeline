"""Workflow-aware scheduler.

Reads `data/scheduler.json` (next to `SQLITE_PATH`) — same shape as the
old version (rules list + global enabled flag) so existing UI keeps working
but the runtime is now in terms of Workflows and Tasks.

**Who actually owns time-based execution.** The deploy runs systemd timers
(`radar-fetch/classify/enrich/curate/briefing-audio.timer`). This module is a
second, independent clock inside the API process, and running both at once
doubled the hourly fetch rate and made the per-window classify spend the sum of
two fixed batches. `SCHEDULER_AUTORUN=0` (the default) therefore keeps the tick
loop dormant: rules, intervals, `next_run_at` and the manual
`POST /api/workflows/trigger/{id}` all still work, but nothing fires by itself.
Set `SCHEDULER_AUTORUN=1` only if the timers are disabled.

Default rules ship on first read (existing rules gain any *new* key a later
default introduced — that is how `require_content` reaches a scheduler.json
written before it existed):

  - fetch-SAP-RSS      every 60 min, 100 items/feed (the RSS window cap), 30 days
  - classify-SAP-RSS   every 30 min, batch 30, only_unclassified, body-only
  - fetch-Vibe-Coding  every 60 min, dev.to public API (AI coding tags)
  - classify-Vibe-Coding disabled by default
  - curate-daily       daily: soft-delete meaningless / 原文丢失 rows
  - purge-daily        daily: physically delete rows marked > grace_days ago
  - enrich-SAP-RSS     every 5h: capture original bodies, 10 min after each
                       Token Plan reset (Firecrawl/HTTP)
  - calibrate-3d       every 3 days: recalibrate the favorite-driven ranking
                       profile from stars (local, free, no LLM); the systemd
                       timer is what actually fires it

**The interval is a promise about the systemd timer.** `/api/health/pipeline`
calls a stage stale when `now - latest > interval × 2`, and in this deploy the
timers are what actually fire, so a promise shorter than the timer's real gap
turns into a recurring false "断流" (enrich promised 2h while
`radar-enrich.timer` fires every 5h, with a 4h gap once a day). Keep the two in
step — `tests/test_scheduler_logic.py` fails when a unit in `deploy/systemd/`
fires less often than its rule promises.

The tick loop is 60s. On each tick we look at the schedule, decide what's due,
and call the matching runner. `fetch` calls the fetcher registry; `classify`
calls `pipeline.run_classify`; `curate`, `purge` and `enrich` call the
curation/enrich modules; `attention` and `cluster` are follow-up stages the
orchestrator fires itself when classify finishes (they aren't time-based).

Quota: only `QUOTA_KINDS` (classify / enrich) are held back when
`quota_state.json` says the Token Plan window is spent. Fetching and curation
are free and keep going.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text

from .config import settings
from .db import sqlite_session
from . import clock

log = logging.getLogger("radar.scheduler")


SCHEDULER_PATH: Path = settings.sqlite_path.parent / "scheduler.json"
_state_lock = threading.Lock()


DEFAULT_RULES: list[dict] = [
    {"id": "fetch-SAP-RSS",      "kind": "fetch",    "source": "SAP-RSS",
     # 100 == sap_rss.FEED_COUNT: requesting the full RSS window is free (same
     # two requests) and the window is the only reason a post is ever missed.
     "interval_min": 60, "limit_per_feed": 100, "days_lookback": 30,
     "enabled": True},
    {"id": "classify-SAP-RSS",   "kind": "classify", "source": "SAP-RSS",
     "interval_min": 30, "batch": 30, "only_unclassified": True,
     "require_content": True,   # full-text classification only
     "enabled": True},
    {"id": "fetch-Vibe-Coding",  "kind": "fetch",    "source": "Vibe-Coding",
     "interval_min": 60, "limit_per_feed": 100, "days_lookback": 30,
     "enabled": True},
    {"id": "classify-Vibe-Coding", "kind": "classify", "source": "Vibe-Coding",
     "interval_min": 30, "batch": 30, "only_unclassified": True,
     "require_content": True,
     "enabled": False},
    # Daily curation: mark meaningless / 原文丢失 rows. Soft delete only —
    # reversible from the Jobs page or POST /api/curation/restore.
    {"id": "curate-daily",       "kind": "curate",   "source": "*",
     "interval_min": 1440, "batch": 5000,
     "enabled": True},
    # Daily physical delete of rows marked more than grace_days ago. Enabled by
    # default because that is the point of soft delete; the grace window is what
    # keeps it safe, not a manual step.
    {"id": "purge-daily",        "kind": "purge",    "source": "*",
     "interval_min": 1440, "grace_days": 7, "batch": 5000,
     "enabled": True},
    # Capture originals (Firecrawl when FIRECRAWL_API_KEY is set, else plain
    # HTTP). Costs external credits, so it runs in small batches. 300 min ==
    # radar-enrich.timer, which fires 10 min after each Token Plan reset
    # (00/05/10/15/20) — the largest gap between fires is 5h, so the promise
    # (and the health endpoint's ×2 grace) has to cover that, not 2h.
    {"id": "enrich-SAP-RSS",     "kind": "enrich",   "source": "SAP-RSS",
     "interval_min": 300, "batch": 20, "only_failed": True,
     "enabled": True},
    # Preference calibration: reads 收藏, writes data/preference_profile.json
    # and the personal_score column. Free (no network/LLM), so it never waits
    # for the Token Plan window. 4320 min == radar-calibrate.timer.
    {"id": "calibrate-3d",       "kind": "calibrate", "source": "*",
     "interval_min": 4320, "enabled": True},
]

# Rules whose work spends LLM quota. Only these are held back when
# `data/quota_state.json` says the Token Plan window is exhausted — fetching,
# curation and purging cost nothing and must keep running (before this, hitting
# the plan cap also stopped the hourly fetch and the daily cleanup, because the
# gate was evaluated for every rule).
QUOTA_KINDS = frozenset({"classify", "enrich"})


# ----- Persistence -----

def _merge_rule_defaults(rules: list[dict]) -> tuple[list[dict], list[str], list[str]]:
    """Bring an existing rules list up to date with DEFAULT_RULES.

    Two upgrades, both idempotent:
      * a rule that does not exist yet is appended (curate/purge/enrich were
        added after the first deploy);
      * an existing rule gains any *new key* a later DEFAULT_RULES entry
        introduced (e.g. `require_content`).

    The second half is what was missing: the live scheduler.json predates
    `require_content`, and `rule.get("require_content", False)` therefore
    silently meant "teaser classification is fine" on the server even though
    the repo default was True. Existing values are never overwritten — an
    operator's edit wins.

    Returns (rules, added_ids, added_keys) where added_keys is "rule.key".
    """
    added_ids: list[str] = []
    added_keys: list[str] = []
    by_id = {r.get("id"): r for r in rules}
    for default in DEFAULT_RULES:
        rid = default["id"]
        current = by_id.get(rid)
        if current is None:
            rules.append(dict(default))
            added_ids.append(rid)
            continue
        for key, value in default.items():
            if key not in current:
                current[key] = value
                added_keys.append(f"{rid}.{key}")
    return rules, added_ids, added_keys


def load_rules() -> dict:
    with _state_lock:
        if not SCHEDULER_PATH.exists():
            state = {"enabled": False, "rules": [dict(r) for r in DEFAULT_RULES]}
            _write_unlocked(state)
            return state
        try:
            data = json.loads(SCHEDULER_PATH.read_text())
            data.setdefault("enabled", False)
            data.setdefault("rules", [])
            # Upgrade path: an existing scheduler.json predates new stages
            # (curate / purge / enrich) *and* new rule keys (require_content).
            # Merge both instead of asking the operator to hand-edit JSON.
            before = len(data["rules"])
            data["rules"], added_ids, added_keys = _merge_rule_defaults(data["rules"])
            if added_ids or added_keys or len(data["rules"]) != before:
                _write_unlocked(data)
                if added_ids:
                    log.info("scheduler.json: added rules %s", ", ".join(added_ids))
                if added_keys:
                    log.info("scheduler.json: backfilled keys %s",
                             ", ".join(added_keys))
            return data
        except Exception as e:
            log.warning("scheduler.json unreadable, falling back to defaults: %s", e)
            return {"enabled": False, "rules": [dict(r) for r in DEFAULT_RULES]}


def autorun_enabled(state: dict | None = None) -> bool:
    """Is the in-process scheduler allowed to *fire* rules on its own?

    The deploy runs systemd timers (`radar-*.timer`) as the scheduled executor.
    The in-process tick loop is a second, independent clock: with both on, the
    hourly fetch ran twice and the per-window classify spend was the sum of two
    fixed batches. `SCHEDULER_AUTORUN=0` (default) therefore keeps the tick loop
    dormant — rules, intervals and `last_run_at` stay visible in the UI, and
    `POST /api/workflows/trigger/{id}` still runs one rule on demand.
    """
    state = load_rules() if state is None else state
    return bool(state.get("enabled")) and bool(settings.scheduler_autorun)


def quota_applies(rule: dict) -> bool:
    """True when this rule's work would spend LLM quota (see QUOTA_KINDS)."""
    return rule.get("kind") in QUOTA_KINDS


def save_rules(state: dict) -> None:
    with _state_lock:
        _write_unlocked(state)


def _write_unlocked(state: dict) -> None:
    SCHEDULER_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SCHEDULER_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    tmp.replace(SCHEDULER_PATH)


def update_rule(rule_id: str, patch: dict) -> dict | None:
    state = load_rules()
    for r in state["rules"]:
        if r["id"] == rule_id:
            r.update(patch)
            save_rules(state)
            return r
    return None


def set_enabled(rule_id: str, enabled: bool) -> dict | None:
    return update_rule(rule_id, {"enabled": enabled})


# ----- Off-peak / quota helpers -----

_PEAK_WINDOWS = ((0, 5), (30, 35))


def _in_peak_window(now: datetime) -> bool:
    m = now.minute
    return any(lo <= m <= hi for lo, hi in _PEAK_WINDOWS)


def _is_due(rule: dict, now: datetime) -> bool:
    if not rule.get("enabled", False):
        return False
    last = rule.get("last_run_at")
    interval = int(rule.get("interval_min", 60))
    if not last:
        return True
    last_dt = clock.parse(last)
    if last_dt is None:
        return True
    # `now` is Beijing wall clock; compare like for like.
    return clock.as_local(now) >= last_dt + timedelta(minutes=interval)


def _record_last_run(rule_id: str, when: datetime) -> None:
    state = load_rules()
    for r in state["rules"]:
        if r["id"] == rule_id:
            r["last_run_at"] = clock.iso(when)   # e.g. 2026-10-10T22:49:00+08:00
            save_rules(state)
            return


# ----- Tick loop -----

def _insert_task(workflow_name: str, source: str, kind: str, status: str, *,
                 total: int = 0, processed: int = 0, failed: int = 0,
                 error: str | None = None, extra: dict | None = None,
                 started_at: datetime | None = None) -> int:
    """Write one `tasks` row. Shared by the scheduler and the timer scripts."""
    finished = clock.now_naive() if status in ("done", "error", "skipped") else None
    with sqlite_session() as s:
        t_row = s.execute(text("""
            INSERT INTO tasks (workflow_name, source, kind, status, total,
                               processed, failed, started_at, finished_at,
                               error, extra)
            VALUES (:wf, :src, :kind, :st, :total, :proc, :fail, :now, :fin,
                    :err, :extra)
        """), {
            "wf": workflow_name, "src": source, "kind": kind, "st": status,
            "total": int(total), "proc": int(processed), "fail": int(failed),
            "now": started_at or clock.now_naive(), "fin": finished,
            "err": (error[:500] if error else None),
            "extra": json.dumps(extra or {}, ensure_ascii=False),
        })
        return int(t_row.lastrowid or 0)


def _make_synthetic_task(rule: dict, status: str, *, error: str | None = None,
                         extra: dict | None = None) -> int:
    """Insert a noop / error task row so the UI sees scheduler activity.

    Avoids the noisy "every minute 5 noop rows" problem the old code had by
    coalescing: a rule that fires but has nothing to do gets ONE noop row
    per rule per minute, not per source.
    """
    return _insert_task(f"rule-{rule['id']}", rule["source"], rule["kind"],
                        status, error=error,
                        extra={"scheduled": True, "rule_id": rule["id"],
                               **(extra or {})})


def record_run(kind: str, source: str, *, status: str = "done",
               stats: dict | None = None, error: str | None = None,
               trigger: str = "systemd", workflow_name: str | None = None,
               total: int = 0, processed: int = 0, failed: int = 0,
               started_at: datetime | None = None) -> int:
    """Record an *external* run (a systemd timer script) in `tasks`.

    Before this, `radar-fetch.timer` fetched every hour without leaving a single
    row behind: the Jobs page showed only the runs the in-process scheduler had
    fired, so half of the pipeline's activity was invisible. Best effort — a
    broken SQLite file must never turn a successful fetch into a failed one.
    Returns the task id, or 0 when the row could not be written.

    `started_at` must be captured *before* the work: the row is written when the
    run finishes, so defaulting it to now would report every run as 0 seconds.
    """
    try:
        return _insert_task(
            workflow_name or f"timer-{kind}-{source}", source, kind, status,
            total=total, processed=processed, failed=failed, error=error,
            extra={"trigger": trigger, **(stats or {})},
            started_at=started_at,
        )
    except Exception as e:  # observability must not break the work itself
        log.warning("record_run(%s/%s) failed: %s", kind, source, e)
        return 0


def _run_rule(rule: dict) -> int:
    rid = rule["id"]
    if rule["kind"] == "classify":
        import radar as pl
        task_id = pl.run_classify(
            source=rule["source"],
            limit=int(rule.get("batch", 30)),
            only_unclassified=bool(rule.get("only_unclassified", True)),
            require_content=bool(rule.get("require_content", False)),
            body_chars=rule.get("body_chars"),
        )
        if not task_id:
            return _make_synthetic_task(rule, "done", extra={"noop": True})
        return task_id

    if rule["kind"] == "fetch":
        from . import fetchers
        fn = fetchers.REGISTRY.get(rule["source"])
        if not fn:
            return _make_synthetic_task(rule, "error",
                                        error=f"unknown source: {rule['source']}",
                                        extra={"rule_id": rid})
        try:
            result = fn(
                days_lookback=int(rule.get("days_lookback", 30)),
                limit_per_feed=int(rule.get("limit_per_feed", 100)),
            )
        except Exception as e:
            return _make_synthetic_task(rule, "error", error=str(e),
                                        extra={"rule_id": rid})
        return _make_synthetic_task(rule, "done", extra={
            "fetched": result,
        })

    if rule["kind"] == "curate":
        from . import curation
        result = curation.apply(limit=int(rule.get("batch", 5000)))
        return _make_synthetic_task(rule, "done", extra={"curation": result})

    if rule["kind"] == "purge":
        from . import curation
        result = curation.purge(grace_days=int(rule.get("grace_days", 7)),
                                limit=int(rule.get("batch", 5000)))
        return _make_synthetic_task(rule, "done", extra={"purge": result})

    if rule["kind"] == "calibrate":
        from . import personalize
        try:
            result = personalize.calibrate(
                apply=True, force=bool(rule.get("force", False)))
        except personalize.CalibrationBusy as e:
            return _make_synthetic_task(rule, "error", error=str(e))
        return _make_synthetic_task(rule, "done", extra={"calibrate": {
            "applied": result.get("applied"),
            "reason": result.get("reason"),
            "stars": (result.get("stats") or {}).get("stars"),
            "cv_auc": (result.get("metrics") or {}).get("cv_auc"),
            "baseline_auc": (result.get("metrics") or {}).get("baseline_auc"),
            "personal_scores_updated": result.get("personal_scores_updated"),
        }})

    if rule["kind"] == "enrich":
        from . import enrich
        result = enrich.run_enrich(
            source=None if rule.get("source") in (None, "*") else rule["source"],
            limit=int(rule.get("batch", 10)),
            only_failed=bool(rule.get("only_failed", False)),
        )
        return _make_synthetic_task(rule, "done", extra={"enrich": {
            "requested": result.get("requested"), "ok": result.get("ok"),
            "failed": result.get("failed"), "nav_only": result.get("nav_only"),
        }})

    return _make_synthetic_task(rule, "error",
                                error=f"unknown kind: {rule['kind']}")


# ----- Restart-resume -----

def _resume_orphan_tasks() -> int:
    """Re-attach running tasks after a restart.

    Tasks with kind='classify' have in-memory workers; we re-collect their
    pending attempt_items and reseed the executor. Other kinds have no live
    state — we mark them error so the next tick re-runs them.
    """
    import radar as pl

    resumed = 0
    with sqlite_session() as s:
        rows = s.execute(text("""
            SELECT id, source, kind FROM tasks WHERE status='running'
        """)).fetchall()

    with pl._handle_lock:
        in_memory = set(pl._active_attempts.keys())

    for r in rows:
        if r.id in in_memory:
            continue
        if r.kind != "classify":
            with sqlite_session() as s:
                s.execute(text("""
                    UPDATE tasks SET status='error',
                        error='interrupted by restart', finished_at=:now
                    WHERE id=:id
                """), {"now": clock.now_naive(), "id": r.id})
            continue
        with sqlite_session() as s:
            pend = s.execute(text("""
                SELECT ai.article_id, ai.attempt_id
                FROM attempt_items ai
                WHERE ai.task_id=:tid AND ai.status='pending'
                ORDER BY ai.id ASC
            """), {"tid": r.id}).fetchall()
            if not pend:
                s.execute(text("""
                    UPDATE tasks SET status='done', finished_at=:now
                    WHERE id=:id
                """), {"now": clock.now_naive(), "id": r.id})
                continue
            attempt_id = int(pend[0].attempt_id)
            ids = [int(p.article_id) for p in pend if p.article_id is not None]
            s.execute(text("""
                UPDATE tasks SET extra = JSON_SET(
                    COALESCE(extra, '{}'), '$.resumed', CAST(1 AS JSON))
                WHERE id=:id
            """), {"id": r.id})

        # Re-read the real rows: the handle's articles must look exactly like
        # _list_pending_articles() output (key `id`, plus the captured body), and
        # attempt_items only carries article_id. Getting this wrong crashed
        # run_classify() with KeyError: 'id' on the first request after a
        # restart that happened during a classify run.
        arts: list[dict] = []
        if ids:
            from sqlalchemy import bindparam
            from .db import mysql_session as _mysql_session
            with _mysql_session() as ms:
                fetched = ms.execute(
                    text("SELECT id, source, title, link, summary, tags, content "
                         "FROM articles WHERE id IN :ids")
                    .bindparams(bindparam("ids", expanding=True)),
                    {"ids": ids}).fetchall()
            by_id = {int(f.id): dict(f._mapping) for f in fetched}
            arts = [by_id[i] for i in ids if i in by_id]
        if not arts:
            with sqlite_session() as s:
                s.execute(text("""
                    UPDATE tasks SET status='done', finished_at=:now,
                        error='resumed rows no longer exist'
                    WHERE id=:id
                """), {"now": clock.now_naive(), "id": r.id})
            continue

        handle = pl.AttemptHandle(int(r.id), attempt_id, r.source,
                                  "classify", arts)
        with pl._handle_lock:
            pl._active_attempts[int(r.id)] = handle
            pl._active_by_source[r.source] = int(r.id)
        pl._replenish(handle)
        resumed += 1
    return resumed


# ----- Tick loop -----

_stop = threading.Event()
_thread: threading.Thread | None = None


def _tick_loop():
    log.info("scheduler tick loop started")
    while not _stop.is_set():
        try:
            tick()
        except Exception as e:
            log.exception("scheduler tick failed: %s", e)
        for _ in range(60):
            if _stop.is_set():
                return
            time.sleep(1)


def tick() -> None:
    """One pass: re-evaluate all rules and fire the ones that are due."""
    state = load_rules()
    if not state.get("enabled"):
        return
    if not settings.scheduler_autorun:
        # systemd timers own the schedule (see autorun_enabled). Manual
        # triggers still work; nothing fires by itself.
        _note_dormant()
        return
    now = clock.now_naive()
    if _in_peak_window(now):
        return
    from .classifier import read_quota_state
    qs = read_quota_state()

    for rule in state["rules"]:
        if not _is_due(rule, now):
            continue
        if qs and quota_applies(rule):
            # Only the quota-spending rules wait: fetch / curate / purge cost
            # nothing upstream and must keep running when the Token Plan window
            # is spent (on 2026-10-11 the plan cap also silenced the hourly
            # fetch, because the gate used to be evaluated for every rule).
            _record_quota_skip(rule, qs, now)
            continue
        try:
            task_id = _run_rule(rule)
            log.info("scheduler fired rule=%s task=%s", rule["id"], task_id)
        except Exception as e:
            log.exception("rule %s failed: %s", rule["id"], e)
            # Mark the attempt even when it blew up: without this the rule is
            # due again on the very next 60s tick, so a persistent failure
            # (bad source, DB outage) turns into a request every minute.
            _make_synthetic_task(rule, "error", error=str(e))
        finally:
            _record_last_run(rule["id"], now)


def _record_quota_skip(rule: dict, qs: dict, now: datetime) -> None:
    """One synthetic error row per rule per 30 min while the window is spent."""
    last = clock.parse(rule.get("last_quota_skip_at"))
    if last and (clock.as_local(now) - last).total_seconds() < 1800:
        return
    _make_synthetic_task(
        rule, "error",
        error=f"quota exhausted ({qs.get('kind')}); resets at {qs.get('reset_at')}",
        extra={"quota_skip": True})
    update_rule(rule["id"], {"last_quota_skip_at": clock.iso(now)})


_dormant_logged = False


def _note_dormant() -> None:
    """Say once per process why the tick loop is not firing anything."""
    global _dormant_logged
    if _dormant_logged:
        return
    _dormant_logged = True
    log.info("scheduler dormant: SCHEDULER_AUTORUN=0 (systemd timers own the "
             "schedule); rules stay visible and can be triggered manually")


def start() -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    try:
        n = _resume_orphan_tasks()
        if n:
            log.info("scheduler resumed %d orphan task(s) from previous run", n)
    except Exception as e:
        log.warning("resume_orphan_tasks failed: %s", e)
    if not settings.scheduler_autorun:
        log.info("scheduler started in manual-only mode "
                 "(SCHEDULER_AUTORUN=0): systemd timers own the schedule")
    _thread = threading.Thread(target=_tick_loop, name="radar-scheduler",
                               daemon=True)
    _thread.start()


def stop() -> None:
    _stop.set()
    t = _thread
    if t and t.is_alive():
        t.join(timeout=5)


def trigger_now(rule_id: str) -> int:
    state = load_rules()
    rule = next((r for r in state["rules"] if r["id"] == rule_id), None)
    if not rule:
        raise KeyError(rule_id)
    return _run_rule(rule)


def next_run(rule: dict, now: datetime | None = None) -> datetime | None:
    now = now or clock.now_naive()
    if not rule.get("enabled", False):
        return None
    last = rule.get("last_run_at")
    interval = int(rule.get("interval_min", 60))
    if last:
        last_dt = clock.parse(last) or clock.as_local(now)
    else:
        last_dt = clock.as_local(now)
    return last_dt + timedelta(minutes=interval)