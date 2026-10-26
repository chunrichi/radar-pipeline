"""Backfill / drain classification for the articles that still need it.

Calls POST /api/classify in batches and keeps going until the eligible queue, the
wall-clock budget (`--deadline-s`) or the Token Plan window (`quota_state.json`)
says stop. Avoids the :00 and :30 peak minutes so we don't compete with other
cron jobs sharing the LLM endpoint.

Run from the backend/ directory:
    python scripts/backfill_classify.py [--api http://127.0.0.1:9090]
                                       [--sources SAP-RSS Vibe-Coding ...]
                                       [--batch 20] [--dry-run]

Passes, in quota-priority order — a later pass only runs when the earlier one
found nothing to do, so the budget always goes to new articles first:

  1. ``body-first``  rows with a captured body, never classified (`--only-with-body`)
  2. ``residue``     teaser-only rows, whose body cannot be fetched at all
                     (`--fallback-without-body`); scored on the leaner body budget
  3. ``upgrade``     rows already classified from a teaser that has since got a
                     captured body (`--upgrade-stale`) — see schema.upgrade_filter

Shape of the run: this used to be "N fixed batches per source per fire", which
made the per-window spend the sum of two schedulers' fixed batches and left
quota unused at the end of a window. It is now a drain loop bounded by a
deadline slightly shorter than the systemd unit's TimeoutStartSec, so one
executor consumes the window as fast as the plan allows and exits cleanly.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib import request, error

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.config import settings
from radar.db import mysql_engine
from radar.schema import (eligible, has_body, needs_classify, needs_extract,
                         upgrade_filter)
from sqlalchemy import text


def wait_off_peak():
    """Sleep if we're within 5 minutes of an hour or half-hour (Beijing time)."""
    from radar import clock
    now = clock.now()
    m = now.minute
    if m <= 5 or (30 <= m <= 35):
        # round up to next safe minute
        target_min = 6 if m <= 5 else 36
        delta = (target_min - m) * 60 - now.second
        print(f"  [peak] sleeping {delta}s until off-peak (m={m:02d})")
        time.sleep(max(delta, 0))


def quota_status() -> dict | None:
    """Read quota_state.json from the backend data dir, or None if not exhausted.

    Delegates to radar.classifier so the reset boundary / time zone rules live in
    exactly one place (Beijing time).
    """
    from radar.classifier import read_quota_state
    return read_quota_state()


class QuotaExhausted(Exception):
    pass


class ApiUnreachable(Exception):
    """The API restarted (or is down) — a deploy must not look like a bug."""


@dataclass(frozen=True)
class Pass:
    """What one drain pass is allowed to select and how it should be scored."""
    label: str
    upgrade: bool = False          # re-classify rows that already have a category
    require_content: bool = False  # only rows with a captured body
    body_chars: int | None = None  # None → server default (CLASSIFY_BODY_CHARS)
    prompt_version: str | None = None  # widen `upgrade` to stale-prompt rows
    missing_extract: bool = False  # legacy rows: body stored, digest missing


def api_open(req, timeout: int = 30, attempts: int = 4):
    """urlopen with retries: the API is restarted by every deploy, and this
    script runs unattended from a timer."""
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            return request.urlopen(req, timeout=timeout)
        except error.HTTPError:
            raise           # the server answered; retrying will not help
        except error.URLError as e:
            last = e
            if i + 1 < attempts:
                delay = 5 * (i + 1)
                print(f"  ! api not answering ({e}); retrying in {delay}s")
                time.sleep(delay)
    raise ApiUnreachable(str(last))


# Wall-clock deadline for the whole run (0 = unlimited). Set from --deadline-s.
DEADLINE = 0.0

# A drain loop must not turn a provider hiccup into a request storm. 2026-10-20:
# one overloaded hour produced 78 item failures on only 35 distinct articles,
# because every batch that had a failure was immediately re-posted — three
# failing batches landed inside 3 minutes (11:12 / 11:14 / 11:15). Cool down
# after a failed batch, and give up on a source after a few consecutive ones;
# the next timer fire retries the leftovers anyway.
DEFAULT_FAILURE_COOLDOWN_S = 60.0
DEFAULT_MAX_FAILED_BATCHES = 3


def _out_of_time() -> bool:
    return bool(DEADLINE) and time.monotonic() >= DEADLINE


def _time_left() -> float:
    return max(0.0, DEADLINE - time.monotonic()) if DEADLINE else float("inf")


def _failure_cooldown(seconds: float) -> float:
    """Sleep between a batch with failures and its retry, bounded by deadline.

    Returns the seconds actually slept (0 when disabled or out of time). Split
    out so the retry policy can be tested without a real API.
    """
    if seconds <= 0 or _out_of_time():
        return 0.0
    seconds = min(seconds, _time_left())
    if seconds <= 0:
        return 0.0
    print(f"  ! batch had failures; cooling down {seconds:.0f}s before retrying")
    time.sleep(seconds)
    return seconds


def post_classify(api: str, source: str, limit: int, pass_: Pass) -> dict:
    body = json.dumps({
        "source": source,
        "limit": limit,
        "only_unclassified": not pass_.upgrade,
        "require_content": pass_.require_content,
        "upgrade_stale": pass_.upgrade,
        "prompt_version": pass_.prompt_version,
        "body_chars": pass_.body_chars,
        "backfill_extract": pass_.missing_extract,
    }).encode()
    req = request.Request(
        f"{api}/api/classify",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with api_open(req) as resp:
            return json.loads(resp.read())
    except error.HTTPError as e:
        if e.code == 503:
            # Quota-exhausted: API returns 503 with detail body
            detail = json.loads(e.read().decode())
            if detail.get("quota_exhausted"):
                raise QuotaExhausted(detail) from e
        raise


def get_task(api: str, task_id: int, timeout_s: int = 600) -> dict:
    """Poll until status is done/error or timeout."""
    deadline = time.time() + timeout_s
    last_processed = -1
    while time.time() < deadline:
        with api_open(request.Request(f"{api}/api/tasks/{task_id}"), timeout=10) as r:
            data = json.loads(r.read())
        status = data["task"]["status"]
        processed = data["task"]["processed"]
        total = data["task"]["total"]
        failed = data["task"]["failed"]
        if processed != last_processed:
            print(f"    task {task_id}: {status} {processed}/{total} (failed={failed})")
            last_processed = processed
        if status in ("done", "error"):
            return data
        time.sleep(4)
    raise TimeoutError(f"task {task_id} timed out after {timeout_s}s")


def remaining(api: str, source: str, pass_: Pass) -> int:
    """Count rows this pass would classify.

    Built from the *same* schema fragments the API's `_list_pending_articles`
    uses — including the body filter and the upgrade predicate. If these two
    disagree the loop posts batches the API refuses (404) and retries them
    forever.
    """
    where = ["source=:s", eligible()]
    params: dict = {"s": source}
    if pass_.upgrade:
        frag, extra = upgrade_filter(prompt_version=pass_.prompt_version)
        where.append(frag)
        params.update(extra)
        if pass_.require_content:
            where.append(has_body())
    elif pass_.missing_extract:
        where.append(needs_extract())
    else:
        where.append(needs_classify())
        if pass_.require_content:
            where.append(has_body())
    with mysql_engine.connect() as c:
        n = c.execute(text(
            f"SELECT COUNT(*) FROM articles WHERE {' AND '.join(where)}"),
            params).scalar()
    return int(n or 0)


# Only used when the database cannot be read (or is empty). Keep this list in
# sync with the fetchers, but do not treat it as the source of truth: a source
# added later (Vibe-Coding-Daily was one) was invisible to the hardcoded list,
# so the timer and the "开始回填" button drained nothing and exited immediately.
_FALLBACK_SOURCES = ["SAP-RSS", "Vibe-Coding", "Vibe-Coding-Daily",
                     "SAP-AI", "Blog", "Technology"]


def all_sources() -> list[str]:
    """Every source that actually has rows, discovered from the database."""
    try:
        with mysql_engine.connect() as c:
            rows = c.execute(text(
                "SELECT DISTINCT source FROM articles "
                "WHERE source IS NOT NULL AND source <> '' ORDER BY source"
            )).fetchall()
        found = sorted({str(r[0]) for r in rows if r[0]})
        if found:
            return found
    except Exception as e:
        print(f"  ! could not list sources from DB ({e}); using built-in list")
    return list(_FALLBACK_SOURCES)


def _sleep_until_reset(qs: dict) -> bool:
    """Wait out the quota window when the reset is inside our deadline."""
    from radar import clock
    reset = clock.parse(qs.get("reset_at"))
    if reset is None:
        return False
    delta = (reset - clock.now()).total_seconds()
    if delta <= 0 or delta > _time_left():
        return False
    print(f"!!! quota exhausted ({qs['kind']}); sleeping {delta:.0f}s "
          f"until the {qs['reset_at']} reset")
    time.sleep(delta + 5)
    return True


def _run_pass(args, pass_: Pass) -> int:
    grand_total = 0
    for source in args.sources:
        if _out_of_time():
            print(f"! deadline reached ({args.deadline_s}s) — stopping before {source}")
            return grand_total
        rem = remaining(args.api, source, pass_)
        print(f"=== {source} [{pass_.label}]: {rem} eligible ===")
        if args.dry_run or rem == 0:
            continue
        jobs_done = 0
        failures = 0
        failed_batches = 0
        while True:
            if _out_of_time():
                print(f"  ! deadline reached ({args.deadline_s}s), stopping this run")
                return grand_total

            qs = quota_status()
            if qs:
                if args.wait_for_reset and _sleep_until_reset(qs):
                    continue
                print(f"!!! quota exhausted ({qs['kind']}, code={qs['code']}), "
                      f"resets at {qs['reset_at']}")
                print("    rerun after the reset (or POST /api/quota/clear after topping up)")
                return grand_total

            rem = remaining(args.api, source, pass_)
            if rem == 0:
                print(f"  done: no more eligible rows for {source}")
                break
            if args.max_jobs_per_source and jobs_done >= args.max_jobs_per_source:
                print(f"  hit --max-jobs-per-source={args.max_jobs_per_source}, stopping")
                break
            if args.max_rows and grand_total >= args.max_rows:
                print(f"  hit --max-rows={args.max_rows}, stopping")
                return grand_total
            batch = min(args.batch, rem)
            wait_off_peak()
            print(f"  -> posting batch of {batch}...")
            try:
                resp = post_classify(args.api, source, batch, pass_)
            except QuotaExhausted as e:
                qs = e.args[0]
                print(f"!!! quota exhausted mid-run ({qs['kind']}, code={qs['code']}), "
                      f"resets at {qs['reset_at']}")
                return grand_total
            except ApiUnreachable as e:
                print(f"  ! API unreachable, stopping this run: {e}")
                return grand_total
            except error.HTTPError as e:
                body = e.read().decode()[:200]
                print(f"  ! {source}: HTTP {e.code}: {body}")
                if e.code == 404:
                    # "no pending articles for this source/filter" — the queue is
                    # empty for this source. Retrying would spin forever.
                    print(f"  -> {source}: nothing the API will accept, moving on")
                    break
                failures += 1
                if failures >= 5:
                    print(f"  ! {failures} consecutive HTTP failures, moving on")
                    break
                time.sleep(10)
                continue
            job_id = resp.get("job_id") or resp.get("task_id")
            if not job_id:
                print(f"  ! no task_id in response: {resp}")
                break
            print(f"  task_id={job_id}, polling...")
            final = get_task(args.api, job_id)
            processed = final["task"]["processed"]
            failed = final["task"]["failed"]
            grand_total += processed
            failures = 0
            print(f"  task {job_id} finished: processed={processed} failed={failed}")
            jobs_done += 1
            if processed == 0:
                # No progress — break to avoid an infinite loop
                print("  ! no progress, breaking")
                break
            if failed:
                failed_batches += 1
                if failed_batches >= args.max_failed_batches:
                    print(f"  ! {failed_batches} consecutive failed batches for "
                          f"{source}, leaving the rest to the next timer run")
                    break
                _failure_cooldown(args.failure_cooldown_s)
            else:
                failed_batches = 0
        print()

    return grand_total


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--api", default="http://127.0.0.1:9090")
    p.add_argument("--sources", nargs="+", default=None,
                   help="restrict to these sources (default: every source "
                        "present in the articles table)")
    p.add_argument("--batch", type=int, default=20)
    p.add_argument("--max-rows", type=int, default=0,
                   help="stop after this many processed rows (0 = no cap)")
    p.add_argument("--max-jobs-per-source", type=int, default=0,
                   help="deprecated fixed-batch cap (0 = drain the queue)")
    p.add_argument("--deadline-s", type=int, default=0,
                   help="wall-clock budget for the whole run; keep it below the "
                        "systemd TimeoutStartSec so the unit exits cleanly")
    p.add_argument("--only-with-body", action="store_true",
                   help="classify only rows whose original body was captured")
    p.add_argument("--fallback-without-body", action="store_true",
                   help="if the body-first pass finds nothing, sweep the "
                        "remaining rows on their teaser instead of idling")
    p.add_argument("--upgrade-stale", action="store_true",
                   help="finally, re-classify rows that were scored on a teaser "
                        "and have since got a captured body")
    p.add_argument("--reclassify-prompt-version", action="store_true",
                   help="widen --upgrade-stale to rows written by an older "
                        "prompt (explicit, whole-corpus-scale backfill)")
    p.add_argument("--backfill-extract", action="store_true",
                   help="finally, re-run the classify call for legacy rows that "
                        "have a captured body but never got a content_summary")
    p.add_argument("--body-chars", type=int, default=None,
                   help="body budget override (default: CLASSIFY_BODY_CHARS; the "
                        "residue/upgrade passes use the lean budget)")
    p.add_argument("--wait-for-reset", action="store_true",
                   help="sleep until the quota reset when it lands inside the "
                        "deadline instead of exiting")
    p.add_argument("--failure-cooldown-s", type=float,
                   default=DEFAULT_FAILURE_COOLDOWN_S,
                   help="cool-down before retrying rows a batch just failed on "
                        "(0 disables)")
    p.add_argument("--max-failed-batches", type=int,
                   default=DEFAULT_MAX_FAILED_BATCHES,
                   help="stop draining a source after this many consecutive "
                        "failed batches; the next timer fire retries them")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if not args.sources:
        # Discover sources instead of carrying a hardcoded list. The old default
        # omitted Vibe-Coding-Daily, so 326 pending rows were visible in the UI
        # but every backfill run finished in under a second with 0 processed.
        args.sources = all_sources()

    global DEADLINE
    if args.deadline_s > 0:
        DEADLINE = time.monotonic() + args.deadline_s

    prompt_version = None
    if args.reclassify_prompt_version:
        from radar.classifier import PROMPT_VERSION
        prompt_version = PROMPT_VERSION

    print(f"Target API: {args.api}")
    print(f"Sources: {args.sources}")
    print(f"Batch size: {args.batch}")
    if args.only_with_body:
        print("Mode: body-first only (rows whose original was captured)")
    if args.upgrade_stale:
        print("Upgrade pass: on" + (" (including stale prompt versions)"
                                    if prompt_version else ""))
    if args.backfill_extract:
        print("Extract pass: on (legacy rows with a body but no content_summary)")
    if args.deadline_s:
        print(f"Deadline: {args.deadline_s}s")
    print()

    lean = args.body_chars if args.body_chars is not None else settings.classify_body_chars_lean
    first = Pass(label="body-first" if args.only_with_body else "unclassified",
                 require_content=args.only_with_body,
                 body_chars=args.body_chars)
    residue = Pass(label="residue", require_content=False, body_chars=lean)
    upgrade = Pass(label="upgrade", upgrade=True, require_content=False,
                   body_chars=lean, prompt_version=prompt_version)
    # The full body budget on purpose: the extraction *is* the deliverable here.
    extract = Pass(label="extract", missing_extract=True, require_content=False,
                   body_chars=args.body_chars)

    totals: dict[str, int] = {}
    totals[first.label] = _run_pass(args, first)
    done = sum(totals.values())

    if args.fallback_without_body and args.only_with_body and done == 0:
        print()
        print("=== body-first pass found nothing; sweeping the remainder ===")
        # The residue is posts whose body cannot be fetched at all — scoring them
        # on the teaser beats leaving them unclassified forever. The leaner body
        # budget is deliberate: these rows are worth less than a full read.
        totals["residue"] = _run_pass(args, residue)
        done = sum(totals.values())

    if args.upgrade_stale and done == 0:
        print()
        print("=== unclassified queue is empty; upgrading teaser-scored rows ===")
        totals["upgrade"] = _run_pass(args, upgrade)
        done = sum(totals.values())

    if args.backfill_extract and done == 0:
        print()
        print("=== nothing left to classify; backfilling missing digests ===")
        totals["extract"] = _run_pass(args, extract)

    for label, n in totals.items():
        print(f"=== {label}: {n} row(s) processed")
    print(f"=== TOTAL processed: {sum(totals.values())} ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
