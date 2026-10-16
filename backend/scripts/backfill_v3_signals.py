"""Backfill v3 attention/audience/cluster_hint for already-classified articles.

These articles were classified under v2 (no attention_score, audience_tags,
cluster_hint, novelty_llm). This script re-calls the LLM on each one to fill
in just the v3-only fields — keeping the existing category, dev/useful/rec.

Run from the backend/ directory:
    python scripts/backfill_v3_signals.py \
      [--batch 30] [--sources SAP-RSS Vibe-Coding ...] [--max N]

Idempotent: skips articles that already have an attention_score. Quota-aware:
if the Token Plan window is exhausted, exits cleanly.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text
from radar.db import mysql_engine
from radar.config import settings
from radar.classifier import (
    get_classifier, read_quota_state, QuotaExhaustedError,
)


def quota_status() -> dict | None:
    return read_quota_state()


def list_eligible(sources, batch):
    """Articles that are classified but missing attention_score."""
    from radar.schema import eligible as _eligible
    where = ("a.attention_score IS NULL "
             "AND a.category IS NOT NULL AND a.category <> '' "
             f"AND {_eligible('a')}")
    params: dict = {"lim": batch}
    if sources:
        where += " AND a.source IN :src"
    sql = f"""
        SELECT a.id, a.source, a.title, a.summary, a.tags
        FROM articles a
        WHERE {where}
        ORDER BY a.pub_date DESC, a.id DESC
        LIMIT :lim
    """
    with mysql_engine.connect() as c:
        if sources:
            from sqlalchemy import bindparam
            stmt = text(sql).bindparams(bindparam("src", expanding=True))
            rows = c.execute(stmt, {"lim": batch, "src": sources}).fetchall()
        else:
            rows = c.execute(text(sql), {"lim": batch}).fetchall()
    return [dict(r._mapping) for r in rows]


def write_back(art_id: int, result) -> None:
    """Write only the v3-only fields (don't touch existing 4-dim scores)."""
    params: dict = {"id": art_id}
    sets: list[str] = []
    if result.attention_score is not None:
        sets.append("attention_score = :att")
        params["att"] = result.attention_score
    sets.append("novelty_llm = :nllm")
    params["nllm"] = result.novelty_llm
    if result.audience_tags:
        sets.append("audience_tags = :aud")
        params["aud"] = json.dumps(result.audience_tags, ensure_ascii=False)
    if result.cluster_hint:
        sets.append("cluster_hint = :ch")
        params["ch"] = result.cluster_hint
    with mysql_engine.connect() as c:
        c.execute(text(f"UPDATE articles SET {', '.join(sets)} WHERE id = :id"), params)
        c.commit()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--batch", type=int, default=30, help="articles per LLM call")
    p.add_argument("--max", type=int, default=2000, help="max articles total")
    p.add_argument("--sources", nargs="+", default=None)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    print(f"Target: {settings.db_host}/{settings.db_name}")
    print(f"Batch: {args.batch} · Max: {args.max} · Sources: {args.sources or 'all'}")
    print(f"Dry-run: {args.dry_run}")
    print()

    clf = get_classifier()
    grand_total = 0
    grand_failed = 0
    t0 = time.time()

    while grand_total + grand_failed < args.max:
        qs = quota_status()
        if qs:
            print(f"!!! quota exhausted ({qs['kind']}, code={qs['code']}), "
                  f"resets at {qs['reset_at']}; exiting")
            return
        arts = list_eligible(args.sources, args.batch)
        if not arts:
            print("no more eligible articles")
            break
        print(f"batch {grand_total // args.batch + 1}: {len(arts)} articles")
        if args.dry_run:
            for a in arts[:3]:
                print(f"  would-classify id={a['id']} title={a['title'][:60]!r}")
            return
        ok = 0
        failed = 0
        for a in arts:
            try:
                result = clf.classify(
                    title=a.get("title", "") or "",
                    summary=a.get("summary", "") or "",
                    tags=a.get("tags", "") or "",
                )
                write_back(a["id"], result)
                ok += 1
            except QuotaExhaustedError as e:
                print(f"  ! quota exhausted mid-batch: {e}")
                failed += 1
                # stop early but record what we did
                break
            except Exception as e:
                failed += 1
                print(f"  ! id={a['id']} failed: {str(e)[:120]}")
        grand_total += ok
        grand_failed += failed
        elapsed = time.time() - t0
        rate = (grand_total + grand_failed) / max(elapsed, 0.1)
        print(f"  ok={ok} failed={failed} total={grand_total + grand_failed} "
              f"elapsed={elapsed:.1f}s rate={rate:.2f}/s")

        # brief pause between batches to be friendly to Token Plan
        if ok + failed >= args.batch and arts and len(arts) == args.batch:
            time.sleep(2)

    print(f"\nDone. ok={grand_total} failed={grand_failed} "
          f"elapsed={time.time() - t0:.1f}s")


if __name__ == "__main__":
    main()