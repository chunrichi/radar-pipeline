"""Curation CLI: report junk, soft-delete it, restore, or purge.

Examples (from the backend/ directory):
    python scripts/curate.py --scan
    ... scripts/curate.py --apply --reasons placeholder llm_failed body_failed
    ... scripts/curate.py --restore-reason llm_failed
    ... scripts/curate.py --purge --grace-days 7
    ... scripts/curate.py --stats

`--scan` is always read-only. `--apply` marks rows; `--purge` deletes only rows
whose marker is older than the grace window, so applying twice is harmless.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar import curation, clock  # noqa: E402
from radar import scheduler as sched  # noqa: E402


def _dump(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scan", action="store_true", help="read-only junk report")
    p.add_argument("--apply", action="store_true", help="soft-delete detected junk")
    p.add_argument("--restore-reason", metavar="REASON")
    p.add_argument("--restore-ids", nargs="*", type=int)
    p.add_argument("--restore-all", action="store_true")
    p.add_argument("--purge", action="store_true", help="physical delete past grace")
    p.add_argument("--dry-run", action="store_true",
                   help="with --purge: report what would be deleted")
    p.add_argument("--stats", action="store_true")
    p.add_argument("--source")
    p.add_argument("--limit", type=int, default=5000)
    p.add_argument("--reasons", nargs="*", default=None,
                   help="restrict --apply to these reasons")
    p.add_argument("--grace-days", type=int, default=7)
    p.add_argument("--with-signals", action="store_true")
    args = p.parse_args()

    did = False
    if args.stats:
        _dump(curation.stats()); did = True
    if args.scan:
        _dump(curation.scan(source=args.source, limit=args.limit)); did = True
    if args.apply:
        started_at = clock.now_naive()
        result = curation.apply(source=args.source, limit=args.limit,
                                reasons=tuple(args.reasons) if args.reasons else None)
        # radar-curate.timer 的运行此前不留任何 tasks 行：脊柱上「整理」
        # 一直显示三年前的最后一次 rule 盖章。这里补上运行事实，量放在
        # extra.curation 下（与进程内调度器同一个形状）。
        sched.record_run("curate", args.source or "*", trigger="systemd",
                         stats={"curation": {
                             "marked": result.get("marked"),
                             "by_reason": result.get("by_reason")}},
                         total=result.get("marked") or 0,
                         started_at=started_at)
        _dump(result); did = True
    if args.restore_all or args.restore_reason or args.restore_ids:
        _dump({"restored": curation.restore(
            ids=args.restore_ids, reason=args.restore_reason,
            all_deleted=args.restore_all)})
        did = True
    if args.purge:
        started_at = clock.now_naive()
        result = curation.purge(grace_days=args.grace_days, limit=args.limit,
                                with_signals=args.with_signals,
                                dry_run=args.dry_run)
        if not args.dry_run:
            sched.record_run("purge", "*", trigger="systemd",
                             stats={"purge": {
                                 "purged": result.get("purged"),
                                 "held_for_recovery": result.get("held_for_recovery")}},
                             total=result.get("purged") or 0,
                             started_at=started_at)
        _dump(result); did = True
    if not did:
        p.print_help()


if __name__ == "__main__":
    main()
