"""Fill in missing / bogus publish dates.

58 Vibe-Coding rows carry `pub_date = 1970-01-01` (epoch 0) because the old
importer failed to parse the RSS date, and a few rows are NULL. The dev.to
public API returns the real `published_at`, so those can be repaired exactly —
no LLM, no quota.

Dates are written as naive Beijing wall clock (see radar/clock.py).

    python scripts/backfill_pub_dates.py [--dry-run] [--limit 200]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from radar import clock  # noqa: E402
from radar.db import mysql_session  # noqa: E402
from radar.enrich import USER_AGENT, _devto_slug  # noqa: E402


def fetch_published(url: str) -> str | None:
    slug = _devto_slug(url)
    if not slug:
        return None
    req = urllib.request.Request(
        f"https://dev.to/api/articles/{slug}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode()).get("published_at")
    except Exception as e:
        print(f"    fetch failed: {type(e).__name__}: {str(e)[:60]}")
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--keep-unfixable", action="store_true",
                    help="leave the bogus epoch date instead of nulling it")
    args = ap.parse_args()

    with mysql_session() as s:
        rows = [dict(r._mapping) for r in s.execute(text("""
            SELECT id, source, link, pub_date, title FROM articles
            WHERE (pub_date IS NULL OR pub_date < '2000-01-01')
              AND link LIKE '%dev.to%'
            ORDER BY id LIMIT :lim
        """), {"lim": args.limit}).fetchall()]

    print(f"{len(rows)} rows with a missing/epoch pub_date and a dev.to link")
    fixed = failed = 0
    for row in rows:
        published = fetch_published(row["link"])
        if not published:
            failed += 1
            continue
        local = clock.parse(published)
        if local is None:
            failed += 1
            continue
        value = clock.as_local_naive(local)
        print(f"  {row['id']:<6} {str(row['pub_date'])[:10]} → {value}  "
              f"{(row['title'] or '')[:50]}")
        if not args.dry_run:
            with mysql_session() as s:
                s.execute(text("UPDATE articles SET pub_date=:p WHERE id=:id"),
                          {"p": value, "id": row["id"]})
        fixed += 1
        time.sleep(0.4)

    # Whatever is still epoch-dated cannot be resolved (the post is gone from
    # dev.to). 1970-01-01 is a lie; NULL renders as "—".
    nulled = 0
    if not args.keep_unfixable:
        with mysql_session() as s:
            stale = [int(r[0]) for r in s.execute(text(
                "SELECT id FROM articles WHERE pub_date < '2000-01-01'")).fetchall()]
        if stale and not args.dry_run:
            with mysql_session() as s:
                s.execute(text("UPDATE articles SET pub_date=NULL "
                               "WHERE pub_date < '2000-01-01'"))
        nulled = len(stale)
        print(f"nulled {nulled} unresolvable epoch date(s)")

    print(f"{'would fix' if args.dry_run else 'fixed'} {fixed}, failed {failed}")


if __name__ == "__main__":
    main()
