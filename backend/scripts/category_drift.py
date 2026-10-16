"""Report category-label drift: what the model said vs. what we stored.

`_normalize_fields()` snaps the model's label to the 14-entry CATEGORY_ENUM
(case-insensitive + substring match, otherwise "Other"). That mapping is
deliberate, but it used to be silent and unmeasurable — the
long tail ("Invalid", "News", …) was invisible: how big is it and which
labels are involved.

`articles.category_raw` (written since the classify-provenance migration) keeps
the original label, so the drift is now a query:

    python scripts/category_drift.py            # summary + top mappings
    python scripts/category_drift.py --limit 50 # more rows
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.db import mysql_engine
from radar.schema import capabilities
from sqlalchemy import text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30)
    args = ap.parse_args()

    if "category_raw" not in capabilities():
        print("articles.category_raw does not exist yet — run the API once "
              "(schema.ensure_classify_schema) or scripts/migrate_v11 --apply.")
        return 1

    with mysql_engine.connect() as c:
        total = c.execute(text(
            "SELECT COUNT(*) FROM articles WHERE category IS NOT NULL "
            "AND category <> ''")).scalar() or 0
        raw = c.execute(text(
            "SELECT COUNT(*) FROM articles WHERE category_raw IS NOT NULL "
            "AND category_raw <> ''")).scalar() or 0
        print(f"classified rows: {total}   with raw label: {raw} "
              f"({(100.0 * raw / total) if total else 0:.1f}%)")

        print("\n-- raw label rewritten by the enum mapping (top) --")
        rows = c.execute(text("""
            SELECT category_raw, category, COUNT(*) AS n
            FROM articles
            WHERE category_raw IS NOT NULL AND category_raw <> ''
              AND category_raw <> category
            GROUP BY category_raw, category
            ORDER BY n DESC
            LIMIT :lim
        """), {"lim": args.limit}).fetchall()
        if not rows:
            print("(none)")
        for r in rows:
            print(f"{r.n:6d}  {r.category_raw!r} -> {r.category}")

        print("\n-- labels that fell through to Other (top) --")
        rows = c.execute(text("""
            SELECT category_raw, COUNT(*) AS n
            FROM articles
            WHERE category = 'Other' AND category_raw IS NOT NULL
              AND category_raw <> '' AND category_raw <> 'Other'
            GROUP BY category_raw
            ORDER BY n DESC
            LIMIT :lim
        """), {"lim": args.limit}).fetchall()
        if not rows:
            print("(none)")
        for r in rows:
            print(f"{r.n:6d}  {r.category_raw!r} -> Other")
    return 0


if __name__ == "__main__":
    sys.exit(main())
