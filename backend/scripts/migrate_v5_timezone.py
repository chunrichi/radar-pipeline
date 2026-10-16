"""Migrate v5: put every stored timestamp on the Beijing clock.

Background
----------
The pipeline had two wall clocks in one database:

  * MySQL's own defaults (`articles.created_at` / `updated_at`,
    `ON UPDATE CURRENT_TIMESTAMP`) are evaluated in the server session zone —
    **Asia/Shanghai** on the original deployment;
  * Python wrote `datetime.utcnow()` into `user_signals.ts`,
    `articles.deleted_at`, `articles.content_fetched_at`,
    `article_embeddings.computed_at`, SQLite `tasks` / `attempts` /
    `attempt_items`, and `pub_date` (feedparser parses RSS dates as UTC).

This script shifts the UTC-written values by +8h so every column means
"Beijing wall clock", and records a marker so it is idempotent.

Touched (only if they are non-NULL):
    MySQL  articles.pub_date, articles.deleted_at, articles.content_fetched_at,
           article_embeddings.computed_at, user_signals.ts
    SQLite tasks.started_at/finished_at, attempts.*, attempt_items.updated_at,
           workflows.created_at/last_run_at
    file   data/quota_state.json  (naive reset_at/detected_at were UTC)

Dry run:
    python scripts/migrate_v5_timezone.py --dry-run
Apply:
    python scripts/migrate_v5_timezone.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from radar import clock  # noqa: E402
from radar.config import settings  # noqa: E402
from radar.db import mysql_session, sqlite_session  # noqa: E402

MARKER = "timezone_v5_beijing"

MYSQL_COLUMNS = [
    ("articles", "pub_date"),
    ("articles", "deleted_at"),
    ("articles", "content_fetched_at"),
    ("article_embeddings", "computed_at"),
    ("user_signals", "ts"),
]

SQLITE_COLUMNS = [
    ("tasks", "started_at"),
    ("tasks", "finished_at"),
    ("attempts", "started_at"),
    ("attempts", "finished_at"),
    ("attempt_items", "updated_at"),
    ("workflows", "created_at"),
    ("workflows", "last_run_at"),
]


def _ensure_marker_table() -> None:
    with mysql_session() as s:
        s.execute(text("""
            CREATE TABLE IF NOT EXISTS pipeline_meta (
                k VARCHAR(64) NOT NULL PRIMARY KEY,
                v VARCHAR(255) NULL,
                updated_at DATETIME(3) NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """))


def _marker_done() -> bool:
    with mysql_session() as s:
        row = s.execute(text("SELECT v FROM pipeline_meta WHERE k=:k"),
                        {"k": MARKER}).first()
    return bool(row and row[0])


def _set_marker(v: str) -> None:
    with mysql_session() as s:
        s.execute(text("""
            INSERT INTO pipeline_meta (k, v, updated_at) VALUES (:k, :v, :t)
            ON DUPLICATE KEY UPDATE v=VALUES(v), updated_at=VALUES(updated_at)
        """), {"k": MARKER, "v": v, "t": clock.now_naive()})


def _shift_mysql(table: str, column: str, dry_run: bool) -> int:
    with mysql_session() as s:
        n = int(s.execute(text(
            f"SELECT COUNT(*) FROM {table} WHERE {column} IS NOT NULL"
        )).scalar() or 0)
        if dry_run or not n:
            return n
        s.execute(text(
            f"UPDATE {table} SET {column} = DATE_ADD({column}, INTERVAL 8 HOUR) "
            f"WHERE {column} IS NOT NULL"
        ))
    return n


def _shift_sqlite(table: str, column: str, dry_run: bool) -> int:
    try:
        with sqlite_session() as s:
            n = int(s.execute(text(
                f"SELECT COUNT(*) FROM {table} WHERE {column} IS NOT NULL"
            )).scalar() or 0)
            if dry_run or not n:
                return n
            s.execute(text(
                f"UPDATE {table} SET {column} = datetime({column}, '+8 hours') "
                f"WHERE {column} IS NOT NULL"
            ))
        return n
    except Exception as e:  # table may not exist yet on a fresh install
        print(f"  ! sqlite {table}.{column}: {e}")
        return 0


# JSON state files written by the pre-v5 code stored naive UTC strings.
STATE_FILES: list[tuple[str, tuple[str, ...]]] = [
    ("quota_state.json", ("reset_at", "detected_at")),
    ("enrich_state.json", ("started_at", "finished_at")),
]


def _fix_state_file(name: str, keys: tuple[str, ...], dry_run: bool) -> list[str]:
    p = settings.sqlite_path.parent / name
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text())
    except Exception:
        return []
    changes: list[str] = []
    for key in keys:
        if not data.get(key):
            continue
        aware = clock.parse_legacy_utc(data[key])
        if not aware:
            continue
        new = clock.iso(aware)
        if new != data[key]:
            changes.append(f"{name}.{key}: {data[key]} -> {new}")
            data[key] = new
    if changes and not dry_run:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    return changes


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="run again even if the marker says it is done")
    ap.add_argument("--files-only", action="store_true",
                    help="only upgrade the JSON state files, never the tables")
    args = ap.parse_args()

    _ensure_marker_table()
    if _marker_done() and not args.force and not args.files_only:
        print(f"already applied ({MARKER}); nothing to do "
              f"(use --force to repeat, --files-only for the JSON files)")
        return

    print(f"pipeline time zone: {clock.tz()}  (marker: {MARKER})")
    total = 0
    if not args.files_only:
        for table, column in MYSQL_COLUMNS:
            n = _shift_mysql(table, column, args.dry_run)
            total += n
            print(f"  mysql  {table}.{column:<20} rows={n}")
        for table, column in SQLITE_COLUMNS:
            n = _shift_sqlite(table, column, args.dry_run)
            total += n
            print(f"  sqlite {table}.{column:<20} rows={n}")
        print(f"{'would shift' if args.dry_run else 'shifted'} {total} timestamps (+8h)")

    for name, keys in STATE_FILES:
        for change in _fix_state_file(name, keys, args.dry_run):
            print(f"  file   {change}")

    if not args.dry_run and not args.files_only:
        _set_marker(clock.iso(clock.now()) or "done")
        print("marker written")


if __name__ == "__main__":
    main()
