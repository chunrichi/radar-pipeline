"""Migrate v11: classification provenance (classify_input / prompt_version /
category_raw).

Adds, idempotently:

    classify_input  — 'body' | 'teaser': what the LLM actually read
    prompt_version  — SHA1 prefix of the classify prompt + schema that wrote it
    category_raw    — the model's label before CATEGORY_ENUM snapping

Why: without these, a row scored on a 103-character teaser could never be
upgraded once its body arrived (nothing recorded how it was scored), and a
prompt change could only be backfilled by wiping the corpus
(`reset_classification.py`) and re-spending the whole quota.

The same DDL runs automatically at API startup (radar/api.py `_init`), so this
script is for running it deliberately / where the API is stopped. It also
reports how many rows are currently teaser-scored — that is the population the
`backfill_classify.py --upgrade-stale` pass will re-score.

Run from the backend/ directory:
    python scripts/migrate_v11_classify_provenance.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.db import mysql_engine  # noqa: E402
from radar.schema import ensure_classify_schema  # noqa: E402
from sqlalchemy import text  # noqa: E402


def _counts() -> dict:
    """Row counts that the backfill decisions depend on (best effort)."""
    out: dict = {}
    queries = {
        "classified": "SELECT COUNT(*) FROM articles WHERE category IS NOT NULL AND category <> ''",
        "classified_no_body": ("SELECT COUNT(*) FROM articles WHERE category IS NOT NULL "
                               "AND category <> '' AND (content IS NULL OR CHAR_LENGTH(content) = 0)"),
        "unclassified": "SELECT COUNT(*) FROM articles WHERE category IS NULL OR category = ''",
    }
    try:
        with mysql_engine.connect() as c:
            for name, sql in queries.items():
                out[name] = int(c.execute(text(sql)).scalar() or 0)
            out["legacy_no_prompt_version"] = int(c.execute(text(
                "SELECT COUNT(*) FROM articles WHERE category IS NOT NULL "
                "AND category <> '' AND (prompt_version IS NULL OR prompt_version = '')"
            )).scalar() or 0)
    except Exception as e:
        out["error"] = str(e)[:200]
    return out


def main() -> None:
    result = ensure_classify_schema(verbose=True)
    print(json.dumps({
        "added_columns": result["added_columns"],
        "counts": _counts(),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
