"""Unit tests for the fetcher policies: rotation, overflow, saturation, upsert.

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_fetch_logic.py

What is locked down (all four were real defects or wasteful behaviours):

  * the dev.to tag list was walked in full every hour — a measured run fetched
    264 items and inserted 0–2, i.e. ~99% of the requests confirmed "already
    seen"; now it rotates through `DEVTO_TAGS_PER_RUN` tags and remembers each
    tag's newest `published_at`, widening the page only when a page overflows;
  * the SAP RSS window is capped at 100 items by the endpoint and the old
    `--limit 30` threw that reach away — `_window_saturated()` now says when the
    cap is hiding posts instead of letting it be discovered by a missing
    article;
  * the fetchers did `SELECT` then `INSERT`, so two concurrent runs could raise
    IntegrityError on `uk_source_link` and abort the rest of the source's run —
    both now use one atomic upsert;
  * the fetchers bypassed the cross-process fetch lock entirely, so the
    documented per-host pacing was really "processes × pacer".

No network and no MySQL: `fetchstate` is pointed at a temp file and the lock
test holds the lock in-process.
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-fetch-test.db")

from radar import fetchstate  # noqa: E402
from radar.fetchers import devto, sap_rss  # noqa: E402
from radar.fetchers.upsert import INSERT_SQL  # noqa: E402


def _isolated_state() -> None:
    fd, path = tempfile.mkstemp(prefix="radar-feedstate-", suffix=".json")
    os.close(fd)
    os.unlink(path)
    fetchstate.STATE_PATH = Path(path)


def test_upsert_is_a_single_atomic_statement() -> None:
    sql = str(INSERT_SQL)
    # One statement instead of SELECT-then-INSERT: no race on uk_source_link.
    assert sql.count("INSERT") == 1
    assert "INSERT IGNORE" in sql
    # ON DUPLICATE KEY UPDATE reports rowcount 1 for a no-op duplicate too
    # (SQLAlchemy connects with CLIENT_FOUND_ROWS), which would make every
    # re-seen article look new — measured on the server, see fetchers/upsert.py.
    assert "ON DUPLICATE KEY UPDATE" not in sql
    # The body-fetch marker must be written explicitly: NULL means "no body yet".
    assert "fetch_status" in sql


def test_tag_rotation_wraps_and_advances_cursor() -> None:
    _isolated_state()
    tags = ["a", "b", "c", "d"]
    assert fetchstate.pick_devto_tags(tags, 2) == ["a", "b"]
    assert fetchstate.pick_devto_tags(tags, 2) == ["c", "d"]
    assert fetchstate.pick_devto_tags(tags, 2) == ["a", "b"]
    # 0 / oversized means "every tag, every run" and must not move the cursor.
    assert fetchstate.pick_devto_tags(tags, 0) == tags
    assert fetchstate.pick_devto_tags(tags, 9) == tags
    # Cursor is still where the first two calls left it (2) → c, d.
    assert fetchstate.pick_devto_tags(tags, 2) == ["c", "d"]


def test_overflow_widens_the_page_then_heals() -> None:
    _isolated_state()
    assert fetchstate.devto_per_page("vibecoding", 50) == 50
    fetchstate.note_devto_tag("vibecoding", newest="2026-10-12T10:00:00+08:00",
                              overflow=True, per_page=50)
    assert fetchstate.devto_per_page("vibecoding", 50) == 100
    fetchstate.note_devto_tag("vibecoding", newest="2026-10-12T12:00:00+08:00",
                              overflow=False)
    assert fetchstate.devto_per_page("vibecoding", 50) == 50


def test_page_overflow_detection() -> None:
    prev = "2026-10-12T10:00:00+08:00"
    # Full page, oldest item still newer than the last visit → something between
    # the cursor and the page edge was never seen.
    assert devto._page_overflowed(prev, "2026-10-12T11:00:00+08:00", True) is True
    # Page reaches back past the cursor → nothing missed.
    assert devto._page_overflowed(prev, "2026-10-12T09:00:00+08:00", True) is False
    # Not a full page → the endpoint simply has nothing older.
    assert devto._page_overflowed(prev, "2026-10-12T11:00:00+08:00", False) is False
    # First visit: no cursor to compare against.
    assert devto._page_overflowed(None, "2026-10-12T11:00:00+08:00", True) is False


def test_devto_link_normalisation() -> None:
    assert devto.normalize_link("https://dev.to/u/p?utm=x#frag") == "https://dev.to/u/p"
    assert devto.normalize_link("https://dev.to/u/p/") == "https://dev.to/u/p"


def test_rss_window_saturation() -> None:
    since = datetime(2026, 9, 12, 0, 0, 0)
    inside = datetime(2026, 10, 1, 0, 0, 0)     # newer than the floor
    outside = datetime(2026, 8, 1, 0, 0, 0)     # older than the floor
    # Cap reached and the window still starts after the floor → posts between
    # the floor and the window edge are unreachable.
    assert sap_rss._window_saturated(True, inside, since) is True
    # Cap reached but the window reaches past the floor → nothing is hidden.
    assert sap_rss._window_saturated(True, outside, since) is False
    # Not capped (we sliced it ourselves): a different problem, not this one.
    assert sap_rss._window_saturated(False, inside, since) is False
    assert sap_rss._window_saturated(True, None, since) is False
    assert sap_rss._window_saturated(True, inside, None) is False


def test_rss_url_uses_the_endpoint_cap() -> None:
    assert sap_rss.FEED_COUNT == 100
    url = sap_rss._feed_url("https://community.sap.com/x?category.id=technology")
    assert url.endswith("&count=100")
    url = sap_rss._feed_url("https://community.sap.com/x")
    assert url.endswith("?count=100")


def test_fetchers_skip_while_another_process_holds_the_lock() -> None:
    """With the outbound lock held, a fetch must exit without any request."""
    from radar import enrich

    with enrich._enrich_lock():
        stats = sap_rss.fetch_and_upsert()
    assert stats["skipped"].startswith("busy"), stats
    assert stats["fetched"] == 0 and stats["inserted"] == 0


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
