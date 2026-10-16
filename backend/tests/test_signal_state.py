"""Regression tests for the 收藏 (star) toggle in `signals.py`.

The reported bug: star an article, go back, re-enter it — the star is gone.
Two rules were wrong, and they are independent:

  * the detail button was never hydrated from the server (covered by the
    browser round-trip in `tmp/star_e2e/`);
  * `session_article_state` reported `starred` as "has *ever* been starred"
    (a MAX over star events). The 取消收藏 button writes `skip`, which that
    rule could never see — so the row stayed starred in every list, in the
    已收藏 tab and in the `starred=1` filter, and the button could never
    turn back off.

These tests pin the server rule: the **newest star/skip decision wins**, and
`id` (write order) breaks ties, because star → change your mind → un-star
inside one second is a normal sequence and `ts` cannot distinguish it.

Runs without pytest:

    cd backend && PYTHONPATH=. python tests/test_signal_state.py
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import types
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text                        # noqa: E402
from sqlalchemy.orm import sessionmaker                           # noqa: E402

import radar.db as db                                             # noqa: E402
from radar import clock, signals                                  # noqa: E402

# The signal code talks to MySQL through `db.mysql_session()`, which resolves
# `db.MysqlSession` at call time. Swapping that one global is enough to run
# the real queries (and the real inserts) against a throwaway SQLite file.
sqlite3.register_converter("DATETIME", lambda raw: datetime.fromisoformat(raw.decode()))
_DB = Path(tempfile.mkdtemp(prefix="radar-signals-")) / "signals.db"
_ENGINE = create_engine(
    f"sqlite:///{_DB}",
    connect_args={"detect_types": sqlite3.PARSE_DECLTYPES},
)
db.MysqlSession = sessionmaker(bind=_ENGINE, autocommit=False, autoflush=False)

# pymysql hands back a datetime for a DATETIME column; the sqlite3 driver
# cannot, because `MAX(ts) AS last_at` is an expression and sqlite3 has no
# decltype for it. Swap only the name `signals` itself uses, so the real
# `radar.clock` stays untouched for every other module.
_clock_iso = clock.iso
signals.clock = types.SimpleNamespace(
    now_naive=clock.now_naive,
    iso=lambda dt: _clock_iso(dt) if isinstance(dt, datetime) else str(dt),
)

with _ENGINE.begin() as _c:
    _c.execute(text("""
        CREATE TABLE IF NOT EXISTS user_signals (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id  INTEGER NOT NULL,
            event       VARCHAR(16) NOT NULL,
            value       DECIMAL(8,2) DEFAULT NULL,
            session     VARCHAR(64) DEFAULT NULL,
            ts          DATETIME NOT NULL
        )
    """))


def _reset() -> None:
    with _ENGINE.begin() as c:
        c.execute(text("DELETE FROM user_signals"))


def _ev(article_id: int, event: str, session: str = "dev-1", value=None) -> None:
    """Write one event through the real insert path."""
    signals.record_event(signals.EventIn(
        article_id=article_id, event=event, value=value, session=session))


def _ev_at(article_id: int, event: str, ts, session: str = "dev-1") -> None:
    """Write one event with an explicit timestamp (to force a tie)."""
    with _ENGINE.begin() as c:
        c.execute(text("""
            INSERT INTO user_signals (article_id, event, value, session, ts)
            VALUES (:aid, :ev, NULL, :sess, :ts)
        """), {"aid": article_id, "ev": event, "sess": session, "ts": ts})


def test_record_event_round_trips() -> None:
    _reset()
    _ev(7, "star", value=1)
    state = signals.session_article_state("dev-1")
    assert 7 in state, state
    assert state[7]["starred"] is True, state


def test_reopening_a_starred_article_reports_it_starred() -> None:
    """The exact user complaint: star, come back, ask again."""
    _reset()
    _ev(7, "star", value=1)
    assert signals.session_article_state("dev-1")[7]["starred"] is True
    # A second read must not change the answer (the old MAX rule also passed
    # here; the point is that the *new* rule still does).
    assert signals.session_article_state("dev-1")[7]["starred"] is True
    assert signals.session_starred_ids("dev-1") == [7]


def test_unstar_clears_the_flag() -> None:
    """取消收藏 writes `skip`; it has to actually clear the star."""
    _reset()
    _ev(7, "star", value=1)
    _ev(7, "skip")
    assert signals.session_article_state("dev-1")[7]["starred"] is False
    assert signals.session_starred_ids("dev-1") == []


def test_star_again_after_unstar() -> None:
    _reset()
    _ev(7, "star", value=1)
    _ev(7, "skip")
    _ev(7, "star", value=1)
    assert signals.session_article_state("dev-1")[7]["starred"] is True
    assert signals.session_starred_ids("dev-1") == [7]


def test_write_order_breaks_a_same_second_tie() -> None:
    """Both events share a timestamp — `id` must decide, not `ts`.

    The production column is DATETIME(3): star → change your mind → un-star
    inside one millisecond is a normal sequence, and an implementation that
    ordered by `ts` would keep the row starred.
    """
    _reset()
    ts = clock.now_naive().replace(microsecond=123000)
    _ev_at(7, "star", ts)
    _ev_at(7, "skip", ts)
    with _ENGINE.begin() as c:
        pairs = c.execute(text(
            "SELECT event, ts FROM user_signals WHERE article_id=7 ORDER BY id"
        )).fetchall()
    assert len({str(r[1]) for r in pairs}) == 1, f"expected one shared ts: {pairs}"
    assert signals.session_article_state("dev-1")[7]["starred"] is False
    assert signals.session_starred_ids("dev-1") == []


def test_sessions_are_isolated() -> None:
    """Stars are per-device: another browser must not see or clear mine."""
    _reset()
    _ev(7, "star", session="dev-1", value=1)
    assert signals.session_article_state("dev-2") == {}
    assert signals.session_starred_ids("dev-2") == []
    _ev(7, "skip", session="dev-2")
    assert signals.session_article_state("dev-1")[7]["starred"] is True


def test_only_starred_ids_are_returned() -> None:
    _reset()
    for aid in (1, 2, 3):
        _ev(aid, "star", value=1)
    _ev(2, "skip")
    _ev(4, "view")
    assert signals.session_starred_ids("dev-1") == [1, 3]
    assert sorted(signals.session_article_state("dev-1")) == [1, 2, 3, 4]


def test_viewed_and_dwell_are_untouched_by_the_star_rule() -> None:
    _reset()
    _ev(7, "view")
    _ev(7, "dwell", value=42)
    _ev(7, "star", value=1)
    _ev(7, "skip")
    st = signals.session_article_state("dev-1")[7]
    assert st["viewed"] is True, st
    assert st["dwell_s"] == 42, st
    assert st["starred"] is False, st
    assert st["last_at"], st


def test_empty_session_never_touches_the_db() -> None:
    calls = {"n": 0}
    real = signals.mysql_session

    def _boom():
        calls["n"] += 1
        raise AssertionError("empty session must not query")

    signals.mysql_session = _boom
    try:
        assert signals.session_article_state("") == {}
        assert signals.session_article_state(None) == {}
        assert signals.session_starred_ids(None) == []
        assert signals.session_starred_ids("   ") == []
    finally:
        signals.mysql_session = real
    assert calls["n"] == 0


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
