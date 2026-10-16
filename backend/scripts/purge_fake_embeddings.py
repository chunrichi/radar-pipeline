"""Back up and purge the fake embedding cache.

Every row in `article_embeddings` is a sha256 pseudo-vector written by the
silent fallback in the old `attention._embed_text` (MiniMax embeddings need a
separate balance and the OpenAI-shaped call never worked). Comparing them
produced noise, not novelty. The table is unused since novelty became lexical
(radar/lexical.py), so keeping the junk in place would only invite someone to
mistake it for real vectors later.

    python scripts/purge_fake_embeddings.py [--apply]

Without --apply this only reports. With --apply it snapshots the table to
`article_embeddings_backup_<beijing timestamp>` and empties it.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text                                # noqa: E402

from radar import clock                                    # noqa: E402
from radar.db import mysql_session                         # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    with mysql_session() as s:
        total = int(s.execute(text("SELECT COUNT(*) FROM article_embeddings")).scalar() or 0)
        dims = s.execute(text(
            "SELECT COUNT(DISTINCT dim) d, MIN(computed_at) first, MAX(computed_at) last "
            "FROM article_embeddings")).first()
    backup = "article_embeddings_backup_" + clock.now().strftime("%Y%m%d_%H%M%S")
    print(f"rows={total} distinct_dims={dims.d} first={dims.first} last={dims.last}")
    print(f"backup table: {backup}")
    if not args.apply:
        print("dry run — nothing written. Re-run with --apply.")
        return 0
    if total == 0:
        print("already empty")
        return 0

    with mysql_session() as s:
        exists = s.execute(text(
            "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME=:t"), {"t": backup}).scalar()
        if exists:
            print(f"backup table {backup} already exists — refusing to overwrite")
            return 1
        s.execute(text(f"CREATE TABLE {backup} AS SELECT * FROM article_embeddings"))
        s.execute(text("DELETE FROM article_embeddings"))
    with mysql_session() as s:
        left = int(s.execute(text("SELECT COUNT(*) FROM article_embeddings")).scalar() or 0)
        kept = int(s.execute(text(f"SELECT COUNT(*) FROM {backup}")).scalar() or 0)
    print(f"done: purged {total} rows, backup {backup} holds {kept}, table now {left}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
