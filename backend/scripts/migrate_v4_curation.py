"""Migrate v4: curation columns (soft delete) + stored-original metadata.

Adds, idempotently:

    deleted_at, delete_reason, delete_note        — soft delete marker
    content_summary, content_status,
    content_source, content_fetched_at            — captured original body
    idx_articles_deleted                          — purge / live-filter index

The same DDL runs automatically at API startup (radar/api.py `_init`), so this
script is for running it deliberately / on a server where the API is stopped.

Run from the backend/ directory:
    python scripts/migrate_v4_curation.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.schema import ensure_curation_schema  # noqa: E402


def main() -> None:
    result = ensure_curation_schema(verbose=True)
    print(json.dumps({
        "added_columns": result["added_columns"],
        "added_indexes": result["added_indexes"],
        "articles_columns": len(result["columns"]),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
