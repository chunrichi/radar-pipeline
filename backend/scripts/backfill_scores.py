"""Backfill novelty_signal + topic_heat (+ rank_score) for classified articles.

The attention stage used to be a manual, quota-costing errand that nobody ran
(5 of 2,649 rows had a novelty score, and those 5 were noise). It is lexical
and free now, so this script sweeps the whole classified corpus in chunks.

    python scripts/backfill_scores.py \
      [--chunk 500] [--source SAP-RSS] [--force] [--dry-run] [--no-rank]

* default mode fills rows where either score is still NULL (idempotent, safe to
  re-run, and what a timer would call);
* ``--force`` recomputes every classified row (use after a formula change);
* ``--dry-run`` prints how many rows would be touched and stops;
* rank_score is recomputed at the end unless ``--no-rank``.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text                                    # noqa: E402

from radar import attention                                    # noqa: E402
from radar import schema                                       # noqa: E402
from radar.db import mysql_session                             # noqa: E402
from radar.schema import eligible as _eligible                 # noqa: E402


def count_targets(source: str | None, force: bool, has_heat: bool) -> int:
    where = ["a.category IS NOT NULL AND a.category <> ''", _eligible("a")]
    params: dict = {}
    if source:
        where.append("a.source = :src")
        params["src"] = source
    if not force:
        if has_heat:
            where.append("(a.novelty_signal IS NULL OR a.topic_heat IS NULL)")
        else:
            where.append("a.novelty_signal IS NULL")
    with mysql_session() as s:
        return int(s.execute(text(
            f"SELECT COUNT(*) FROM articles a WHERE {' AND '.join(where)}"
        ), params).scalar() or 0)


def count_classified(source: str | None) -> int:
    """Rows the rank sweep will page through (eligible, classified, live)."""
    where = ["a.category IS NOT NULL AND a.category <> ''", _eligible("a")]
    params: dict = {}
    if source:
        where.append("a.source = :src")
        params["src"] = source
    with mysql_session() as s:
        return int(s.execute(text(
            f"SELECT COUNT(*) FROM articles a WHERE {' AND '.join(where)}"
        ), params).scalar() or 0)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--chunk", type=int, default=500)
    ap.add_argument("--source", default=None)
    ap.add_argument("--force", action="store_true",
                    help="recompute every classified row, not just missing ones")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-rank", action="store_true")
    args = ap.parse_args()
    if args.chunk < 1:
        ap.error("--chunk must be >= 1 (a 0 chunk would drop both LIMIT and OFFSET)")

    caps = schema.capabilities(refresh=True)
    has_heat = "topic_heat" in caps
    if "novelty_signal" not in caps:
        ap.error("articles.novelty_signal is missing — run migrate_v3_signals.py first")

    # A dry run must not write anything, so the column is only created on the
    # real path; the dry run reports against whatever the table already has.
    if not args.dry_run:
        added = schema.ensure_score_schema(verbose=True).get("added_columns", [])
        if added:
            print(f"schema: added {added}", flush=True)
            has_heat = True

    todo = count_targets(args.source, args.force, has_heat)
    print(f"targets={todo} force={args.force} source={args.source or 'all'} "
          f"topic_heat={'yes' if has_heat else 'NO (column missing)'}", flush=True)
    if args.dry_run:
        return 0
    if todo == 0:
        print("nothing to do", flush=True)

    t0 = time.time()
    done = 0
    if args.force:
        # Page through a stable ordering to the end; termination is "the page is
        # empty", not "nothing was scoreable", so a run of empty-text rows cannot
        # strand everything older than it.
        offset = 0
        while True:
            res = attention.compute_corpus_scores(
                limit=args.chunk, source=args.source, only_missing=False,
                force=True, offset=offset)
            if res.get("targets", 0) == 0:
                break
            done += res.get("scored", 0)
            offset += args.chunk
            print(f"  scored={done}/{todo} corpus={res.get('corpus')} "
                  f"({round(time.time() - t0, 1)}s)", flush=True)
    else:
        # The missing set shrinks as we write, so re-querying the head of the
        # ordering terminates. A short page is NOT the end: `scored` counts only
        # rows that had scoreable text, so one empty-text row would otherwise
        # end the sweep early. Only "nothing scored at all" stops it.
        while True:
            res = attention.compute_corpus_scores(limit=args.chunk,
                                                  source=args.source,
                                                  only_missing=True)
            scored = res.get("scored", 0)
            if scored == 0:
                if res.get("targets", 0):
                    print(f"  stuck: {res['targets']} rows selected but none had "
                          f"scoreable text (empty title+summary) — leaving them NULL",
                          flush=True)
                break
            done += scored
            print(f"  scored={done}/{todo} corpus={res.get('corpus')} "
                  f"({round(time.time() - t0, 1)}s)", flush=True)

    if not args.no_rank:
        # Page by the number of eligible classified rows and advance regardless
        # of how many rows a page updated: a page can legitimately update fewer
        # than it selected (rows whose signals are all NULL), and that must not
        # stop the sweep early leaving the tail unranked.
        total = count_classified(args.source)
        ranked = 0
        offset = 0
        while offset < total:
            n = attention.recompute_rank_scores(source=args.source, limit=args.chunk,
                                                force=True, offset=offset)
            ranked += n
            offset += args.chunk
            print(f"  rank={ranked}/{total} ({round(time.time() - t0, 1)}s)", flush=True)
        print(f"rank_score updated={ranked}", flush=True)

    print(f"done: scores={done} in {round(time.time() - t0, 1)}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
