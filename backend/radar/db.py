"""DB connections: MySQL (target) + SQLite (local state)."""
from __future__ import annotations

import time
from contextlib import contextmanager
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, declarative_base
from .config import settings

Base = declarative_base()

# MySQL
mysql_engine = create_engine(
    settings.db_url,
    pool_pre_ping=True,
    pool_recycle=1800,
    pool_size=5,
    max_overflow=10,
)


@event.listens_for(mysql_engine, "connect")
def _pin_session_timezone(dbapi_conn, _record):
    """Force the session to UTC+8 so MySQL's own CURRENT_TIMESTAMP is Beijing.

    `articles.created_at` / `updated_at` come from MySQL defaults, not from
    Python. The RDS server happens to be Asia/Shanghai, but relying on a
    server-side setting for the meaning of a stored column is how the pipeline
    ended up with two clocks eight hours apart (see radar/clock.py).
    """
    cur = dbapi_conn.cursor()
    try:
        cur.execute("SET time_zone = '+08:00'")
    finally:
        cur.close()


MysqlSession = sessionmaker(bind=mysql_engine, autocommit=False, autoflush=False)

# SQLite (local task state)
settings.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
sqlite_engine = create_engine(
    f"sqlite:///{settings.sqlite_path}",
    connect_args={"check_same_thread": False},
)
SqliteSession = sessionmaker(bind=sqlite_engine, autocommit=False, autoflush=False)


@contextmanager
def mysql_session():
    s = MysqlSession()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


@contextmanager
def sqlite_session():
    s = SqliteSession()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# Transient MySQL states whose error text looks fatal in the UI. A batch UPDATE
# hitting contention dies instantly; retrying the whole statement (not the
# process) turns a "task failed" row into a nothing-burger instead of a scare.
TRANSIENT_ERROR_CODES = frozenset({1213, 1205})   # deadlock, lock wait timeout


def transient_mysql_error(e: Exception) -> int | None:
    """The MySQL error code if `e` is one of the transient lock errors."""
    code = getattr(e, "orig", None)
    code = getattr(code, "args", [None])[0]
    return code if isinstance(code, int) and code in TRANSIENT_ERROR_CODES else None


def run_with_retry(fn, *, attempts: int = 3, pause_s: float = 0.4):
    """Run `fn()` retrying whole-transaction transient lock errors.

    For the follow-up UPDATE batches the transaction is tiny, so re-running it
    in full is free; what the retry buys is silence — a 1213 stops appearing as
    a red task row the operator cannot account for.
    """
    last = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as e:
            last = e
            if transient_mysql_error(e) is None or i == attempts - 1:
                raise
            time.sleep(pause_s * (i + 1))
    raise last  # unreachable; keeps type checkers honest


def describe_exc(e: Exception) -> str:
    """One short human line for an exception — no SQL dump, no params.

    SQLAlchemy's message for a failed statement embeds the SQL and every bound
    parameter; in a task table that is noise and hides the one thing worth
    reading (first line: code + reason).
    """
    line = str(e).splitlines()[0].strip()
    if "[SQL:" in line:
        line = line.split("[SQL:", 1)[0]
    return (f"{type(e).__name__}: {line}".strip(": ") or
            type(e).__name__)[:300]
