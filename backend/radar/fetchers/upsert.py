"""Shared insert-or-ignore for the article rows the fetchers discover.

Both fetchers used to do "SELECT id FROM articles WHERE source=? AND link=?",
then INSERT when the row was absent. That is a check-then-act race between two
processes that legitimately run at the same time (`/api/fetch`, another fetcher
invocation, the hourly `fetch_sources.py`), and `articles` already carries
`uk_source_link(source, link)` — so losing the race raised IntegrityError and
aborted the rest of that source's run. One statement removes the race.

Why `INSERT IGNORE` and not `ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)`
(measured on the production server, 2026-10-12):

    ON DUPLICATE KEY UPDATE id=LAST_INSERT_ID(id)
        insert    -> rowcount 1
        duplicate -> rowcount 1     <-- indistinguishable

SQLAlchemy's MySQL dialect connects with CLIENT_FOUND_ROWS, so the affected-row
count reports *matched* rows: a duplicate that changes nothing still counts as 1.
With `INSERT IGNORE` the duplicate is skipped outright and the count is honest:

    INSERT IGNORE
        insert    -> rowcount 1, lastrowid = new id
        duplicate -> rowcount 0, lastrowid = 0

The fetchers only ever insert on first sight (`updated_at` and any captured body
are deliberately left alone), so "ignore the duplicate" is exactly the intended
semantics — and unlike a caught IntegrityError it does not poison the caller's
transaction (sap_rss writes a whole feed in one session).

`fetch_status` is part of the column list on purpose: NULL means "no body
captured yet" (see radar/schema.py — this column used to carry two meanings and
silently hid rows from the classifier).
"""
from __future__ import annotations

from sqlalchemy import text

INSERT_SQL = text("""
    INSERT IGNORE INTO articles
        (source, title, link, link_text, pub_date, summary, tags, fetch_status)
    VALUES (:source, :title, :link, :link_text, :pub_date, :summary, :tags, NULL)
""")


def upsert_row(session, art: dict) -> tuple[bool, int]:
    """Insert-or-ignore one discovered article.

    Returns (inserted, article_id). `article_id` is only meaningful when
    `inserted` is True (a skipped duplicate reports 0).
    """
    res = session.execute(INSERT_SQL, art)
    try:
        inserted = int(res.rowcount or 0) == 1
    except (TypeError, ValueError):
        inserted = False
    try:
        article_id = int(res.lastrowid or 0)
    except (TypeError, ValueError):
        article_id = 0
    return inserted, article_id


def upsert_article(session, art: dict) -> bool:
    """True when a new row appeared."""
    return upsert_row(session, art)[0]
