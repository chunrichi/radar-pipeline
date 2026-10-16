"""SAP Community RSS fetcher.

Two feeds:
  - Technology: https://community.sap.com/khhcw49343/rss/Category?category.id=technology
  - Blog:       https://community.sap.com/khhcw49343/rss/Community?interaction.style=blog

Both feed URLs use `&count=100` to widen the RSS window. Default is 20, and
the endpoint ignores `page=` / `start=` / `offset=` / `pageSize=` /
`pageIndex=` etc. — only `count` is honored, with a hard cap at 100.
That cap is the only reason we ever miss an article: once a post is older
than the 100-item window, the RSS endpoint will not return it. The SAP
Community board endpoints do not expose pagination, so the only options
are (a) keep `count=100` and accept that posts older than the window are
unreachable via RSS, or (b) maintain a manual list of important URLs that
fell out of the window. See `_window_saturated()` — (b) is now at least
*reported* instead of being discovered by noticing a missing article.

`count` is additive: requesting more than before never drops already-seen
items (verified — set diff vs. `count=20` baseline is pure new ids), so
the wider window is safe to turn on permanently. `FEED_COUNT` and the caller's
`limit_per_feed` must agree for that to buy anything: slicing the 100-item
window down to 30 discarded the extra reach, which is why the default limit
(and `fetch_sources.py --limit`) is 100.

Requests are paced through `enrich._PACER` and the whole run holds
`enrich.network_guard()`, so a second fetcher/enrich process skips instead of
doubling the request rate at a host that answers 403 to bursts. `ETag` /
`Last-Modified` are remembered in `data/feed_state.json`: an unchanged feed
answers 304 and costs no body download at all.

Dedupe: by link, against existing rows in `articles` (last 30 days).
"""
from __future__ import annotations

import sys
import urllib.error
import urllib.request

import feedparser
from datetime import datetime, timedelta, timezone
from typing import Iterator

from ..db import mysql_session
from .. import clock, fetchstate
from ..enrich import EnrichBusy, _PACER, network_guard, USER_AGENT
from .upsert import upsert_article


FEED_TIMEOUT_S = 30
MAX_FEED_BYTES = 8 * 1024 * 1024
# The RSS endpoint hard-caps `count` at 100. Bumping it past 100 has no
# effect; lowering it to 20 (the default) shrinks the window and makes
# "important post aged out of the window" failures recur.
FEED_COUNT = 100


def _feed_url(path: str) -> str:
    """Build an SAP Community RSS URL with the widened window.

    Centralised so the cap is set in one place — bumping it later (if SAP
    ever raises the cap) is a one-line change.
    """
    sep = "&" if "?" in path else "?"
    return f"{path}{sep}count={FEED_COUNT}"


FEEDS: list[tuple[str, str]] = [
    ("Technology", _feed_url("https://community.sap.com/khhcw49343/rss/Category?category.id=technology")),
    ("Blog",       _feed_url("https://community.sap.com/khhcw49343/rss/Community?interaction.style=blog")),
]


def parse_pub(entry) -> datetime | None:
    """RSS date → naive Beijing wall clock.

    feedparser normalises `*_parsed` to a UTC struct_time, so the tuple is UTC;
    the DB column holds Beijing time (see radar/clock.py).
    """
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        v = entry.get(key)
        if v:
            try:
                utc = datetime(*v[:6], tzinfo=timezone.utc)
                return clock.as_local(utc).replace(tzinfo=None)
            except Exception:
                continue
    return None


def _load_feed(url: str) -> tuple[object | None, bool]:
    """Fetch a feed with a real timeout + conditional GET.

    `feedparser.parse(url)` performs its own `opener.open(request)` with no
    timeout and no size cap: one unresponsive host blocks the caller (a
    scheduler thread or the hourly timer) indefinitely, and an error page is
    silently reported as "fetched 0 articles".

    Returns (feed, not_modified); a 304 is the only "unchanged" case. Measured
    2026-10-12: community.sap.com sends neither `ETag` nor `Last-Modified`, and
    its body is not stable either (every response embeds a fresh feed-level
    `<pubDate>`), so a content hash could never match — the conditional GET is
    kept because it is free and correct, but this endpoint will always be
    re-read. The 100-item window above is therefore the real reach limit.
    """
    validators = fetchstate.feed_validators(url)
    headers = {"User-Agent": USER_AGENT}
    if validators.get("etag"):
        headers["If-None-Match"] = validators["etag"]
    if validators.get("last_modified"):
        headers["If-Modified-Since"] = validators["last_modified"]
    req = urllib.request.Request(url, headers=headers)
    _PACER.wait(url)
    try:
        with urllib.request.urlopen(req, timeout=FEED_TIMEOUT_S) as resp:
            raw = resp.read(MAX_FEED_BYTES)
            fetchstate.set_feed_validators(
                url, resp.headers.get("ETag"), resp.headers.get("Last-Modified"))
            return feedparser.parse(raw), False
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, True
        raise


def _window_saturated(cap_reached: bool, oldest_in_window: datetime | None,
                      since: datetime | None) -> bool:
    """Is the endpoint's own 100-item cap hiding posts we should have seen?

    True when the feed returned its full window *and* even the oldest item in
    that window is newer than the lookback floor — anything between the floor
    and the window edge is unreachable via RSS. This is the "posts aged out of
    the window" failure that used to be noticed only by missing an article.
    """
    if not cap_reached or oldest_in_window is None or since is None:
        return False
    return oldest_in_window > since


def iter_articles(limit_per_feed: int = FEED_COUNT,
                  since: datetime | None = None,
                  window: dict | None = None) -> Iterator[dict]:
    """Yield candidate articles across both feeds.

    `window` (optional, mutable) collects per-feed diagnostics for the caller's
    stats: entries seen, whether the endpoint cap was reached, the oldest
    timestamp in the window, and whether that means posts are unreachable.
    """
    if window is not None:
        window.setdefault("feeds", [])
    for src, url in FEEDS:
        info: dict = {"feed": src, "url": url, "entries": 0, "used": 0,
                      "not_modified": False, "cap_reached": False,
                      "oldest_pub": None, "saturated": False}
        try:
            d, not_modified = _load_feed(url)
        except Exception as e:
            info["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            print(f"[sap_rss] feed failed: {url}: {e}", file=sys.stderr)
            if window is not None:
                window["feeds"].append(info)
            continue
        if not_modified:
            info["not_modified"] = True
            if window is not None:
                window.setdefault("not_modified", 0)
                window["not_modified"] += 1
                window["feeds"].append(info)
            continue
        if getattr(d, "bozo", 0) and not d.entries:
            print(f"[sap_rss] feed unparsable (bozo={d.bozo}): {url}",
                  file=sys.stderr)
            info["error"] = "unparsable"
            if window is not None:
                window["feeds"].append(info)
            continue
        entries = d.entries
        info["entries"] = len(entries)
        info["cap_reached"] = len(entries) >= FEED_COUNT
        used = entries[:max(1, int(limit_per_feed))]
        info["used"] = len(used)
        oldest: datetime | None = None
        for e in used:
            link = (e.get("link") or "").strip()
            title = (e.get("title") or "").strip()
            if not link or not title:
                continue
            pub = parse_pub(e)
            if pub and (oldest is None or pub < oldest):
                oldest = pub
            yield {
                "source": "SAP-RSS",
                "sub_source": src,
                "title": title[:512],
                "link": link[:1024],
                "link_text": title[:512],
                "summary": (e.get("summary") or "")[:4000],
                "tags": ",".join(t.get("term", "") for t in e.get("tags", []))[:512],
                "pub_date": pub,
            }
        info["oldest_pub"] = clock.iso(oldest)
        info["saturated"] = _window_saturated(info["cap_reached"], oldest, since)
        if info["saturated"]:
            print(f"[sap_rss] window saturated on {src}: the {FEED_COUNT}-item cap "
                  f"does not reach back to {clock.iso(since)} (oldest seen "
                  f"{info['oldest_pub']}) — older posts are unreachable via RSS",
                  file=sys.stderr)
        if window is not None:
            window["feeds"].append(info)
            if info["saturated"]:
                window.setdefault("saturated", []).append(src)


def fetch_and_upsert(days_lookback: int = 30,
                     limit_per_feed: int = FEED_COUNT) -> dict:
    """Fetch RSS, upsert to MySQL articles. Returns stats.

    Network work happens first (under the shared outbound lock), then the rows
    are written in one short session — the old code held a MySQL transaction
    open for the whole network walk.
    """
    since = clock.now_naive() - timedelta(days=days_lookback)
    window: dict = {}
    try:
        # One outbound fetcher at a time across processes.
        with network_guard():
            arts = list(iter_articles(limit_per_feed=limit_per_feed, since=since,
                                      window=window))
    except EnrichBusy as e:
        print(f"[sap_rss] skipped: {e}", file=sys.stderr)
        return {"fetched": 0, "inserted": 0, "updated": 0, "skipped_old": 0,
                "not_modified": window.get("not_modified", 0),
                "window_saturated": window.get("saturated", []),
                "skipped": "busy (another fetch/enrich run holds the lock)"}

    fetched = 0
    inserted = 0
    updated = 0
    skipped_old = 0
    with mysql_session() as s:
        for art in arts:
            fetched += 1
            if art["pub_date"] and art["pub_date"] < since:
                skipped_old += 1
                continue
            if upsert_article(s, art):
                inserted += 1
            else:
                updated += 1

    return {
        "fetched": fetched,
        "inserted": inserted,
        "updated": updated,
        "skipped_old": skipped_old,
        "not_modified": window.get("not_modified", 0),
        "window_saturated": window.get("saturated", []),
        "feeds": window.get("feeds", []),
    }
