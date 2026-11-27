"""Read-only per-item pipeline board: one endpoint for the 管线 page.

Why one endpoint
----------------
The page has to answer three questions at once: what is still queued, what
did the latest classify run do, and where is each individual article stuck.
Fetch is a batch; classify / score / cluster are per item. Ten rows rendered
from twenty requests would be twenty failure surfaces and twenty subtly
different instants of a live corpus. Here the whole board is one query set
and one payload.

Honesty rules
--------------
* Unknown is not zero. A queue whose column does not exist yet is ``None``,
  not 0; a cluster with no ``article_clusters`` row has ``members=None``; a
  score stage is ``pending`` unless *both* rank_score and recommendation are
  present. ``0`` is only used where zero is a measured fact (no classify run
  means zero failed items).
* A single dead block must not blank the page: each queue count, the run,
  and the item list catch their own errors, log one short line to stderr,
  and leave a ``None`` / ``[]`` behind.
* Timestamps are not invented. MySQL naive DATETIME is Beijing wall clock
  (clock.as_local), SQLite text is parsed loosely like api._localize_times.

Where the data lives
---------------------
Articles (and article_clusters) are in MySQL. Tasks, attempts and
attempt_items are in SQLite (backend/data/radar.db). There is no cross-DB
join: the latest classify task and its per-article statuses are read from
SQLite, then overlaid in Python onto the MySQL rows. That split is why the
queue counts and the run can disagree in time for a moment — and why the
payload says ``generated_at`` instead of pretending to be atomic.

Read-only by construction: no path here writes to MySQL, SQLite or disk.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import bindparam, text

from . import clock, schema
from .db import describe_exc, mysql_session, sqlite_session


# The page is a review surface, not an export: 80 rows fit one long scroll.
LIMIT_DEFAULT = 30
LIMIT_MIN = 1
LIMIT_MAX = 80

STATUS_DEFAULT = "all"
STATUS_VALUES = ("all", "pending", "failed")

# attempt_items.error is an SDK/HTTP essay; the board shows one line of it.
ERROR_CHARS = 300
REASON_JOIN = "、"

_WARNED: set[str] = set()


# ----------------------------------------------------------------------
# pure helpers — no database, fully testable on their own
# ----------------------------------------------------------------------


def clamp_limit(limit: Any = LIMIT_DEFAULT) -> int:
    """Clamp the page size to 1..80; a junk value falls back to the default.

    Values are clamped rather than rejected: ``limit=0`` from an over-eager
    client should still render a board, and 422 on a read-only page is a
    worse answer than the nearest legal limit.
    """
    try:
        value = int(limit)
    except (TypeError, ValueError, OverflowError):
        return LIMIT_DEFAULT
    return max(LIMIT_MIN, min(LIMIT_MAX, value))


def normalize_status(status: Any = STATUS_DEFAULT) -> str:
    """Whitelist the row filter. Anything outside all|pending|failed is all.

    This value never reaches SQL text; it only selects one of the three
    fixed WHERE clauses below.
    """
    value = str(status or "").strip().lower()
    return value if value in STATUS_VALUES else STATUS_DEFAULT


def truncate_error(value: Any, limit: int = ERROR_CHARS) -> Optional[str]:
    """First ``limit`` characters of an error message, or None if empty."""
    if value is None:
        return None
    text_value = str(value).strip()
    if not text_value:
        return None
    return text_value[:limit]


def failure_summary(extra: Any, error: Any) -> Optional[str]:
    """One line explaining why a run failed.

    ``tasks.extra.fail_reasons`` is the rolled-up bucket counts written by
    pipeline._finalize_attempt ("模型空响应": 1). It is the operator-facing
    answer, so it wins over the raw first/last error. Without a roll-up the
    task ``error`` text is the only evidence left, truncated to the same 300
    characters as a per-item error.
    """
    data = extra
    if isinstance(extra, str) and extra.strip():
        try:
            data = json.loads(extra)
        except (TypeError, ValueError):
            data = None
    if isinstance(data, Mapping):
        reasons = data.get("fail_reasons")
        if isinstance(reasons, Mapping):
            parts: list[str] = []
            for key, count in reasons.items():
                try:
                    n = int(count)
                except (TypeError, ValueError, OverflowError):
                    continue
                if n > 0:
                    parts.append(f"{key}×{n}")
            if parts:
                return REASON_JOIN.join(parts)
    return truncate_error(error)


def parse_sqlite_time(value: Any) -> Optional[datetime]:
    """Tolerant SQLite text timestamp reader, matching api._localize_times.

    SQLAlchemy returns real datetimes for typed columns, but raw ``text()``
    queries on the SQLite engine hand back strings. ``fromisoformat`` covers
    the modern rows; the explicit formats keep the older SQLite layout
    (space separator, microseconds) readable too.
    """
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        pass
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def sqlite_iso(value: Any) -> Optional[str]:
    """SQLite text/naive-Beijing value → offset ISO (or None)."""
    parsed = parse_sqlite_time(value)
    return clock.iso(parsed) if parsed is not None else None


def mysql_iso(value: Any) -> Optional[str]:
    """MySQL naive Beijing datetime → offset ISO (or None)."""
    parsed = parse_sqlite_time(value)
    if parsed is None:
        return None
    return clock.iso(clock.as_local(parsed))


def _mapping(row: Any) -> Mapping[str, Any]:
    """Accept a plain dict, a SQLAlchemy Row, or anything dict()-able."""
    if row is None:
        return {}
    if isinstance(row, Mapping):
        return row
    mapping = getattr(row, "_mapping", None)
    if mapping is not None:
        return mapping
    try:
        return dict(row)
    except (TypeError, ValueError):
        pass
    try:
        return vars(row)
    except TypeError:
        return {}


def _cap_known(caps: Optional[set[str]], name: str) -> bool:
    """Whether the column is available; None caps means "assume full schema"."""
    return caps is None or name in caps


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _float_or_none(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _str_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    text_value = str(value).strip()
    return text_value or None


def _overlay_item(row: Any, overlay: Any) -> Mapping[str, Any]:
    """Accept either this row's attempt_item or the whole id→item map.

    The board builds one overlay per article, but a caller shaping a single
    row may naturally hand over the complete map. Both are unambiguous: a
    per-item mapping carries a ``status`` key, while the map is keyed by
    article id and never does.
    """
    item = _mapping(overlay)
    if not item:
        return {}
    if "status" in item or "updated_at" in item or "article_id" in item:
        return item
    article_id = _int_or_none(_mapping(row).get("id"))
    if article_id is None:
        return {}
    candidate = item.get(article_id)
    if candidate is None:
        candidate = item.get(str(article_id))
    return _mapping(candidate)


# ----- the four stage inferences ---------------------------------------


def fetch_stage(row: Any, caps: Optional[set[str]] = None) -> dict:
    """created_at proves the row was stored; 403/404 is a known body failure.

    ``fetch_status`` grew two meanings (1 = RSS row, 200 = body captured),
    so only the two hard failures count as failed here — the same rule
    schema.fetch_ok uses for the queue.
    """
    row = _mapping(row)
    at = mysql_iso(row.get("created_at"))
    code = (_int_or_none(row.get("fetch_status"))
            if _cap_known(caps, "fetch_status") else None)
    if code in schema.FETCH_HARD_FAILURES:
        return {"state": "failed", "at": at}
    if at is not None:
        return {"state": "done", "at": at}
    return {"state": "skipped", "at": None}


def classify_stage(row: Any, overlay: Any = None,
                   caps: Optional[set[str]] = None,
                   run_running: bool = False) -> dict:
    """Classify state, overridden by the latest run's attempt_item.

    Overlay statuses are the runtime vocabulary of attempt_items:
    ok | error | pending | retry | skipped. ``pending``/``retry`` mean a
    worker will (or did) pick the item up; whether it is "running" depends on
    the *task* still being live, which the caller passes in.
    """
    row = _mapping(row)
    item = _overlay_item(row, overlay)

    if fetch_stage(row, caps)["state"] == "failed":
        # The original body is gone (403/404); re-classifying would only
        # re-fail. The row is terminal for this board, not merely waiting.
        return {"state": "skipped", "value": None, "at": None, "error": None}

    row_category = _str_or_none(row.get("category"))

    if item:
        status = str(item.get("status") or "").strip().lower()
        at = sqlite_iso(item.get("updated_at"))
        value = _str_or_none(item.get("category")) or row_category
        error = truncate_error(item.get("error"))
        if status == "ok":
            return {"state": "done", "value": value, "at": at, "error": None}
        if status == "error":
            return {"state": "failed", "value": value, "at": at, "error": error}
        if status == "skipped":
            return {"state": "skipped", "value": value, "at": at, "error": error}
        # pending / retry / an unknown future status are all "not classified
        # yet". A live task makes them running; a closed one leaves pending,
        # which is the honest state of a run that ended with work undone.
        return {
            "state": "running" if run_running else "pending",
            "value": None,
            "at": at,
            "error": None,
        }

    if row_category:
        return {
            "state": "done",
            "value": row_category,
            "at": mysql_iso(row.get("updated_at")),
            "error": None,
        }
    return {"state": "pending", "value": None, "at": None, "error": None}


def score_stage(row: Any, caps: Optional[set[str]] = None) -> dict:
    """Done only when both score columns are measured; NULL is not zero."""
    row = _mapping(row)
    rank = (_float_or_none(row.get("rank_score"))
            if _cap_known(caps, "rank_score") else None)
    rec = (_float_or_none(row.get("recommendation"))
           if _cap_known(caps, "recommendation") else None)
    if rank is not None and rec is not None:
        return {"state": "done", "value": rec}
    return {"state": "pending", "value": None}


def cluster_stage(row: Any, caps: Optional[set[str]] = None) -> dict:
    """A hint means the row belongs to a topic; the member count may be gone.

    ``article_clusters`` is a generated cache, not the source of truth: when
    the table is missing or has no row for this hint the stage is still done
    (the hint exists) but ``members`` is None, never 0.
    """
    row = _mapping(row)
    hint = (_str_or_none(row.get("cluster_hint"))
            if _cap_known(caps, "cluster_hint") else None)
    if not hint:
        return {"state": "pending", "value": None, "members": None}
    card_label = _str_or_none(row.get("cluster_card_label"))
    stored_label = (_str_or_none(row.get("cluster_label"))
                    if _cap_known(caps, "cluster_label") else None)
    members = _int_or_none(row.get("cluster_member_count"))
    return {"state": "done",
            "value": card_label or stored_label or hint,
            "members": members}


def item_state(stages: Mapping[str, Mapping[str, Any]]) -> str:
    """Roll four stages into one word: failed > running > pending > done.

    ``skipped`` is terminal like ``done``: fetch skipped is a row that was
    never stored, classify skipped is a body failure already counted as
    failed on the fetch stage, and both must not keep the page at pending.
    """
    states = [str(stage.get("state") or "") for stage in stages.values()]
    if "failed" in states:
        return "failed"
    if "running" in states:
        return "running"
    if "pending" in states:
        return "pending"
    return "done"


def shape_item(row: Any, overlay: Any, caps: Optional[set[str]] = None,
               run_running: bool = False) -> dict:
    """Shape one MySQL article row plus its SQLite run overlay.

    Key order is part of the contract the pipeline page reads, so it is
    spelled out here rather than left to dict construction order elsewhere.
    """
    row = _mapping(row)

    category = _str_or_none(row.get("category"))
    recommendation = (_float_or_none(row.get("recommendation"))
                      if _cap_known(caps, "recommendation") else None)
    rank_score = (_float_or_none(row.get("rank_score"))
                  if _cap_known(caps, "rank_score") else None)

    if _cap_known(caps, "cluster_hint"):
        hint = _str_or_none(row.get("cluster_hint"))
    else:
        hint = None
    card_label = _str_or_none(row.get("cluster_card_label"))
    stored_label = (_str_or_none(row.get("cluster_label"))
                    if _cap_known(caps, "cluster_label") else None)
    members = _int_or_none(row.get("cluster_member_count"))
    rank = (_int_or_none(row.get("cluster_rank"))
            if _cap_known(caps, "cluster_hint") else None)
    if hint:
        cluster = {
            "hint": hint,
            "label": card_label or stored_label,
            "members": members,
            "rank": rank,
        }
    else:
        cluster = {"hint": None, "label": None, "members": None, "rank": None}

    if "has_body" in row:
        has_body = bool(row.get("has_body"))
    elif _cap_known(caps, "content"):
        has_body = bool(row.get("content"))
    else:
        has_body = False

    stages = {
        "fetch": fetch_stage(row, caps),
        "classify": classify_stage(row, overlay, caps, run_running),
        "score": score_stage(row, caps),
        "cluster": cluster_stage(row, caps),
    }

    article_id = _int_or_none(row.get("id"))
    return {
        "id": article_id if article_id is not None else 0,
        "title": str(row.get("title") or ""),
        "source": str(row.get("source") or ""),
        "link": str(row.get("link") or ""),
        "created_at": mysql_iso(row.get("created_at")),
        "pub_date": mysql_iso(row.get("pub_date")),
        "has_body": has_body,
        "category": category,
        "recommendation": recommendation,
        "rank_score": rank_score,
        "cluster": cluster,
        "stages": stages,
        "item_state": item_state(stages),
    }


def shape_run(task: Any) -> Optional[dict]:
    """Shape the latest SQLite classify task row; None when there is none."""
    row = _mapping(task)
    if not row:
        return None
    status = str(row.get("status") or "").strip()
    return {
        "task_id": _int_or_none(row.get("id")) or 0,
        "kind": str(row.get("kind") or "classify"),
        "source": str(row.get("source") or ""),
        "status": status,
        "running": status == "running",
        "total": _int_or_none(row.get("total")) or 0,
        "processed": _int_or_none(row.get("processed")) or 0,
        "failed": _int_or_none(row.get("failed")) or 0,
        "started_at": sqlite_iso(row.get("started_at")),
        "finished_at": sqlite_iso(row.get("finished_at")),
        "failure": failure_summary(row.get("extra"), row.get("error")),
    }


def failed_article_ids(overlay: Mapping[int, Mapping[str, Any]],
                       limit: int) -> list[int]:
    """Article IDs in run order whose latest overlay status is error.

    ``overlay`` is built newest-first from attempt_items, so its insertion
    order *is* "RUN 内 updated_at DESC". Limit is applied here, before the
    MySQL lookup, so a 3,000-row failure history never becomes an IN list.
    """
    ids: list[int] = []
    for article_id, item in overlay.items():
        status = str(_mapping(item).get("status") or "").strip().lower()
        if status != "error":
            continue
        numeric = _int_or_none(article_id)
        if numeric is not None:
            ids.append(numeric)
        if len(ids) >= limit:
            break
    return ids


# ----------------------------------------------------------------------
# SQL fragments — only capabilities decide which columns are referenced
# ----------------------------------------------------------------------


def _warn_once(tag: str, exc: Any) -> None:
    """One short stderr line per failing block — never a SQL/stack dump.

    The board is polled while the page is open; logging the same dead MySQL
    exception on every poll would bury the first, useful occurrence.
    """
    if tag in _WARNED:
        return
    _WARNED.add(tag)
    if isinstance(exc, BaseException):
        detail = describe_exc(exc)
    else:
        detail = str(exc)
    print(f"[pipeline_board] {tag} failed: {detail}", file=sys.stderr)


def _live_sql(caps: set[str]) -> str:
    return "a.deleted_at IS NULL" if "deleted_at" in caps else "1=1"


def _fetch_ok_sql(caps: set[str]) -> str:
    if "fetch_status" not in caps:
        return "1=1"
    return "(a.fetch_status IS NULL OR a.fetch_status NOT IN (403, 404))"


def _category_present_sql(alias: str = "a") -> str:
    return f"({alias}.category IS NOT NULL AND {alias}.category <> '')"


def _pending_where(caps: set[str]) -> str:
    """Live rows with at least one queue stage unfinished.

    The three terms mirror the three queue counts exactly, including their
    capability guards: when rank_score/cluster_hint do not exist, those
    stages are unknown and must not drag every row into "pending".
    """
    terms = [
        f"({schema.needs_classify('a')} AND {_fetch_ok_sql(caps)})",
    ]
    if "rank_score" in caps and "recommendation" in caps:
        terms.append(
            f"({_category_present_sql()} AND "
            "(a.rank_score IS NULL OR a.recommendation IS NULL))"
        )
    if "cluster_hint" in caps:
        terms.append(
            f"({_category_present_sql()} AND "
            "(a.cluster_hint IS NULL OR a.cluster_hint = ''))"
        )
    return f"{_live_sql(caps)} AND ({' OR '.join(terms)})"


def _item_columns(caps: set[str]) -> str:
    """SELECT list, with NULL aliases for columns an older schema lacks.

    NULL aliases keep one row shape for shape_item; the capability set is
    still passed along so "column absent" can mean unknown rather than zero.
    """
    columns = [
        "a.id", "a.source", "a.title", "a.link",
        "a.created_at", "a.pub_date", "a.updated_at", "a.category",
    ]
    columns.append(
        "a.recommendation" if "recommendation" in caps else "NULL AS recommendation"
    )
    columns.append(
        "a.rank_score" if "rank_score" in caps else "NULL AS rank_score"
    )
    columns.append(
        "a.cluster_hint" if "cluster_hint" in caps else "NULL AS cluster_hint"
    )
    columns.append(
        "a.cluster_label" if "cluster_label" in caps else "NULL AS cluster_label"
    )
    columns.append(
        "a.cluster_rank" if "cluster_rank" in caps else "NULL AS cluster_rank"
    )
    columns.append(
        "(a.content IS NOT NULL AND CHAR_LENGTH(a.content) > 0) AS has_body"
        if "content" in caps else "0 AS has_body"
    )
    columns.append(
        "a.fetch_status" if "fetch_status" in caps else "NULL AS fetch_status"
    )
    # Filled in by _attach_cluster_cards, never by a column-to-column join:
    # see _query_articles for the collation reason.
    columns += [
        "NULL AS cluster_card_label",
        "NULL AS cluster_member_count",
    ]
    return ", ".join(columns)


def _execute(sql: str, params: dict) -> list[dict]:
    """Run one SELECT, expanding list bindparams (``IN :ids``)."""
    stmt = text(sql)
    for key, value in params.items():
        if isinstance(value, (list, tuple, set)):
            stmt = stmt.bindparams(bindparam(key, expanding=True))
    with mysql_session() as s:
        rows = s.execute(stmt, params).fetchall()
    return [dict(r._mapping) for r in rows]


def _query_articles(caps: set[str], where: str, params: dict,
                    order: str, limit: Optional[int]) -> list[dict]:
    """Fetch article rows. The cluster card is fetched separately.

    Why not a LEFT JOIN on ``ac.cluster_key = a.cluster_hint``:
    production's ``articles.cluster_hint`` is utf8mb4_unicode_ci while
    ``article_clusters.cluster_key`` is utf8mb4_0900_ai_ci. Comparing the two
    columns raises MySQL 1267 "illegal mix of collations", which would blank
    every item row on the real database (and the missing-table fallback would
    not catch it). Forcing BINARY on both sides works but measured 91 ms on
    production versus 0.5 ms for the separate IN lookup below.
    """
    limit_sql = " LIMIT :lim" if limit is not None else ""
    query_params = dict(params)
    if limit is not None:
        query_params["lim"] = int(limit)
    order_sql = f" ORDER BY {order}" if order else ""
    sql = (
        f"SELECT {_item_columns(caps)} "
        f"FROM articles a "
        f"WHERE {where}{order_sql}{limit_sql}"
    )
    try:
        return _execute(sql, query_params)
    except Exception as e:
        _warn_once("items", e)
        return []


def _attach_cluster_cards(rows: list[dict], caps: set[str]) -> list[dict]:
    """Fill cluster label / member_count for the page's hints in one query.

    An absent ``article_clusters`` table (or a dead read) leaves the row's
    members None — unknown is not zero — and never removes the article itself.
    """
    if "cluster_hint" not in caps or not rows:
        return rows
    hints = sorted({
        str(row.get("cluster_hint") or "").strip() for row in rows
    } - {""})
    if not hints:
        return rows
    try:
        cards = _execute(
            "SELECT cluster_key, label, member_count FROM article_clusters "
            "WHERE cluster_key IN :hints",
            {"hints": hints},
        )
    except Exception as e:
        _warn_once("article_clusters", e)
        return rows
    by_key = {str(card.get("cluster_key") or ""): card for card in cards}
    for row in rows:
        hint = str(row.get("cluster_hint") or "").strip()
        card = by_key.get(hint) or {}
        row["cluster_card_label"] = card.get("label")
        row["cluster_member_count"] = card.get("member_count")
    return rows


def _count_query(sql: str) -> int:
    with mysql_session() as s:
        return int(s.execute(text(sql)).scalar() or 0)


# ----------------------------------------------------------------------
# database blocks — one failure never blanks the rest
# ----------------------------------------------------------------------


def _capabilities() -> set[str]:
    """schema.capabilities() without letting a dead information_schema throw."""
    try:
        return set(schema.capabilities())
    except Exception as e:
        _warn_once("capabilities", e)
        return set()


def _collect_queue(caps: set[str]) -> dict:
    """The three queue counts; each independently nullable and non-fatal."""
    queue = {
        "classify": None,
        "score": None,
        "cluster": None,
        "failed": 0,
    }
    live = _live_sql(caps)
    classify_sql = (
        "SELECT COUNT(*) FROM articles a "
        f"WHERE {live} AND {_fetch_ok_sql(caps)} "
        f"AND {schema.needs_classify('a')}"
    )
    try:
        queue["classify"] = _count_query(classify_sql)
    except Exception as e:
        _warn_once("queue.classify", e)

    if "rank_score" in caps and "recommendation" in caps:
        score_sql = (
            "SELECT COUNT(*) FROM articles a "
            f"WHERE {live} AND {_category_present_sql()} "
            "AND (a.rank_score IS NULL OR a.recommendation IS NULL)"
        )
        try:
            queue["score"] = _count_query(score_sql)
        except Exception as e:
            _warn_once("queue.score", e)

    if "cluster_hint" in caps:
        cluster_sql = (
            "SELECT COUNT(*) FROM articles a "
            f"WHERE {live} AND {_category_present_sql()} "
            "AND (a.cluster_hint IS NULL OR a.cluster_hint = '')"
        )
        try:
            queue["cluster"] = _count_query(cluster_sql)
        except Exception as e:
            _warn_once("queue.cluster", e)
    return queue


def _collect_run() -> tuple[Optional[dict], dict[int, dict], int]:
    """Latest classify task (any status) + per-article overlay + error count.

    The failed count is a measured zero when no classify task exists. A
    task whose attempt_items cannot be read still reports the run but with an
    empty overlay: the run row itself is known, the per-item detail is not.
    """
    try:
        with sqlite_session() as s:
            row = s.execute(text("""
                SELECT id, workflow_id, workflow_name, source, kind, status,
                       total, processed, failed, started_at, finished_at,
                       error, extra
                FROM tasks WHERE kind=:kind ORDER BY id DESC LIMIT 1
            """), {"kind": "classify"}).first()
    except Exception as e:
        _warn_once("run", e)
        return None, {}, 0

    if not row:
        return None, {}, 0
    task = dict(row._mapping)
    try:
        run = shape_run(task)
    except Exception as e:
        _warn_once("run.shape", e)
        run = None

    try:
        with sqlite_session() as s:
            rows = s.execute(text("""
                SELECT article_id, status, category, error, updated_at
                FROM attempt_items WHERE task_id=:id
                ORDER BY updated_at DESC, id DESC
            """), {"id": task.get("id")}).fetchall()
        items = [dict(r._mapping) for r in rows]
    except Exception as e:
        _warn_once("attempt_items", e)
        items = []

    overlay: dict[int, dict] = {}
    failed = 0
    for item in items:
        if str(item.get("status") or "").strip().lower() == "error":
            failed += 1
        article_id = _int_or_none(item.get("article_id"))
        if article_id is None or article_id in overlay:
            continue
        # Newest first: the first row per article is its current status.
        overlay[article_id] = item
    return run, overlay, failed


def _collect_items(status: str, limit: int, caps: set[str],
                   overlay: dict[int, dict], run: Optional[dict]) -> list[dict]:
    """The article list for the selected status, shaped with run overlays."""
    run_running = bool(run and run.get("running"))

    if status == "failed":
        # No run means no per-item evidence, whatever an overlay might hold:
        # the contract says this list is empty, not "everything looks failed".
        if run is None:
            return []
        ids = failed_article_ids(overlay, limit)
        if not ids:
            return []
        rows = _attach_cluster_cards(
            _query_articles(caps, "a.id IN :ids", {"ids": ids}, "", None), caps
        )
        by_id: dict[int, dict] = {}
        for row in rows:
            article_id = _int_or_none(row.get("id"))
            if article_id is not None:
                by_id[article_id] = row
        out: list[dict] = []
        for article_id in ids:
            row = by_id.get(article_id)
            if row is None:
                continue
            try:
                out.append(shape_item(row, overlay.get(article_id), caps,
                                      run_running))
            except Exception as e:
                _warn_once("shape_item", e)
        return out

    if status == "pending":
        where = _pending_where(caps)
        order = "a.created_at ASC, a.id ASC"
    else:
        where = _live_sql(caps)
        order = "a.created_at DESC, a.id DESC"

    rows = _attach_cluster_cards(_query_articles(caps, where, {}, order, limit), caps)
    out = []
    for row in rows:
        article_id = _int_or_none(row.get("id"))
        try:
            out.append(shape_item(row,
                                  overlay.get(article_id) if article_id else None,
                                  caps, run_running))
        except Exception as e:
            _warn_once("shape_item", e)
    return out


def get_board(limit: Any = LIMIT_DEFAULT, status: Any = STATUS_DEFAULT) -> dict:
    """GET /api/pipeline/board payload.

    Contract keys, in order: generated_at, queue{classify,score,cluster,
    failed}, run, items. Each block is isolated; a dead MySQL still returns
    200 with queue counts None, items [], and whatever SQLite can say about
    the run (or run=None when even that is unreadable).
    """
    page_limit = clamp_limit(limit)
    page_status = normalize_status(status)
    generated_at = clock.iso(clock.now())

    try:
        caps = _capabilities()
    except Exception as e:                           # defensive: never 500
        _warn_once("capabilities", e)
        caps = set()

    try:
        queue = _collect_queue(caps)
    except Exception as e:
        _warn_once("queue", e)
        queue = {"classify": None, "score": None, "cluster": None, "failed": 0}

    try:
        run, overlay, failed = _collect_run()
    except Exception as e:
        _warn_once("run", e)
        run, overlay, failed = None, {}, 0
    queue["failed"] = failed

    try:
        items = _collect_items(page_status, page_limit, caps, overlay, run)
    except Exception as e:
        _warn_once("items", e)
        items = []

    return {
        "generated_at": generated_at,
        "queue": queue,
        "run": run,
        "items": items,
    }
