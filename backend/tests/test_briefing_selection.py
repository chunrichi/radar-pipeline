"""Unit tests for the daily-briefing selection rule (radar/briefing_audio.py).

Plain asserts, no pytest needed — runs anywhere the backend deps are importable:

    cd backend && PYTHONPATH=. python tests/test_briefing_selection.py

What this locks down: the briefing used to ignore its own `date` parameter and
sort the *whole* corpus by rank_score, so every day read out the same 12
articles (measured: 2026-10-11 and 2026-10-12 shared 10 of 12 feed ids, led by
a July evergreen). The rule is now "ingested in the last 24h + backfill from
rows this briefing has not read yet", and these tests pin the parts that can
regress without a database:

  * the window is 24h, anchored at 07:00 Beijing, and returned as naive
    wall-clock time so it compares against `articles.created_at` directly;
  * merging keeps primary order, drops already-briefed rows, dedupes primary
    against backfill, and never overruns the limit;
  * an old meta JSON without the new `selection` key still constructs — if it
    did not, `load_meta` would raise and every historical briefing would look
    like it had no audio.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-briefing-test.db")

from radar import clock  # noqa: E402
from radar.briefing_audio import (  # noqa: E402
    BRIEFING_WINDOW_HOURS,
    SELECTION_RULE,
    BriefingMeta,
    balance_by_source,
    merge_picks,
    window_bounds,
)


def _row(i: int) -> dict:
    return {"id": i}


def _srow(i: int, source: str) -> dict:
    return {"id": i, "source": source}


# ----- window -----

def test_window_is_24h_ending_at_the_anchor_hour():
    since, until = window_bounds(datetime(2026, 10, 12))
    assert until == datetime(2026, 10, 12, 7, 0), until
    assert since == datetime(2026, 10, 11, 7, 0), since
    assert (until - since).total_seconds() == BRIEFING_WINDOW_HOURS * 3600


def test_window_is_naive_beijing_even_when_the_day_is_aware():
    aware = clock.as_local(datetime(2026, 10, 12, 0, 0))
    since, until = window_bounds(aware)
    assert since.tzinfo is None and until.tzinfo is None, (since, until)
    assert until == datetime(2026, 10, 12, 7, 0), until


# ----- merge -----

def test_merge_keeps_primary_order_then_backfills():
    out = merge_picks([_row(1), _row(2)], [_row(3), _row(4)], set(), 4)
    assert [r["id"] for r in out] == [1, 2, 3, 4]


def test_merge_drops_already_briefed_rows():
    out = merge_picks([_row(1), _row(2)], [_row(3)], {2}, 3)
    assert [r["id"] for r in out] == [1, 3]


def test_merge_dedupes_primary_against_backfill():
    out = merge_picks([_row(1), _row(2)], [_row(2), _row(3)], set(), 5)
    assert [r["id"] for r in out] == [1, 2, 3]


def test_merge_stops_at_limit():
    out = merge_picks([_row(i) for i in range(1, 10)], [], set(), 3)
    assert [r["id"] for r in out] == [1, 2, 3]


def test_merge_returns_short_list_when_candidates_run_out():
    out = merge_picks([_row(1)], [_row(2)], {2}, 5)
    assert [r["id"] for r in out] == [1]


def test_merge_with_empty_primary_is_pure_backfill():
    out = merge_picks([], [_row(7), _row(8)], set(), 2)
    assert [r["id"] for r in out] == [7, 8]


# ----- source balance -----

def test_balance_gives_a_seat_to_a_source_ranked_below_the_cut():
    """The real 2026-10-12 shape: 119 Vibe-Coding candidates ranked above 10
    SAP-RSS ones, so all 12 seats went to Vibe-Coding and SAP — the reason this
    radar exists — never appeared."""
    pool = ([_srow(i, "Vibe-Coding") for i in range(1, 120)]
            + [_srow(900 + i, "SAP-RSS") for i in range(10)])
    out, cap_broken = balance_by_source(pool, 12, max_share=0.5)
    ids = [r["id"] for r in out]
    assert len(out) == 12, ids
    assert any(900 <= i < 910 for i in ids), "SAP-RSS lost its seat"
    assert sum(1 for r in out if r["source"] == "Vibe-Coding") <= 6
    assert sum(1 for r in out if r["source"] == "SAP-RSS") <= 6
    assert cap_broken is False


def test_balance_caps_a_dominant_source():
    pool = [_srow(i, "A") for i in range(1, 21)] + [_srow(100 + i, "B") for i in range(10)]
    out, cap_broken = balance_by_source(pool, 12, max_share=0.5)
    assert len(out) == 12
    assert sum(1 for r in out if r["source"] == "A") <= 6
    assert sum(1 for r in out if r["source"] == "B") <= 6
    assert cap_broken is False


def test_balance_groups_devto_source_names_into_one_family():
    """Vibe-Coding + Vibe-Coding-Daily are one dev.to family, not two seats."""
    from radar.personalize import source_family
    pool = ([_srow(i, "Vibe-Coding") for i in range(1, 13)]
            + [_srow(100 + i, "Vibe-Coding-Daily") for i in range(1, 13)]
            + [_srow(200 + i, "SAP-RSS") for i in range(1, 13)])
    out, cap_broken = balance_by_source(
        pool, 12, max_share=0.5, family_of=source_family)
    assert len(out) == 12
    devto = sum(1 for r in out if source_family(r["source"]) == "vibe")
    sap = sum(1 for r in out if source_family(r["source"]) == "sap")
    assert (devto, sap) == (6, 6), (devto, sap)
    assert cap_broken is False


def test_balance_keeps_pool_rank_order_not_coverage_order():
    pool = [_srow(1, "A"), _srow(2, "B"), _srow(3, "A"), _srow(4, "A")]
    out, _ = balance_by_source(pool, 3, max_share=0.5)
    assert [r["id"] for r in out] == [1, 2, 3]


def test_balance_returns_short_list_when_pool_is_small():
    out, _ = balance_by_source([_srow(1, "A"), _srow(2, "B")], 12)
    assert [r["id"] for r in out] == [1, 2]


def test_balance_single_source_still_fills_the_briefing():
    """A soft cap: with nobody else to take the seats, one source fills them."""
    pool = [_srow(i, "A") for i in range(1, 20)]
    out, cap_broken = balance_by_source(pool, 12, max_share=0.5)
    assert len(out) == 12
    assert cap_broken is True, "单源回填时软上限会被打破，UI 需要被告知"


def test_balance_tops_up_when_other_sources_run_out():
    pool = [_srow(i, "A") for i in range(1, 21)] + [_srow(200, "B"), _srow(201, "B")]
    out, _ = balance_by_source(pool, 12, max_share=0.5)
    assert len(out) == 12, "briefing must still be full"
    assert {200, 201} <= {r["id"] for r in out}, "the small source's two rows must both fit"
    assert sum(1 for r in out if r["source"] == "A") == 10


def test_balance_handles_missing_source_key():
    out, _ = balance_by_source([{"id": 1}, {"id": 2, "source": "B"}], 2)
    assert len(out) == 2


# ----- meta backward compatibility -----

def test_selection_rule_names_the_window():
    assert BRIEFING_WINDOW_HOURS == 24
    assert "24h" in SELECTION_RULE


def test_old_meta_without_selection_key_still_constructs():
    """Historical metas predate `selection`; they must not raise."""
    meta = BriefingMeta(
        date="2026-10-11", generated_at="2026-10-11T23:50:00+08:00",
        feed_count=12, model="MiniMax-M3", voice_id="male-qn-jingying",
        speed=1.0, total_chars=4924, chunk_count=11, audio_bytes=7275936,
        host_script_chars=4924, feed_ids=[1739, 3323],
    )
    assert meta.selection == ""
    assert meta.to_dict()["selection"] == ""


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"  ok   {name}")
            except AssertionError as e:
                failures += 1
                print(f"  FAIL {name}: {e}")
            except Exception as e:
                failures += 1
                print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failures else 'PASSED'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
