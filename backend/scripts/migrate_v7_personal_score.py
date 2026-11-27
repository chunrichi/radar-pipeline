"""Migrate v7: add articles.personal_score for favorite-driven ranking.

Background
----------
The reader's 收藏 is the only explicit preference signal the pipeline has. The
generic rank_score is a fixed weighted sum and cannot learn that, say, SAP-AI
is starred 32% of the time while News-Update is starred 3% of the time.

radar/personalize.py learns that profile every three days and writes a score
per article. The column is intentionally separate from rank_score so the
generic ranking stays available, the change is auditable, and the rollback is
one file deletion (data/preference_profile.json) plus a rank pass.

Idempotent: existing column/index are left alone.

Dry run:
    python scripts/migrate_v7_personal_score.py --dry-run
Apply:
    python scripts/migrate_v7_personal_score.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text

from radar.config import settings
from radar.db import mysql_session

COLUMN = "personal_score"
DDL = ("ALTER TABLE articles ADD COLUMN personal_score DECIMAL(4,3) NULL "
       "COMMENT 'personalized rank score 0-1 (个人偏好)'")
INDEX = "idx_articles_personal"


def _columns(s) -> set[str]:
    rows = s.execute(text(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
    ), {"db": settings.db_name}).fetchall()
    return {str(r[0]) for r in rows}


def _indexes(s) -> set[str]:
    rows = s.execute(text(
        "SELECT DISTINCT INDEX_NAME FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA=:db AND TABLE_NAME='articles'"
    ), {"db": settings.db_name}).fetchall()
    return {str(r[0]) for r in rows}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would change without altering the table")
    args = ap.parse_args()

    with mysql_session() as s:
        cols = _columns(s)
        idx = _indexes(s)
    todo_col = COLUMN not in cols
    todo_idx = INDEX not in idx
    print(f"database={settings.db_name} table=articles")
    print(f"column {COLUMN}: {'missing -> add' if todo_col else 'present'}")
    print(f"index {INDEX}: {'missing -> add' if todo_idx else 'present'}")
    if args.dry_run or not (todo_col or todo_idx):
        return 0
    with mysql_session() as s:
        if todo_col:
            s.execute(text(DDL))
            print(f"added column articles.{COLUMN}")
        if todo_idx:
            s.execute(text(f"ALTER TABLE articles ADD INDEX {INDEX} ({COLUMN})"))
            print(f"added index articles.{INDEX}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
