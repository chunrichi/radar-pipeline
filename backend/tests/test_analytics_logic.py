"""Unit tests for the 统计 page's arithmetic.

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_analytics_logic.py

What is actually at risk here is not the SQL but the three honesty rules the
page repeats in every figure, each of which is a wrong number if it slips:

  * a never-measured value must never be counted as a 0 (a bin, a mean, a
    median) — the corpus's unmeasured scores are 0 rows today, but the moment
    a backfill leaves a NULL the page would invent a distribution;
  * a day with no rows is a real 0 and must be zero-filled, while a day
    outside the window must not be back-filled — both errors move the axis;
  * the cross-tab must land each count in its own cell, in the axis order the
    other blocks published, with a structurally empty cell as 0.
"""
from __future__ import annotations

import sys
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radar.analytics import (  # noqa: E402
    BUCKETS, buckets, cross_tab, day_range, day_series, matrix, quantile, share, spread,
)


# ----------------------------------------------------------------------
# buckets
# ----------------------------------------------------------------------

def test_buckets_split_five_equal_bins():
    # 0.199 stays in the first bin; 0.2 opens the second; 0.55 sits in the
    # third; 0.99 and 1.0 both close the last one.
    assert buckets([0.0, 0.199, 0.2, 0.55, 0.99, 1.0]) == [2, 1, 1, 0, 2]


def test_buckets_drop_unmeasured_rather_than_zeroing_them():
    counts = buckets([None, None, 0.5])
    assert sum(counts) == 1, counts          # the two NULLs are in no bin
    assert counts[2] == 1


def test_buckets_tolerate_a_sloppy_boundary():
    # A DECIMAL(4,3) can only hold what it holds; 1.0 and a stray 1.2 both
    # belong to the top bin, never off the end of the list.
    assert len(buckets([1.2])) == BUCKETS
    assert buckets([1.2]) == [0, 0, 0, 0, 1]
    assert buckets([-0.1]) == [1, 0, 0, 0, 0]


def test_buckets_of_nothing_is_five_zeros():
    assert buckets([]) == [0] * BUCKETS


# ----------------------------------------------------------------------
# quantiles and spread
# ----------------------------------------------------------------------

def test_quantile_interpolates_and_survives_one_value():
    assert quantile([1.0], 0.5) == 1.0
    assert quantile([0.0, 1.0], 0.5) == 0.5
    assert quantile([0.0, 0.5, 1.0], 0.5) == 0.5
    assert quantile([], 0.5) is None


def test_spread_of_unmeasured_is_all_none_never_zero():
    sp = spread([None, None], total=2)
    assert sp["measured"] == 0 and sp["missing"] == 2
    assert sp["mean"] is None and sp["median"] is None and sp["p10"] is None


def test_spread_ignores_unmeasured_in_the_mean():
    sp = spread([0.0, 1.0, None], total=3)
    assert sp["measured"] == 2 and sp["missing"] == 1
    assert sp["mean"] == 0.5 and sp["min"] == 0.0 and sp["max"] == 1.0


def test_spread_missing_is_unknown_when_the_total_is_unknown():
    assert spread([0.5])["missing"] is None


# ----------------------------------------------------------------------
# days
# ----------------------------------------------------------------------

def test_day_range_ends_today_and_keeps_order():
    days = day_range(date(2026, 10, 13), 4)
    assert days == ["2026-10-10", "2026-10-11", "2026-10-12", "2026-10-13"]


def test_day_series_zero_fills_a_silent_day():
    days = day_range(date(2026, 10, 13), 3)
    series = day_series([(date(2026, 10, 12), 5)], days)
    assert series == [
        {"day": "2026-10-11", "count": 0},
        {"day": "2026-10-12", "count": 5},
        {"day": "2026-10-13", "count": 0},
    ]


def test_day_series_never_back_fills_outside_the_window():
    days = day_range(date(2026, 10, 13), 2)
    series = day_series([(date(2026, 10, 1), 99), ("2026-10-13", 4)], days)
    assert [d["count"] for d in series] == [0, 4]


def test_day_series_accepts_the_datetime_sqlalchemy_hands_back():
    days = day_range(date(2026, 10, 13), 1)
    series = day_series([(datetime(2026, 10, 13, 0, 0), 7)], days)
    assert series == [{"day": "2026-10-13", "count": 7}]


def test_day_series_adds_rows_that_land_on_one_day():
    days = day_range(date(2026, 10, 13), 1)
    assert day_series([("2026-10-13", 2), ("2026-10-13", 3)], days)[0]["count"] == 5


# ----------------------------------------------------------------------
# cross-tab, shares
# ----------------------------------------------------------------------

def test_matrix_lands_each_count_in_its_own_cell():
    rows = ["SAP-RSS", "Vibe-Coding"]
    cols = ["SAP-ERP", "AI-Agent"]
    values = matrix([("SAP-RSS", "SAP-ERP", 861),
                     ("Vibe-Coding", "AI-Agent", 486)], rows, cols)
    assert values == [[861, 0], [0, 486]]


def test_matrix_keeps_the_axis_order_it_was_given():
    # The page reads category columns in ranking order; a dict's order would
    # silently re-sort them and the figure would stop matching its labels.
    rows, cols = ["a"], ["second", "first"]
    assert matrix([("a", "first", 1), ("a", "second", 2)], rows, cols) == [[2, 1]]


def test_cross_tab_contract_is_rows_first():
    # values[i][j] is row i against column j. Reversed, the same numbers draw
    # a correct-looking figure with every cell in the wrong place.
    tab = cross_tab([("cat-a", "src-a", 3), ("cat-b", "src-b", 7)],
                    ["cat-a", "cat-b"], ["src-a", "src-b"])
    assert tab["rows"] == ["cat-a", "cat-b"]
    assert tab["cols"] == ["src-a", "src-b"]
    assert tab["values"] == [[3, 0], [0, 7]]
    assert len(tab["values"]) == len(tab["rows"])
    assert len(tab["values"][0]) == len(tab["cols"])


def test_share_is_unknown_not_zero_when_the_whole_is_unknown():
    assert share(3, 0) is None and share(3, None) is None
    assert share(None, 10) is None
    assert share(1, 4) == 0.25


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
            except Exception as e:  # import / runtime problems are failures too
                failures += 1
                print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print(f"{'FAILED' if failures else 'PASSED'} ({failures} failure(s))")
    sys.exit(1 if failures else 0)
