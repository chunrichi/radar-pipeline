"""Recalibrate the favorite-driven ranking profile (manual entry point).

The 3-day systemd timer runs this with --apply:
    scripts/calibrate_rank.py --apply

Default is a dry run: it prints what would change without writing
data/preference_profile.json or touching articles.personal_score.

Useful flags:
    --apply            write the profile and recompute personal_score
    --force            ignore "no new favorites" and the 66-hour interval guard
    --no-rescore       write the profile but do not sweep 21k rows
    --json             machine-readable report on stdout

No LLM, no network, no quota: fitting is milliseconds and the full sweep is a
few thousand-row UPDATE batches.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar import personalize


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true",
                    help="write the profile and recompute personal_score")
    ap.add_argument("--force", action="store_true",
                    help="ignore the no-new-favorites and 66-hour guards")
    ap.add_argument("--no-rescore", action="store_true",
                    help="write the profile without the full personal_score sweep")
    ap.add_argument("--json", action="store_true",
                    help="print the raw report as JSON")
    args = ap.parse_args()

    try:
        result = personalize.calibrate(
            apply=bool(args.apply),
            force=bool(args.force),
            recalc_scores=not args.no_rescore,
        )
    except personalize.CalibrationBusy as e:
        print(f"跳过：{e}", file=sys.stderr)
        return 0

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        print(personalize.format_report(result))
        if not args.apply:
            print("（演练模式：未写盘；加 --apply 才会生效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
