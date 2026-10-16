"""dev.to fetcher — the Vibe-Coding source.

The old Vibe-Coding rows (1,549 of them) were imported by a Hermes-era script
that browsed dev.to tag pages; this repo had no fetcher for the source at all,
so the corpus stopped growing on its own. This is the replacement, built on
dev.to's **public API** (no key):

    GET https://dev.to/api/articles?tag=<tag>&per_page=<n>   → list (no body)
    GET https://dev.to/api/articles/<user>/<slug>            → one, with body_markdown

Four deliberate choices:

* discovery only writes the article row (title/url/date/description/tags) — the
  same shape as `sap_rss.py`, so both sources look alike in the table;
* for the handful of *newly inserted* rows we also grab the author's
  `body_markdown` in the same pass. That is a few extra requests per run, not
  per article in the corpus, and it means a freshly discovered post can be
  classified on its real text instead of a 103-character teaser;
* the tag list is scanned **round-robin** (`DEVTO_TAGS_PER_RUN`, cursor in
  `data/feed_state.json`) instead of re-walking all ten pages every hour. A
  measured run fetched 264 items and inserted 0–2, i.e. ~99% of the requests
  were spent confirming "already seen". Each tag keeps the newest
  `published_at` we have seen; if a page is full and even its oldest item is
  newer than that cursor, the window overflowed and the next visit requests a
  doubled page for that tag (self-healing, no ordering assumption);
* every outbound request goes through `enrich._PACER`, and the whole run holds
  `enrich.network_guard()` so a second fetcher/enrich process skips instead of
  doubling the per-host rate.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import timedelta
from typing import Iterator
from urllib import error, request

from sqlalchemy import text

from .. import clock, fetchstate
from ..config import settings
from ..db import mysql_session
from ..enrich import (EnrichBusy, _PACER, _devto_api_scrape, network_guard,
                      USER_AGENT)
from ..schema import capabilities
from .upsert import upsert_row

SOURCE = "Vibe-Coding"
API_LIST = "https://dev.to/api/articles"

# Tags that cover the corpus' subject matter (AI coding, agents, assistants).
# dev.to tags are lowercase alphanumeric, no hyphens ("ai-programming" is empty).
DEFAULT_TAGS: tuple[str, ...] = (
    "vibecoding", "aicoding", "aiagents", "agentic", "claudecode",
    "cursor", "llm", "openai", "promptengineering", "copilot",
)


def configured_tags() -> list[str]:
    raw = settings.devto_tags
    tags = [t.strip().lower() for t in raw.split(",") if t.strip()]
    return tags or list(DEFAULT_TAGS)


def _api_get(url: str) -> object:
    _PACER.wait(url)
    req = request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    })
    with request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8", "ignore"))


def normalize_link(url: str) -> str:
    """dev.to URLs without query/fragment/trailing slash — matches the corpus."""
    return re.sub(r"[?#].*$", "", (url or "").strip()).rstrip("/")


def _page_overflowed(prev_newest: str | None, oldest_in_page: str | None,
                     page_full: bool) -> bool:
    """Did this tag publish more than one page since our last visit?

    A full page whose *oldest* item is still newer than the cursor we stored
    means something between the cursor and the page edge was never seen.
    """
    if not page_full or not prev_newest or not oldest_in_page:
        return False
    prev = clock.parse(prev_newest)
    oldest = clock.parse(oldest_in_page)
    if prev is None or oldest is None:
        return False
    return oldest > prev


def iter_articles(limit_per_tag: int = 30,
                  tags: list[str] | None = None,
                  per_page: int | None = None,
                  diag: list | None = None) -> Iterator[dict]:
    """Yield candidate articles across `tags`, deduped by link.

    `diag` (optional, mutable) collects one entry per visited tag: how many
    items came back, the page size used, the newest/oldest `published_at` in
    the page, and whether the page was full. `fetch_and_upsert` turns that into
    the persisted cursor + overflow signal.
    """
    seen: set[str] = set()
    base_page = int(per_page or max(1, int(settings.devto_per_page)))
    for tag in (tags or configured_tags()):
        page = fetchstate.devto_per_page(tag, base_page)
        url = f"{API_LIST}?tag={tag}&per_page={page}"
        info: dict = {"tag": tag, "page": page, "items": 0, "yielded": 0,
                      "newest": None, "oldest": None, "full": False}
        try:
            items = _api_get(url)
        except error.HTTPError as e:
            if e.code == 429:
                _PACER.penalise(url, retry_after=e.headers.get("Retry-After"))
            print(f"[devto] tag={tag} HTTP {e.code}")
            info["error"] = f"HTTP {e.code}"
            if diag is not None:
                diag.append(info)
            continue
        except Exception as e:
            print(f"[devto] tag={tag} {type(e).__name__}: {str(e)[:80]}")
            info["error"] = f"{type(e).__name__}: {str(e)[:80]}"
            if diag is not None:
                diag.append(info)
            continue
        if not isinstance(items, list):
            if diag is not None:
                diag.append(info)
            continue
        info["items"] = len(items)
        info["full"] = len(items) >= page
        newest = oldest = None
        for a in items:
            link = normalize_link(a.get("url") or "")
            title = (a.get("title") or "").strip()
            published = clock.parse(a.get("published_at"))
            if published is not None:
                if newest is None or published > newest:
                    newest = published
                if oldest is None or published < oldest:
                    oldest = published
            if not link or not title or link in seen:
                continue
            seen.add(link)
            info["yielded"] += 1
            yield {
                "source": SOURCE,
                "sub_source": f"dev.to/{tag}",
                "title": title[:512],
                "link": link[:1024],
                "link_text": title[:512],
                "summary": (a.get("description") or "")[:4000],
                "tags": ",".join(a.get("tag_list") or [])[:512],
                "pub_date": clock.as_local_naive(published) if published else None,
            }
        info["newest"] = clock.iso(newest)
        info["oldest"] = clock.iso(oldest)
        if diag is not None:
            diag.append(info)


def _store_body(article_id: int, row: dict) -> bool:
    """Fetch the author's markdown for one newly inserted row."""
    cols = capabilities()
    out = _devto_api_scrape(row["link"])
    if not out or out.get("status") != "ok":
        return False
    md = out.get("markdown") or ""
    if not md:
        return False
    sets = ["content=:c", "fetch_status=200"]
    params: dict = {"c": md, "id": article_id}
    if "content_status" in cols:
        sets.append("content_status=:st"); params["st"] = "ok"
    if "content_source" in cols:
        sets.append("content_source=:src"); params["src"] = "devto-api"
    if "content_fetched_at" in cols:
        sets.append("content_fetched_at=:now"); params["now"] = clock.now_naive()
    if "markdown_len" in cols:
        sets.append("markdown_len=:ml"); params["ml"] = len(md)
    if "content_lines" in cols:
        sets.append("content_lines=:cl")
        params["cl"] = len([ln for ln in md.splitlines() if ln.strip()])
    with mysql_session() as s:
        s.execute(text(f"UPDATE articles SET {', '.join(sets)} WHERE id=:id"), params)
    return True


def fetch_and_upsert(days_lookback: int = 30, limit_per_feed: int = 30,
                     with_body: bool = True, max_bodies: int = 25) -> dict:
    """Fetch dev.to tags, upsert into `articles`. Returns stats.

    Same signature as `sap_rss.fetch_and_upsert` so `REGISTRY` and the scheduler
    treat every source identically, plus two dev.to-only knobs:

    * ``with_body``  — also pull the author's markdown for newly inserted rows;
    * ``max_bodies`` — cap on those per run. A first run can find ~190 new posts;
      at the pacer's 4s per-host gap that is 15 minutes of requests, which is
      fine once but not hourly. The remainder is picked up by the enrich timer,
      which targets rows without a body anyway.
    """
    since = clock.now_naive() - timedelta(days=days_lookback)
    fetched = inserted = updated = skipped_old = bodies = bodies_skipped = 0
    all_tags = configured_tags()
    visit = fetchstate.pick_devto_tags(all_tags, settings.devto_tags_per_run)
    diag: list[dict] = []

    try:
        with network_guard():
            for art in iter_articles(limit_per_tag=limit_per_feed, tags=visit,
                                     diag=diag):
                fetched += 1
                if art["pub_date"] and art["pub_date"] < since:
                    skipped_old += 1
                    continue
                with mysql_session() as s:
                    # Atomic upsert (uk_source_link): a concurrent fetcher can no
                    # longer make this INSERT raise IntegrityError and abort the
                    # rest of the run.
                    inserted_here, article_id = upsert_row(s, art)
                if not inserted_here:
                    updated += 1
                    continue
                inserted += 1
                # Only for new rows — a handful per run — so a fresh post is
                # classifiable on its real text instead of the teaser.
                if article_id and with_body and bodies < max(0, max_bodies):
                    try:
                        bodies += 1 if _store_body(article_id, art) else 0
                    except Exception as e:
                        print(f"[devto] body fetch failed for {art['link']}: {str(e)[:80]}")
                elif article_id and with_body:
                    bodies_skipped += 1
    except EnrichBusy as e:
        print(f"[devto] skipped: {e}", file=sys.stderr)
        return {"fetched": fetched, "inserted": inserted, "updated": updated,
                "skipped_old": skipped_old, "bodies": bodies,
                "bodies_deferred": bodies_skipped, "tags": all_tags,
                "tags_scanned": visit,
                "skipped": "busy (another fetch/enrich run holds the lock)"}

    # Persist the rotation cursor: newest published_at per tag + overflow flag.
    saturated: list[str] = []
    for info in diag:
        tag = info.get("tag")
        if not tag:
            continue
        overflow = _page_overflowed(fetchstate.devto_tag_state(tag).get("newest"),
                                    info.get("oldest"), bool(info.get("full")))
        fetchstate.note_devto_tag(tag, newest=info.get("newest"),
                                  overflow=overflow, per_page=info.get("page"))
        if overflow:
            saturated.append(tag)
            print(f"[devto] tag={tag} window overflowed (page of {info.get('page')} "
                  f"is entirely newer than the last visit) — next visit widens it",
                  file=sys.stderr)

    return {
        "fetched": fetched,
        "inserted": inserted,
        "updated": updated,
        "skipped_old": skipped_old,
        "bodies": bodies,
        "bodies_deferred": bodies_skipped,
        "tags": all_tags,
        "tags_scanned": visit,
        "window_saturated": saturated,
    }
