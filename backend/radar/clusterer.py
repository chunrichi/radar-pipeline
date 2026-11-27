"""Clusterer: group articles that are about the same underlying thing.

Inputs:
- `articles.cluster_hint` (set by the LLM at classify time)
- `articles.title`, `articles.pub_date`, `articles.attention_score`,
  `articles.recommendation`, `articles.novelty_signal`,
  `articles.user_signal_score`

For each unique cluster_hint:
- One row in `article_clusters` with cluster_key = hint, member_count, best
  article id, label.
- One row per member in `article_cluster_members`.
- `articles.cluster_rank` (1 = best) and `articles.cluster_label` are written
  back so list views can hide non-best siblings and label clusters.

Selection of "best" (the article the UI shows as the cluster entry):
1. Highest rank_score (recomputed by attention.recompute_rank_scores).
2. Tiebreak: more recent pub_date.
3. Tiebreak: longer content_lines (the more substantial write-up).

This module is idempotent and incremental: it only re-evaluates clusters
whose last_seen_at is recent or whose membership has changed.
"""
from __future__ import annotations

import logging
from datetime import datetime
from sqlalchemy import text

from .db import describe_exc, mysql_session, run_with_retry
from . import clock
from .config import settings
from .schema import eligible as _eligible

LOG = logging.getLogger(__name__)

# Ceiling of `article_cluster_members.rank_in_cluster` and
# `articles.cluster_rank` (SMALLINT UNSIGNED). A hint is whatever topic the
# classifier emits, and a topic bucket can outgrow any fixed rank column —
# `topic-vibe-coding` reached 128 members on 2026-11-27 and, against the old
# signed TINYINT (max 127), every pass died with MySQL 1264. Ranks past the
# ceiling collapse onto the last slot: only the head of a 65k-member "cluster"
# ever needs a stable order.
MAX_RANK = 65535


def _has_v3_columns(s) -> set[str]:
    return {r[0] for r in s.execute(text(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
    ), {"db": settings.db_name}).fetchall()}


def _hint_groups(s, source: str | None = None) -> list[tuple[str, int, datetime]]:
    """Return [(cluster_hint, member_count, max_pub_date), ...] for hints
    with at least 2 members and a non-empty label."""
    sql = f"""
        SELECT cluster_hint, COUNT(*) c, MAX(pub_date) max_pub
        FROM articles
        WHERE cluster_hint IS NOT NULL AND cluster_hint <> ''
          AND category IS NOT NULL AND category <> ''
          AND {_eligible()}
          {("AND source = :src" if source else "")}
        GROUP BY cluster_hint
        HAVING c >= 1
        ORDER BY max_pub DESC
    """
    params = {"src": source} if source else {}
    return [tuple(r) for r in s.execute(text(sql), params).fetchall()]


def _label_from_hint(hint: str, titles: list[str]) -> str:
    """Build a short human label for a cluster.

    Heuristic: prefer the most common 2-3 keyword across the member titles.
    If that fails, fall back to the hint itself.
    """
    if not titles:
        return hint
    from collections import Counter
    import re
    stop = set("the and with from this that have are for not you your but our what into out use new as about on in to a is of it")
    words: Counter = Counter()
    for t in titles:
        for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", t):
            wl = w.lower()
            if wl in stop:
                continue
            words[wl] += 1
    top = [w for w, _ in words.most_common(5)][:3]
    if not top:
        return hint
    return " · ".join(top)[:255]


def run_clusterer(min_members: int = 1, source: str | None = None,
                  limit: int | None = None) -> dict:
    """One clusterer pass.

    min_members: ignore hints with fewer than N members. Default 1 means every
    hint becomes a cluster; raise to 2 to only cluster truly-related items.
    source: if given, only cluster hints whose members are from this source.
    limit: cap on the number of hints considered (top by recency). None = all.

    Returns {"clusters_upserted", "members_updated"}, plus "errors" (count) and
    "error_samples" when individual hints failed; a failed hint is logged and
    skipped, never fatal to the pass.
    """
    with mysql_session() as s:
        cols = _has_v3_columns(s)
        if {"cluster_hint", "cluster_rank", "cluster_label"} - cols:
            return {"clusters_upserted": 0, "members_updated": 0,
                    "skipped": "v3 columns missing"}
        if not {"rank_score", "pub_date", "content_lines"} <= cols:
            return {"clusters_upserted": 0, "members_updated": 0,
                    "skipped": "rank_score or content_lines missing"}

        hints = _hint_groups(s, source=source)
        if limit is not None and limit >= 0:
            hints = hints[:limit]
        if not hints:
            return {"clusters_upserted": 0, "members_updated": 0}

    upserted = 0
    members_updated = 0
    now = clock.now_naive()

    def _upsert_hint(hint: str, max_pub: datetime | None) -> int:
        """One hint's upsert as a single transaction, retried on lock errors."""
        with mysql_session() as s:
            rows = s.execute(text(f"""
                SELECT a.id, a.title, a.pub_date, a.rank_score,
                       a.attention_score, a.recommendation, a.novelty_signal,
                       a.user_signal_score, a.content_lines
                FROM articles a
                WHERE a.cluster_hint = :hint
                  AND a.category IS NOT NULL AND a.category <> ''
                  AND {_eligible("a")}
                ORDER BY a.rank_score IS NULL ASC, a.rank_score DESC,
                         a.pub_date DESC, a.id DESC,
                         COALESCE(a.content_lines, 0) DESC
            """), {"hint": hint}).fetchall()
            if len(rows) < min_members:
                return 0
            titles = [r.title for r in rows if r.title]
            label = _label_from_hint(hint, titles)
            best_id = int(rows[0].id)

            # Upsert cluster row
            cluster_id = s.execute(text("""
                SELECT id FROM article_clusters WHERE cluster_key = :k
            """), {"k": hint}).scalar()
            if cluster_id:
                s.execute(text("""
                    UPDATE article_clusters
                    SET label = :l, member_count = :c,
                        best_article_id = :b, last_seen_at = :ls
                    WHERE id = :id
                """), {"l": label, "c": len(rows), "b": best_id,
                       "ls": max_pub or now, "id": cluster_id})
            else:
                s.execute(text("""
                    INSERT INTO article_clusters
                        (cluster_key, label, member_count, best_article_id,
                         first_seen_at, last_seen_at)
                    VALUES (:k, :l, :c, :b, :fs, :ls)
                """), {"k": hint, "l": label, "c": len(rows),
                       "b": best_id, "fs": max_pub or now, "ls": max_pub or now})
                cluster_id = s.execute(text(
                    "SELECT id FROM article_clusters WHERE cluster_key = :k"
                ), {"k": hint}).scalar()

            # Wipe and re-insert members
            s.execute(text("""
                DELETE FROM article_cluster_members WHERE cluster_id = :c
            """), {"c": cluster_id})
            for position, r in enumerate(rows, start=1):
                rank = min(position, MAX_RANK)
                s.execute(text("""
                    INSERT INTO article_cluster_members
                        (cluster_id, article_id, rank_in_cluster)
                    VALUES (:c, :a, :r)
                """), {"c": cluster_id, "a": int(r.id), "r": rank})
                # Mirror rank into articles.cluster_rank for cheap filtering
                s.execute(text("""
                    UPDATE articles SET cluster_rank = :r,
                        cluster_label = :l WHERE id = :id
                """), {"r": rank, "l": label if rank == 1 else label,
                       "id": int(r.id)})
        return len(rows)

    # One hint's failure must not strand the rest of the pass. `_upsert_hint`
    # is a per-hint transaction, so a bad row rolls back only its own cluster —
    # before this guard, one oversized group (the 1264 above) aborted the loop
    # and left ~15k hints un-clustered for days while the failure inbox filled.
    errors: list[dict] = []
    for hint, _count, max_pub in hints:
        try:
            members_updated += run_with_retry(
                lambda h=hint, m=max_pub: _upsert_hint(h, m))
            upserted += 1
        except Exception as e:
            message = describe_exc(e)
            errors.append({"hint": hint, "error": message})
            LOG.warning("clusterer: hint %r skipped: %s", hint, message)

    out: dict = {"clusters_upserted": upserted, "members_updated": members_updated}
    if errors:
        out["errors"] = len(errors)
        out["error_samples"] = errors[:5]
    return out