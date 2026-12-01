"""FastAPI app: workflows / tasks / attempts / articles / signals.

End-to-end surface for the v3 stack:

  GET  /api/health
  GET  /api/sources
  GET  /api/sidebar                       - jev-style 3-section header
  GET  /api/stats                         - source × category counts
  GET  /api/analytics?days=30             - every figure on the 统计 page
  GET  /api/pipeline/board                - per-item stages + queues (read-only)
  GET  /api/profile                       - learned favorite profile (every 3 days)
  POST /api/calibrate?force=0&dry_run=0   - recalibrate now (free, no LLM)
  GET  /api/spend                         - cumulative LLM cost
  GET  /api/quota
  POST /api/quota/clear
  GET  /api/workflows                     - scheduler state + per-rule next_run
  PUT  /api/workflows
  POST /api/workflows/enabled
  PATCH /api/workflows/rules/{id}
  POST /api/workflows/trigger/{id}
  GET  /api/tasks?limit=&status=&source=  - recent tasks
  GET  /api/tasks/{id}                    - task + its attempts + items
  POST /api/tasks/{id}/retry              - re-run this task's failed items
  GET  /api/tasks/{id}/stream             - SSE
  POST /api/classify
  POST /api/fetch
  POST /api/attention                     - run attention stage ad-hoc
  POST /api/cluster                       - run clusterer ad-hoc
  GET  /api/curation                      - soft-delete stats
  POST /api/curation/scan                 - junk report / apply soft delete
  POST /api/curation/restore              - undo a soft delete
  POST /api/curation/purge                - physical delete past grace window
  GET  /api/enrich                        - original-content capture status
  POST /api/enrich                        - capture + summarize bodies
  GET  /api/articles                      - list (with sort, filter)
  GET  /api/articles/feed                 - curated feeds
                                       (for-you | trending | fresh | attention)
  GET  /api/articles/clusters             - top clusters
  GET  /api/articles/{id}
  GET  /api/articles/{id}/siblings        - other articles in same cluster
  GET  /api/articles/{id}/deepread        - cached close reading (精读)
  POST /api/articles/{id}/deepread/stream - one close reading as SSE
  POST /api/deepread/search               - DeepSeek web search only
  GET  /api/deepread/status               - capability / model / quota
  POST /api/signals                       - record a single event
  POST /api/signals/batch                 - record many events at once
  GET  /api/backfill
  POST /api/backfill/start
  POST /api/backfill/stop
  GET  /api/briefing/audio?date=YYYY-MM-DD     - mp3 stream of the daily briefing
  GET  /api/briefing/audio/status?date=...     - meta (404 if not generated yet)
  GET  /api/briefing/archive                    - list of historical briefings on disk
  GET  /api/briefing/archive/{date}             - one historical briefing + its full item list
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import bindparam, text
from sse_starlette.sse import EventSourceResponse

from .db import sqlite_session, mysql_session
from . import clock
from .models import Task, Attempt, AttemptItem
from . import fetchers, attention, clusterer, curation, enrich, schema, personalize
from . import retry
from . import analytics
from . import pipeline_board
from . import scheduler as sched
import radar as pl
from .config import settings
from .signals import (
    EventIn as SignalEventIn,
    record_event,
    record_events_batch,
    session_article_state,
    session_starred_ids,
)


# The front-end (Vite dev server, ports below) proxies /api, so it needs no
# CORS at all. `allow_origins=["*"]` on an unauthenticated 0.0.0.0 API means any
# page the operator happens to visit could POST /api/curation/purge
# (confirm=true) or /api/backfill/stop from the browser — a tunnel or VPN does
# not protect cross-origin requests. Keep the list to the origins you actually
# serve; override with CORS_ORIGINS="https://a,https://b" when the setup changes.
_DEFAULT_CORS_ORIGINS = [
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:8181",
    "http://127.0.0.1:8181",
]
_cors_origins = [o.strip() for o in os.getenv(
    "CORS_ORIGINS", ",".join(_DEFAULT_CORS_ORIGINS)).split(",") if o.strip()]

app = FastAPI(title="Radar Pipeline", version="3.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _init():
    from .db import sqlite_engine, Base
    Base.metadata.create_all(sqlite_engine)
    try:
        schema.ensure_curation_schema(verbose=True)
        schema.ensure_score_schema(verbose=True)
        schema.ensure_classify_schema(verbose=True)
        schema.ensure_storage_hygiene_schema(verbose=True)
        # 精读 cache lives in MySQL next to the articles. Imported here so a
        # deployment without the agent harness still boots the rest of the app.
        from .deepread.store import ensure_schema as ensure_deepread_schema
        ensure_deepread_schema(verbose=True)
    except Exception as e:  # never block boot on a migration failure
        print(f"[api] schema ensure failed: {e}", file=__import__("sys").stderr)
    sched.start()


@app.on_event("shutdown")
def _shutdown():
    sched.stop()


# ----- Schemas -----

class FetchRequest(BaseModel):
    source: str = "SAP-RSS"
    limit_per_feed: int = 50
    days_lookback: int = 30


class ClassifyRequest(BaseModel):
    source: str
    limit: int = 20
    only_unclassified: bool = True
    require_content: bool = False   # only rows whose original was captured
    upgrade_stale: bool = False     # re-classify teaser-scored rows that now
                                    # have a captured body (see schema.upgrade_filter)
    body_chars: Optional[int] = None  # override CLASSIFY_BODY_CHARS for this run
    prompt_version: Optional[str] = None  # with upgrade_stale: also re-score
                                          # rows written by a different prompt
    backfill_extract: bool = False   # legacy rows: body stored, digest missing


class RulePatch(BaseModel):
    enabled: Optional[bool] = None
    interval_min: Optional[int] = None
    batch: Optional[int] = None
    limit_per_feed: Optional[int] = None
    days_lookback: Optional[int] = None
    only_unclassified: Optional[bool] = None
    only_failed: Optional[bool] = None
    # Without this field the in-app default (`bool(rule.get(...))` → False) could
    # never be corrected from the UI, which is exactly how a scheduler.json that
    # predates the key ended up classifying teasers forever.
    require_content: Optional[bool] = None
    grace_days: Optional[int] = None


class SchedulerToggle(BaseModel):
    enabled: bool


# ----- Health / meta -----

@app.get("/api/health")
def health():
    return {"status": "ok", "time": clock.iso(clock.now()), "timezone": settings.timezone}


@app.get("/api/sources")
def list_sources():
    return {
        "fetchers": list(fetchers.REGISTRY.keys()),
        "schema_columns": [
            "id", "source", "title", "link", "link_text", "pub_date",
            "summary", "tags", "category", "seq", "created_at", "updated_at",
        ],
    }


@app.get("/api/sidebar")
def sidebar_state():
    """Aggregated jev-style sidebar data.

    Returns in one round-trip:
      - sources:    per-source volume + classified/unclassified counts
      - workflows:  enabled + next_run_at per rule
      - summary:    totals
    """
    sources: list[dict] = []
    try:
        with mysql_session() as s:
            # `unclassified` counts only rows a classify run can actually pick
            # up (live + not a 403/404 body failure). It used to be a raw
            # `category IS NULL` count, which is why the band showed "79 待分类"
            # while the worker reported nothing to do.
            rows = s.execute(text(f"""
                SELECT a.source,
                       COUNT(*) AS total,
                       SUM(CASE WHEN a.category IS NULL OR a.category='' THEN 1 ELSE 0 END) AS unclassified_raw,
                       SUM(CASE WHEN (a.category IS NULL OR a.category='')
                                 AND {schema.eligible('a')} THEN 1 ELSE 0 END) AS unclassified,
                       AVG(a.attention_score) AS avg_attention,
                       AVG(a.novelty_signal) AS avg_novelty,
                       AVG(a.user_signal_score) AS avg_user_signal
                FROM articles a
                WHERE {schema.live('a')}
                GROUP BY a.source
                ORDER BY total DESC
            """)).fetchall()
            def _avg(v):
                """AVG over an all-NULL input is NULL, and that is information:
                「从未评估」 must not travel as 0 (a real, measured zero)."""
                return None if v is None else round(float(v), 3)

            sources = [
                {
                    "name": r.source,
                    "total": int(r.total),
                    "unclassified": int(r.unclassified or 0),
                    "unclassified_raw": int(r.unclassified_raw or 0),
                    "avg_attention": _avg(r.avg_attention),
                    "avg_novelty": _avg(r.avg_novelty),
                    "avg_user_signal": _avg(r.avg_user_signal),
                }
                for r in rows
            ]
    except Exception as e:
        print(f"[api] sidebar MySQL query failed: {e}", file=__import__('sys').stderr)

    rules: list[dict] = []
    try:
        state = sched.load_rules()
        rules = [
            {
                "id": r["id"],
                "kind": r["kind"],
                "source": r["source"],
                "enabled": bool(r.get("enabled", False)),
                "interval_min": int(r.get("interval_min", 60)),
            }
            for r in state.get("rules", [])
        ]
    except Exception:
        pass

    enabled_rules = sum(1 for r in rules if r["enabled"])
    return {
        "sources": sources,
        "rules": rules,
        "summary": {
            "total_articles": sum(s["total"] for s in sources),
            "total_unclassified": sum(s["unclassified"] for s in sources),
            "enabled_rules": enabled_rules,
            "total_rules": len(rules),
            "fetchers": list(fetchers.REGISTRY.keys()),
        },
    }


@app.get("/api/stats")
def stats():
    with mysql_session() as s:
        by_source = s.execute(text(
            f"SELECT source, COUNT(*) c FROM articles WHERE {schema.live()} "
            "GROUP BY source"
        )).fetchall()
        by_cat = s.execute(text(
            f"SELECT COALESCE(category, '(unclassified)') c, COUNT(*) n "
            f"FROM articles WHERE {schema.live()} GROUP BY category"
        )).fetchall()
    return {
        "by_source": [dict(r._mapping) for r in by_source],
        "by_category": [dict(r._mapping) for r in by_cat],
    }


@app.get("/api/analytics")
def analytics_state(days: int = Query(30, ge=analytics.WINDOW_MIN, le=analytics.WINDOW_MAX)):
    """Every figure on the 统计 page in one round trip.

    One request rather than ten: one instant of a live corpus, one failure
    surface, and each block still reports its own error (analytics.collect),
    so a dead query dims one figure instead of blanking the page.

    Read-only by construction: no path under analytics writes to MySQL,
    SQLite or the filesystem.
    """
    return analytics.collect(days=days)


@app.get("/api/pipeline/board")
def pipeline_board_state(limit: int = 30, status: str = "all"):
    """Per-item pipeline board for the 管线 page.

    Fetch is a batch, but classify / score / cluster are per article: this is
    the one read-only payload that carries every queue count, the latest
    classify run, and each row's four stage states. It replaces a fan-out of
    task + article requests that could never agree on the same instant.

    ``limit`` is clamped to 1..80 in the module (not 422ed) and ``status`` is
    whitelisted to all|pending|failed; an unknown status renders "all". No
    value from this query string is interpolated into SQL.

    Every block fails on its own (queue → null, items → [], run → null), so a
    dead MySQL or a missing article_clusters table still answers 200 and lets
    the frontend render "unknown" instead of a blank page.
    """
    return pipeline_board.get_board(limit=limit, status=status)


@app.get("/api/spend")
def spend_stats():
    from .classifier import get_classifier
    return get_classifier().cache_stats()


@app.get("/api/quota")
def quota_status():
    from .classifier import read_quota_state, QUOTA_STATE_PATH
    qs = read_quota_state()
    return {
        "exhausted": qs is not None,
        "state_file": str(QUOTA_STATE_PATH),
        "state": qs,
    }


@app.post("/api/quota/clear")
def quota_clear():
    from .classifier import clear_quota_state
    clear_quota_state()
    return {"cleared": True}


# ----- Pipeline health (the spine's server-side verdict) -----

@app.get("/api/health/pipeline")
def pipeline_health():
    """Per-stage spine facts: last activity, staleness vs the promised interval.

    /jobs 的管线脊柱从这两个事实回答「管线通不通」：
      latest  — 该阶段最近一次活动（空跑也算，timer 开火本身就是事实）；
      stale   — 现在 − latest > 承诺间隔 × 2（宽限倍数容忍错峰窗口）。
    followup 阶段（rank/cluster）没有 timer，由 classify 触发，永远不会
    stale —— 它们只有「完成」与「失败」两态。手工/回填运行不算在 staleness
    判定里：它们不是节拍的一部分。

    承诺间隔取自规则的 interval_min，而真正开火的是 systemd 定时器：规则
    必须承诺得不比 timer 慢（tests/test_scheduler_logic.py 把关），否则宽限
    比真实节拍还短，健康阶段会周期性被判成断流。
    """
    state = sched.load_rules()
    interval_by_kind: dict[str, int] = {}
    for r in state["rules"]:
        if not r.get("enabled"):
            continue
        iv = int(r.get("interval_min") or 0)
        if iv <= 0:
            continue
        k = r["kind"]
        prev = interval_by_kind.get(k)
        interval_by_kind[k] = iv if prev is None else min(prev, iv)
    # followup 阶段不被 timer 拥有，没有「应该多久跑一次」这回事。
    for k in ("rank", "cluster"):
        interval_by_kind.pop(k, None)

    with sqlite_session() as s:
        rows = s.execute(text("""
            SELECT kind, MAX(started_at) latest FROM tasks
            WHERE status IN ('done', 'running')
            GROUP BY kind
        """)).fetchall()
        # SQLite 禁止在 GROUP BY 里引用 MAX 别名：错误行的"每种最新一次"
        # 交给 Python 归并，错误行总量有限（百级），排序扫一遍即可。
        errs = s.execute(text("""
            SELECT kind, started_at at, error FROM tasks
            WHERE status = 'error'
            ORDER BY id DESC
        """)).fetchall()
    last_error: dict[str, dict] = {}
    for r in errs:
        k = r.kind
        if k not in last_error or str(r.at) > str(last_error[k]["at"]):
            last_error[k] = {"at": r.at, "error": (r.error or "")[:160]}

    now = clock.now_naive()
    stages: dict[str, dict] = {}
    union = set(r.kind for r in rows) | set(last_error)
    for k in union:
        latest = next((r.latest for r in rows if r.kind == k), None)
        age_min = None
        if latest:
            # tasks 行是 naive 北京墙钟；归到同一种 naive 再做差。
            dt = clock.as_local_naive(clock.parse(latest))
            if dt:
                age_min = round((now - dt).total_seconds() / 60)
        iv = interval_by_kind.get(k)
        stale = bool(iv and age_min is not None and age_min > iv * 2)
        err = last_error.get(k)
        stages[k] = {
            "latest": clock.iso(clock.parse(latest)) if latest else None,
            "age_min": age_min,
            "interval_min": iv,
            "stale": stale,
            "last_error": err,
        }
    return {"now": clock.iso(now), "stages": stages}


# ----- Scheduler / workflow API -----

@app.get("/api/workflows")
def workflows_get():
    state = sched.load_rules()
    now = clock.now_naive()
    for r in state["rules"]:
        nr = sched.next_run(r, now)
        r["next_run_at"] = clock.iso(nr) if nr else None
    # `enabled` is the operator's switch; `autorun` says whether the process may
    # actually fire rules by itself. The UI needs both to explain why a switched
    # "on" scheduler still does nothing (systemd timers own the schedule).
    state["autorun"] = bool(settings.scheduler_autorun)
    state["effective"] = sched.autorun_enabled(state)
    return state


@app.put("/api/workflows")
def workflows_put(state: dict):
    if "rules" not in state or not isinstance(state["rules"], list):
        raise HTTPException(400, "state must have a 'rules' array")
    for r in state["rules"]:
        for k in ("id", "kind", "source", "interval_min"):
            if k not in r:
                raise HTTPException(400, f"rule missing required field: {k}")
        if r["kind"] not in ("fetch", "classify", "curate", "purge",
                             "enrich", "calibrate"):
            raise HTTPException(400, f"rule {r['id']} has invalid kind: {r['kind']}")
    sched.save_rules(state)
    return {"saved": True, "rules": len(state["rules"])}


@app.post("/api/workflows/enabled")
def workflows_set_enabled(body: SchedulerToggle):
    state = sched.load_rules()
    state["enabled"] = body.enabled
    sched.save_rules(state)
    return {"enabled": body.enabled, "autorun": bool(settings.scheduler_autorun),
            "effective": bool(body.enabled and settings.scheduler_autorun)}


@app.patch("/api/workflows/rules/{rule_id}")
def workflows_patch_rule(rule_id: str, patch: RulePatch):
    update = {k: v for k, v in patch.model_dump().items() if v is not None}
    if not update:
        raise HTTPException(400, "no fields to update")
    new_rule = sched.update_rule(rule_id, update)
    if not new_rule:
        raise HTTPException(404, f"rule not found: {rule_id}")
    return new_rule


@app.post("/api/workflows/trigger/{rule_id}")
def workflows_trigger(rule_id: str):
    state = sched.load_rules()
    rule = next((r for r in state["rules"] if r["id"] == rule_id), None)
    if not rule:
        raise HTTPException(404, f"rule not found: {rule_id}")

    # Manual triggers used to bypass the quota gate the scheduler tick applies:
    # clicking Run on a classify rule during a spent Token Plan created a batch
    # whose every item failed with 2067. Refuse up front, with the same shape
    # the classify endpoint returns, so the UI can say when the window resets.
    from .classifier import read_quota_state
    qs = read_quota_state()
    if qs and sched.quota_applies(rule):
        raise HTTPException(
            status_code=503,
            detail={
                "quota_exhausted": True,
                "kind": qs["kind"],
                "code": qs["code"],
                "reset_at": qs["reset_at"],
                "message": qs["message"],
            },
        )

    task_id = sched.trigger_now(rule_id)
    if not task_id:
        # classify returns 0 when the queue is empty. That is a no-op, not a
        # failure: say so instead of making the UI guess between quota window
        # and "被错峰窗口挡住".
        return {"task_id": 0, "noop": True,
                "message": f"规则 {rule_id} 没有可处理的数据，本次未提交任务。"}
    return {"task_id": task_id, "message": f"已按规则 {rule_id} 提交任务 #{task_id}。"}


# ----- Task / attempt API -----

# Timestamp columns that come back from SQLite as plain strings (raw SQL text()
# queries skip type coercion), so they need the same Beijing-offset treatment as
# real datetimes.
_TS_KEYS = frozenset({"started_at", "finished_at", "updated_at", "created_at",
                      "pub_date", "last_seen_at", "content_fetched_at"})


def _localize_times(d: dict) -> dict:
    for k, v in list(d.items()):
        if k in _TS_KEYS and isinstance(v, str) and v:
            dt = clock.parse(v)
            if dt is not None:
                d[k] = clock.iso(dt)
    return d


def _row_with_extra(row) -> dict:
    # Task/attempt rows are stored as naive Beijing wall clock; hand the client
    # an offset so a browser in any time zone renders the right instant.
    d = _localize_times(clock.to_jsonable(dict(row)))
    raw = d.pop("extra", None)
    if raw and isinstance(raw, str):
        try:
            d["extra"] = json.loads(raw)
        except Exception:
            d["extra"] = None
    elif raw is None:
        d["extra"] = None
    return d


@app.get("/api/tasks")
def list_tasks(
    limit: int = 50,
    status: Optional[str] = None,
    source: Optional[str] = None,
    kind: Optional[str] = None,
):
    where = ["1=1"]
    params: dict = {"lim": limit}
    if status:
        where.append("status = :st")
        params["st"] = status
    if source:
        where.append("source = :src")
        params["src"] = source
    if kind:
        where.append("kind = :k")
        params["k"] = kind
    with sqlite_session() as s:
        rows = s.execute(text(f"""
            SELECT id, workflow_id, workflow_name, source, kind, status,
                   total, processed, failed,
                   started_at, finished_at, error, extra
            FROM tasks WHERE {' AND '.join(where)}
            ORDER BY id DESC LIMIT :lim
        """), params).fetchall()
    return [_row_with_extra(r._mapping) for r in rows]


@app.get("/api/tasks/{task_id}")
def get_task(task_id: int):
    with sqlite_session() as s:
        task = s.execute(text("""
            SELECT id, workflow_id, workflow_name, source, kind, status,
                   total, processed, failed,
                   started_at, finished_at, error, extra
            FROM tasks WHERE id=:id
        """), {"id": task_id}).first()
        if not task:
            raise HTTPException(404, "task not found")
        attempts = s.execute(text("""
            SELECT id, attempt_no, status, started_at, finished_at, error, extra
            FROM attempts WHERE task_id=:id ORDER BY attempt_no ASC
        """), {"id": task_id}).fetchall()
        items = s.execute(text("""
            SELECT id, attempt_id, article_id, title, status,
                   score_attention, score_novelty, score_useful, score_rec,
                   category, cluster_hint, audience_tags,
                   rationale, summary_zh, error, updated_at
            FROM attempt_items WHERE task_id=:id ORDER BY id ASC
        """), {"id": task_id}).fetchall()
    return {
        "task": _row_with_extra(task._mapping),
        "attempts": [_row_with_extra(a._mapping) for a in attempts],
        "items": [_localize_times(clock.to_jsonable(dict(r._mapping))) for r in items],
    }


@app.post("/api/tasks/{task_id}/retry")
def retry_task_endpoint(task_id: int):
    """Re-run one failed task from its own record.

    The UI's failure inbox knows only the task row, so this is the endpoint it
    should call. Rebuilding the run here (same source, same stage, same selection
    mode, only the articles whose item failed) is what stops a Vibe-Coding
    failure from being retried against SAP-RSS with `require_content=True` — the
    old path that answered "no pending articles for this source/filter".
    """
    try:
        outcome = retry.retry_task(task_id)
    except retry.TaskNotFound as e:
        raise HTTPException(404, str(e))
    except retry.RetryNotPossible as e:
        raise HTTPException(409, detail=e.detail)
    return outcome.as_dict()


@app.get("/api/tasks/{task_id}/stream")
async def stream_task(task_id: int):
    q = pl.subscribe(task_id)
    async def event_gen():
        try:
            while True:
                try:
                    evt = await asyncio.get_event_loop().run_in_executor(None, q.get, True, 30)
                except Exception:
                    yield {"event": "ping", "data": json.dumps({"t": time.time()})}
                    continue
                yield {"event": "msg", "data": json.dumps(evt, default=str)}
                if evt.get("type") == "task_done":
                    break
        finally:
            pl.unsubscribe(task_id, q)
    return EventSourceResponse(event_gen())


@app.post("/api/classify")
def trigger_classify(req: ClassifyRequest):
    from .classifier import read_quota_state
    qs = read_quota_state()
    if qs:
        raise HTTPException(
            status_code=503,
            detail={
                "quota_exhausted": True,
                "kind": qs["kind"],
                "code": qs["code"],
                "reset_at": qs["reset_at"],
                "message": qs["message"],
            },
        )
    task_id = pl.run_classify(req.source, req.limit, req.only_unclassified,
                              req.require_content,
                              upgrade_stale=req.upgrade_stale,
                              body_chars=req.body_chars,
                              prompt_version=req.prompt_version,
                              missing_extract=req.backfill_extract)
    if not task_id:
        # 404 is the right status (the backfill script uses it to stop), but the
        # body has to say *why*. A bare "no pending articles" made an empty
        # capture queue, an already-classified source and a wrong filter look
        # identical in the Jobs page notice.
        if req.upgrade_stale:
            why = "没有需要升级重跑的条目（可能都已用全文或当前提示词处理过）"
        elif req.backfill_extract:
            why = "没有缺少摘要的历史条目"
        elif req.require_content:
            why = "没有已抓到原文的待分类条目（先跑「抓原文」，或关闭「只分全文」）"
        else:
            why = "没有待分类条目"
        raise HTTPException(404, detail={
            "code": "nothing_to_retry",
            "message": f"{req.source}：{why}。",
            "source": req.source,
        })
    with sqlite_session() as s:
        total = s.execute(text("SELECT total FROM tasks WHERE id=:id"),
                          {"id": task_id}).scalar()
    return {"task_id": task_id, "total": total}


@app.post("/api/fetch")
def trigger_fetch(req: FetchRequest):
    fn = fetchers.REGISTRY.get(req.source)
    if not fn:
        raise HTTPException(400, f"unknown source: {req.source}")
    started_at = clock.now_naive()
    try:
        result = fn(days_lookback=req.days_lookback,
                    limit_per_feed=req.limit_per_feed)
    except Exception as e:
        sched.record_run("fetch", req.source, status="error", error=str(e),
                         trigger="api", total=0, started_at=started_at)
        raise HTTPException(500, f"fetch failed: {e}")
    # A manual/API fetch used to leave no trace in the Jobs page at all: only
    # the in-process scheduler wrote a synthetic row, so the UI's picture of
    # "when did we last fetch" was wrong half the time. The counts go into
    # `extra` flat, the same shape fetch_sources.py writes — the Jobs matrix
    # reads them to size the run's bar.
    sched.record_run("fetch", req.source, status="done", trigger="api",
                     stats=dict(result), total=int(result.get("fetched", 0) or 0),
                     processed=int(result.get("inserted", 0) or 0),
                     started_at=started_at)
    return result


@app.post("/api/attention")
def trigger_attention(source: Optional[str] = None,
                      limit: int = 1000):
    """Run the attention stage for a source (or all sources if None).

    Recomputes corpus-relative novelty + topic heat for rows missing them,
    rolls up behavior signals, and re-ranks. Lexical and local: this endpoint
    no longer spends LLM quota (the embedding path it used to call could never
    succeed — see radar/lexical.py).
    """
    return attention.run_attention_pass(limit=limit, source=source)


@app.get("/api/profile")
def profile_get():
    """The learned favorite profile (weights, category affinities, audit trail).

    Read-only. With no profile yet this explains why (needs MIN_STARS) instead
    of returning 404: "not enough favorites" is a state, not a missing route.
    """
    return personalize.profile_summary()


@app.post("/api/calibrate")
def calibrate_now(force: int = 0, dry_run: int = 0):
    """Recalibrate the preference profile now (free: no LLM, no network).

    The 3-day systemd timer calls the same code path. force=1 ignores the
    "no new favorites" / 66-hour guards; dry_run=1 returns the candidate
    report without writing the profile or personal_score.
    """
    try:
        return personalize.calibrate(apply=not bool(dry_run),
                                     force=bool(force))
    except personalize.CalibrationBusy:
        raise HTTPException(409, "另一次偏好校准正在进行，请稍后重试。")


@app.post("/api/cluster")
def trigger_cluster(min_members: int = 1,
                    source: Optional[str] = None,
                    limit: Optional[int] = None):
    return clusterer.run_clusterer(min_members=min_members,
                                   source=source, limit=limit)


# ----- Curation (junk detection / soft delete / purge) -----

class CurationScanRequest(BaseModel):
    source: Optional[str] = None
    limit: int = 5000
    dry_run: bool = True
    reasons: Optional[list[str]] = None


class CurationRestoreRequest(BaseModel):
    ids: Optional[list[int]] = None
    reason: Optional[str] = None
    all: bool = False


class PurgeRequest(BaseModel):
    grace_days: int = 7
    limit: int = 5000
    with_signals: bool = False
    confirm: bool = False
    dry_run: bool = False


class EnrichRequest(BaseModel):
    source: Optional[str] = None
    limit: int = 10
    force: bool = False
    only_failed: bool = False
    recover_only: bool = False   # only rows curation marked as 原文丢失


@app.get("/api/curation")
def curation_state():
    """How many rows are marked deleted, by reason, and what a purge would take."""
    return curation.stats()


@app.post("/api/curation/scan")
def curation_scan(req: CurationScanRequest):
    """Read-only junk report. Default dry_run=true — nothing is written."""
    if req.dry_run:
        return curation.scan(source=req.source, limit=req.limit)
    return curation.apply(source=req.source, limit=req.limit,
                          reasons=tuple(req.reasons) if req.reasons else None)


@app.post("/api/curation/restore")
def curation_restore(req: CurationRestoreRequest):
    if not req.ids and not req.reason and not req.all:
        raise HTTPException(400, "pass ids=[...], reason=..., or all=true")
    n = curation.restore(ids=req.ids, reason=req.reason, all_deleted=req.all)
    return {"restored": n}


@app.post("/api/curation/purge")
def curation_purge(req: PurgeRequest):
    """Physical delete of rows soft-deleted longer than grace_days."""
    if not req.confirm and not req.dry_run:
        raise HTTPException(400, "purge needs confirm=true (irreversible)")
    return curation.purge(grace_days=req.grace_days, limit=req.limit,
                          with_signals=req.with_signals, dry_run=req.dry_run)


# ----- Original-content capture (Firecrawl first, HTTP fallback) -----

@app.get("/api/enrich")
def enrich_state():
    state = enrich.job_state()
    return {
        **state,
        "firecrawl_configured": bool(settings.firecrawl_api_key),
        "content_dir": str(settings.content_dir),
    }


@app.post("/api/enrich")
def enrich_start(req: EnrichRequest):
    """Capture + summarize the original body for articles that lack one.

    Runs in a daemon thread; poll GET /api/enrich for the result.
    """
    return enrich.start_job(source=req.source, limit=req.limit,
                            force=req.force, only_failed=req.only_failed,
                            recover_only=req.recover_only)


# ----- Articles -----

def _article_columns(s, *, include_content: bool) -> tuple[str, set[str]]:
    """Resolve SELECT column list dynamically based on what the table has.

    Returns (select_sql, set_of_existing_columns).
    """
    cols = schema.capabilities()

    base = ["id", "source", "title", "link", "link_text", "pub_date",
            "summary", "tags", "category", "seq"]
    if "recommendation" in cols:
        base += ["development_value", "novelty", "usefulness", "recommendation"]
    if "attention_score" in cols:
        base += ["attention_score", "audience_tags", "cluster_hint",
                 "cluster_label", "cluster_rank", "novelty_signal",
                 "user_signal_score", "rank_score"]
    if "topic_heat" in cols:
        base.append("topic_heat")
    if "personal_score" in cols:
        base.append("personal_score")
    if "summary_zh" in cols:
        base.append("summary_zh")
    if "category_options" in cols:
        base.append("category_options")
    if include_content:
        base += ["content", "content_lines", "markdown_len"]
        for opt in ("content_summary", "content_status", "content_source",
                    "content_fetched_at", "fetch_status"):
            if opt in cols:
                base.append(opt)
    return ", ".join(base), cols


def _serialize_article(row: dict, include_content: bool = False) -> dict:
    """Shape one article row for the API.

    `include_content` is for the detail route only: the captured body is
    thousands of characters and must not ride along on every list response.
    Dropping it unconditionally is why the reading page could never show
    「原文（完整 markdown）」 even for the 4,600+ rows whose body we had.
    """
    row = clock.to_jsonable(row)
    if "category_options" in row and isinstance(row["category_options"], str):
        try:
            row["category_options"] = json.loads(row["category_options"])
        except Exception:
            row["category_options"] = []
    if "audience_tags" in row and isinstance(row["audience_tags"], str):
        try:
            row["audience_tags"] = json.loads(row["audience_tags"])
        except Exception:
            row["audience_tags"] = []
    # Compute confidence from category_options entropy if missing.
    opts = row.get("category_options")
    if isinstance(opts, list) and opts:
        probs = [max(float(o.get("probability", 0) or 0), 1e-9) for o in opts]
        n = len(probs)
        if n <= 1:
            row["confidence"] = 1.0
        else:
            ent = -sum(p * math.log(p) for p in probs)
            max_ent = math.log(n)
            row["confidence"] = round(max(0.0, 1.0 - ent / max_ent), 3) if max_ent > 0 else 1.0
    # No options ⇒ confidence was never computed: leave the key out so the UI
    # renders absence instead of a fake 0.
    if not include_content:
        row.pop("content", None)
    return row


# Stable tiebreak for every ordering. Without it, MySQL is free to return any
# row order it likes when the leading key is a tie — and when `rank_score` is
# NULL for the whole table (attention never ran) *every* row is a tie, so
# `ORDER BY rank_score DESC` degenerated into a backward scan of
# `idx_articles_rank`, i.e. descending id. That is why the leftover "verify"
# row (id 16369) was the first SAP-RSS article the UI showed.
_TIEBREAK = "pub_date DESC, id DESC"


def _rank_order(sort: str, cols: set[str]) -> str:
    """Deterministic, NULL-last ordering for a score column."""
    metric = {
        "rank_score": "rank_score",
        "personal": "personal_score",
        "rec": "recommendation",
        "attention": "attention_score",
        "novelty": "novelty_signal",
        "heat": "topic_heat",
        "user": "user_signal_score",
    }.get(sort)
    if sort == "pub_date" or metric is None:
        return _TIEBREAK
    if metric not in cols:
        return _TIEBREAK
    # `col IS NULL` sorts 0 (has value) before 1 (NULL) → unranked rows last.
    return f"{metric} IS NULL ASC, {metric} DESC, {_TIEBREAK}"


def _annotate_read_state(items: list[dict], session: Optional[str]) -> list[dict]:
    """Attach `viewed` / `starred` flags to each item based on the session's
    reading history. No-op when `session` is empty.

    The flags are read by the list/feed/cluster endpoints; the search endpoint
    does the same after ranking. Stamping every row keeps the rest of the
    pipeline (frontend, sort, pagination) ignorant of where the data came from.

    Without a session the flags are left *absent*, not stamped `false`: `false`
    is a claim ("unread", "not starred") that this endpoint cannot make when it
    has not been told whose reading history to consult. The session-less
    callers (dashboard, briefing) were making that claim about rows the reader
    had in fact starred; absent is what the frontend already renders as
    "unknown".
    """
    if not session or not items:
        return items
    state = session_article_state(session)
    for it in items:
        s = state.get(int(it.get("id") or 0))
        it["viewed"] = bool(s and s.get("viewed"))
        it["starred"] = bool(s and s.get("starred"))
    return items


def _stmt(sql: str, params: dict):
    """`text()` plus expanding bindparams for list-valued parameters.

    `articles.id IN :sids` needs ``expanding=True`` or SQLAlchemy passes the
    whole list to the driver as a single scalar. Callers reuse the same
    `params` dict for `execute`.
    """
    stmt = text(sql)
    for key, value in params.items():
        if isinstance(value, (list, tuple, set)):
            stmt = stmt.bindparams(bindparam(key, expanding=True))
    return stmt


# Read-state filters use a subquery on `user_signals`. That table is small —
# it only ever grows with this device's own events — but note it is indexed on
# (article_id, ts) and (event, ts) only: `session` is not indexed
# (scripts/migrate_v3_signals.py), so these EXISTS probes scan it. The starred
# set is not probed per row: it is resolved once per request by
# `session_starred_ids` and passed as an IN list.
_SESSION_USER_SIGNALS = (
    "user_signals u "
    "WHERE u.session = :sess AND u.article_id = articles.id"
)


@app.get("/api/articles")
def list_articles(
    source: Optional[str] = None,
    category: Optional[str] = None,
    cluster_hint: Optional[str] = None,
    min_rec: float = 0.0,
    min_attention: float = 0.0,
    limit: int = 50,
    offset: int = 0,
    sort: str = "rank_score",  # rank_score | rec | attention | pub_date
    session: Optional[str] = None,
    unread: int = 0,   # 1 = only rows this session has not opened
    starred: int = 0,  # 1 = only rows this session has starred
):
    with mysql_session() as s:
        select_cols, cols = _article_columns(s, include_content=False)

        where = [schema.eligible(),
                 "category IS NOT NULL AND category <> ''"]
        params: dict = {"lim": limit, "off": offset}
        if source:
            where.append("source = :src"); params["src"] = source
        if category:
            where.append("category = :cat"); params["cat"] = category
        if cluster_hint:
            where.append("cluster_hint = :ch"); params["ch"] = cluster_hint
        if min_rec > 0 and "recommendation" in cols:
            where.append("recommendation >= :minr"); params["minr"] = min_rec
        if min_attention > 0 and "attention_score" in cols:
            where.append("attention_score >= :mina"); params["mina"] = min_attention
        # Read-state filters need a session — without one they are silently
        # ignored so an old client (no `session`) still gets a result.
        if (unread or starred) and session:
            params["sess"] = session[:64]
            if unread:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM " + _SESSION_USER_SIGNALS + " "
                    "AND u.event IN ('view','open'))"
                )
            if starred:
                star_ids = session_starred_ids(session)
                if not star_ids:
                    return []          # 只看收藏, and nothing is starred
                where.append("articles.id IN :sids")
                params["sids"] = star_ids

        order = _rank_order(sort, cols)

        rows = s.execute(_stmt(f"""
            SELECT {select_cols} FROM articles
            WHERE {' AND '.join(where)}
            ORDER BY {order}
            LIMIT :lim OFFSET :off
        """, params), params).fetchall()
    items = [_serialize_article(dict(r._mapping)) for r in rows]
    return _annotate_read_state(items, session)


_ATTENTION_CACHE: dict = {"at": 0.0, "present": False}


def _attention_present() -> bool:
    """Whether any row has an attention_score (cached 60s).

    `feed=fresh` filters on attention_score >= 0.3. While the attention stage
    has never run, that filter makes the feed provably empty; we drop it and say
    so in the response instead of pretending the user's filters emptied it.
    """
    now = time.time()
    if now - _ATTENTION_CACHE["at"] < 60:
        return bool(_ATTENTION_CACHE["present"])
    present = False
    try:
        with mysql_session() as s:
            present = bool(s.execute(text(
                "SELECT EXISTS(SELECT 1 FROM articles WHERE attention_score IS NOT NULL)"
            )).scalar())
    except Exception:
        present = False
    _ATTENTION_CACHE.update({"at": now, "present": present})
    return present


@app.get("/api/articles/feed")
def articles_feed(
    feed: str = "for-you",  # for-you | trending | fresh | attention | starred
    source: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 30,
    session: Optional[str] = None,
    unread: int = 0,
    starred: int = 0,
):
    """Curated feeds:

      for-you    — personal_score after a 3-day favorite calibration,
                   rank_score before one exists (then rec/attention/date)
      trending   — recent + high attention (popular now)
      fresh      — most recent published, with attention > 0.3 once attention
                   has run at all
      attention  — highest attention_score, any date
      starred    — rows this session has starred (needs `session`)
    """
    with mysql_session() as s:
        _, cols = _article_columns(s, include_content=False)

        base_where = [schema.eligible(),
                      "category IS NOT NULL AND category <> ''"]
        params: dict = {"lim": limit}
        if source:
            base_where.append("source = :src"); params["src"] = source
        # The reading page always sends `category`; without this it was silently
        # ignored on every feed (only /api/articles honoured it).
        if category:
            base_where.append("category = :cat"); params["cat"] = category

        if feed == "for-you":
            # 推荐 is where the learned preference belongs. COALESCE covers the
            # window between a classify batch and its rank followup: a brand-new
            # row without personal_score is ordered by its generic score, not
            # pushed to the bottom. Other feeds stay generic on purpose.
            if "personal_score" in cols and personalize.profile_active():
                order = ("COALESCE(personal_score, rank_score) IS NULL ASC, "
                         "COALESCE(personal_score, rank_score) DESC, " + _TIEBREAK)
            else:
                order = _rank_order("rank_score", cols)
            if "rank_score" not in cols:
                order = ("(COALESCE(attention_score,0)*0.4 + COALESCE(novelty_signal,0)*0.3 "
                         f"+ COALESCE(user_signal_score,0)*0.3) DESC, {_TIEBREAK}")
        elif feed == "trending":
            order = ("(COALESCE(attention_score,0) * (1.0 / (1.0 + "
                     "DATEDIFF(NOW(), COALESCE(pub_date, NOW())))) ) DESC, "
                     f"{_TIEBREAK}")
            base_where.append("pub_date >= DATE_SUB(NOW(), INTERVAL 7 DAY)")
        elif feed == "fresh":
            order = _TIEBREAK
            if "attention_score" in cols and _attention_present():
                base_where.append("attention_score >= 0.3")
        elif feed == "attention":
            order = _rank_order("attention", cols)
        elif feed == "starred":
            # Stars are personal: the feed is empty without a session, and the
            # order is the latest star first (newest thing I cared about).
            if not session:
                return []
            star_ids = session_starred_ids(session)
            if not star_ids:
                return []
            order = ("(SELECT MAX(ts) FROM user_signals "
                     "WHERE session = :sess AND article_id = articles.id "
                     "AND event = 'star') DESC, " + _TIEBREAK)
            params["sess"] = session[:64]
            params["sids"] = star_ids
            base_where.append("articles.id IN :sids")
        else:
            raise HTTPException(400, f"unknown feed: {feed}")

        # Read-state filters apply on top of any feed. `starred` is redundant on
        # the starred feed itself (that feed *is* the filter), but `unread` is
        # not: 未读 + 已收藏 has to compose like it does on every other tab.
        if (unread or starred) and session:
            params.setdefault("sess", session[:64])
            if unread:
                base_where.append(
                    "NOT EXISTS (SELECT 1 FROM " + _SESSION_USER_SIGNALS + " "
                    "AND u.event IN ('view','open'))"
                )
            if starred and feed != "starred":
                star_ids = session_starred_ids(session)
                if not star_ids:
                    return []      # 只看收藏, and nothing is starred
                base_where.append("articles.id IN :sids")
                params["sids"] = star_ids

        select_cols, _ = _article_columns(s, include_content=False)
        rows = s.execute(_stmt(f"""
            SELECT {select_cols} FROM articles
            WHERE {' AND '.join(base_where)}
            ORDER BY {order}
            LIMIT :lim
        """, params), params).fetchall()
    items = [_serialize_article(dict(r._mapping)) for r in rows]
    return _annotate_read_state(items, session)


# ----- Search -----

# Whole-word Chinese bigrams plus a 30-token western split. Cheap (regex
# against an in-process string), and matches the corpus's two languages
# without dragging a segmenter in.
_TOKEN_SPLIT = re.compile(r"[\s,，。；;、:：\"'`()()\[\]【】/\\|]+")
# Anything that's not a Han run or alnum becomes a token boundary.
def _like_terms(q: str) -> list[str]:
    q = (q or "").strip()
    if not q:
        return []
    # Split on punctuation/whitespace, drop short noise.
    parts = [p.strip() for p in _TOKEN_SPLIT.split(q) if p and p.strip()]
    # Also emit per-character Han singletons: "Jev" → "J e v" is nonsense
    # for CJK, but 中文 → ["中", "文"] matches more freely than the original
    # two-character run. Trim to 2..12 chars to skip 1-char noise.
    out: list[str] = []
    seen: set[str] = set()
    for p in parts:
        if 2 <= len(p) <= 32 and p not in seen:
            out.append(p); seen.add(p)
        # If the part is a CJK string, add each bigram (without the
        # segmenter we cannot do better; 2-char windows catch 80% of the
        # overlap that matters for a LIKE search over titles).
        if any('一' <= c <= '鿿' for c in p):
            for i in range(len(p) - 1):
                bg = p[i:i + 2]
                if bg not in seen:
                    out.append(bg); seen.add(bg)
    return out


def _build_like_where(terms: list[str], extra_cols: list[str]) -> tuple[str, dict]:
    """AND-of-LIKEs over the searchable text columns.

    `extra_cols` is a list of qualified columns that exist on this schema
    (e.g. ``a.summary_zh``); missing ones are simply skipped. The query
    always hits `title` and `summary` — they're part of the original
    schema and present on every row.
    """
    if not terms:
        return "1=1", {}
    parts: list[str] = []
    params: dict = {}
    for i, t in enumerate(terms):
        ph = f"t{i}"
        # Escape LIKE wildcards so a user typing "50%" does not become a
        # glob. Backslash and the two SQL LIKE metachars.
        safe = (t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
        like = f"%{safe}%"
        sub: list[str] = ["title LIKE :"+ph+" ESCAPE '\\\\'",
                          "summary LIKE :"+ph+" ESCAPE '\\\\'"]
        for c in extra_cols:
            sub.append(f"{c} LIKE :{ph} ESCAPE '\\\\'")
        # Each term must match somewhere; AND across terms.
        parts.append("(" + " OR ".join(sub) + ")")
        params[ph] = like
    return " AND ".join(parts), params


def _llm_expand_query(q: str) -> list[str]:
    """Use the configured chat model to expand a free-form query into
    concrete keywords/concepts (English + 中文) the LIKE search can match.

    Cheap, deterministic-shaped call: temperature 0.2, small max_tokens, JSON
    response. Quota-aware: a 5h exhaustion raises out so the caller can
    fall back to the plain keyword path and still return *something* instead
    of a 503.
    """
    from .classifier import Classifier, QuotaExhaustedError
    cli = Classifier()
    sys_p = (
        "You expand a search query into concrete keywords/concepts that would "
        "match article titles and summaries in a mixed English/Chinese tech "
        "news corpus. Output JSON only, schema: {\"terms\": [string, ...]}. "
        "Each term 1-3 words, no punctuation, lowercase. Include both the "
        "original phrasing and likely synonyms / product names / Chinese "
        "translations. Maximum 12 terms. Do not include generic words like "
        "'article' or 'news'."
    )
    try:
        resp = cli.client.chat.completions.create(
            model=cli.model,
            messages=[
                {"role": "system", "content": sys_p},
                {"role": "user", "content": q.strip()[:300]},
            ],
            temperature=0.2,
            # Thinking tokens count toward max_tokens: keep enough headroom
            # that the JSON answer still fits under the max thinking depth.
            max_tokens=1600,
            response_format={"type": "json_object"},
            **settings.openai_reasoning_extra_body(),
        )
        import json as _json
        data = _json.loads(resp.choices[0].message.content or "{}")
        terms = [str(t).strip() for t in (data.get("terms") or [])]
        return [t for t in terms if 1 <= len(t) <= 40][:12]
    except QuotaExhaustedError:
        raise
    except Exception as e:
        print(f"[search] LLM expand failed, using raw query: {e}",
              file=__import__("sys").stderr)
        return []


def _llm_rerank(q: str, items: list[dict], top_n: int) -> list[dict]:
    """Ask the LLM to score each candidate (id, title, summary snippet) for
    relevance to the query, return the top `top_n` ids in that order.

    Fall back to the input order on any failure so the endpoint is still
    useful when the model is unavailable.
    """
    if not items:
        return items
    from .classifier import Classifier, QuotaExhaustedError
    # Cap the payload so a 200-item LIKE result does not blow the prompt.
    sample = items[:60]
    bullets = []
    for it in sample:
        body = (it.get("summary_zh") or it.get("summary") or "")[:240]
        bullets.append({
            "id": int(it.get("id") or 0),
            "title": (it.get("title") or "")[:140],
            "snippet": body,
        })
    sys_p = (
        "You are a search re-ranker. Given a user query and a list of "
        "candidate articles (id, title, snippet), pick the ones that "
        "truly answer or are highly relevant to the query. Output JSON: "
        "{\"ids\": [int, ...]} in relevance order, max 30 ids. Skip "
        "candidates that are only loosely related. Reply with JSON only."
    )
    try:
        cli = Classifier()
        resp = cli.client.chat.completions.create(
            model=cli.model,
            messages=[
                {"role": "system", "content": sys_p},
                {"role": "user",
                 "content": f"QUERY: {q.strip()[:300]}\n\nCANDIDATES:\n"
                            f"{json.dumps(bullets, ensure_ascii=False)}"},
            ],
            temperature=0.1,
            # Same headroom rule as _llm_expand_query: thinking counts toward
            # max_tokens and M3.1-Flash always thinks.
            max_tokens=2200,
            response_format={"type": "json_object"},
            **settings.openai_reasoning_extra_body(),
        )
        data = json.loads(resp.choices[0].message.content or "{}")
        ids = [int(i) for i in (data.get("ids") or []) if int(i) > 0]
        order = {int(it.get('id') or 0): it for it in items}
        ranked = [order[i] for i in ids if i in order]
        # Tail: anything the LLM dropped but still LIKE-matched, in original
        # order, so the user does not lose candidates the model just ignored.
        seen = set(ids)
        tail = [it for it in items if int(it.get("id") or 0) not in seen]
        return (ranked + tail)[:top_n]
    except QuotaExhaustedError:
        raise
    except Exception as e:
        print(f"[search] LLM rerank failed, keeping LIKE order: {e}",
              file=__import__("sys").stderr)
        return items[:top_n]


@app.get("/api/articles/search")
def articles_search(
    q: str = Query("", max_length=200),
    ai: int = 0,           # 1 = use LLM to expand query + rerank
    source: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 30,
    offset: int = 0,
    session: Optional[str] = None,
    unread: int = 0,
    starred: int = 0,
):
    """LIKE-based search over title / summary / summary_zh / content_summary.

    `ai=1` adds two LLM passes:
      1. expand the query into 1-3 word concepts (so 「Jev」 can also find
         中文 variants of the same name);
      2. rerank the LIKE results by relevance (the model sees id+title+snippet
         and returns the best ids in order).

    Both passes degrade silently on quota exhaustion (the 5h / weekly / plan
    checks return the plain LIKE result), so the endpoint is always useful.
    """
    q = (q or "").strip()
    if not q:
        return {"q": "", "ai": bool(ai), "terms": [], "items": [],
                "engine": "empty"}

    from .classifier import QuotaExhaustedError
    base_terms = _like_terms(q)
    extra_terms: list[str] = []
    engine = "like"
    quota_blocked = False
    if ai:
        try:
            extra_terms = _llm_expand_query(q)
            engine = "ai"
        except QuotaExhaustedError:
            quota_blocked = True
            engine = "like"
    # Combine: keep user-supplied words first so a literal match always wins.
    seen_t: set[str] = set()
    terms: list[str] = []
    for t in base_terms + extra_terms:
        tl = t.lower()
        if tl not in seen_t and 1 <= len(t) <= 40:
            seen_t.add(tl)
            terms.append(t)
    terms = terms[:18]

    with mysql_session() as s:
        _, cols = _article_columns(s, include_content=False)
        extra_cols: list[str] = []
        if "summary_zh" in cols:
            extra_cols.append("summary_zh")
        if "content_summary" in cols:
            extra_cols.append("content_summary")
        where_terms, tparams = _build_like_where(terms, extra_cols)

        where = [schema.eligible(),
                 "category IS NOT NULL AND category <> ''",
                 where_terms]
        params: dict = {**tparams, "lim": max(1, min(limit, 60)),
                        "off": offset}
        if source:
            where.append("source = :src"); params["src"] = source
        if category:
            where.append("category = :cat"); params["cat"] = category
        if (unread or starred) and session:
            params["sess"] = session[:64]
            if unread:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM " + _SESSION_USER_SIGNALS + " "
                    "AND u.event IN ('view','open'))"
                )
            if starred:
                star_ids = session_starred_ids(session)
                if not star_ids:
                    return {"q": q, "ai": bool(ai), "terms": terms,
                            "engine": engine, "quota_blocked": quota_blocked,
                            "items": []}
                where.append("articles.id IN :sids")
                params["sids"] = star_ids

        # Order: prefer rows whose title contains the original query words;
        # fall back to rec, then pub_date. The CASE keeps the ordering
        # deterministic without a full-text index.
        if base_terms:
            title_clauses = []
            for i, t in enumerate(base_terms[:6]):
                ph = f"tt{i}"
                safe = (t.replace("\\", "\\\\")
                          .replace("%", "\\%").replace("_", "\\_"))
                title_clauses.append(
                    f"(CASE WHEN title LIKE :{ph} ESCAPE '\\\\' "
                    f"THEN 1 ELSE 0 END)")
                params[ph] = f"%{safe}%"
            title_boost = " + ".join(title_clauses) if title_clauses else "0"
            order = (f"({title_boost}) DESC, "
                     f"COALESCE(recommendation, 0) DESC, " + _TIEBREAK)
        else:
            order = _TIEBREAK

        select_cols, _ = _article_columns(s, include_content=False)
        rows = s.execute(_stmt(f"""
            SELECT {select_cols} FROM articles
            WHERE {' AND '.join(where)}
            ORDER BY {order}
            LIMIT :lim OFFSET :off
        """, params), params).fetchall()
    items = [_serialize_article(dict(r._mapping)) for r in rows]

    if ai and not quota_blocked and items:
        try:
            items = _llm_rerank(q, items, top_n=max(1, min(limit, 60)))
        except QuotaExhaustedError:
            quota_blocked = True
            engine = "like"

    _annotate_read_state(items, session)
    return {
        "q": q,
        "ai": bool(ai),
        "engine": engine,
        "quota_blocked": quota_blocked,
        "terms": terms,
        "items": items,
    }


# ----- Briefing audio (每日早报 TTS 缓存) -----
#
# 路径与备份：mp3 落 `data/briefings/<date>.mp3`（相对 backend/），
# 由 radar-briefing-audio.timer 每天 07:05（北京时间）跑
# `scripts/build_briefing_audio.py` 预生成；前端按本地日期拉对应音频。
#
# 不存在的日期 → 404 + `{detail: "not_generated", date}`，前端据此显示
# 「今日音频尚未生成（每天 07:05 自动合成）」而不是"加载失败"。
@app.get("/api/briefing/feed")
def briefing_feed(
    date: Optional[str] = Query(None),
    limit: int = 12,
    session: Optional[str] = None,
):
    """今天早报真正会播的那几条 —— 与音频共用同一次选集。

    以前页面读的是 `/api/articles/feed?feed=for-you`（全库 top12，没有时间
    维度），与音频各读各的；现在两边都走 `briefing_audio.pick_feed`。

    有音频就用音频那份**快照**（`<date>.json` 的 feed_ids），没有才现算：
    语料在一天里会动（分类、重排），现算出来的列表几分钟后就可能和
    07:05 合成的那份 mp3 不一样 —— 「听到的」和「看到的」必须是同一份。
    """
    from . import briefing_audio
    date_str = date or clock.now().date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    limit = max(1, min(limit, 40))

    meta = briefing_audio.load_meta(date_str)
    if meta and meta.feed_ids:
        ids = [int(i) for i in meta.feed_ids][:limit]
        source = "audio"
    else:
        day = clock.as_local(datetime.fromisoformat(date_str + "T00:00:00"))
        ids = [int(p["id"]) for p in briefing_audio.pick_feed(day, limit=limit)]
        source = "live"

    out = {
        "date": date_str,
        "rule": (meta.selection if meta and meta.selection else briefing_audio.SELECTION_RULE),
        "window_hours": briefing_audio.BRIEFING_WINDOW_HOURS,
        "source": source,
        "items": [],
    }
    if not ids:
        return out
    with mysql_session() as s:
        select_cols, _ = _article_columns(s, include_content=False)
        # bindparam + expanding=True，比手工拼字符串更难漏防御（ids 是
        # int，但万一以后从元数据里读出来原样用，注入面就关上了）。
        # 不走 _stmt() — 它在 'list-values inside text()' 的情形下偶尔
        # 命中 statement cache 的旧版本（compile 后 expanding 信息丢失）。
        sql = f"SELECT {select_cols} FROM articles WHERE id IN :ids"
        from sqlalchemy import bindparam as _bp
        stmt = text(sql).bindparams(_bp("ids", expanding=True))
        rows = s.execute(stmt, {"ids": ids}).fetchall()
    by_id = {int(r.id): _serialize_article(dict(r._mapping)) for r in rows}
    items = [by_id[i] for i in ids if i in by_id]
    # 已读/收藏标记按本设备 session 打；没有 session 时函数是 no-op，
    # 老客户端拿到的响应与以前逐字节一致（字段缺失，而不是 false）。
    _annotate_read_state(items, session)
    out["items"] = items
    # 来源构成：一眼看出今天这份是不是又被单一来源占满了。
    mix: dict[str, int] = {}
    cap_broken = False
    for it in items:
        name = it.get("source") or ""
        mix[name] = mix.get(name, 0) + 1
        if it.get("_cap_broken"):
            cap_broken = True
    out["sources"] = mix
    if mix:
        # 给 UI 一个总览：比例 + 是否触发「单一来源上限被打破」的提示语。
        top_src, top_n = max(mix.items(), key=lambda kv: kv[1])
        top_share = top_n / max(1, len(items))
        out["sources_warn"] = None
        if cap_broken or top_share > briefing_audio.BRIEFING_MAX_SHARE + 0.01:
            out["sources_warn"] = (
                "本期候选集中「{src}」占 {pct:.0%}，"
                "为保证早报凑齐 12 条，"
                "「单一来源最多占一半」的软上限被触发。".format(
                    src=top_src, pct=top_share,
                )
            )
    return out


@app.get("/api/briefing/script")
def briefing_script(date: Optional[str] = Query(None)):
    """当天的播报文稿（中文纯文本）—— 音频说了什么，可以直接读出来核对。

    以前文稿不落盘（meta 只记字数），于是一份混着模型 `<think>` 英文推理的
    稿子被直接合成进 mp3 也没人发现。现在 `<date>.txt` 与 mp3 一起原子写入。
    """
    from . import briefing_audio
    date_str = date or clock.now().date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    return briefing_audio.script_text(date_str)


@app.get("/api/briefing/audio/status")
def briefing_audio_status(date: Optional[str] = Query(None)):
    from . import briefing_audio
    date_str = date or clock.now().date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    meta = briefing_audio.audio_status(date_str)
    if meta is None:
        return {"date": date_str, "available": False}
    return {"date": date_str, "available": True, **meta}


@app.get("/api/briefing/audio")
def briefing_audio_stream(date: Optional[str] = Query(None)):
    from . import briefing_audio
    from fastapi.responses import FileResponse
    date_str = date or clock.now().date().isoformat()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    mp3_path, _, _ = briefing_audio.briefing_paths(date_str)
    if not mp3_path.exists():
        # 区分「没生成」与「服务器故障」：404 → 前端当成"还没到 07:05"
        raise HTTPException(404, detail={"code": "not_generated", "date": date_str})
    return FileResponse(
        mp3_path,
        media_type="audio/mpeg",
        headers={
            # 前端用 `?v=<generated_at>` 区分每一份 mp3；这里把
            # `max-age` 收紧 + `must-revalidate`，让边缘缓存也走
            # 304 协商而不是直接 1 小时命中旧字节。
            "Cache-Control": "public, max-age=60, must-revalidate",
            "X-Briefing-Date": date_str,
        },
    )


@app.get("/api/briefing/archive")
def briefing_archive(limit: int = 60):
    """List cached briefings on disk, newest first.

    The list is intentionally cheap: per-entry preview is fetched lazily by
    /api/briefing/archive/{date}. `available` always matches whether the mp3
    is on disk (a meta JSON without its mp3 is hidden from the list).
    """
    from . import briefing_audio
    return {
        "items": briefing_audio.list_history(limit=limit),
        "today": clock.now().date().isoformat(),
    }


@app.get("/api/briefing/archive/{date}")
def briefing_archive_one(date: str):
    """One historical briefing: full status + every item it played.

    404 when the mp3 is missing (or hasn't been generated yet); the UI uses
    this to decide between the inline player and a disabled button.

    The whole 选集 is returned, not a preview: 「往期」 is where a date that
    scrolled off the 早报 page is *read*, and a 12 条 briefing that only
    showed 5 titles had no way to reach the rest — the count said 12 and the
    page could never show them. The list is one PK lookup over ≤12 ids.
    """
    from . import briefing_audio
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise HTTPException(400, "date must be YYYY-MM-DD")
    meta = briefing_audio.audio_status(date)
    if meta is None:
        raise HTTPException(404, detail={"code": "not_generated", "date": date})
    # Read the meta JSON to get feed_ids (audio_status strips them)
    full_meta = briefing_audio.load_meta(date)
    feed_ids = [int(i) for i in (full_meta.feed_ids if full_meta else [])]
    bytes_total = int(meta.get("audio_bytes") or 0)
    duration = int(round(bytes_total / briefing_audio._BYTES_PER_SEC)) if bytes_total else 0
    return {
        **meta,
        "feed_ids": feed_ids,
        "feed_items": briefing_audio.feed_titles(feed_ids),
        # audio_status 不带字数字段，而 meta JSON 里有 —— 卡片上「主持稿 N 字」
        # 一直显示不出来就是这个原因。
        "host_script_chars": int(full_meta.host_script_chars) if full_meta else 0,
        "duration_seconds": duration,
        "is_today": date == clock.now().date().isoformat(),
    }


@app.get("/api/articles/clusters")
def articles_clusters(source: Optional[str] = None,
                      category: Optional[str] = None,
                      limit: int = 30,
                      min_members: int = 2,
                      session: Optional[str] = None,
                      unread: int = 0,
                      starred: int = 0):
    """Top clusters, ordered by max rank_score of best member.

    Each cluster entry includes best article + count + label. The 'best'
    is the highest-rank_score member; the UI hides siblings unless the user
    opens the cluster.

    未读 / 已收藏 are answered for the cluster's *best* article. The reading
    page renders those two toggles on every tab and has always sent `session`
    here, but this endpoint took no session at all — so on 同话题 both toggles
    silently returned the unfiltered list, which reads exactly like "my
    favorites did not save".
    """
    with mysql_session() as s:
        _, cols = _article_columns(s, include_content=False)
        if "cluster_hint" not in cols:
            return []

        where = ["a.cluster_hint IS NOT NULL AND a.cluster_hint <> ''",
                 "a.cluster_rank = 1",
                 "a.category IS NOT NULL AND a.category <> ''",
                 schema.eligible("a")]
        params: dict = {"lim": limit}
        if source:
            where.append("a.source = :src"); params["src"] = source
        if category:
            where.append("a.category = :cat"); params["cat"] = category
        if (unread or starred) and session:
            params["sess"] = session[:64]
            if unread:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM user_signals u "
                    "WHERE u.session = :sess AND u.article_id = a.id "
                    "AND u.event IN ('view','open'))"
                )
            if starred:
                star_ids = session_starred_ids(session)
                if not star_ids:
                    return []      # 只看收藏, and nothing is starred
                where.append("a.id IN :sids")
                params["sids"] = star_ids

        select_cols, _ = _article_columns(s, include_content=False)
        qparams = {**params, "mm": min_members}
        rows = s.execute(_stmt(f"""
            SELECT ac.cluster_key, ac.label, ac.member_count, ac.last_seen_at,
                   {select_cols.replace('id,', 'a.id,', 1)}
            FROM article_clusters ac
            JOIN articles a ON a.id = ac.best_article_id
            WHERE {' AND '.join(where)} AND ac.member_count >= :mm
            ORDER BY a.rank_score IS NULL ASC, a.rank_score DESC,
                     ac.last_seen_at DESC, a.id DESC
            LIMIT :lim
        """, qparams), qparams).fetchall()
    out = []
    for r in rows:
        d = dict(r._mapping)
        out.append({
            "cluster_key": d.pop("cluster_key"),
            "cluster_label": d.pop("label"),
            "member_count": int(d.pop("member_count")),
            "last_seen_at": d.pop("last_seen_at"),
            "best": _serialize_article(_annotate_read_state([d], session)[0]),
        })
    return out


@app.get("/api/articles/{article_id}")
def get_article(article_id: int, session: Optional[str] = None):
    """One article, plus the caller's read state for it.

    The detail page is where 收藏 is toggled, so it has to be told whether the
    row is *already* starred. Without `session` the response carries no
    `starred` flag and the button comes up un-starred every time — which is
    exactly how a saved favorite looked like it had been cancelled.
    """
    with mysql_session() as s:
        select_cols, _ = _article_columns(s, include_content=True)
        row = s.execute(
            text(f"SELECT {select_cols} FROM articles WHERE id=:i AND {schema.live()}"),
            {"i": article_id},
        ).first()
    if not row:
        raise HTTPException(404, "article not found")
    item = _serialize_article(dict(row._mapping), include_content=True)
    return _annotate_read_state([item], session)[0]


@app.get("/api/articles/{article_id}/siblings")
def get_article_siblings(article_id: int):
    """Other articles in the same cluster (sorted by cluster_rank)."""
    with mysql_session() as s:
        ch = s.execute(text(
            "SELECT cluster_hint FROM articles WHERE id=:i"
        ), {"i": article_id}).scalar()
        if not ch:
            return []
        select_cols, _ = _article_columns(s, include_content=False)
        rows = s.execute(text(f"""
            SELECT {select_cols} FROM articles
            WHERE cluster_hint = :ch AND id <> :i
              AND {schema.eligible()}
            ORDER BY cluster_rank ASC, pub_date DESC, id DESC
        """), {"ch": ch, "i": article_id}).fetchall()
    return [_serialize_article(dict(r._mapping)) for r in rows]

# ----- Deep read (精读) -----

def _load_article_for_deepread(article_id: int) -> Optional[dict]:
    """The detail row with its body — exactly what the agent is allowed to read."""
    with mysql_session() as s:
        select_cols, _ = _article_columns(s, include_content=True)
        row = s.execute(text(
            f"SELECT {select_cols} FROM articles WHERE id=:i AND {schema.live()}"
        ), {"i": article_id}).first()
    if not row:
        return None
    return _serialize_article(dict(row._mapping), include_content=True)


def _deepread_module():
    """Import the optional agent package only when a route actually needs it."""
    from . import deepread
    return deepread


class DeepReadStreamIn(BaseModel):
    force: bool = False


class DeepReadSearchIn(BaseModel):
    query: str
    count: Optional[int] = None
    article_id: Optional[int] = None


@app.get("/api/deepread/status")
def deepread_status():
    """What the panel needs to render its idle/disabled states honestly."""
    try:
        module = _deepread_module()
        return {"available": True, **module.status()}
    except Exception as exc:
        print(f"[deepread] status import failed: {exc}", file=sys.stderr)
        return {
            "available": False,
            "enabled": False,
            "search_configured": bool(settings.deepseek_api_key),
            "error": "精读运行时没有安装（pydantic-ai）。",
        }


@app.get("/api/articles/{article_id}/deepread")
def get_deepread(article_id: int):
    """The last cached report, if one exists. 404 is the normal "not yet"."""
    article = _load_article_for_deepread(article_id)
    if not article:
        raise HTTPException(404, "article not found")
    try:
        module = _deepread_module()
    except Exception:
        raise HTTPException(503, detail={
            "code": "deepread_unavailable",
            "message": "精读运行时没有安装（pydantic-ai）。",
        })
    cached = module.get_cached(article)
    if not cached:
        raise HTTPException(404, detail={
            "code": "deepread_none",
            "message": "这篇文章还没有精读。",
        })
    return {"article_id": article_id, **cached}


@app.post("/api/articles/{article_id}/deepread/stream")
async def stream_deepread(
    article_id: int,
    request: Request,
    req: DeepReadStreamIn = DeepReadStreamIn(),
):
    """One close reading as SSE: phase / tool / read / search / report / done.

    POST because the run spends quota and writes a cache row; the browser reads
    the response body with fetch() rather than EventSource.
    """
    article = _load_article_for_deepread(article_id)
    if not article:
        raise HTTPException(404, "article not found")
    try:
        module = _deepread_module()
    except Exception:
        raise HTTPException(503, detail={
            "code": "deepread_unavailable",
            "message": "精读运行时没有安装（pydantic-ai）。",
        })

    async def event_gen():
        try:
            async for evt in module.stream_deepread(article, force=bool(req.force)):
                if await request.is_disconnected():
                    break
                kind = str(evt.get("type") or "message")
                yield {
                    "event": kind,
                    "data": json.dumps(evt, ensure_ascii=False, default=str),
                }
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # last line of defence for a broken agent stream
            print(f"[deepread] SSE failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            yield {
                "event": "error",
                "data": json.dumps({
                    "type": "error",
                    "code": "stream_failed",
                    "message": f"精读连接中断（{type(exc).__name__}）。",
                    "retryable": True,
                }, ensure_ascii=False),
            }

    return EventSourceResponse(
        event_gen(),
        ping=15,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/articles/{article_id}/deepread/visual")
async def deepread_visual(article_id: int):
    """Render the on-demand Archify visual edition of a cached close reading.

    No LLM call and no agent run: the page is built from the report the reader
    already sees. Rendering is synchronous and fast, but pushed to a worker
    thread so the API loop is never blocked by the Node subprocess.
    """
    article = _load_article_for_deepread(article_id)
    if not article:
        raise HTTPException(404, "article not found")
    try:
        module = _deepread_module()
    except Exception:
        raise HTTPException(503, detail={
            "code": "deepread_unavailable",
            "message": "精读运行时没有安装（pydantic-ai）。",
        })
    try:
        result = await asyncio.to_thread(module.render_visual, article)
    except module.VisualMissing as exc:
        raise HTTPException(404, detail={"code": "deepread_none", "message": exc.message})
    except module.VisualNotWorthy as exc:
        raise HTTPException(422, detail={"code": "visual_not_worthy", "message": exc.message})
    except module.VisualUnavailable as exc:
        raise HTTPException(503, detail={"code": "visual_unavailable", "message": exc.message})
    except module.VisualRenderError as exc:
        raise HTTPException(502, detail={
            "code": "visual_failed",
            "message": exc.message,
            "detail": exc.detail,
        })
    return {"article_id": article_id, **result}


@app.post("/api/deepread/search")
async def deepread_search(req: DeepReadSearchIn):
    """Ad-hoc web search from the 精读 panel: DeepSeek results, no LLM call."""
    query = " ".join((req.query or "").split())
    if not query:
        raise HTTPException(422, detail={
            "code": "empty_query",
            "message": "请输入要搜索的词。",
        })
    if len(query) > 128:
        query = query[:128]
    try:
        module = _deepread_module()
    except Exception:
        raise HTTPException(503, detail={
            "code": "deepread_unavailable",
            "message": "精读运行时没有安装（pydantic-ai）。",
        })
    try:
        results = await module.search_related(query, req.count)
    except module.SearchRequestError as exc:
        code = 503 if exc.code == "search_not_configured" else 502
        raise HTTPException(code, detail={"code": exc.code, "message": exc.message})
    return {"query": query, "results": results}


# ----- User signal capture -----

@app.post("/api/signals")
def signal_post(ev: SignalEventIn):
    row_id = record_event(ev)
    return {"id": row_id}


@app.post("/api/signals/batch")
def signal_post_batch(events: list[SignalEventIn]):
    n = record_events_batch(events)
    return {"recorded": n}


# ----- Backfill control (unchanged) -----

# Portable defaults; every path can be pointed elsewhere via env on the server
# (see .env.example: BACKFILL_LOG_FILE=/var/log/radar-backfill.log etc.).
_BACKEND_ROOT = Path(__file__).resolve().parent.parent

BACKFILL_PID_FILE = Path(os.getenv("BACKFILL_PID_FILE", "/tmp/radar-backfill.pid"))
BACKFILL_LOCK_FILE = Path(os.getenv("BACKFILL_LOCK_FILE", "/tmp/radar-backfill.lock"))
BACKFILL_LOG_FILE = Path(os.getenv("BACKFILL_LOG_FILE", "/tmp/radar-backfill.log"))
# The child runs with this process's interpreter and the package root, plus a
# bundled `_vendor` dir when one exists (deployments that ship extra deps).
_vendor = _BACKEND_ROOT / "_vendor"
_BACKFILL_ENV = {
    "PYTHONPATH": os.getenv(
        "BACKFILL_PYTHONPATH",
        os.pathsep.join(str(p) for p in (_BACKEND_ROOT, _vendor) if p.is_dir()),
    ),
}
_BACKFILL_PY = os.getenv("BACKFILL_PYTHON", sys.executable)
_BACKFILL_SCRIPT = os.getenv(
    "BACKFILL_SCRIPT", str(_BACKEND_ROOT / "scripts" / "backfill_classify.py")
)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().decode("utf-8", errors="ignore")
        return "backfill_classify.py" in cmd
    except Exception:
        return False


def _read_pid() -> int:
    if not BACKFILL_PID_FILE.exists():
        return 0
    try:
        return int(BACKFILL_PID_FILE.read_text().strip())
    except Exception:
        return 0


_BACKFILL_LOCK_FH = None


def _backfill_claim():
    """Take the cross-request start lock, or return None if someone holds it.

    `_read_pid()` + `_pid_alive()` is check-then-act: two clicks in quick
    succession both pass it, the second overwrites the pid file, and
    `/api/backfill/stop` can then only kill the second process. flock closes
    that window inside the API process; the pid file still covers a child left
    running by an API process that has since restarted.
    """
    global _BACKFILL_LOCK_FH
    fh = open(BACKFILL_LOCK_FILE, "a+")
    try:
        import fcntl
    except ImportError:      # non-POSIX: best effort, pid file only
        _BACKFILL_LOCK_FH = fh
        return fh
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    _BACKFILL_LOCK_FH = fh
    return fh


def _backfill_release() -> None:
    global _BACKFILL_LOCK_FH
    fh, _BACKFILL_LOCK_FH = _BACKFILL_LOCK_FH, None
    if fh is None:
        return
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def _remaining_counts() -> dict[str, int]:
    """Rows a classify run could actually pick up right now.

    Must use `schema.eligible()`, the same predicate the workers use. The old
    `fetch_status IS NULL OR fetch_status = '200'` test dropped the `1` rows the
    RSS fetcher writes and the `0` rows the importers write, so the Jobs page
    advertised a backlog no worker would ever touch.
    """
    with mysql_session() as s:
        rows = s.execute(text(f"""
            SELECT source, COUNT(*) c FROM articles
            WHERE (category IS NULL OR category = '')
              AND {schema.eligible()}
            GROUP BY source
        """)).fetchall()
    return {r.source: int(r.c) for r in rows}


@app.get("/api/backfill")
def backfill_status():
    pid = _read_pid()
    alive = _pid_alive(pid)
    if not alive and BACKFILL_PID_FILE.exists():
        BACKFILL_PID_FILE.unlink(missing_ok=True)
        pid = 0
    active_task_id = 0
    if alive:
        with sqlite_session() as s:
            r = s.execute(text("""
                SELECT id FROM tasks WHERE status='running' AND kind='classify'
                ORDER BY started_at DESC LIMIT 1
            """)).first()
            if r:
                active_task_id = int(r.id)
    return {
        "running": alive,
        "pid": pid,
        "log_file": str(BACKFILL_LOG_FILE),
        "active_task_id": active_task_id,
        "remaining": _remaining_counts(),
    }


@app.post("/api/backfill/start")
def backfill_start(batch: int = 30, sources: list[str] | None = None):
    pid = _read_pid()
    if _pid_alive(pid):
        return {"running": True, "pid": pid, "already_running": True}
    if _backfill_claim() is None:
        return {"running": True, "pid": _read_pid(), "already_running": True}
    try:
        pid = _read_pid()          # re-check now that we hold the lock
        if _pid_alive(pid):
            return {"running": True, "pid": pid, "already_running": True}
        env = {**os.environ, **_BACKFILL_ENV}
        cmd = [_BACKFILL_PY, "-u", _BACKFILL_SCRIPT, "--batch", str(batch)]
        if sources:
            cmd += ["--sources", *sources]
        logf = open(BACKFILL_LOG_FILE, "ab", buffering=0)
        try:
            proc = subprocess.Popen(
                cmd, env=env, stdin=subprocess.DEVNULL, stdout=logf,
                stderr=logf, start_new_session=True,
            )
        finally:
            logf.close()           # the child keeps its own copy of the fd
        BACKFILL_PID_FILE.write_text(str(proc.pid))
    finally:
        _backfill_release()
    return {"running": True, "pid": proc.pid, "already_running": False, "cmd": cmd}


@app.post("/api/backfill/stop")
def backfill_stop():
    pid = _read_pid()
    if not pid or not _pid_alive(pid):
        if BACKFILL_PID_FILE.exists():
            BACKFILL_PID_FILE.unlink(missing_ok=True)
        return {"running": False, "stopped": False, "reason": "not running"}
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except ProcessLookupError:
        pass
    BACKFILL_PID_FILE.unlink(missing_ok=True)
    return {"running": False, "stopped": True, "pid": pid}


@app.post("/api/backfill/resume")
def backfill_resume(batch: int = 30, sources: list[str] | None = None):
    return backfill_start(batch=batch, sources=sources)


# ----- MCP (Model Context Protocol) -----
#
# The dashboard API doubles as an MCP endpoint: `POST /mcp` speaks JSON-RPC 2.0
# (the JSON half of Streamable HTTP), exposing the data an assistant would
# otherwise have to reconstruct from ten REST routes. Mounting it here rather
# than running a second service means the MCP tools travel through exactly the
# same code paths, DB pool and scheduler state as the UI.
#
# Read tools are always advertised; trigger tools are gated behind
# MCP_ALLOW_ACTIONS=1 (see radar/mcp/server.py). stdio clients use
# `python -m radar.mcp` and never touch this mount. Set MCP_HTTP=0 to keep the
# API surface REST-only.
#
# The subpackage is imported defensively for the same reason the schema
# migrations above are: a selective deploy that did not ship `radar/mcp/` should
# cost the assistant endpoint, not the dashboard. Any failure other than an
# ImportError still fails the boot, so a genuinely broken MCP module is loud.
if settings.mcp_http:
    try:
        from .mcp.server import register_http_routes

        _mcp_server = register_http_routes(app)
    except ImportError as exc:  # pragma: no cover - partial checkout / deploy
        print(f"[api] MCP endpoint unavailable: {exc}", file=sys.stderr)


@app.get("/api/mcp")
def mcp_info():
    """Connection info for the MCP page; degrades instead of 500-ing.

    The import sits inside the handler for the same reason the `POST /mcp` mount
    is defensive: a selective deploy without `radar/mcp/` should still render a
    page that says "MCP 不可用", not a broken dashboard. Any ImportError becomes
    the same shape the page would otherwise get from `describe_server()`, so the
    front-end needs only one fallback path.
    """
    try:
        from .mcp.server import describe_server

        return describe_server()
    except ImportError as exc:
        return {"available": False, "enabled": False, "error": str(exc)}
