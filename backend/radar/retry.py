"""Retry a task from its own record instead of from a rule's defaults.

Why this module exists
----------------------
The Jobs page's 失败信箱 only knows a task row: `kind`, `source`, and the
per-item outcomes.  It used to retry by calling the stage endpoint with the
first *enabled rule* of that kind.  On a multi-source install that is the wrong
source half the time — a failed Vibe-Coding classify was re-submitted against
SAP-RSS — and the rule's `require_content=True` then filtered out the rows that
were waiting for a body.  The API answered ``no pending articles for this
source/filter`` and the operator had no way to tell "already handled" from
"wrong source" from "capture queue is empty".

`retry_task()` rebuilds the run from the failed Task + AttemptItem rows:

  * same stage, same source;
  * for classify, the same selection mode (`only_unclassified`,
    `require_content`, `upgrade_stale`, `missing_extract`) and *only the
    articles whose item failed or was left pending*;
  * for the other stages, the parameters of the matching rule (or sensible
    defaults when no rule exists).

When nothing can be retried it raises `RetryNotPossible` with a sentence that
names the actual reason, so the UI never shows a bare "no data".
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import bindparam, text

from .db import mysql_session, sqlite_session
from . import attention, clusterer, clock, curation, enrich, fetchers, schema
from . import scheduler as sched


# AttemptItem rows that still represent unfinished work. `skipped` is terminal
# (the item did not need work even before the attempt), `ok` is done.
_RETRYABLE_ITEM_STATES = frozenset({"error", "pending", "retry"})


class TaskNotFound(LookupError):
    """No such task in the local ledger."""


class RetryNotPossible(RuntimeError):
    """The task exists but there is genuinely nothing (left) to retry."""

    def __init__(self, message: str, *, code: str = "nothing_to_retry",
                 **detail: Any):
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = {"code": code, "message": message, **detail}


@dataclass
class RetryOutcome:
    kind: str
    source: str
    task_id: int | None = None
    total: int = 0
    message: str = ""
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "ok": True,
            "kind": self.kind,
            "source": self.source,
            "task_id": self.task_id,
            "total": int(self.total or 0),
            "message": self.message,
            **self.extra,
        }


# --------------------------------------------------------------------------
# Reading the failed run
# --------------------------------------------------------------------------

def _parse_extra(raw: Any) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
    return {}


def _load_task(task_id: int) -> tuple[dict, list[dict]]:
    with sqlite_session() as s:
        row = s.execute(text("""
            SELECT id, workflow_name, source, kind, status, total, processed,
                   failed, error, extra, started_at
            FROM tasks WHERE id=:id
        """), {"id": task_id}).first()
        if not row:
            raise TaskNotFound(f"任务 #{task_id} 不存在。")
        items = s.execute(text("""
            SELECT article_id, status, error
            FROM attempt_items WHERE task_id=:id ORDER BY id ASC
        """), {"id": task_id}).fetchall()
    task = dict(row._mapping)
    task["extra"] = _parse_extra(task.get("extra"))
    return task, [dict(r._mapping) for r in items]


def _failed_article_ids(items: list[dict]) -> list[int]:
    ids: list[int] = []
    seen: set[int] = set()
    for it in items:
        aid = it.get("article_id")
        if aid is None:
            continue
        if (it.get("status") or "pending") not in _RETRYABLE_ITEM_STATES:
            continue
        try:
            aid = int(aid)
        except (TypeError, ValueError):
            continue
        if aid not in seen:
            seen.add(aid)
            ids.append(aid)
    return ids


def _rule_for(kind: str, source: str | None) -> dict:
    """The rule that describes this stage/source, or an empty dict.

    A rule does not have to be enabled: retrying a failed task is exactly the
    manual, one-off use case the enabled flag is not meant to gate. Prefer an
    exact source match; curation/purge rules use ``*`` and match any source.
    """
    try:
        rules = sched.load_rules().get("rules") or []
    except Exception:
        rules = []
    for r in rules:
        if r.get("kind") == kind and r.get("source") == source:
            return r
    for r in rules:
        if r.get("kind") == kind and r.get("source") in ("*", None):
            return r
    return {}


# --------------------------------------------------------------------------
# Classify
# --------------------------------------------------------------------------

def _classify_mode(task: dict, extra: dict) -> tuple[bool, bool]:
    """(upgrade_stale, missing_extract) for the failed run.

    New tasks carry these in `extra`. Older rows have no parameters at all, so
    the workflow name is the fallback (it encodes the same modes).
    """
    name = str(task.get("workflow_name") or "")
    upgrade = bool(extra.get("upgrade_stale")) or name.startswith("ad-hoc-upgrade-")
    extract = bool(extra.get("missing_extract")) or name.startswith("ad-hoc-extract-")
    return upgrade, extract


def _pending_counts(source: str, article_ids: list[int]) -> dict:
    """Counts used to explain a retry that selected nothing.

    Best-effort: an explanation must never turn a clean 409 into a 500.
    """
    out = {"pending": None, "with_body": None, "alive": None}
    try:
        with mysql_session() as s:
            if article_ids:
                row = s.execute(
                    text(f"""
                        SELECT COUNT(*) AS alive,
                               SUM(CASE WHEN {schema.needs_classify()}
                                        THEN 1 ELSE 0 END) AS pending
                        FROM articles
                        WHERE id IN :ids AND source=:src AND {schema.eligible()}
                    """).bindparams(bindparam("ids", expanding=True)),
                    {"ids": article_ids, "src": source},
                ).first()
            else:
                row = s.execute(text(f"""
                    SELECT COUNT(*) AS pending,
                           SUM(CASE WHEN {schema.has_body()}
                                    THEN 1 ELSE 0 END) AS with_body
                    FROM articles
                    WHERE source=:src AND {schema.eligible()}
                      AND {schema.needs_classify()}
                """), {"src": source}).first()
        if row:
            keys = list(row._mapping.keys())
            for key in keys:
                value = row._mapping[key]
                out[key] = int(value) if value is not None else 0
    except Exception:
        pass
    return out


def _empty_classify_message(task: dict, extra: dict,
                            ids: list[int], require_content: bool,
                            upgrade: bool = False,
                            extract: bool = False) -> str:
    source = task.get("source") or "?"
    counts = _pending_counts(source, ids)

    if ids:
        alive = counts.get("alive")
        pending = counts.get("pending")
        if alive is None:
            # Counting failed (DB hiccup). The retry itself already returned 0,
            # so say what we know without inventing a number.
            return (f"#{task.get('id')} 这批失败条目没有选出可重试的内容；"
                    "可能已被后续运行处理完成。")
        if alive == 0:
            return (f"#{task.get('id')} 的 {len(ids)} 条失败条目已经不在了："
                    "可能被清理、原文抓取失败被排除，或所属来源已变。无需重试。")
        if upgrade or extract:
            what = "升级重跑" if upgrade else "补摘要"
            return (f"#{task.get('id')} 仍有 {alive} 条条目，但都不满足这次的{what}条件"
                    "（可能已被后续运行处理完成）。无需重试。")
        if pending == 0:
            return (f"#{task.get('id')} 的 {len(ids)} 条失败条目现在都有分类结果了："
                    "它们已被后续运行处理完成，无需重试。")
        return (f"#{task.get('id')} 仍有 {pending} 条条目存在，但不满足本次筛选条件"
                f"（require_content={'开' if require_content else '关'}）。"
                "检查原文是否已抓回，或关闭该限制后再试。")

    pending = counts.get("pending")
    with_body = counts.get("with_body")
    if pending == 0:
        return f"{source} 当前没有待分类条目。"
    if require_content and with_body == 0:
        return (f"{source} 还有 {pending} 条待分类，但都没有抓到原文；"
                "这次运行要求先有全文（require_content=开）。"
                "请先跑「抓原文」，或在规则里关闭「只分全文」。")
    if pending is None:
        return f"{source} 没有选出可重试的条目。"
    return (f"{source} 当前有 {pending} 条待分类（其中 {with_body or 0} 条已有原文），"
            "但本次重试没有选中它们；请检查筛选条件。")


def _quota_block() -> None:
    """Refuse a retry that would spend a quota window we already know is spent.

    `/api/classify` has this gate; the retry path used to skip it, so clicking
    重试 during a spent plan created another batch whose every item failed with
    2067 — a second red row instead of one clear sentence.
    """
    from .classifier import read_quota_state
    qs = read_quota_state()
    if not qs:
        return
    reset_at = qs.get("reset_at") or "额度恢复后"
    raise RetryNotPossible(
        f"Token Plan 额度已耗尽（{qs.get('kind') or 'quota'}），预计 {reset_at} 恢复；"
        "恢复后再重试，否则只会再生成一批失败条目。",
        code="quota_exhausted",
        quota_exhausted=True,
        kind=qs.get("kind"),
        reset_at=reset_at,
    )


def _retry_classify(task: dict, items: list[dict]) -> RetryOutcome:
    import radar as pl

    _quota_block()
    extra = task.get("extra") or {}
    ids = _failed_article_ids(items)
    upgrade, extract = _classify_mode(task, extra)
    only_unclassified = bool(extra.get("only_unclassified", True))
    require_content = bool(extra.get("require_content", False))
    # No attempt_items (very old rows, or a crash before items were written) →
    # fall back to the task's original batch size rather than an arbitrary 20.
    limit = (len(ids) if ids else
             max(int(extra.get("limit") or 0), int(task.get("total") or 0), 20))

    new_id = pl.run_classify(
        source=task["source"],
        limit=limit,
        only_unclassified=only_unclassified,
        require_content=require_content,
        upgrade_stale=upgrade,
        body_chars=extra.get("body_chars"),
        prompt_version=extra.get("prompt_version") if upgrade else None,
        missing_extract=extract,
        article_ids=ids or None,
        trigger="retry",
        retry_of=int(task["id"]),
    )
    if not new_id:
        raise RetryNotPossible(
            _empty_classify_message(task, extra, ids, require_content,
                                    upgrade=upgrade, extract=extract),
            kind=task.get("kind"), source=task.get("source"),
            retried_from=int(task["id"]),
        )

    with sqlite_session() as s:
        total = s.execute(text("SELECT total FROM tasks WHERE id=:id"),
                          {"id": new_id}).scalar()
    total = int(total or 0)
    # `total` is what the queue actually selected, not the number of failed
    # item rows: some may have been purged or excluded since the failure.
    what = f"{total} 条失败条目" if ids else f"{total} 条待分类"
    return RetryOutcome(
        kind="classify", source=task["source"], task_id=new_id, total=total,
        message=f"已重试{what}（来源 {task['source']}），任务 #{new_id}。",
        extra={"retried_from": int(task["id"]), "article_ids": len(ids)},
    )


# --------------------------------------------------------------------------
# Other stages
# --------------------------------------------------------------------------

def _retry_fetch(task: dict) -> RetryOutcome:
    source = task["source"]
    fn = fetchers.REGISTRY.get(source)
    if not fn:
        raise RetryNotPossible(
            f"未知来源 {source}，无法重试抓取。",
            kind="fetch", source=source, retried_from=int(task["id"]),
        )
    rule = _rule_for("fetch", source)
    started_at = clock.now_naive()
    try:
        result = fn(
            days_lookback=int(rule.get("days_lookback", 30) or 30),
            limit_per_feed=int(rule.get("limit_per_feed", 100) or 100),
        )
    except Exception as e:
        try:
            sched.record_run("fetch", source, status="error",
                             error=str(e)[:500], trigger="retry",
                             total=0, started_at=started_at)
        except Exception:
            pass
        raise RetryNotPossible(
            f"重试抓取仍然失败（{source}）：{e}",
            kind="fetch", source=source, retried_from=int(task["id"]),
        ) from e

    fetched = int(result.get("fetched", 0) or 0)
    inserted = int(result.get("inserted", 0) or 0)
    rec = sched.record_run(
        "fetch", source, status="done", trigger="retry",
        stats=dict(result), total=fetched, processed=inserted,
        started_at=started_at,
    )
    return RetryOutcome(
        kind="fetch", source=source, task_id=rec or None, total=fetched,
        message=f"已重跑抓取（{source}）：拉取 {fetched}，新增 {inserted}。",
        extra={"retried_from": int(task["id"])},
    )


def _retry_rank(task: dict) -> RetryOutcome:
    source = task["source"]
    rule = _rule_for("rank", source)
    result = attention.run_rank_pass(source=source,
                                     limit=int(rule.get("batch", 1000) or 1000))
    scored = int(result.get("scored", 0) or 0)
    rec = sched.record_run(
        "rank", source, status="done", trigger="retry",
        stats={"result": result},
        total=scored, processed=int(result.get("rank_updated", 0) or 0),
    )
    return RetryOutcome(
        kind="rank", source=source, task_id=rec or None, total=scored,
        message=(f"已重跑评分（{source}）：评分 {scored} 条，"
                 f"重排 {int(result.get('rank_updated', 0) or 0)} 条。"),
        extra={"retried_from": int(task["id"])},
    )


def _retry_cluster(task: dict) -> RetryOutcome:
    source = task["source"]
    rule = _rule_for("cluster", source)
    result = clusterer.run_clusterer(
        min_members=int(rule.get("min_members", 1) or 1),
        source=source,
    )
    members = int(result.get("members_updated", 0) or 0)
    rec = sched.record_run(
        "cluster", source, status="done", trigger="retry",
        stats={"result": result},
        total=members, processed=members,
    )
    return RetryOutcome(
        kind="cluster", source=source, task_id=rec or None, total=members,
        message=(f"已重跑聚类（{source}）：{int(result.get('clusters_upserted', 0) or 0)} 组，"
                 f"{members} 条入组。"),
        extra={"retried_from": int(task["id"])},
    )


def _retry_enrich(task: dict) -> RetryOutcome:
    source = task["source"]
    rule = _rule_for("enrich", source)
    # Enrichment spends LLM quota for the digest step, so the same gate as
    # classify applies.
    _quota_block()
    # The rule's `only_failed` describes the *scheduled* sweep (403/404 rows
    # only). A failed task should recover whatever it was doing, and the rows
    # with no body at all are exactly the ones classify's require_content gate
    # is waiting on. Do not narrow the retry to hard-failure rows.
    started = enrich.start_job(
        source=None if source in (None, "*") else source,
        limit=int(rule.get("batch", 10) or 10),
        force=False,
        only_failed=False,
    )
    if not started.get("started"):
        raise RetryNotPossible(
            "抓原文任务已经在运行，等它结束后再重试。",
            kind="enrich", source=source, retried_from=int(task["id"]),
        )
    return RetryOutcome(
        kind="enrich", source=source, task_id=None, total=0,
        message="已重新启动抓原文（后台运行，进度见「内容整理」）。",
        extra={"retried_from": int(task["id"])},
    )


def _retry_curate(task: dict) -> RetryOutcome:
    rule = _rule_for("curate", task["source"])
    result = curation.apply(
        source=curation_source(task["source"]),
        limit=int(rule.get("batch", 5000) or 5000),
    )
    marked = int(result.get("marked", 0) or 0)
    rec = sched.record_run(
        "curate", task["source"], status="done", trigger="retry",
        stats={"curation": result}, total=marked, processed=marked,
    )
    return RetryOutcome(
        kind="curate", source=task["source"], task_id=rec or None,
        total=marked,
        message=f"已重跑整理：标记 {marked} 条（软删除，可恢复）。",
        extra={"retried_from": int(task["id"])},
    )


def _retry_purge(task: dict) -> RetryOutcome:
    rule = _rule_for("purge", task["source"])
    result = curation.purge(
        grace_days=int(rule.get("grace_days", 7) or 7),
        limit=int(rule.get("batch", 5000) or 5000),
    )
    purged = int(result.get("purged", 0) or 0)
    rec = sched.record_run(
        "purge", task["source"], status="done", trigger="retry",
        stats={"purge": result}, total=purged, processed=purged,
    )
    return RetryOutcome(
        kind="purge", source=task["source"], task_id=rec or None,
        total=purged,
        message=f"已重跑清理：物理删除 {purged} 条。",
        extra={"retried_from": int(task["id"])},
    )


def curation_source(source: str | None) -> str | None:
    return None if source in (None, "*") else source


_RETRY_BY_KIND = {
    "classify": _retry_classify,
    "fetch": _retry_fetch,
    "rank": _retry_rank,
    "cluster": _retry_cluster,
    "enrich": _retry_enrich,
    "curate": _retry_curate,
    "purge": _retry_purge,
}


def retry_task(task_id: int) -> RetryOutcome:
    """Re-run one failed task. Raises TaskNotFound / RetryNotPossible."""
    task, items = _load_task(task_id)
    if task.get("status") == "running":
        raise RetryNotPossible(
            f"任务 #{task_id} 仍在运行，等它结束后再重试。",
            code="still_running", kind=task.get("kind"),
            source=task.get("source"), retried_from=task_id,
        )

    kind = task.get("kind") or ""
    runner = _RETRY_BY_KIND.get(kind)
    if runner is None:
        raise RetryNotPossible(
            f"阶段 {kind or '?'} 不支持手动重试。",
            code="unsupported_kind", kind=kind,
            source=task.get("source"), retried_from=task_id,
        )
    if kind == "classify":
        return runner(task, items)
    return runner(task)
