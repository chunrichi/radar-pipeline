"""Aggregates for the 统计 page — every figure on it, in one round trip.

Why one endpoint
----------------
The page draws ten figures from four different places (the MySQL corpus, the
reading-signal log, the curation state, the SQLite task log). Ten separate
requests would be ten failure points, ten latencies, and ten subtly different
instants of a corpus that is being written to while the operator looks at it.
Here each block is one query against one connection, and the page renders one
payload.

Why every block carries its own error
-------------------------------------
A single failing query must dim one figure, not blank the page. `collect()`
runs each block in its own try/except, and its own session: a failed statement
leaves a SQLAlchemy session needing a rollback, so sharing one session would
turn the first failure into all of them. A failed block is `None` in the
payload and names itself in `errors`, which the page prints in place of the
figure. This is the same contract /api/sidebar already keeps for its sources.

Honesty rules this module keeps
----------------------------------------------
* A never-measured value is ``None``, never 0. ``AVG`` over an all-NULL column
  is NULL and it travels as NULL.
* A day with no rows is a measured zero and is zero-filled: "nothing arrived
  that day" is a fact the reader wants. A row whose date is *missing* is
  counted on its own line and is never folded into a day.
* A block whose source column does not exist yet (an un-migrated database)
  reports the key as absent rather than as 0 — unknown is not zero.
* Nothing here is estimated, smoothed, extrapolated or sampled.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional, Sequence

from sqlalchemy import text

from . import clock, curation, schema
from .db import mysql_session, sqlite_session

# The five scored axes, in the order the interface reads them. This module
# knows the columns; the labels are copy and live in the frontend (ui.jsx).
SCORE_KEYS: tuple[str, ...] = (
    "attention_score",
    "novelty_signal",
    "topic_heat",
    "recommendation",
    "usefulness",
)

# A score is 0–1, so the distribution is five bins of 20%.
BIN_EDGES: tuple[float, ...] = (0.2, 0.4, 0.6, 0.8)
BUCKETS = len(BIN_EDGES) + 1

# Optional columns: present on a migrated database, absent on an older one.
# Keyed by the column that must exist; a missing column's keys are simply not
# in the payload (the frontend renders them as unknown, not as zero).
OPTIONAL_COLUMNS: dict[str, dict[str, str]] = {
    "content_status": {
        "body_ok": "SUM(a.content_status = 'ok')",
        "body_gone": "SUM(a.content_status = 'gone')",
        "body_error": "SUM(a.content_status = 'error')",
        "body_nav_only": "SUM(a.content_status = 'nav_only')",
        "body_untracked": "SUM(a.content_status IS NULL)",
    },
    "classify_input": {
        "read_body": "SUM(a.classify_input = 'body')",
        "read_teaser": "SUM(a.classify_input = 'teaser')",
        "read_untracked": "SUM(a.classify_input IS NULL)",
    },
}

WINDOW_MIN, WINDOW_MAX = 7, 90


# ----------------------------------------------------------------------
# pure arithmetic — no database, fully testable on its own
# ----------------------------------------------------------------------

def _i(v: Any) -> int:
    """A SQL COUNT/SUM as an int. A NULL sum (no rows) is a real zero."""
    return 0 if v is None else int(v)


def _opt_i(v: Any) -> Optional[int]:
    """Like _i, but keeps a NULL: unknown is not zero."""
    return None if v is None else int(v)


def _f(v: Any) -> Optional[float]:
    """A DECIMAL/NULL column as a float or None."""
    return None if v is None else float(v)


def _opt_f(v: Any, places: int = 3) -> Optional[float]:
    return None if v is None else round(float(v), places)


def buckets(values: Iterable[Optional[float]]) -> list[int]:
    """Count measured values into five equal 20% bins.

    A never-measured (None) value is counted in no bin at all — it belongs to
    the missing side of the spread, and a bin would render it as a zero the
    corpus never recorded. 1.0 lands in the top bin rather than off the end.
    """
    counts = [0] * BUCKETS
    for v in values:
        if v is None:
            continue
        i = int(float(v) * BUCKETS)
        counts[0 if i < 0 else BUCKETS - 1 if i >= BUCKETS else i] += 1
    return counts


def quantile(ordered: Sequence[float], q: float) -> Optional[float]:
    """Linear-interpolated quantile of an already-sorted list."""
    if not ordered:
        return None
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    value = ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)
    return round(float(value), 3)


def spread(values: Iterable[Optional[float]], total: Optional[int] = None) -> dict:
    """Where one score's mass sits, and how much of it was never measured.

    With nothing measured, every figure is None — the block renders 未评估 and
    draws no bar, rather than a mean of 0.0 that would read as a real result.
    """
    measured = sorted(float(v) for v in values if v is not None)
    n = len(measured)
    if n == 0:
        return {
            "measured": 0,
            "missing": None if total is None else int(total),
            "mean": None, "median": None, "p10": None, "p90": None,
            "min": None, "max": None,
        }
    return {
        "measured": n,
        "missing": None if total is None else max(0, int(total) - n),
        "mean": round(sum(measured) / n, 3),
        "median": quantile(measured, 0.5),
        "p10": quantile(measured, 0.1),
        "p90": quantile(measured, 0.9),
        "min": round(measured[0], 3),
        "max": round(measured[-1], 3),
    }


def day_range(end: date, days: int) -> list[str]:
    """The `days` ISO dates ending at `end`, oldest first."""
    return [(end - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]


def day_series(rows: Iterable[Sequence[Any]], days: Sequence[str]) -> list[dict]:
    """Zero-fill a (day, count) result into one entry per day of `days`.

    A day with no rows is a measured zero — nothing arrived — so it is drawn as
    an empty column instead of being skipped, which would silently compress the
    axis. Rows outside the window are ignored: a figure never back-fills a day
    it does not show.
    """
    got: dict[str, int] = {}
    for r in rows:
        d = r[0]
        # A datetime is a date subclass, and its isoformat carries a time —
        # that would never match a day key and the day would read as 0.
        if isinstance(d, datetime):
            d = d.date()
        key = d.isoformat() if isinstance(d, date) else str(d)
        got[key] = got.get(key, 0) + _i(r[1])
    return [{"day": d, "count": got.get(d, 0)} for d in days]


def matrix(
    pairs: Iterable[Sequence[Any]],
    rows_order: Sequence[str],
    cols_order: Sequence[str],
) -> list[list[int]]:
    """A cross-tab: `pairs` are (row, col, count), the orders fix the axes."""
    cell = {(str(r), str(c)): _i(n) for r, c, n in pairs}
    return [[cell.get((r, c), 0) for c in cols_order] for r in rows_order]


def cross_tab(
    pairs: Iterable[Sequence[Any]],
    rows_order: Sequence[str],
    cols_order: Sequence[str],
) -> dict:
    """The cross-tab as the payload carries it: rows first, then columns.

    The orientation is part of the contract, not a convention the renderer
    may guess: `values[i][j]` is row i against column j, and it is asserted
    in the tests. Getting it backwards draws a 14×6 figure from a 6×14 grid —
    every cell right, every cell in the wrong place.
    """
    return {
        "rows": list(rows_order),
        "cols": list(cols_order),
        "values": matrix(pairs, rows_order, cols_order),
    }


def share(part: Optional[float], total: Optional[float]) -> Optional[float]:
    """A share of the whole, or None when the whole is unknown or empty."""
    if part is None or not total:
        return None
    return round(float(part) / float(total), 4)


# ----------------------------------------------------------------------
# MySQL blocks
# ----------------------------------------------------------------------

def _corpus() -> dict:
    """What the corpus is: how much, how old, and what shape its content is in."""
    caps = schema.capabilities()
    base = """
        COUNT(*) total,
        SUM(a.pub_date IS NULL) undated,
        MIN(a.pub_date) first_pub, MAX(a.pub_date) last_pub,
        MIN(a.created_at) first_seen, MAX(a.created_at) last_seen,
        SUM(a.category IS NULL OR a.category = '') unclassified,
        COUNT(DISTINCT a.category) categories,
        SUM(a.tags IS NULL OR a.tags = '') untagged
    """
    # Optional columns report as absent, not as zero: on a database that never
    # ran the migration, "how many bodies were lost" has no answer, and 0 would
    # be a claim.
    optional: list[str] = []
    for column, exprs in OPTIONAL_COLUMNS.items():
        if column in caps:
            for alias, sql in exprs.items():
                base += f", {sql} {alias}"
                optional.append(alias)
    with mysql_session() as s:
        r = s.execute(text(
            f"SELECT {base} FROM articles a WHERE {schema.live('a')}"
        )).fetchone()
    d = r._mapping
    out = {
        "total": _i(d["total"]),
        "unclassified": _i(d["unclassified"]),
        "categories": _i(d["categories"]),
        "untagged": _i(d["untagged"]),
        # A missing pub_date is stated on its own line, never spread over days.
        "dated": _i(d["total"]) - _i(d["undated"]),
        "undated": _i(d["undated"]),
        "first_pub": _iso(d["first_pub"]),
        "last_pub": _iso(d["last_pub"]),
        "first_seen": _iso(d["first_seen"]),
        "last_seen": _iso(d["last_seen"]),
    }
    for alias in optional:
        out[alias] = _opt_i(d[alias])
    return out


def _intake(days: int) -> dict:
    """When rows arrived (created_at is when *we* stored it, not when it was published)."""
    today = clock.now_naive().date()
    start = today - timedelta(days=days - 1)
    live = schema.live("a")
    with mysql_session() as s:
        rows = s.execute(text(f"""
            SELECT DATE(a.created_at) d, COUNT(*) c FROM articles a
            WHERE {live} AND a.created_at >= :since
            GROUP BY DATE(a.created_at) ORDER BY d
        """), {"since": datetime.combine(start, datetime.min.time())}).fetchall()
        series = day_series(rows, day_range(today, days))
        totals = s.execute(text(f"""
            SELECT COUNT(*) total,
                   SUM(a.created_at >= :d7) w7,
                   SUM(a.created_at >= :d30) w30,
                   SUM(a.created_at IS NULL) no_stamp
            FROM articles a WHERE {live}
        """), {
            "d7": datetime.combine(today - timedelta(days=6), datetime.min.time()),
            "d30": datetime.combine(today - timedelta(days=29), datetime.min.time()),
        }).fetchone()._mapping
        peak = s.execute(text(f"""
            SELECT DATE(a.created_at) d, COUNT(*) c FROM articles a
            WHERE {live} AND a.created_at IS NOT NULL
            GROUP BY DATE(a.created_at) ORDER BY c DESC LIMIT 1
        """)).fetchone()
    counts = [r["count"] for r in series]
    return {
        "window_days": days,
        "start": series[0]["day"] if series else None,
        "end": series[-1]["day"] if series else None,
        "days": series,
        "window_total": sum(counts),
        "window_peak": max(counts) if counts else 0,
        "day_peak": None if peak is None else {
            "day": _iso(peak[0]), "count": _i(peak[1]),
        },
        "total": _i(totals["total"]),
        "last7": _i(totals["w7"]),
        "last30": _i(totals["w30"]),
        # Rows with no created_at cannot be placed on a day at all.
        "no_stamp": _i(totals["no_stamp"]),
    }


def _sources() -> list[dict]:
    """Per-source volume and the mean of each scored axis, NULLs preserved."""
    avg_sql = ", ".join(f"AVG(a.{k}) avg_{k}" for k in SCORE_KEYS)
    with mysql_session() as s:
        rows = s.execute(text(f"""
            SELECT a.source, COUNT(*) total, {avg_sql}
            FROM articles a WHERE {schema.live('a')}
            GROUP BY a.source ORDER BY total DESC
        """)).fetchall()
    out = []
    for r in rows:
        d = r._mapping
        out.append({
            "source": d["source"],
            "total": _i(d["total"]),
            "avg": {k: _opt_f(d[f"avg_{k}"]) for k in SCORE_KEYS},
        })
    return out


def _categories() -> list[dict]:
    with mysql_session() as s:
        rows = s.execute(text(f"""
            SELECT COALESCE(NULLIF(a.category, ''), '(unclassified)') c,
                   COUNT(*) n
            FROM articles a WHERE {schema.live('a')}
            GROUP BY COALESCE(NULLIF(a.category, ''), '(unclassified)')
            ORDER BY n DESC, c ASC
        """)).fetchall()
    total = sum(_i(r[1]) for r in rows)
    return [
        {"category": r[0], "count": _i(r[1]), "share": share(_i(r[1]), total)}
        for r in rows
    ]


def _matrix_block(sources: Optional[list[dict]], categories: Optional[list[dict]]) -> dict:
    """Category × source, on the axes the other two blocks already established.

    Rows are the categories (14, ranked by volume) and columns are the sources
    (6), because six columns fit a phone and fourteen do not.
    """
    if not sources or not categories:
        raise RuntimeError("source and category blocks are needed for the matrix")
    row_names = [c["category"] for c in categories]
    col_names = [s["source"] for s in sources]
    with mysql_session() as s:
        pairs = s.execute(text(f"""
            SELECT COALESCE(NULLIF(a.category, ''), '(unclassified)') c, a.source,
                   COUNT(*) n
            FROM articles a WHERE {schema.live('a')}
            GROUP BY COALESCE(NULLIF(a.category, ''), '(unclassified)'), a.source
        """)).fetchall()
    return cross_tab(pairs, row_names, col_names)


def _scores() -> list[dict]:
    """The shape of each scored axis: five bins, the spread, and the unmeasured."""
    cols = ", ".join(f"a.{k}" for k in SCORE_KEYS)
    with mysql_session() as s:
        rows = s.execute(text(
            f"SELECT {cols} FROM articles a WHERE {schema.live('a')}"
        )).fetchall()
    out = []
    for i, key in enumerate(SCORE_KEYS):
        values = [_f(r[i]) for r in rows]
        sp = spread(values, total=len(rows))
        sp["bins"] = buckets(values)
        out.append({"key": key, **_drop_none(sp)})
    return out


def _signals() -> dict:
    """Reading behaviour: sparse by nature — one reader, a few days of history."""
    with mysql_session() as s:
        events = s.execute(text("""
            SELECT event, COUNT(*) c, COUNT(DISTINCT session) sessions
            FROM user_signals GROUP BY event ORDER BY c DESC
        """)).fetchall()
        head = s.execute(text("""
            SELECT COUNT(*) total, COUNT(DISTINCT article_id) articles,
                   COUNT(DISTINCT session) sessions,
                   MIN(ts) first, MAX(ts) last
            FROM user_signals
        """)).fetchone()._mapping
        scored = s.execute(text(
            f"SELECT COUNT(*) c FROM articles a WHERE {schema.live('a')} "
            "AND a.user_signal_score IS NOT NULL"
        )).scalar()
        corpus = s.execute(text(
            f"SELECT COUNT(*) c FROM articles a WHERE {schema.live('a')}"
        )).scalar()
    return {
        "events": [{"event": r[0], "count": _i(r[1]), "sessions": _i(r[2])}
                   for r in events],
        "total": _i(head["total"]),
        "articles": _i(head["articles"]),
        "sessions": _i(head["sessions"]),
        "first": _iso(head["first"]),
        "last": _iso(head["last"]),
        # How much of the corpus carries a reader-derived score at all.
        "scored": _i(scored),
        "corpus": _i(corpus),
        "coverage": share(_i(scored), _i(corpus)),
    }


def _clusters() -> dict:
    """Same-subject groups: how many, and how many are a group of one."""
    try:
        with mysql_session() as s:
            r = s.execute(text("""
                SELECT COUNT(*) keys_total,
                       SUM(member_count = 1) singles,
                       SUM(member_count > 1) grouped,
                       MAX(member_count) largest,
                       SUM(member_count) members
                FROM article_clusters
            """)).fetchone()._mapping
    except Exception:
        return {}
    return {
        "keys": _i(r["keys_total"]),
        "singles": _i(r["singles"]),
        "grouped": _i(r["grouped"]),
        "largest": _i(r["largest"]),
        "members": _i(r["members"]),
    }


# ----------------------------------------------------------------------
# SQLite block — the task log
# ----------------------------------------------------------------------

def _tasks(days: int) -> dict:
    """Runs by kind and by day, with the failure share on each.

    The task table is young: it was recreated with the workflow/attempt model,
    so `first` is the record's own beginning rather than the pipeline's. The
    page states that date instead of implying the pipeline started then.
    """
    today = clock.now_naive().date()
    start = today - timedelta(days=days - 1)
    with sqlite_session() as s:
        head = s.execute(text(
            "SELECT COUNT(*) total, MIN(started_at) first, MAX(started_at) last "
            "FROM tasks"
        )).fetchone()._mapping
        kinds = s.execute(text("""
            SELECT kind,
                   COUNT(*) total,
                   SUM(status = 'done') done,
                   SUM(status = 'error') failed,
                   SUM(status NOT IN ('done', 'error')) open,
                   SUM(CASE WHEN finished_at IS NOT NULL AND finished_at >= started_at
                            THEN (julianday(finished_at) - julianday(started_at)) * 86400
                       END) secs,
                   SUM(finished_at IS NOT NULL AND finished_at >= started_at) timed
            FROM tasks GROUP BY kind ORDER BY total DESC
        """)).fetchall()
        day_rows = s.execute(text("""
            SELECT substr(started_at, 1, 10) d, status, COUNT(*) c
            FROM tasks WHERE started_at >= :since
            GROUP BY d, status
        """), {"since": start.isoformat()}).fetchall()

    by_day: dict[str, dict] = {
        d: {"day": d, "done": 0, "failed": 0, "open": 0}
        for d in day_range(today, days)
    }
    for r in day_rows:
        row = by_day.get(str(r[0]))
        if row is None:                      # outside the window: not shown
            continue
        if r[1] == "done":
            row["done"] += _i(r[2])
        elif r[1] == "error":
            row["failed"] += _i(r[2])
        else:
            row["open"] += _i(r[2])
    series = [by_day[d] for d in day_range(today, days)]

    out_kinds = []
    for r in kinds:
        d = r._mapping
        timed = _i(d["timed"])
        total = _i(d["total"])
        out_kinds.append({
            "kind": d["kind"],
            "total": total,
            "done": _i(d["done"]),
            "failed": _i(d["failed"]),
            "open": _i(d["open"]),
            # A run with no usable end stamp averages nothing; the count of
            # those runs is stated instead of a duration being invented.
            "avg_seconds": _opt_f(float(d["secs"]) / timed, 1) if timed and d["secs"] is not None else None,
            "untimed": total - timed,
        })

    total = _i(head["total"])
    failed = sum(k["failed"] for k in out_kinds)
    return {
        "total": total,
        "done": sum(k["done"] for k in out_kinds),
        "failed": failed,
        "open": sum(k["open"] for k in out_kinds),
        "failure_share": share(failed, total),
        "first": _iso(head["first"]),
        "last": _iso(head["last"]),
        "window_days": days,
        "days": series,
        "window_total": sum(d["done"] + d["failed"] + d["open"] for d in series),
        "by_kind": out_kinds,
    }


# ----------------------------------------------------------------------
# assembly
# ----------------------------------------------------------------------

def _iso(v: Any) -> Optional[str]:
    """A stored naive Beijing DATETIME as an ISO string with its offset.

    Every time the interface shows is Beijing time;
    the column is naive, so the offset has to be attached here rather than
    guessed by whatever time zone the browser happens to be in.
    """
    if v is None:
        return None
    if isinstance(v, str):
        v = _parse_loose(v)
        if v is None:
            return None
    if isinstance(v, date) and not isinstance(v, datetime):
        # A MySQL DATE() comes back as a plain date: a day has no clock, so
        # there is no offset to attach and none is invented.
        return v.isoformat()
    try:
        return clock.iso(clock.as_local(v))
    except Exception:
        return None


def _parse_loose(s: str) -> Optional[datetime]:
    """SQLite stores these as text; accept with and without microseconds."""
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _drop_none(d: dict) -> dict:
    """Keep explicit keys but let the JSON carry null (absence is a value here)."""
    return d


def collect(days: int = 30) -> dict:
    """Every block the 统计 page draws, each with its own failure state."""
    days = max(WINDOW_MIN, min(WINDOW_MAX, int(days)))
    out: dict[str, Any] = {
        "generated_at": clock.iso(clock.now()),
        "window_days": days,
        "errors": {},
    }

    def block(name: str, fn: Callable[[], Any]) -> Any:
        try:
            value = fn()
        except Exception as e:                       # one dead block, one dim figure
            out[name] = None
            out["errors"][name] = f"{type(e).__name__}: {e}"
            print(f"[analytics] {name} failed: {e}", file=sys.stderr)
            return None
        out[name] = value
        return value

    block("corpus", _corpus)
    block("intake", lambda: _intake(days))
    sources = block("sources", _sources)
    categories = block("categories", _categories)
    block("matrix", lambda: _matrix_block(sources, categories))
    block("scores", _scores)
    block("signals", _signals)
    block("clusters", _clusters)
    block("curation", curation.stats)
    block("tasks", lambda: _tasks(days))
    return out
