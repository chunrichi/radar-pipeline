#!/usr/bin/env python
"""Build the daily briefing audio (主持人稿 → TTS → mp3 cache).

Invoked by the radar-briefing-audio.timer systemd unit. Idempotent: a
successful same-day run is a no-op unless --force is passed. Exit codes:

    0  — audio built (or already up-to-date) and meta written
    1  — chat LLM error (quota, network, schema). Quota is not persisted here
         because TTS has its own quota; surface to systemd logs only.
    2  — TTS error (RPM 429 or 402). Will retry on next timer fire.

Usage:
  python -m scripts.build_briefing_audio               # today (Beijing)
  python -m scripts.build_briefing_audio --date 2026-10-11
  python -m scripts.build_briefing_audio --limit 8    # fewer items, faster
  python -m scripts.build_briefing_audio --force      # overwrite today's cache
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make `radar` importable when running directly.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from radar import briefing_audio
from radar.briefing_audio import (
    BriefingAudioError, TTSQuotaError, build_briefing_audio,
)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--date", default=None,
                   help="Beijing date YYYY-MM-DD. Defaults to today.")
    p.add_argument("--limit", type=int, default=12,
                   help="Max articles to include in the briefing.")
    p.add_argument("--force", action="store_true",
                   help="Overwrite today's cache even if it exists.")
    args = p.parse_args()

    print(f"[briefing-audio] date={args.date or 'today'} limit={args.limit} "
          f"force={args.force}", flush=True)

    try:
        meta = build_briefing_audio(date_str=args.date, limit=args.limit,
                                    force=args.force)
    except TTSQuotaError as e:
        print(f"[briefing-audio] TTS 字符额度耗尽: {e}", file=sys.stderr, flush=True)
        return 2
    except BriefingAudioError as e:
        print(f"[briefing-audio] 合成失败: {e}", file=sys.stderr, flush=True)
        return 2
    except Exception as e:
        # LLM / 网络错误归到 chat 路径，退出码 1，timer 会按 OnFailure 走
        print(f"[briefing-audio] LLM 或未知错误: {e}", file=sys.stderr, flush=True)
        return 1

    if meta is None:
        print("[briefing-audio] no feed to brief", flush=True)
        return 0

    print(f"[briefing-audio] OK: {meta.date}  feed={meta.feed_count}  "
          f"chars={meta.host_script_chars}  chunks={meta.chunk_count}  "
          f"bytes={meta.audio_bytes}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())