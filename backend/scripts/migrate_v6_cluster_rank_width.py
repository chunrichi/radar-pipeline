"""Migrate v6: widen the cluster rank columns past 127.

Background
----------
`article_cluster_members.rank_in_cluster` (and the copy mirrored into
`articles.cluster_rank`) was a **signed TINYINT**: max 127. The value is just
the 1-based position of a member inside its `cluster_hint` group, and a group
can grow without bound — a hint is whatever topic the classifier emits
(`topic-vibe-coding`, `misc-empty`, ...), not a curated entity.

On 2026-11-27 `topic-vibe-coding` reached 128 members (94 Vibe-Coding + 34
Vibe-Coding-Daily) and every clustering pass died with:

    DataError: (pymysql.err.DataError) (1264, "Out of range value for column
    'rank_in_cluster' at row 1")

RDS runs with STRICT_TRANS_TABLES, so the INSERT raised instead of clamping.
That rolled back the cluster's own transaction *and* aborted the rest of the
pass, so ~15k of 15.5k hints stopped being re-clustered and the failure inbox
collected one row per classify batch.

Both columns become SMALLINT UNSIGNED (65535). `radar/clusterer.py` caps the
rank at that ceiling (MAX_RANK) and isolates per-hint failures so a single bad
group can never abort a pass again.

Idempotent: re-running is a no-op once the columns are wide enough.

Dry run:
    python scripts/migrate_v6_cluster_rank_width.py --dry-run
Apply:
    python scripts/migrate_v6_cluster_rank_width.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from radar.config import settings  # noqa: E402
from radar.db import mysql_session  # noqa: E402

# (table, column, DDL that makes it wide enough)
WIDEN: tuple[tuple[str, str, str], ...] = (
    ("article_cluster_members", "rank_in_cluster",
     "ALTER TABLE article_cluster_members "
     "MODIFY COLUMN rank_in_cluster SMALLINT UNSIGNED NOT NULL DEFAULT 1"),
    ("articles", "cluster_rank",
     "ALTER TABLE articles "
     "MODIFY COLUMN cluster_rank SMALLINT UNSIGNED NULL DEFAULT 0"),
)


def _wide_enough(current: str) -> bool:
    """True when the column can already hold a rank far past 127.

    startswith() rather than "int in type": `tinyint` contains "int" and is
    exactly the type this migration exists to get rid of.
    """
    kind = current.lower().strip()
    return ("unsigned" in kind and
            kind.startswith(("smallint", "mediumint", "int", "bigint", "integer")))


def _column_type(s, table: str, column: str) -> str | None:
    return s.execute(text(
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME=:t AND COLUMN_NAME=:c"
    ), {"db": settings.db_name, "t": table, "c": column}).scalar()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change, alter nothing")
    args = ap.parse_args()

    print(f"Target: {settings.db_host}:{settings.db_port}/{settings.db_name}")
    done: list[str] = []
    skipped: list[str] = []
    with mysql_session() as s:
        for table, column, ddl in WIDEN:
            current = _column_type(s, table, column)
            if current is None:
                skipped.append(f"{table}.{column} (missing)")
                print(f"  skip {table}.{column}: column does not exist")
                continue
            if _wide_enough(current):
                skipped.append(f"{table}.{column} ({current})")
                print(f"  ok   {table}.{column} = {current}")
                continue
            print(f"  +    {table}.{column}: {current} -> SMALLINT UNSIGNED")
            if not args.dry_run:
                s.execute(text(ddl))
                done.append(f"{table}.{column} ({current} -> smallint unsigned)")

    print(json.dumps({"altered": done, "already_wide": skipped,
                      "dry_run": args.dry_run}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
