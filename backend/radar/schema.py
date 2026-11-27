"""Shared MySQL schema helpers: idempotent migration + canonical SQL fragments.

Why this module exists
----------------------
`articles.fetch_status` grew two meanings over time:

  * ``1``  — row inserted by the RSS fetcher (`fetchers/sap_rss.py`), body
             never fetched. Also ``0`` (pipeline default / unknown).
  * ``200 / 403 / 404`` — HTTP status of the *body* fetch.

Every read path used to filter on ``fetch_status IS NULL OR fetch_status='200'``
which silently excluded the ``1`` and ``0`` rows. Result: 69 articles were
counted as "待分类" by the sidebar while no worker would ever pick them up.
The fragments below are the single source of truth for
"this row is live and classifiable"; the fetch-status collision is resolved by
treating 403/404 (real body failures) as the only hard failure.

Also owns the idempotent ALTER for the curation columns (soft delete + stored
original content), because MySQL has no ``ADD COLUMN IF NOT EXISTS``.
"""
from __future__ import annotations

import sys

from sqlalchemy import text

from .db import mysql_session

# Columns that mark a row deleted instead of removing it. Physical deletion is a
# separate, delayed step (curation.purge) so every mistake stays reversible.
CURATION_COLUMNS: list[tuple[str, str]] = [
    ("deleted_at",         "DATETIME(3) NULL COMMENT 'soft delete marker; NULL = live'"),
    ("delete_reason",      "VARCHAR(32) NULL COMMENT 'placeholder|llm_failed|body_failed|no_text|manual'"),
    ("delete_note",        "VARCHAR(255) NULL COMMENT 'why, e.g. fetch_status=403'"),
    ("content_summary",    "TEXT NULL COMMENT 'LLM summary/extract of the stored original body'"),
    ("content_status",      "VARCHAR(16) NULL COMMENT 'ok|nav_only|blocked|gone|error'"),
    ("content_source",     "VARCHAR(16) NULL COMMENT 'firecrawl|http'"),
    ("content_fetched_at", "DATETIME(3) NULL COMMENT 'when the body was captured'"),
]

CURATION_INDEXES: list[tuple[str, str]] = [
    # purge scan (deleted_at < cutoff) and the live filter both use this
    ("idx_articles_deleted", "(`deleted_at`)"),
]

# Score columns added after the v3 migration. `topic_heat` is corpus-wide topic
# activity (lexical, computed by attention.compute_corpus_scores) and is what
# the UI shows as 热门度; it exists because the behavior-only
# `user_signal_score` is NULL for every article the single reader has not
# opened. Added here as well as in a script so a fresh deploy self-heals.
SCORE_COLUMNS: list[tuple[str, str]] = [
    ("topic_heat", "DECIMAL(4,3) DEFAULT NULL COMMENT 'lexical topic heat 0-1 (热门度)'"),
    # 个人偏好分：六维加权 + 类别偏好；由 attention.recompute_rank_scores
    # 随 rank_score 一起维护，画像由 personalize.py 每 3 天校准一次。
    ("personal_score", "DECIMAL(4,3) DEFAULT NULL COMMENT 'personalized rank score 0-1 (个人偏好)'"),
]

# Classification provenance. Without these, "was this row scored on its real
# body or on a 103-character teaser, and by which prompt?" was unanswerable —
# so a teaser-scored row could never be upgraded once the body arrived, and
# changing the prompt could only be backfilled by wiping the whole corpus
# (`reset_classification.py`).
CLASSIFY_COLUMNS: list[tuple[str, str]] = [
    ("classify_input", "VARCHAR(16) NULL COMMENT 'body|teaser — what the LLM actually read'"),
    ("prompt_version", "VARCHAR(32) NULL COMMENT 'hash of the classify prompt+schema that wrote this row'"),
    ("category_raw",   "VARCHAR(64) NULL COMMENT 'label the model returned before enum snapping'"),
]

# Hard failures: the body fetch answered 403/404. Those rows are excluded from
# classify/attention until enrich.py either recovers the body or curation marks
# them as 原文丢失.
FETCH_HARD_FAILURES = (403, 404)

_caps: set[str] | None = None
_caps_warned = False


def table_columns(table: str = "articles") -> set[str]:
    """Column names of `table` in the configured schema."""
    from .config import settings
    with mysql_session() as s:
        return {r[0] for r in s.execute(text(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME=:t"
        ), {"db": settings.db_name, "t": table}).fetchall()}


def capabilities(refresh: bool = False) -> set[str]:
    """Cached column set for `articles` (refreshed by ensure_curation_schema).

    A *failure* is never cached. From an empty set, `live()` degrades to `1=1`
    and `eligible()` loses the soft-delete filter — which also weakens
    curation's `hold_back` guard and makes `detect_junk`'s `has_body` check
    permanently false. Caching `set()` made that state permanent for the whole
    process, because `set()` is not None so nothing ever retried. Return an
    empty set for this one call and attempt the query again next time.
    """
    global _caps, _caps_warned
    if _caps is None or refresh:
        try:
            _caps = table_columns()
            _caps_warned = False
        except Exception as e:
            if not _caps_warned:
                print(f"[schema] capabilities() failed, will retry: {e}",
                      file=sys.stderr)
                _caps_warned = True
            return set()
    return _caps


def _col(alias: str, name: str) -> str:
    return f"{alias}.{name}" if alias else name


def live(alias: str = "") -> str:
    """SQL fragment: row is not soft-deleted. Degrades to 1=1 pre-migration."""
    if "deleted_at" not in capabilities():
        return "1=1"
    return f"{_col(alias, 'deleted_at')} IS NULL"


def fetch_ok(alias: str = "") -> str:
    """SQL fragment: body fetch is not a known hard failure (403/404)."""
    return (f"({_col(alias, 'fetch_status')} IS NULL "
            f"OR {_col(alias, 'fetch_status')} NOT IN (403, 404))")


def eligible(alias: str = "") -> str:
    """Row is live and eligible for classify / attention / clustering."""
    return f"({live(alias)} AND {fetch_ok(alias)})"


def has_body(alias: str = "") -> str:
    """SQL fragment: the original body was captured (not just the RSS teaser)."""
    return (f"({_col(alias, 'content')} IS NOT NULL "
            f"AND CHAR_LENGTH({_col(alias, 'content')}) > 0)")


def needs_classify(alias: str = "") -> str:
    """SQL fragment: no category yet — the normal classify queue."""
    return (f"({_col(alias, 'category')} IS NULL "
            f"OR {_col(alias, 'category')} = '')")


def needs_extract(alias: str = "") -> str:
    """SQL fragment: a *legacy* row that has a body but no extraction.

    `content_summary` comes out of the same call as the classification (that is
    what halved the cost), so a row classified before that change — or one whose
    body was captured afterwards — sits there with a body and no digest.

    Bounded by `prompt_version`: any row this pass processes gains the current
    version marker and therefore *leaves* the population, even when the model
    answers with no extraction at all (NO_CONTENT / chrome). Without that bound
    the pass would re-ask the same unproductive rows on every timer round.
    Rows classified since the migration are handled by upgrade_filter() instead
    (teaser scored, body arrived later), which also produces the extraction.
    """
    caps = capabilities()
    if "content_summary" not in caps:
        return "1=0"
    stale = ("1=1" if "prompt_version" not in caps
             else f"({_col(alias, 'prompt_version')} IS NULL "
                  f"OR {_col(alias, 'prompt_version')} = '')")
    return (f"({_col(alias, 'category')} IS NOT NULL "
            f"AND CHAR_LENGTH({_col(alias, 'category')}) > 0 "
            f"AND {has_body(alias)} "
            f"AND ({_col(alias, 'content_summary')} IS NULL "
            f"OR CHAR_LENGTH({_col(alias, 'content_summary')}) = 0) "
            f"AND {stale})")


def upgrade_filter(alias: str = "",
                   prompt_version: str | None = None) -> tuple[str, dict]:
    """SQL + params for rows worth classifying *again*.

    Two bounded cases:

      * a row classified from a teaser that meanwhile got a captured body
        (`classify_input='teaser' AND has_body`) — the cheap, always-on case;
      * a row written by an older prompt (`prompt_version` NULL or different) —
        only included when the caller passes `prompt_version`, i.e. an explicit,
        operator-initiated backfill. Leaving this on by default would requeue
        the entire corpus on the next prompt tweak and burn the whole quota.

    Pre-migration (no `classify_input` column) there is nothing to upgrade, so
    the fragment degrades to a false predicate instead of raising.

    The *same* helper builds the queue and the script's `COUNT(*)`, which is
    what keeps them from disagreeing (the failure mode that used to make the
    backfill script POST batches the API refused, over and over).
    """
    caps = capabilities()
    if "classify_input" not in caps:
        return "1=0", {}
    teaser = (f"({_col(alias, 'classify_input')} = 'teaser' "
              f"AND {has_body(alias)})")
    params: dict = {}
    if prompt_version and "prompt_version" in caps:
        stale = (f"({_col(alias, 'prompt_version')} IS NULL "
                 f"OR {_col(alias, 'prompt_version')} <> :prompt_version)")
        params["prompt_version"] = prompt_version
        return f"({teaser} OR {stale})", params
    return teaser, params


def ensure_curation_schema(verbose: bool = False) -> dict:
    """Idempotently add curation columns + index. Safe to run on every boot."""
    global _caps
    added_cols: list[str] = []
    added_idx: list[str] = []

    existing = table_columns()
    missing = [(n, ddl) for n, ddl in CURATION_COLUMNS if n not in existing]
    for name, ddl in missing:
        stmt = f"ALTER TABLE articles ADD COLUMN {name} {ddl}"
        with mysql_session() as s:
            s.execute(text(stmt))
        added_cols.append(name)
        if verbose:
            print(f"[schema] + column articles.{name}", file=sys.stderr)

    if missing or "deleted_at" not in existing:
        existing = table_columns()

    idx_names = {r[0] for r in _index_names()}
    for name, cols in CURATION_INDEXES:
        if name in idx_names:
            continue
        with mysql_session() as s:
            s.execute(text(f"ALTER TABLE articles ADD INDEX {name} {cols}"))
        added_idx.append(name)
        if verbose:
            print(f"[schema] + index articles.{name}", file=sys.stderr)

    _caps = None
    caps = capabilities(refresh=True)
    return {"added_columns": added_cols, "added_indexes": added_idx,
            "columns": sorted(caps)}


def _index_names() -> list[tuple]:
    from .config import settings
    with mysql_session() as s:
        return list(s.execute(text(
            "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
        ), {"db": settings.db_name}).fetchall())


def ensure_score_schema(verbose: bool = False) -> dict:
    """Idempotently add the post-v3 score columns. Safe on every boot."""
    global _caps
    added: list[str] = []
    existing = table_columns()
    for name, ddl in SCORE_COLUMNS:
        if name in existing:
            continue
        with mysql_session() as s:
            s.execute(text(f"ALTER TABLE articles ADD COLUMN {name} {ddl}"))
        added.append(name)
        if verbose:
            print(f"[schema] + column articles.{name}", file=sys.stderr)
    if added:
        _caps = None
        capabilities(refresh=True)
    return {"added_columns": added}


def ensure_classify_schema(verbose: bool = False) -> dict:
    """Idempotently add the classification-provenance columns.

    Same contract as `ensure_curation_schema`: safe to run on every boot, and
    the process-wide column cache is invalidated when something was added so
    `upgrade_filter()` / `_classify_one()` see the new columns immediately.
    """
    global _caps
    added: list[str] = []
    existing = table_columns()
    for name, ddl in CLASSIFY_COLUMNS:
        if name in existing:
            continue
        with mysql_session() as s:
            s.execute(text(f"ALTER TABLE articles ADD COLUMN {name} {ddl}"))
        added.append(name)
        if verbose:
            print(f"[schema] + column articles.{name}", file=sys.stderr)
    if added:
        _caps = None
        capabilities(refresh=True)
    return {"added_columns": added}


def _table_has_unique(table: str, index_name: str) -> bool:
    """True when `table` carries a UNIQUE index literally named `index_name`.

    `information_schema.STATISTICS` lists every index with `NON_UNIQUE=0` for
    both the primary key and unique keys, so matching on INDEX_NAME +
    NON_UNIQUE=0 is enough and needs no join against TABLE_CONSTRAINTS.
    Foreign keys are NOT visible here — they are indexed under the index name,
    never under the constraint name; see `_fk_exists`.
    """
    from .config import settings
    with mysql_session() as s:
        row = s.execute(text(
            "SELECT 1 FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA=:db AND TABLE_NAME=:t "
            "  AND INDEX_NAME=:n AND NON_UNIQUE=0 LIMIT 1"
        ), {"db": settings.db_name, "t": table, "n": index_name}).first()
    return row is not None


def _fk_exists(constraint_name: str) -> bool:
    """A foreign key only appears in `KEY_COLUMN_USAGE` (with a non-null
    `REFERENCED_TABLE_NAME`), never under its own name in `STATISTICS` — the
    latter only knows the index that backs it. Guarding an FK with an
    index-existence check therefore loops forever trying to re-add an FK that
    was already applied, ending in ER_FK_DUP_NAME (1826).
    """
    from .config import settings
    with mysql_session() as s:
        row = s.execute(text(
            "SELECT 1 FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA=:db AND CONSTRAINT_NAME=:n LIMIT 1"
        ), {"db": settings.db_name, "n": constraint_name}).first()
    return row is not None


def ensure_storage_hygiene_schema(verbose: bool = False) -> dict:
    """v13 storage-hygiene fixes — idempotent, safe on every boot.

    1. `article_embeddings(article_id, model)` UNIQUE: stops the
       sha256-pseudo-vector row from being silently overwritten by a real
       embedding later (different model, same article_id). Measured 2026-10-12
       the table holds no rows in production, so swapping the key is free.
       NB: the fresh-install DDL (`scripts/migrate_v3_signals.py`) still
       creates the old shape — `article_id INT PRIMARY KEY` and no FK — so a
       brand-new database is NOT a no-op here; this function is what reshapes
       it. Only an already-migrated database short-circuits on the guards.
    2. `article_cluster_members.cluster_id` FK with ON DELETE CASCADE, plus
       an FK on `article_clusters.best_article_id` SET NULL: when a purged
       article goes away the child row vanishes too, and `best_article_id`
       no longer points at a tombstone. The `clusterer.py` re-insert
       already runs every cycle, so a transient NULL is healed on the next
       rebuild; without this the UI's "best of cluster" card could 404.
    """
    from .config import settings
    added: list[str] = []

    # 1. article_embeddings: make (article_id, model) the unique key.
    if not _table_has_unique("article_embeddings", "uk_article_model"):
        with mysql_session() as s:
            # Drop the old single-column PK first: `PRIMARY KEY (article_id)`
            # caps the table at one row per article, which is exactly the
            # collision this step removes — a second model could never be
            # stored next to the first. (article_id) is also the leading column
            # of the new UK, so keeping both would just be a redundant index.
            # Only do this when the column set actually looks like v3 — guarded
            # by a check on `article_id` being the only PK column.
            pk_cols = [r[0] for r in s.execute(text(
                "SELECT COLUMN_NAME FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='article_embeddings' "
                "  AND INDEX_NAME='PRIMARY'"
            ), {"db": settings.db_name}).fetchall()]
            if pk_cols == ["article_id"]:
                s.execute(text(
                    "ALTER TABLE article_embeddings DROP PRIMARY KEY"
                ))
            s.execute(text(
                "ALTER TABLE article_embeddings "
                "ADD UNIQUE KEY uk_article_model (article_id, model)"
            ))
        added.append("article_embeddings.uk_article_model")
        if verbose:
            print("[schema] + uk article_embeddings(article_id, model)",
                  file=sys.stderr)

    # 2. article_cluster_members: FK to article_clusters.
    # Both `cluster_id` (here) and `article_clusters.id` are plain INT, so
    # this FK is type-compatible. `article_id` needs a widening ALTER first
    # because `articles.id` is BIGINT UNSIGNED — that happens in step 4,
    # which rewrites this table's article_id column.
    if not _fk_exists("fk_acm_cluster"):
        with mysql_session() as s:
            s.execute(text(
                "ALTER TABLE article_cluster_members "
                "ADD CONSTRAINT fk_acm_cluster "
                "FOREIGN KEY (cluster_id) REFERENCES article_clusters(id) "
                "ON DELETE CASCADE"
            ))
        added.append("article_cluster_members.fk_acm_cluster")
        if verbose:
            print("[schema] + fk article_cluster_members.cluster_id -> clusters(id)",
                  file=sys.stderr)

    # 3. article_clusters.best_article_id: SET NULL on delete so a purged
    # best article doesn't leave the cluster row pointing at a tombstone.
    # First widen the column to BIGINT UNSIGNED (must match `articles.id`),
    # then NULL out any orphans, then add the FK. Measured 2026-10-12:
    # max(article_id)=20034 over ~5.3k child rows, so the widening is a table
    # rebuild that still finishes in milliseconds — INT -> BIGINT UNSIGNED is
    # NOT a metadata-only change, but the table is small enough not to care.
    if not _fk_exists("fk_ac_best_article"):
        with mysql_session() as s:
            col_type = s.execute(text(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='article_clusters' "
                "  AND COLUMN_NAME='best_article_id'"
            )).scalar()
            if col_type and "bigint" not in col_type.lower():
                s.execute(text(
                    "ALTER TABLE article_clusters "
                    "MODIFY COLUMN best_article_id BIGINT UNSIGNED DEFAULT NULL"
                ))
                if verbose:
                    print("[schema] widen article_clusters.best_article_id -> BIGINT UNSIGNED",
                          file=sys.stderr)
            nulled = s.execute(text(
                "UPDATE article_clusters ac "
                "LEFT JOIN articles a ON a.id = ac.best_article_id "
                "SET ac.best_article_id = NULL "
                "WHERE ac.best_article_id IS NOT NULL AND a.id IS NULL"
            )).rowcount
            if nulled and verbose:
                print(f"[schema] nulled {nulled} orphan best_article_id rows",
                      file=sys.stderr)
            s.execute(text(
                "ALTER TABLE article_clusters "
                "ADD CONSTRAINT fk_ac_best_article "
                "FOREIGN KEY (best_article_id) REFERENCES articles(id) "
                "ON DELETE SET NULL"
            ))
        added.append("article_clusters.fk_ac_best_article")
        if verbose:
            print("[schema] + fk article_clusters.best_article_id -> articles(id)",
                  file=sys.stderr)

    # 4. article_cluster_members.article_id: same widening, then FK back to
    # articles. With this in place a purged article drops its cluster row
    # along with its embedding/signal rows (the existing explicit DELETE in
    # curation.purge keeps doing the rest).
    if not _fk_exists("fk_acm_article"):
        with mysql_session() as s:
            col_type = s.execute(text(
                "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='article_cluster_members' "
                "  AND COLUMN_NAME='article_id'"
            )).scalar()
            if col_type and "bigint" not in col_type.lower():
                s.execute(text(
                    "ALTER TABLE article_cluster_members "
                    "MODIFY COLUMN article_id BIGINT UNSIGNED NOT NULL"
                ))
                if verbose:
                    print("[schema] widen article_cluster_members.article_id -> BIGINT UNSIGNED",
                          file=sys.stderr)
            # Measured 2026-10-12: 6 rows in production point at articles
            # that are gone (physical drift, not soft delete — the soft-
            # deleted ones still satisfy the FK). Drop only the truly
            # orphaned rows; the 30 soft-deleted members stay because their
            # `articles.deleted_at` row is still present and the FK
            # accepts it.
            removed = s.execute(text(
                "DELETE m FROM article_cluster_members m "
                "LEFT JOIN articles a ON a.id = m.article_id "
                "WHERE a.id IS NULL"
            )).rowcount
            if removed and verbose:
                print(f"[schema] dropped {removed} orphan cluster_member rows",
                      file=sys.stderr)
            s.execute(text(
                "ALTER TABLE article_cluster_members "
                "ADD CONSTRAINT fk_acm_article "
                "FOREIGN KEY (article_id) REFERENCES articles(id) "
                "ON DELETE CASCADE"
            ))
        added.append("article_cluster_members.fk_acm_article")
        if verbose:
            print("[schema] + fk article_cluster_members.article_id -> articles(id)",
                  file=sys.stderr)

    return {"added": added}
