"""Curation: find meaningless / 原文丢失 rows, soft-delete them, purge later.

Three steps, deliberately separated:

1. ``scan()``   — pure read. Classifies candidate rows into reasons:
     * ``placeholder``  — test rows that leaked into the table ("verify",
                          titles in the test set, example.com links).
     * ``llm_failed``   — ``summary`` literally stores an LLM/pipeline error
                          string ("LLM调用失败: HTTP Error 402 …"); the body was
                          never captured, so there is nothing to read.
     * ``body_failed``  — the body fetch answered 403/404 (原文丢失).
     * ``no_text``      — no body, no markdown, and no usable summary at all.
2. ``apply()``   — write ``deleted_at`` / ``delete_reason`` / ``delete_note``.
     Reversible: ``restore()`` clears them. Every read path already filters
     ``deleted_at IS NULL`` (see schema.live).
3. ``purge()``   — physical ``DELETE`` of rows soft-deleted longer than the
     grace window. Never touches a row that is not marked, so a bad rule can
     always be undone before the grace period expires.

The rules are intentionally conservative: a real article with a broken date
(Vibe-Coding rows with pub_date=1970) is *not* junk as long as it has a usable
summary — only rows whose text is an error string or empty are marked.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import text

from .db import mysql_session
from . import clock
from .schema import capabilities, live

# Titles that only ever come from a smoke test.
PLACEHOLDER_TITLES = frozenset({
    "verify", "test", "test article", "test title", "testing", "test post",
    "untitled", "no title", "无标题", "测试", "测试文章", "abc", "asdf",
})

# Hosts that cannot hold real content.
PLACEHOLDER_HOSTS = frozenset({
    "example.com", "example.org", "example.net", "test.com", "test.localhost",
    "localhost", "127.0.0.1", "invalid",
})

# The pipeline used to persist its own failures into `summary`. Those rows have
# no body and no summary — only an error message.
ERROR_SUMMARY_RE = re.compile(
    r"^\s*(LLM调用失败|LLM call failed|处理失败|处理异常|HTTP Error\s*\d+|"
    r"TimeoutError|Traceback|Error:|Exception)",
    re.IGNORECASE,
)

MIN_TEXT_CHARS = 20      # below this, summary/summary_zh carry no information
MAX_PLACEHOLDER_TITLE = 12

REASONS = ("placeholder", "llm_failed", "body_failed", "no_text", "nav_only", "manual")

_SCAN_COLUMNS = (
    "id, source, title, link, summary, summary_zh, content, markdown_len, "
    "content_lines, fetch_status, pub_date, category"
)


def _scan_columns() -> str:
    if "content_status" in capabilities():
        return _SCAN_COLUMNS + ", content_status"
    return _SCAN_COLUMNS


# ----- Rule engine (pure: no DB access, unit-testable) -----

def detect_junk(row: dict) -> dict | None:
    """Return ``{"reason", "note"}`` if `row` should be marked deleted."""
    title = (row.get("title") or "").strip()
    link = (row.get("link") or "").strip()
    summary = (row.get("summary") or "").strip()
    summary_zh = (row.get("summary_zh") or "").strip()
    content = (row.get("content") or "").strip()
    markdown_len = row.get("markdown_len") or 0
    fetch_status = row.get("fetch_status")

    host = (urlparse(link).hostname or "").lower()
    if host in PLACEHOLDER_HOSTS or host.endswith((".example.com", ".example.org")):
        return {"reason": "placeholder", "note": f"test host: {host}"[:255]}
    if title.lower() in PLACEHOLDER_TITLES:
        return {"reason": "placeholder", "note": f"placeholder title: {title[:60]}"[:255]}
    if title.startswith("[NOT_FOUND]") or title.upper().startswith("[NOT FOUND]"):
        # The old bitable importer wrote one of these when it could not resolve
        # an entry, with a placeholder link ("…/—/ba-p/seq26") that cannot be
        # fetched. There is no article behind it.
        return {"reason": "placeholder", "note": "importer NOT_FOUND placeholder"}
    if (row.get("content_status") == "nav_only"):
        return {"reason": "nav_only", "note": "captured body is navigation/boilerplate"}
    # A row whose body we have captured is no longer "原文丢失", even if the
    # legacy error string is still sitting in one of the text columns.
    has_body = bool(content) and row.get("content_status") == "ok"
    if not has_body and ERROR_SUMMARY_RE.match(summary):
        return {"reason": "llm_failed", "note": summary[:200]}
    if not has_body and fetch_status in (403, 404):
        return {"reason": "body_failed", "note": f"fetch_status={fetch_status}"}
    if (not content and not markdown_len
            and len(summary) < MIN_TEXT_CHARS and len(summary_zh) < MIN_TEXT_CHARS
            and len(title) <= MAX_PLACEHOLDER_TITLE):
        return {"reason": "no_text", "note": f"title/summary have no text (title={title[:40]!r})"}
    return None


# ----- Scan -----

def _candidate_sql(source: str | None) -> tuple[str, dict]:
    titles = ", ".join(f":t{i}" for i in range(len(PLACEHOLDER_TITLES)))
    nav_clause = ""
    if "content_status" in capabilities():
        nav_clause = " OR content_status = 'nav_only'"
    where = [
        live(),
        f"(LOWER(title) IN ({titles})"
        " OR link LIKE '%example.com%'"
        " OR link LIKE '%example.org%'"
        " OR summary REGEXP '^[[:space:]]*(LLM调用失败|LLM call failed|处理失败|处理异常|HTTP Error [0-9]+)'"
        " OR title LIKE '[NOT_FOUND]%'"
        " OR fetch_status IN (403, 404)"
        " OR fetch_status = 0"
        + nav_clause +
        " OR ((content IS NULL OR content = '') AND markdown_len IS NULL"
        "     AND CHAR_LENGTH(COALESCE(summary, '')) < 20"
        "     AND CHAR_LENGTH(COALESCE(summary_zh, '')) < 20"
        "     AND CHAR_LENGTH(TRIM(title)) <= 12))",
    ]
    params: dict = {f"t{i}": t for i, t in enumerate(sorted(PLACEHOLDER_TITLES))}
    if source:
        where.append("source = :src")
        params["src"] = source
    return " AND ".join(where), params


def _detected(source: str | None = None, limit: int = 5000) -> tuple[list[dict], int]:
    """Candidate rows from the DB, each with its verdict attached.

    Returns ``(detected, candidate_count)``.
    """
    where_sql, params = _candidate_sql(source)
    with mysql_session() as s:
        rows = s.execute(text(
            f"SELECT {_scan_columns()} FROM articles WHERE {where_sql} "
            "ORDER BY id ASC LIMIT :lim"
        ), {**params, "lim": limit}).fetchall()

    detected: list[dict] = []
    for r in rows:
        d = dict(r._mapping)
        verdict = detect_junk(d)
        if not verdict:
            continue
        d["reason"] = verdict["reason"]
        d["note"] = verdict["note"]
        detected.append(d)
    return detected, len(rows)


def scan(source: str | None = None, limit: int = 5000) -> dict:
    """Read-only: classify candidates, return counts + samples per reason."""
    detected, candidates = _detected(source, limit)
    hits: dict[str, list[dict]] = {}
    for d in detected:
        hits.setdefault(d["reason"], []).append({
            "id": int(d["id"]), "source": d.get("source"),
            "title": (d.get("title") or "")[:80],
            "link": d.get("link"), "note": d["note"],
        })
    return {
        "scanned": candidates,
        "total": len(detected),
        "by_reason": {k: len(v) for k, v in sorted(hits.items())},
        "samples": {k: v[:8] for k, v in sorted(hits.items())},
    }


# ----- Soft delete / restore -----

def apply(source: str | None = None, limit: int = 5000,
          reasons: tuple[str, ...] | None = None) -> dict:
    """Mark detected junk rows as deleted. Reversible via restore()."""
    detected, _ = _detected(source, limit)
    chosen = [d for d in detected if not reasons or d["reason"] in reasons]
    if not chosen:
        return {"marked": 0, "by_reason": {}, "ids": []}

    now = clock.now_naive()
    by_reason: dict[str, int] = {}
    ids: list[int] = []
    with mysql_session() as s:
        for d in chosen:
            aid = int(d["id"])
            s.execute(text(
                "UPDATE articles SET deleted_at=:now, delete_reason=:r, "
                "delete_note=:n WHERE id=:id AND deleted_at IS NULL"
            ), {"now": now, "r": d["reason"], "n": d["note"], "id": aid})
            ids.append(aid)
            by_reason[d["reason"]] = by_reason.get(d["reason"], 0) + 1

    return {"marked": len(ids), "by_reason": by_reason, "ids": ids}


def restore(ids: list[int] | None = None, reason: str | None = None,
            all_deleted: bool = False) -> int:
    """Clear the soft-delete marker. Exactly one selector must be meaningful."""
    where = ["deleted_at IS NOT NULL"]
    params: dict = {}
    if all_deleted:
        pass
    elif ids:
        from sqlalchemy import bindparam
        stmt = text(
            "UPDATE articles SET deleted_at=NULL, delete_reason=NULL, delete_note=NULL "
            "WHERE deleted_at IS NOT NULL AND id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        with mysql_session() as s:
            res = s.execute(stmt, {"ids": list(ids)})
            return int(res.rowcount or 0)
    elif reason:
        where.append("delete_reason = :r")
        params["r"] = reason
    else:
        raise ValueError("restore() needs ids=, reason=, or all_deleted=True")

    with mysql_session() as s:
        res = s.execute(text(
            "UPDATE articles SET deleted_at=NULL, delete_reason=NULL, delete_note=NULL "
            f"WHERE {' AND '.join(where)}"
        ), params)
        return int(res.rowcount or 0)


# ----- Physical purge -----

# Reasons that are worth a recovery attempt before the row disappears. A row in
# this set is only purged once enrich.py has actually tried to fetch its body
# (content_fetched_at IS NOT NULL), so the grace window can never race the
# recovery: 原文丢失 rows are attempted first, and only unrecoverable ones leave.
RECOVERABLE_REASONS = ("llm_failed", "body_failed", "no_text")


def purge(grace_days: int = 7, limit: int = 5000,
          with_signals: bool = False, dry_run: bool = False) -> dict:
    """Physically delete rows soft-deleted more than `grace_days` ago.

    Child rows (embeddings, cluster membership) are removed first; no FK
    constraints exist on this schema. Behavioral signals are kept by default so
    a purge never silently rewrites the user's own history.

    Rows marked 原文丢失/llm_failed are held back until enrichment has attempted
    them (`content_fetched_at` set) — deleting a recoverable original would
    defeat the point of the soft-delete + recovery round trip.
    """
    cutoff = clock.now_naive() - timedelta(days=max(0, int(grace_days)))
    recoverable = ", ".join(f"'{r}'" for r in RECOVERABLE_REASONS)
    has_fetch_col = "content_fetched_at" in capabilities()
    hold_back = (f"(delete_reason NOT IN ({recoverable})"
                 + (" OR content_fetched_at IS NOT NULL)" if has_fetch_col else ")")) \
        if "delete_reason" in capabilities() else "1=1"
    with mysql_session() as s:
        rows = s.execute(text(
            "SELECT id FROM articles WHERE deleted_at IS NOT NULL "
            f"AND deleted_at < :cutoff AND {hold_back} "
            "ORDER BY deleted_at ASC LIMIT :lim"
        ), {"cutoff": cutoff, "lim": limit}).fetchall()
        held = int(s.execute(text(
            "SELECT COUNT(*) FROM articles WHERE deleted_at IS NOT NULL "
            f"AND deleted_at < :cutoff AND NOT {hold_back}"
        ), {"cutoff": cutoff}).scalar() or 0)
    ids = [int(r[0]) for r in rows]
    base = {"cutoff": clock.iso(cutoff), "grace_days": grace_days,
            "held_for_recovery": held, "candidates": len(ids)}
    if dry_run:
        return {"purged": 0, "dry_run": True, "ids": ids, **base}
    if not ids:
        return {"purged": 0, **base}

    from sqlalchemy import bindparam
    from .config import settings

    def _stmt(sql: str):
        return text(sql).bindparams(bindparam("ids", expanding=True))

    # One transaction for every delete. With a session per statement, a failure
    # after the child DELETEs had committed physically removed cluster
    # membership and embeddings while the article row survived — and neither
    # child table is backed up anywhere. Missing child tables are skipped
    # instead of aborting the whole purge.
    members = embeddings = signals = 0
    with mysql_session() as s:
        present = {r[0] for r in s.execute(text(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME IN "
            "('article_cluster_members','article_embeddings','user_signals')"
        ), {"db": settings.db_name}).fetchall()}

        def _run(sql: str) -> int:
            return int(s.execute(_stmt(sql), {"ids": ids}).rowcount or 0)

        if "article_cluster_members" in present:
            members = _run("DELETE FROM article_cluster_members WHERE article_id IN :ids")
        if "article_embeddings" in present:
            embeddings = _run("DELETE FROM article_embeddings WHERE article_id IN :ids")
        if with_signals and "user_signals" in present:
            signals = _run("DELETE FROM user_signals WHERE article_id IN :ids")
        articles = _run(
            "DELETE FROM articles WHERE id IN :ids AND deleted_at IS NOT NULL")

    return {
        "purged": articles,
        "cluster_members": members,
        "embeddings": embeddings,
        "signals": signals,
        **base,
    }


def stats() -> dict:
    """Current curation state: marked rows by reason + how many are purgeable."""
    out: dict = {"deleted": 0, "by_reason": {}, "purgeable": 0,
                 "held_for_recovery": 0, "missing_content": 0, "has_content": 0,
                 "missing_terminal": 0}
    with mysql_session() as s:
        if "deleted_at" not in capabilities():
            return out
        for r in s.execute(text(
            "SELECT COALESCE(delete_reason, 'unknown') r, COUNT(*) n FROM articles "
            "WHERE deleted_at IS NOT NULL GROUP BY r ORDER BY n DESC"
        )).fetchall():
            out["by_reason"][r[0]] = int(r[1])
            out["deleted"] += int(r[1])
        # Same predicate as purge(): what would actually leave right now.
        recoverable = ", ".join(f"'{r}'" for r in RECOVERABLE_REASONS)
        out["purgeable"] = int(s.execute(text(
            "SELECT COUNT(*) FROM articles WHERE deleted_at IS NOT NULL "
            "AND deleted_at < NOW() - INTERVAL 7 DAY "
            f"AND (delete_reason NOT IN ({recoverable})"
            "     OR content_fetched_at IS NOT NULL)"
        )).scalar() or 0)
        out["held_for_recovery"] = int(s.execute(text(
            "SELECT COUNT(*) FROM articles WHERE deleted_at IS NOT NULL "
            f"AND delete_reason IN ({recoverable}) "
            "AND content_fetched_at IS NULL"
        )).scalar() or 0)
        if "content_status" in capabilities():
            out["has_content"] = int(s.execute(text(
                "SELECT COUNT(*) FROM articles WHERE content IS NOT NULL "
                "AND content <> '' AND deleted_at IS NULL"
            )).scalar() or 0)
            # Same terminal verdicts the enrich queue skips (enrich.eligible_*):
            # 'gone' rows will never carry a body, so counting them as
            # "missing" made the coverage bar permanently stop short of 100%.
            out["missing_content"] = int(s.execute(text(
                "SELECT COUNT(*) FROM articles WHERE (content IS NULL OR content = '') "
                "AND deleted_at IS NULL AND (fetch_status IS NULL OR fetch_status NOT IN (403, 404)) "
                "AND (content_status IS NULL OR content_status NOT IN ('gone', 'nav_only'))"
            )).scalar() or 0)
            out["missing_terminal"] = int(s.execute(text(
                "SELECT COUNT(*) FROM articles WHERE (content IS NULL OR content = '') "
                "AND deleted_at IS NULL "
                "AND content_status IN ('gone', 'nav_only')"
            )).scalar() or 0)
    return out
