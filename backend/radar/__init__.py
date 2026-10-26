"""Pipeline orchestrator: Workflow → Task → Attempt → AttemptItem.

The public surface is `run_classify(source, limit, ...)` for back-compat, but
internally every invocation is a Task with one or more Attempts.

Stages (each is a kind the scheduler knows):
    fetch      — pull RSS / feeds into MySQL
    classify   — LLM classify a batch of pending articles
    attention  — embedding novelty + behavior aggregation
    cluster    — group articles by cluster_hint

The orchestrator picks which stage(s) to run, fires workers, tracks in-flight
attempts, and emits SSE events for the UI.
"""
from __future__ import annotations

import json
import queue
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional
from sqlalchemy import text

from .db import mysql_session, sqlite_session, describe_exc
from . import clock
from .models import Workflow, Task, Attempt, AttemptItem
from .classifier import get_classifier
from .config import settings


def _fail_kind(err: str | None) -> str | None:
    """Reduced failure vocabulary for the Jobs page.

    Raw attempt_items errors are SDK/HTTP internals; what the operator needs is
    the bucket that names the recovery: quota, rate limit, upstream bad answer,
    DB contention. Returns None for items that carry no error text.
    """
    if not err:
        return None
    s = err.lower()
    # Rate limit before quota: the 2062 error text starts with "Quota exhausted
    # (rate_limit…", but nothing is spent — it retries after ~30s.
    if "429" in s or "2062" in s or "rate limit" in s or "rate_limit" in s:
        return "上游限流"
    if "quota" in s or "402" in s or "2067" in s:
        return "额度不足"
    if "529" in s or "2064" in s or "overload" in s:
        return "上游过载"
    if "deadlock" in s or "1213" in s or "1205" in s:
        return "数据库争锁"
    if "timeout" in s or "timed out" in s:
        return "超时"
    if ("empty content" in s or "reasoning only" in s
            or "not honour" in s or "schema" in s):
        return "模型空响应"
    return "上游错误"
from . import attention, clusterer


# ----- Pub/sub for SSE -----

_subscribers: dict[int, list[queue.Queue]] = {}
_subs_lock = threading.Lock()


def subscribe(task_id: int) -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=200)
    with _subs_lock:
        _subscribers.setdefault(task_id, []).append(q)
    return q


def unsubscribe(task_id: int, q: queue.Queue):
    with _subs_lock:
        subs = _subscribers.get(task_id, [])
        if q in subs:
            subs.remove(q)


def publish(task_id: int, event: dict):
    with _subs_lock:
        subs = list(_subscribers.get(task_id, []))
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            pass


# ----- In-memory attempt registry (single-flight per source) -----

class AttemptHandle:
    """Live handle for an in-flight attempt."""

    def __init__(self, task_id: int, attempt_id: int, source: str,
                 kind: str, articles: list[dict],
                 body_chars: int | None = None):
        self.task_id = task_id
        self.attempt_id = attempt_id
        self.source = source
        self.kind = kind
        self.articles: list[dict] = list(articles)
        self.body_chars = body_chars
        self.processed = 0
        self.failed = 0
        self.workers_in_flight = 0
        self.lock = threading.Lock()
        # Index of the first article nobody has claimed yet. A claim advances it
        # under `lock`; `processed`/`failed` only move *after* the work is done.
        # Deriving "what is left" from those counters instead is what let every
        # concurrent worker pick the same head item, classify it N times and
        # push `processed` past `total` (N = classify_concurrency).
        self._next_index = 0

    def claim(self) -> dict | None:
        """Take the next unclaimed article. The caller must hold `lock`."""
        if self._next_index >= len(self.articles):
            return None
        art = self.articles[self._next_index]
        self._next_index += 1
        return art

    def has_work(self) -> bool:
        """True while at least one article has not been claimed yet."""
        return self._next_index < len(self.articles)

    def remaining(self) -> list[dict]:
        """Unclaimed articles — diagnostics only, never used to dispatch."""
        return self.articles[self._next_index:]


_active_attempts: dict[int, AttemptHandle] = {}
_active_by_source: dict[str, int] = {}
_handle_lock = threading.Lock()

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            n = max(1, settings.classify_concurrency)
            _executor = ThreadPoolExecutor(
                max_workers=n,
                thread_name_prefix="classify",
            )
        return _executor


# ----- Article listing -----

def _list_pending_articles(source: str, limit: int,
                           only_unclassified: bool,
                           require_content: bool = False,
                           upgrade_stale: bool = False,
                           prompt_version: str | None = None,
                           missing_extract: bool = False,
                           article_ids: list[int] | None = None) -> list[dict]:
    """Articles ready for classification.

    Uses schema.eligible(): soft-deleted rows are out, and only 403/404 body
    failures are treated as hard failures. The old `fetch_status IS NULL OR
    fetch_status='200'` test also dropped the `1` rows written by the RSS
    fetcher and the `0` rows written by the importers, which is exactly why the
    UI showed 79 待分类 that no worker would ever pick up.

    `upgrade_stale` switches from "never classified" to "classified, but on a
    teaser that has since got a body (and optionally by an older prompt)" — the
    predicate comes from schema.upgrade_filter() so this queue and the backfill
    script's COUNT(*) can never disagree.

    `article_ids` narrows the queue to one retry's failed items. The same
    eligibility predicates still apply: an article that has since been
    classified, deleted, or excluded by a hard body failure stays out, which is
    what turns "retry" into "retry whatever is actually still broken".
    """
    from .schema import (eligible, has_body, needs_classify, needs_extract,
                         upgrade_filter)
    where = ["source=:src", eligible()]
    params: dict = {"src": source, "lim": limit}
    if upgrade_stale:
        frag, extra = upgrade_filter(prompt_version=prompt_version)
        where.append(frag)
        params.update(extra)
        if require_content:
            where.append(has_body())
    elif missing_extract:
        # Legacy rows: classified + body + no digest (see schema.needs_extract).
        where.append(needs_extract())
    else:
        if only_unclassified:
            where.append(needs_classify())
        if require_content:
            # Only classify what we can actually read: see the queue note below.
            where.append(has_body())

    ids = [int(i) for i in (article_ids or []) if i is not None]
    if article_ids is not None:
        if not ids:
            return []
        # Bound the retry to the exact failed items. `lim` must not truncate
        # the set we were asked to retry, otherwise a task with 30 failures
        # would silently retry only the first `limit` of them.
        where.append("id IN :ids")
        params["ids"] = ids
        params["lim"] = max(limit, len(ids))

    # `content` (the captured original) is what the classifier prefers over the
    # RSS teaser, so it has to be selected here.
    #
    # Queue order puts rows that already have a captured body first. That is
    # what "match the capture speed" can mean in practice: classification can
    # only ever classify text that exists, so it chases the capture instead of
    # racing past it and scoring teasers. Rows without a body are still
    # eligible — they just wait until the captured queue is empty.
    sql = f"""SELECT id, source, title, link, summary, tags, content
              FROM articles
              WHERE {' AND '.join(where)}
              ORDER BY (content IS NOT NULL AND CHAR_LENGTH(content) > 0) DESC,
                       pub_date DESC, id DESC
              LIMIT :lim"""
    stmt = text(sql)
    if article_ids is not None:
        from sqlalchemy import bindparam
        stmt = stmt.bindparams(bindparam("ids", expanding=True))
    with mysql_session() as s:
        rows = s.execute(stmt, params).fetchall()
    return [dict(r._mapping) for r in rows]


# ----- Classify stage -----

def _classify_one(art: dict, task_id: int, attempt_id: int,
                  body_chars: int | None = None) -> tuple[bool, dict | None, str | None]:
    clf = get_classifier()
    # A shared backoff set by a sibling worker that just saw an empty /
    # reasoning-only answer: wait it out instead of piling more requests onto an
    # upstream that is already struggling.
    from . import throttle
    throttle.wait(max_seconds=30.0)
    body = art.get("content") or ""
    try:
        result = clf.classify(
            title=art.get("title", ""),
            summary=art.get("summary", "") or "",
            tags=art.get("tags", "") or "",
            content=body,
            body_chars=body_chars,
        )
    except Exception as e:
        with sqlite_session() as s:
            s.execute(text("""
                UPDATE attempt_items
                SET status='error', error=:err, updated_at=:now
                WHERE task_id=:tid AND attempt_id=:aid AND article_id=:artid
            """), {"err": str(e)[:1000], "now": clock.now_naive(),
                   "tid": task_id, "aid": attempt_id, "artid": art["id"]})
        return False, None, str(e)

    with mysql_session() as s:
        # Process-wide cached column set. This used to be an
        # `information_schema.COLUMNS` query per article — one extra round trip
        # per row, on the same connection pool the article UPDATE needs.
        from .schema import capabilities
        cols = capabilities()

        params: dict = {"id": art["id"], "cat": result.category}
        sets = ["category=:cat"]

        if {"development_value", "novelty", "usefulness", "recommendation"} <= cols:
            sets += ["development_value=:d", "novelty=:n",
                     "usefulness=:u", "recommendation=:r"]
            params.update({
                "d": result.development_value,
                "n": result.novelty_llm,
                "u": result.usefulness,
                "r": result.recommendation,
            })
        if "summary_zh" in cols:
            sets.append("summary_zh=:sumz")
            params["sumz"] = result.summary
        if "category_options" in cols:
            sets.append("category_options=:copts")
            params["copts"] = json.dumps(result.category_options, ensure_ascii=False)
        if "attention_score" in cols:
            sets.append("attention_score=:att")
            params["att"] = result.attention_score
        if "audience_tags" in cols:
            sets.append("audience_tags=:aud")
            params["aud"] = json.dumps(result.audience_tags, ensure_ascii=False)
        if "cluster_hint" in cols:
            sets.append("cluster_hint=:ch")
            params["ch"] = result.cluster_hint
        if "novelty_llm" in cols:
            sets.append("novelty_llm=:nllm")
            params["nllm"] = result.novelty_llm
        # The extraction doubles as the digest of the original, so it comes out
        # of this same call instead of a second pass over the same 6k characters
        # (that would double the Token Plan cost for identical input).
        if "content_summary" in cols and result.content_summary:
            sets.append("content_summary=:cs")
            params["cs"] = result.content_summary
        # Provenance: what the model actually read, which prompt wrote it, and
        # the raw label before enum snapping. `classify_input` is what
        # schema.upgrade_filter() uses to requeue teaser-scored rows once their
        # body arrives.
        if "classify_input" in cols:
            sets.append("classify_input=:cin")
            params["cin"] = "body" if body.strip() else "teaser"
        if "prompt_version" in cols:
            from .classifier import PROMPT_VERSION
            sets.append("prompt_version=:pv")
            params["pv"] = PROMPT_VERSION
        if "category_raw" in cols and result.category_raw:
            sets.append("category_raw=:craw")
            params["craw"] = result.category_raw[:64]

        s.execute(
            text(f"UPDATE articles SET {', '.join(sets)} WHERE id=:id"),
            params,
        )

    with sqlite_session() as s:
        s.execute(text("""
            UPDATE attempt_items
            SET status='ok',
                score_attention=:att, score_novelty=:nov,
                score_useful=:u, score_rec=:r,
                category=:cat, cluster_hint=:ch,
                audience_tags=:aud,
                rationale=:rat, summary_zh=:sumz,
                error=NULL, updated_at=:now
            WHERE task_id=:tid AND attempt_id=:aid AND article_id=:artid
        """), {
            "att": result.attention_score, "nov": result.novelty_llm,
            "u": result.usefulness, "r": result.recommendation,
            "cat": result.category, "ch": result.cluster_hint,
            "aud": json.dumps(result.audience_tags, ensure_ascii=False),
            "rat": result.rationale, "sumz": result.summary,
            "now": clock.now_naive(),
            "tid": task_id, "aid": attempt_id, "artid": art["id"],
        })
    return True, {
        "development_value": result.development_value,
        "novelty_llm": result.novelty_llm,
        "usefulness": result.usefulness,
        "recommendation": result.recommendation,
        "attention_score": result.attention_score,
        "audience_tags": result.audience_tags,
        "cluster_hint": result.cluster_hint,
        "category": result.category,
        "category_options": result.category_options,
        "rationale": result.rationale,
        "summary": result.summary,
    }, None


def _finalize_attempt(handle: AttemptHandle) -> None:
    """Mark the active attempt done and roll up to the task."""
    with handle.lock:
        if handle.processed + handle.failed < len(handle.articles):
            return  # workers still in flight or more appended
        att_status = "ok" if handle.failed == 0 else "error"
        processed, failed = handle.processed, handle.failed

    now = clock.now_naive()
    try:
        # Roll the per-item failure causes up into the task before closing it:
        # the tasks table shows 失败 N with no reason attached, and the first
        # guess an operator makes from that is usually the wrong one.
        fail_reasons: dict[str, int] = {}
        # `failed`, not `processed`: a batch where every item failed is exactly
        # the one whose reason an operator needs.
        if failed:
            with sqlite_session() as s:
                for row in s.execute(text("""
                    SELECT error FROM attempt_items
                    WHERE task_id=:id AND status='error' AND error IS NOT NULL
                """), {"id": handle.task_id}).fetchall():
                    kind = _fail_kind(row.error)
                    if kind:
                        fail_reasons[kind] = fail_reasons.get(kind, 0) + 1
        with sqlite_session() as s:
            s.execute(text("""
                UPDATE attempts SET status=:st, finished_at=:now
                WHERE id=:id
            """), {"st": att_status, "id": handle.attempt_id, "now": now})
            s.execute(text("""
                UPDATE tasks SET status=:st, processed=:p, failed=:f,
                    finished_at=:now
                WHERE id=:id
            """), {"st": "done" if att_status == "ok" else "error",
                   "p": processed, "f": failed, "now": now, "id": handle.task_id})
            if fail_reasons:
                # `extra` is SQL NULL for ad-hoc tasks (and the JSON scalar
                # `null` for the ORM path that passes extra=None explicitly).
                # JSON_SET(NULL, ...) is NULL and JSON_SET('null', ...) stays
                # null, so the reasons silently vanished; start from an object
                # in either case.
                s.execute(text("""
                    UPDATE tasks SET extra=JSON_SET(
                        CASE WHEN json_valid(extra) AND json_type(extra)='object'
                             THEN extra ELSE '{}' END,
                        '$.fail_reasons', JSON(:extra))
                    WHERE id=:id
                """), {"id": handle.task_id,
                       "extra": json.dumps(fail_reasons, ensure_ascii=False)})
    except Exception as e:
        # A failed write must not keep the handle registered below: every later
        # run_classify for this source would merge into a task the UI shows as
        # forever running, and only an API restart could clear it. Freeing the
        # slot leaves one stale row instead of a source that cannot classify.
        print(f"[pipeline] finalize task={handle.task_id} failed: {e}",
              file=sys.stderr)

    # After a classify attempt, kick off attention + cluster as a follow-up
    # task on the same articles. Best-effort — if it fails, the next scheduled
    # tick will retry. We don't block the classify attempt's "done" state.
    if handle.kind == "classify":
        try:
            _spawn_followup_tasks(handle.source)
        except Exception:
            pass

    with _handle_lock:
        _active_attempts.pop(handle.task_id, None)
        if _active_by_source.get(handle.source) == handle.task_id:
            _active_by_source.pop(handle.source, None)

    publish(handle.task_id, {
        "type": "task_done",
        "task_id": handle.task_id,
        "processed": processed,
        "failed": failed,
    })


def _spawn_followup_tasks(source: str) -> None:
    """Run the cheap post-classify stages for the source, off the worker thread.

    Each stage is its own Task so the UI lists them separately.

    Deliberately no longer an embedding pass: that was hundreds of embedding
    calls (== Token Plan quota, minutes of wall time), and it used to run
    inline inside a classify worker, so every 30-article batch paid for it.
    Since 2026-10-11 novelty and topic heat are lexical and in-process
    (``radar.lexical``), so the rank stage fills them for the rows that still
    lack them — which is what keeps 新颖度/热门度 from going stale on fresh
    articles.
    """
    def _work() -> None:
        for kind, runner in (
            ("rank",    lambda: attention.run_rank_pass(source=source)),
            ("cluster", lambda: clusterer.run_clusterer(min_members=1)),
        ):
            with sqlite_session() as s:
                t = Task(workflow_name=f"followup-{kind}",
                         source=source, kind=kind, status="running", total=0)
                s.add(t); s.flush()
                task_id = int(t.id)
                a = Attempt(task_id=task_id, attempt_no=1, status="running",
                            extra={"triggered_by": "followup"})
                s.add(a); s.flush()
                attempt_id = int(a.id)
            try:
                result = runner()
                now = clock.now_naive()
                with sqlite_session() as s:
                    s.execute(text("""
                        UPDATE attempts SET status='ok', finished_at=:now,
                            extra=COALESCE(extra, '{}') || :extra
                        WHERE id=:id
                    """), {"now": now, "id": attempt_id,
                           "extra": json.dumps({"result": result})})
                    # 结果也写进任务行：Jobs 页的节奏矩阵按 tasks 读数据量，
                    # 只放在 attempt 上等于这次运行「没有量」。
                    s.execute(text("""
                        UPDATE tasks SET status='done', finished_at=:now,
                            extra=:extra
                        WHERE id=:id
                    """), {"now": now, "id": task_id,
                           "extra": json.dumps({"result": result})})
            except Exception as e:
                # describe_exc keeps the tasks row readable: MySQL deadlock
                # dumps used to carry the whole SQL + parameter text, which
                # hides the one line that names the cause.
                with sqlite_session() as s:
                    s.execute(text("""
                        UPDATE attempts SET status='error', error=:err, finished_at=:now
                        WHERE id=:id
                    """), {"err": describe_exc(e), "now": clock.now_naive(),
                           "id": attempt_id})
                    s.execute(text("""
                        UPDATE tasks SET status='error', error=:err, finished_at=:now
                        WHERE id=:id
                    """), {"err": describe_exc(e), "now": clock.now_naive(),
                           "id": task_id})

    threading.Thread(target=_work, name="radar-followup", daemon=True).start()


def _run_one_then_exit(handle: AttemptHandle) -> None:
    """Claim one article, classify it, then hand the slot to the next worker.

    Claiming and counting are deliberately separate: `claim()` advances the
    dispatch cursor while `processed`/`failed` only move once the work is done.
    Everything that can raise around the DB/LLM work is caught here too — an
    exception escaping used to leave `workers_in_flight` above zero forever,
    so `_replenish` saw the pool as full, `_finalize_attempt` was never
    reached, and the source stayed parked on a `running` task until the API
    was restarted.
    """
    job_id = handle.task_id

    with handle.lock:
        if handle.workers_in_flight <= 0:
            return
        art = handle.claim()
        if art is None:
            handle.workers_in_flight -= 1
            should_finalize = handle.workers_in_flight == 0
        else:
            should_finalize = False

    if art is None:
        if should_finalize:
            _finalize_attempt(handle)
        return

    ok, scores, err = False, None, None
    try:
        if handle.kind == "classify":
            ok, scores, err = _classify_one(art, job_id, handle.attempt_id,
                                            handle.body_chars)
        else:
            err = f"unknown stage kind: {handle.kind}"
    except Exception as e:  # settle the slot even when the work blows up
        err = f"{type(e).__name__}: {e}"

    with handle.lock:
        if ok:
            handle.processed += 1
        else:
            handle.failed += 1
        handle.workers_in_flight -= 1
        done = handle.processed + handle.failed
        try:
            with sqlite_session() as s:
                s.execute(text("""
                    UPDATE tasks SET processed=:p, failed=:f
                    WHERE id=:id
                """), {"p": handle.processed, "f": handle.failed,
                       "id": job_id})
        except Exception:
            pass
    publish(job_id, {
        "type": "item",
        "article_id": art["id"],
        "title": art.get("title"),
        "ok": ok,
        "scores": scores,
        "error": err,
        "processed": done,
    })

    ex = _get_executor()
    with handle.lock:
        if (handle.has_work()
                and handle.workers_in_flight < settings.classify_concurrency):
            handle.workers_in_flight += 1
            submit_next = True
        elif not handle.has_work() and handle.workers_in_flight == 0:
            submit_next = False
            should_finalize = True
        else:
            submit_next = False
            should_finalize = False
    if submit_next:
        ex.submit(_run_one_then_exit, handle)
    if should_finalize:
        _finalize_attempt(handle)


def _replenish(handle: AttemptHandle) -> None:
    ex = _get_executor()
    cap = max(1, settings.classify_concurrency)
    while True:
        with handle.lock:
            if not handle.has_work():
                return
            if handle.workers_in_flight >= cap:
                return
            handle.workers_in_flight += 1
        ex.submit(_run_one_then_exit, handle)


# ----- Public entry points -----

def run_classify(source: str, limit: int, only_unclassified: bool = True,
                 require_content: bool = False, upgrade_stale: bool = False,
                 body_chars: int | None = None,
                 prompt_version: str | None = None,
                 missing_extract: bool = False,
                 article_ids: list[int] | None = None,
                 trigger: str = "manual",
                 retry_of: int | None = None) -> int:
    """Create or merge into a classify task. Returns task_id.

    Back-compat: still named `run_classify` so scheduler.py and api.py don't
    change. Internally this creates a Task with kind='classify'.

    `upgrade_stale` selects rows that already have a category but are worth a
    second pass (teaser-scored rows that now have a body; with `prompt_version`,
    also rows written by an older prompt). `missing_extract` selects legacy rows
    that have a body but never got a `content_summary`.

    `article_ids` is the retry path: process exactly the items that failed (or
    were left pending), not whatever happens to be at the head of the source's
    queue. `retry_of` keeps the provenance visible in the task ledger.
    """
    articles = _list_pending_articles(source, limit, only_unclassified,
                                      require_content, upgrade_stale,
                                      prompt_version, missing_extract,
                                      article_ids=article_ids)
    if not articles:
        return 0

    with _handle_lock:
        existing_id = _active_by_source.get(source)
        existing = _active_attempts.get(existing_id) if existing_id else None

    if existing is not None and existing.kind == "classify":
        with existing.lock:
            existing_ids = {a.get("id") for a in existing.articles}
            new_articles = [a for a in articles if a.get("id") not in existing_ids]
            if not new_articles:
                return existing.task_id
            existing.articles.extend(new_articles)
            with sqlite_session() as s:
                s.execute(text("""
                    UPDATE tasks SET total=:t WHERE id=:id
                """), {"t": len(existing.articles), "id": existing.task_id})
                for art in new_articles:
                    s.add(AttemptItem(
                        task_id=existing.task_id,
                        attempt_id=existing.attempt_id,
                        article_id=art["id"],
                        source=source, link=art["link"],
                        title=art["title"], status="pending",
                    ))
        _replenish(existing)
        return existing.task_id

    # New task — single attempt to start with; orchestrator creates follow-ups
    # only after classify finishes (via _finalize_attempt -> _spawn_followup_tasks).
    # An upgrade pass gets its own workflow name so the Jobs page can tell
    # "new rows" apart from "re-scored teasers" and "backfilled digests".
    if upgrade_stale:
        workflow_name = f"ad-hoc-upgrade-{source}"
    elif missing_extract:
        workflow_name = f"ad-hoc-extract-{source}"
    else:
        workflow_name = f"ad-hoc-classify-{source}"
    # Persist the selection knobs on the task itself. A retry can then rebuild
    # the run from the failed task instead of guessing from the first rule in
    # scheduler.json (which used to retry Vibe-Coding failures against SAP-RSS
    # with `require_content=True`, i.e. "no pending articles" every time).
    task_extra = {
        "trigger": trigger,
        "limit": int(limit),
        "only_unclassified": bool(only_unclassified),
        "require_content": bool(require_content),
        "upgrade_stale": True if upgrade_stale else None,
        "missing_extract": True if missing_extract else None,
        "body_chars": body_chars,
        "prompt_version": prompt_version,
    }
    if retry_of is not None:
        task_extra["retry_of"] = int(retry_of)
    with sqlite_session() as s:
        t = Task(
            workflow_name=workflow_name,
            source=source, kind="classify", status="running",
            total=len(articles), extra=task_extra,
        )
        s.add(t); s.flush()
        task_id = int(t.id)
        a = Attempt(task_id=task_id, attempt_no=1, status="running",
                    extra={"trigger": trigger,
                           "retry_of": retry_of,
                           "upgrade_stale": True if upgrade_stale else None})
        s.add(a); s.flush()
        attempt_id = int(a.id)
        for art in articles:
            s.add(AttemptItem(
                task_id=task_id, attempt_id=attempt_id,
                article_id=art["id"], source=source,
                link=art["link"], title=art["title"],
                status="pending",
            ))

    handle = AttemptHandle(task_id, attempt_id, source, "classify", articles,
                           body_chars=body_chars)
    with _handle_lock:
        _active_attempts[task_id] = handle
        _active_by_source[source] = task_id
    _replenish(handle)
    return task_id


# Back-compat alias (old name kept around for any caller that imports it)
def run_classify_sync(source: str, limit: int,
                      only_unclassified: bool = True,
                      require_content: bool = False,
                      upgrade_stale: bool = False,
                      body_chars: int | None = None) -> int:
    return run_classify(source, limit, only_unclassified, require_content,
                        upgrade_stale=upgrade_stale, body_chars=body_chars)