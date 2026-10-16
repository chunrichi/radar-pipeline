"""Run every registered fetcher once (used by the systemd timer and by hand).

    python scripts/fetch_sources.py                        # all sources
    python scripts/fetch_sources.py --sources SAP-RSS      # one source
    python scripts/fetch_sources.py --days-lookback 7 --limit 100

Fetching is cheap (no LLM), so this runs hourly from radar-fetch.timer. It does
not depend on the app scheduler, whose global switch is off by default
(`SCHEDULER_AUTORUN=0`) — the timers are the scheduled executor.

Every run now leaves a `tasks` row per source (via `radar.scheduler.record_run`)
so the Jobs page shows the timer's work too. Before this, half the pipeline's
activity was invisible: only the in-process scheduler wrote task rows, and the
timer path wrote nothing at all.

Requests are paced per host by `enrich._Pacer` and the whole run holds
`enrich.network_guard()` (the cross-process fetch lock), so a second fetcher or
an enrich run skips instead of doubling the rate at a host that answers 403 to
bursts.
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar import clock            # noqa: E402
from radar import fetchers          # noqa: E402
from radar import scheduler as sched  # noqa: E402


def _task_stats(stats: dict) -> dict:
    """Trim a fetcher result down to what belongs on the Jobs page."""
    keep = ("fetched", "inserted", "updated", "skipped_old", "bodies",
            "bodies_deferred", "not_modified", "window_saturated", "tags_scanned")
    return {k: stats[k] for k in keep if k in stats}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sources", nargs="*", default=None,
                    help=f"subset of {sorted(fetchers.REGISTRY)} (default: all)")
    ap.add_argument("--days-lookback", type=int, default=30)
    ap.add_argument("--limit", type=int, default=100,
                    help="items per feed/tag (100 == the SAP RSS window cap)")
    ap.add_argument("--max-bodies", type=int, default=25,
                    help="cap on per-article body fetches per run (dev.to)")
    ap.add_argument("--no-task", action="store_true",
                    help="do not write a tasks row (the old behaviour)")
    args = ap.parse_args()

    sources = args.sources or sorted(fetchers.REGISTRY)
    out: dict[str, dict] = {}
    for name in sources:
        fn = fetchers.REGISTRY.get(name)
        if not fn:
            print(f"[fetch] unknown source: {name}")
            continue
        # Sources take different extra knobs (only dev.to has max_bodies), so
        # pass what each one actually accepts.
        kwargs = {"days_lookback": args.days_lookback, "limit_per_feed": args.limit}
        if "max_bodies" in inspect.signature(fn).parameters:
            kwargs["max_bodies"] = args.max_bodies
        # Captured before the work: the task row is written after it, and a
        # defaulted started_at would report every run as 0 seconds.
        started_at = clock.now_naive()
        try:
            stats = fn(**kwargs)
        except Exception as e:
            stats = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        out[name] = stats
        print(f"[fetch] {name}: {json.dumps(stats, ensure_ascii=False)}")

        if not args.no_task:
            status = ("error" if stats.get("error")
                      else "skipped" if stats.get("skipped") else "done")
            sched.record_run(
                "fetch", name, status=status, trigger="systemd",
                stats=_task_stats(stats), error=stats.get("error"),
                total=int(stats.get("fetched", 0) or 0),
                processed=int(stats.get("inserted", 0) or 0),
                started_at=started_at,
            )

    total = sum(int(s.get("inserted", 0) or 0) for s in out.values())
    print(f"[fetch] done — {total} new row(s)")


if __name__ == "__main__":
    main()
