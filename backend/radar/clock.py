"""One clock for the whole pipeline: Asia/Shanghai (UTC+8, 北京时间).

Why this module exists
----------------------
The pipeline used two different wall clocks in the same database:

  * MySQL's own defaults (``created_at`` / ``updated_at``) are evaluated in the
    server session time zone — Asia/Shanghai on this RDS instance;
  * Python wrote ``datetime.utcnow()`` into ``user_signals.ts``,
    ``articles.deleted_at``, ``articles.content_fetched_at``,
    ``article_embeddings.computed_at``, every SQLite task/attempt row and
    ``pub_date`` (feedparser parses RSS dates as UTC).

So `articles.updated_at` and `tasks.started_at` were eight hours apart for the
same event, and the UI — which printed the raw naive values — showed task times
8h behind article times. Everything now goes through this module, and
``scripts/migrate_v5_timezone.py`` shifted the legacy UTC values to match.

Conventions
-----------
* ``now_naive()``    naive Beijing wall clock — what we write into naive
                     DATETIME columns (matches MySQL's own CURRENT_TIMESTAMP).
* ``now()``          timezone-aware Beijing datetime.
* ``iso(dt)``        ISO 8601 with an explicit ``+08:00`` offset, so a client in
                     any browser time zone renders the correct instant.
* ``parse(s)``       tolerant reader: understands offset-aware strings, legacy
                     ``Z`` suffixes, and bare naive values (assumed Beijing).
* ``parse_legacy_utc(s)``  for state files written before this module existed,
                     where a naive value really was UTC.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import settings

UTC = timezone.utc


def tz():
    """The pipeline time zone (Asia/Shanghai unless APP_TZ says otherwise)."""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.timezone)
    except Exception:  # no tzdata / bad name → fixed UTC+8
        return timezone(timedelta(hours=8))


def now() -> datetime:
    """Timezone-aware 'now' in the pipeline time zone."""
    return datetime.now(tz())


def now_naive() -> datetime:
    """Naive Beijing wall clock — the value stored in naive DATETIME columns."""
    return now().replace(tzinfo=None)


def as_local(dt: datetime | None) -> datetime | None:
    """Attach the pipeline zone to a naive value / convert an aware one."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz())
    return dt.astimezone(tz())


def as_local_naive(dt: datetime | None) -> datetime | None:
    out = as_local(dt)
    return out.replace(tzinfo=None) if out is not None else None


def from_utc_naive(dt: datetime | None) -> datetime | None:
    """Legacy naive-UTC value → aware Beijing (used by the v5 data migration)."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(tz())
    return dt.replace(tzinfo=UTC).astimezone(tz())


def iso(dt: datetime | None) -> str | None:
    """ISO 8601 with offset, e.g. ``2026-10-10T22:49:00+08:00``.

    Naive input is assumed to already be Beijing wall clock.
    """
    if dt is None:
        return None
    return as_local(dt).isoformat(timespec="seconds")


def iso_ms(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return as_local(dt).isoformat(timespec="milliseconds")


def parse(value: str | None) -> datetime | None:
    """Tolerant ISO parser. Naive strings are read as Beijing wall clock."""
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    return as_local(dt)


def parse_legacy_utc(value: str | None) -> datetime | None:
    """For state files written before this module: a naive value was UTC."""
    if not value:
        return None
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz())


def day(dt: datetime | None) -> str | None:
    """``2026-10-10`` in Beijing time."""
    out = as_local(dt)
    return out.strftime("%Y-%m-%d") if out else None


def to_jsonable(obj):
    """Recursively turn datetimes into offset ISO strings for API responses."""
    if isinstance(obj, datetime):
        return iso(obj)
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(v) for v in obj]
    return obj
