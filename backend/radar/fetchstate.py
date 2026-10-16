"""Shared on-disk state for the fetchers: HTTP validators + rotation cursors.

Two wasteful patterns lived in the fetchers and both are cheap to fix with a
small persisted state file (same directory as `enrich.lock`, written
atomically):

  * the SAP Community RSS endpoint was re-downloaded (up to 8 MB) every hour
    even when nothing changed. RSS answers `ETag` / `Last-Modified`, so the
    next request can carry `If-None-Match` / `If-Modified-Since` and get a
    body-less 304;
  * the dev.to fetcher walked all ten tags every run; the observed run was
    ~264 items of which 0–2 were new. The tag list is now scanned round-robin
    (`tag_cursor`) and each tag remembers the newest `published_at` it has
    seen, so a widened page can be requested only for the tags that actually
    overflowed their window.

State is best-effort: an unreadable file degrades to "no validators, no
cursor", never to an exception. Shape:

    {
      "feeds": {"<url>": {"etag": "...", "last_modified": "..."}},
      "devto": {"tag_cursor": 4, "tags": {"vibecoding": {"newest": "...",
                                                         "per_page": 100}}}
    }
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

from .config import settings

STATE_PATH: Path = settings.sqlite_path.parent / "feed_state.json"
_lock = threading.Lock()
_DEVTO_PER_PAGE_MAX = 1000


def _empty() -> dict:
    return {"feeds": {}, "devto": {"tag_cursor": 0, "tags": {}}}


def load() -> dict:
    """Read the state file, tolerating a missing / corrupt one."""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return _empty()
    if not isinstance(data, dict):
        return _empty()
    data.setdefault("feeds", {})
    data.setdefault("devto", {})
    data["devto"].setdefault("tag_cursor", 0)
    data["devto"].setdefault("tags", {})
    return data


def save(state: dict) -> None:
    with _lock:
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            tmp = STATE_PATH.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(STATE_PATH)
        except Exception:
            pass


# ----- RSS / HTTP validators -----

def feed_validators(url: str) -> dict:
    entry = load()["feeds"].get(url)
    return entry if isinstance(entry, dict) else {}


def set_feed_validators(url: str, etag: str | None = None,
                        last_modified: str | None = None) -> None:
    """Remember the validators the server just sent (no-op when it sent none).

    Measured 2026-10-12: community.sap.com sends neither header, so nothing is
    stored for our only RSS feed and every run re-reads it. The state file still
    earns its keep for the dev.to cursors below.
    """
    if not etag and not last_modified:
        return
    with _lock:
        state = load()
        entry = state["feeds"].get(url) or {}
        if etag:
            entry["etag"] = etag
        if last_modified:
            entry["last_modified"] = last_modified
        state["feeds"][url] = entry
    save(state)


# ----- dev.to tag rotation -----

def pick_devto_tags(all_tags: list[str], per_run: int) -> list[str]:
    """Round-robin `per_run` tags out of `all_tags`, advancing the cursor.

    A missing / non-positive / oversized `per_run` means "all tags" and leaves
    the cursor where it is (the pre-rotation behaviour).
    """
    tags = [t for t in all_tags if t]
    if not tags:
        return []
    n = int(per_run or 0)
    if n <= 0 or n >= len(tags):
        return tags
    with _lock:
        state = load()
        cursor = int(state["devto"].get("tag_cursor") or 0) % len(tags)
        picked = [tags[(cursor + i) % len(tags)] for i in range(n)]
        state["devto"]["tag_cursor"] = (cursor + n) % len(tags)
    save(state)
    return picked


def devto_tag_state(tag: str) -> dict:
    entry = load()["devto"]["tags"].get(tag)
    return entry if isinstance(entry, dict) else {}


def note_devto_tag(tag: str, *, newest: str | None = None,
                   overflow: bool = False, per_page: int | None = None) -> None:
    """Record this tag's newest `published_at` and whether its window overflowed.

    `overflow=True` (the page was full and even its oldest item is newer than
    the cursor) doubles the page size for that tag next time via
    `devto_per_page()`, so a busy tag heals itself instead of silently losing
    posts between two visits.
    """
    with _lock:
        state = load()
        entry = state["devto"]["tags"].get(tag) or {}
        if newest:
            entry["newest"] = newest
        if overflow and per_page:
            entry["per_page"] = min(_DEVTO_PER_PAGE_MAX, max(1, int(per_page)) * 2)
        elif overflow:
            entry["per_page"] = min(_DEVTO_PER_PAGE_MAX,
                                    max(1, int(entry.get("per_page") or 50)) * 2)
        elif not overflow:
            entry.pop("per_page", None)
        state["devto"]["tags"][tag] = entry
    save(state)


def devto_per_page(tag: str, default: int) -> int:
    """Page size for this tag: the default, widened while it keeps overflowing."""
    entry = devto_tag_state(tag)
    try:
        boosted = int(entry.get("per_page") or 0)
    except (TypeError, ValueError):
        boosted = 0
    return min(_DEVTO_PER_PAGE_MAX, max(int(default), boosted)) if boosted else int(default)
