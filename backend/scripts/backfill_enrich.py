"""Backfill original bodies + AI extraction (Firecrawl first, HTTP fallback).

For every article without a stored body it:
  1. captures the original as markdown (Firecrawl when FIRECRAWL_API_KEY is set,
     otherwise a plain HTTP fetch — SAP Community answers 403 to plain fetches),
  2. stores it in `articles.content` + `markdown_len` / `content_lines`,
  3. asks the LLM for a Chinese digest → `articles.content_summary`,
  4. mirrors the same thing to `data/content/<id>-<date>-<slug>.md`
     (the Vibe-Coding pipeline kept its `output/md/*.md` backups the same way),
  5. un-deletes a row whose previous verdict was "原文丢失" once the body is back.

Examples (from the backend/ directory):
    python scripts/backfill_enrich.py --limit 20
    ... --only-failed            # the 15 rows whose body fetch answered 403/404
    ... --source Vibe-Coding --limit 60
    ... --max 500                # keep going in batches until done
    ... --no-summary             # capture only, skip the LLM (no quota spend)
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar import enrich, clock  # noqa: E402
from radar import scheduler as sched  # noqa: E402
from radar.classifier import read_quota_state  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--source", help="restrict to one source")
    p.add_argument("--limit", type=int, default=10, help="rows per batch")
    p.add_argument("--max", type=int, default=0, help="stop after N rows total (0 = one batch)")
    p.add_argument("--force", action="store_true", help="re-capture rows that have a body")
    p.add_argument("--only-failed", action="store_true",
                   help="only rows whose body fetch answered 403/404")
    p.add_argument("--recover", action="store_true",
                   help="only rows curation marked as 原文丢失 (llm_failed/body_failed/no_text)")
    p.add_argument("--ids", nargs="*", type=int,
                   help="target specific article ids (implies --force per row)")
    p.add_argument("--no-backup", action="store_true", help="skip the markdown mirror")
    p.add_argument("--no-summary", action="store_true", help="skip the LLM step (no quota)")
    args = p.parse_args()

    if not args.no_summary:
        qs = read_quota_state()
        if qs:
            print(f"!!! quota exhausted ({qs['kind']}, code={qs['code']}), "
                  f"resets at {qs['reset_at']}; use --no-summary to capture only")
            return

    total_ok = total_failed = total_nav = total_recovered = 0
    batch = 0
    enrich_started = clock.now_naive()
    while True:
        batch += 1
        result = enrich.run_enrich(
            source=args.source,
            limit=args.limit,
            force=args.force or bool(args.ids),
            only_failed=args.only_failed,
            backup=not args.no_backup,
            summarize=not args.no_summary,
            recover_only=args.recover,
            ids=args.ids,
        )
        print(f"[batch {batch}] requested={result['requested']} ok={result['ok']} "
              f"failed={result['failed']} bodies={result['bodies_captured']} "
              f"summaries={result['summaries']} nav_only={result['nav_only']} "
              f"recovered={result['recovered']} firecrawl={result['firecrawl']}"
              + (f" stopped={result['stopped_reason']}" if result.get("stopped_reason") else ""))
        for r in result["results"]:
            if not r.get("ok"):
                print(f"    id={r['id']} {r.get('status')}: {str(r.get('error'))[:120]}")
        total_ok += result["ok"]
        total_failed += result["failed"]
        total_nav += result["nav_only"]
        total_recovered += result["recovered"]
        if result["requested"] == 0:
            break
        if result.get("stopped_reason") == "quota_exhausted":
            print("!!! quota exhausted mid-run, stopping")
            break
        # `gone` is forward progress (a deterministic verdict): only stop when
        # nothing at all moved.
        if result["ok"] + result.get("gone", 0) == 0:
            # Nothing is landing (site refusing us, no Firecrawl key). Retrying
            # the same batch merely burns time.
            print(f"  ! no progress ({result.get('stopped_reason') or 'all failed'}), stopping")
            break
        if args.max and total_ok + total_failed >= args.max:
            break
        if not args.max:
            break
        if not args.no_summary and read_quota_state():
            print("!!! quota exhausted mid-run, stopping")
            break
        time.sleep(1)

    print(json.dumps({
        "ok": total_ok, "failed": total_failed, "nav_only": total_nav,
        "recovered": total_recovered,
    }, ensure_ascii=False))

    # radar-enrich.timer 的运行此前不留任何 tasks 行，脊柱会把「抓原文」
    # 误判成断流。best effort：tasks 表坏了也不回滚脚本本身的产出。
    # 量写在 extra.enrich 下，与进程内调度器的形状一致（Jobs 页读这一处）。
    if total_ok or total_failed or total_nav:
        sched.record_run("enrich", args.source or "SAP-RSS", trigger="systemd",
                         status="done",
                         stats={"enrich": {
                             "ok": total_ok, "failed": total_failed,
                             "nav_only": total_nav,
                             "recovered": total_recovered}},
                         total=total_ok + total_failed,
                         started_at=enrich_started)


if __name__ == "__main__":
    main()
