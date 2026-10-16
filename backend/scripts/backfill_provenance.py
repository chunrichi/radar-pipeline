"""Record the classification provenance we can *prove*, without spending quota.

Historical rows (classified before the v11 migration) carry no
`classify_input`. For one group the value is knowable:

  * classified, and there is no captured body → the model can only have read
    the RSS teaser  ⇒ `classify_input='teaser'`;
  * classified, and a body exists → we cannot tell whether that body was there
    when the classification ran, so it stays NULL (unknown, pre-provenance).
    `schema.upgrade_filter()` treats NULL as "unknown", and
    `backfill_classify.py --upgrade-stale --reclassify-prompt-version` is the
    explicit way to redo those rows.

Marking a row as `teaser` is what lets the ongoing pipeline find it later: if
enrich ever captures a body for it, the upgrade pass re-scores it on the real
text (`classify_input='teaser' AND has_body`).

Only rows whose `classify_input` is still NULL are touched, so this is
idempotent and can never overwrite what a real classify call recorded.

    python scripts/backfill_provenance.py            # dry-run (default)
    python scripts/backfill_provenance.py --apply
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.db import mysql_engine
from radar.schema import capabilities, eligible
from sqlalchemy import text

CLASSIFIED = "CHAR_LENGTH(category) > 0"
NO_BODY = "(content IS NULL OR CHAR_LENGTH(content) = 0)"
TEASER_CANDIDATE = (f"{CLASSIFIED} AND {NO_BODY} AND classify_input IS NULL")


def _counts(conn) -> dict:
    def one(q: str) -> int:
        return int(conn.execute(text(q)).scalar() or 0)
    return {
        "classified": one(f"SELECT COUNT(*) FROM articles WHERE {CLASSIFIED}"),
        "teaser_marked_already": one(
            "SELECT COUNT(*) FROM articles WHERE classify_input = 'teaser'"),
        "teaser_candidates_eligible": one(
            f"SELECT COUNT(*) FROM articles WHERE {TEASER_CANDIDATE} AND {eligible()}"),
        "teaser_candidates_deleted": one(
            f"SELECT COUNT(*) FROM articles WHERE {TEASER_CANDIDATE} "
            "AND deleted_at IS NOT NULL"),
        # Left alone on purpose: unknowable without re-running the model.
        "body_rows_unknown": one(
            f"SELECT COUNT(*) FROM articles WHERE {CLASSIFIED} "
            "AND content IS NOT NULL AND CHAR_LENGTH(content) > 0 "
            "AND classify_input IS NULL"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="write the marks (default: dry-run)")
    args = ap.parse_args()

    if "classify_input" not in capabilities():
        print("articles.classify_input is not visible — either the database is "
              "unreachable, or the v11 column migration has not run "
              "(scripts/migrate_v11_classify_provenance.py).")
        return 1

    with mysql_engine.connect() as c:
        before = _counts(c)
        print(json.dumps(before, ensure_ascii=False, indent=2))
        if not args.apply:
            print(f"\ndry-run: would mark {before['teaser_candidates_eligible']} "
                  f"row(s) as classify_input='teaser' "
                  f"(skipping {before['teaser_candidates_deleted']} soft-deleted, "
                  f"leaving {before['body_rows_unknown']} body rows unknown)")
            return 0
        if not before["teaser_candidates_eligible"]:
            print("\nnothing to mark")
            return 0
        res = c.execute(text(
            f"UPDATE articles SET classify_input = 'teaser' "
            f"WHERE {TEASER_CANDIDATE} AND {eligible()}"))
        c.commit()
        after = _counts(c)

    print(f"\nmarked {res.rowcount} row(s) as teaser")
    print(json.dumps(after, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
