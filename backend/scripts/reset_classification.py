"""Clear all classification output so the corpus can be classified again.

What is cleared (derived data only):
    articles.category, category_options, summary_zh,
    development_value, novelty, usefulness, recommendation,
    attention_score, audience_tags, cluster_hint, cluster_label, cluster_rank,
    novelty_llm, novelty_signal, user_signal_score, rank_score
    article_clusters, article_cluster_members, article_embeddings
    (optionally) attempt_items score_*/category/… — task history, off by default

What is deliberately kept:
    the fetched originals (`content`, `content_summary`, `content_status`,
    `content_source`, `content_fetched_at`), `fetch_status`, the soft-delete
    markers (`deleted_at` / `delete_reason`) — otherwise 9 marked rows would
    come back to life and 98 captured bodies would be thrown away — plus
    `summary`, `tags`, `pub_date`, `created_at`, `user_signals` and the
    task/attempt log.

A snapshot table (`articles_backup_<beijing-timestamp>`) is written first
unless --no-backup, so the reset is reversible.

    python scripts/reset_classification.py                 # dry run
    python scripts/reset_classification.py --apply
    python scripts/reset_classification.py --apply --include-attempt-items
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from radar import clock  # noqa: E402
from radar.db import mysql_session  # noqa: E402
from radar.schema import capabilities  # noqa: E402

MARKER = "classification_reset"

CLASSIFY_COLUMNS = [
    "category", "category_options", "summary_zh",
    "development_value", "novelty", "usefulness", "recommendation",
    "attention_score", "audience_tags", "cluster_hint", "cluster_label",
    "cluster_rank", "novelty_llm", "novelty_signal", "user_signal_score",
    "topic_heat", "rank_score",
]

ATTEMPT_ITEM_COLUMNS = [
    "score_attention", "score_novelty", "score_useful", "score_rec",
    "category", "cluster_hint", "audience_tags", "rationale", "summary_zh",
]

DERIVED_TABLES = ["article_clusters", "article_cluster_members", "article_embeddings"]


def _count_classified() -> int:
    with mysql_session() as s:
        return int(s.execute(text(
            "SELECT COUNT(*) FROM articles "
            "WHERE category IS NOT NULL AND category <> ''"
        )).scalar() or 0)


def _backup_name() -> str:
    return "articles_backup_" + clock.now().strftime("%Y%m%d_%H%M%S")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="actually write; without it this is a dry run")
    ap.add_argument("--no-backup", action="store_true")
    ap.add_argument("--include-attempt-items", action="store_true",
                    help="also blank the per-item results in the task log")
    args = ap.parse_args()

    cols = capabilities()
    present = [c for c in CLASSIFY_COLUMNS if c in cols]
    missing = [c for c in CLASSIFY_COLUMNS if c not in cols]

    print(f"timezone  : {clock.tz()}")
    print(f"classified: {_count_classified()} rows currently have a category")
    print(f"columns   : {len(present)} to clear"
          + (f" (absent: {', '.join(missing)})" if missing else ""))
    with mysql_session() as s:
        for t in DERIVED_TABLES:
            n = int(s.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar() or 0)
            print(f"table     : {t} = {n} rows")
        kept = int(s.execute(text(
            "SELECT COUNT(*) FROM articles WHERE content IS NOT NULL "
            "AND CHAR_LENGTH(content) > 0")).scalar() or 0)
        print(f"kept      : {kept} captured originals, "
              f"{int(s.execute(text('SELECT COUNT(*) FROM articles WHERE deleted_at IS NOT NULL')).scalar() or 0)} soft-deleted rows")

    if not args.apply:
        print("\ndry run — nothing written. Re-run with --apply.")
        return

    backup = None
    if not args.no_backup:
        backup = _backup_name()
        select_cols = ", ".join(["id", "source", "title"] + present)
        with mysql_session() as s:
            s.execute(text(f"CREATE TABLE {backup} AS SELECT {select_cols} FROM articles"))
            s.execute(text(f"ALTER TABLE {backup} ADD PRIMARY KEY (id)"))
        print(f"backup    : {backup}")

    if present:
        assignments = ", ".join(f"{c}=NULL" for c in present)
        any_set = " OR ".join(f"{c} IS NOT NULL" for c in present)
        with mysql_session() as s:
            res = s.execute(text(
                f"UPDATE articles SET {assignments} WHERE {any_set}"))
            print(f"cleared   : articles → {int(res.rowcount or 0)} rows updated")

    with mysql_session() as s:
        for t in DERIVED_TABLES:
            res = s.execute(text(f"DELETE FROM {t}"))
            print(f"cleared   : {t} → {int(res.rowcount or 0)} rows deleted")

    if args.include_attempt_items:
        with mysql_session() as s:
            item_cols = [c for c in ATTEMPT_ITEM_COLUMNS
                         if c in {r[0] for r in s.execute(text(
                             "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                             "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='attempt_items'"))}]
            if item_cols:
                res = s.execute(text(
                    "UPDATE attempt_items SET "
                    + ", ".join(f"{c}=NULL" for c in item_cols)))
                print(f"cleared   : attempt_items → {int(res.rowcount or 0)} rows updated")

    with mysql_session() as s:
        s.execute(text("""
            CREATE TABLE IF NOT EXISTS pipeline_meta (
                k VARCHAR(64) NOT NULL PRIMARY KEY,
                v VARCHAR(255) NULL,
                updated_at DATETIME(3) NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))
        s.execute(text("""
            INSERT INTO pipeline_meta (k, v, updated_at) VALUES (:k, :v, :t)
            ON DUPLICATE KEY UPDATE v=VALUES(v), updated_at=VALUES(updated_at)
        """), {"k": MARKER, "t": clock.now_naive(),
               "v": f"{clock.iso(clock.now())} backup={backup or '-'}"})

    print(f"\ndone. classified rows now: {_count_classified()}. "
          f"Restore with: INSERT ... SELECT from {backup or '<backup table>'}.")


if __name__ == "__main__":
    main()
