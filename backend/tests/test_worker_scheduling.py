"""Unit tests for the classify worker scheduler in radar/__init__.py.

Plain asserts, no pytest needed — runs anywhere the backend deps are importable:

    cd backend && PYTHONPATH=. python tests/test_worker_scheduling.py

These lock down two defects an independent review found and reproduced:

  * every worker derived "what is left" from `processed + failed`, which only
    move *after* the work finishes — so all N workers in flight grabbed the
    same head article, classified it N times and pushed `tasks.processed`
    past `tasks.total` (real LLM quota burned on duplicate calls);
  * an exception escaping a worker (MySQL blip, SQLite lock) skipped the
    `workers_in_flight -= 1` line, parking the whole source on a task stuck in
    `running` until the API was restarted.

The real dispatch code is exercised; only the LLM call, the SQLite session and
the follow-up hook are stubbed, so nothing external (no MySQL, no files) is
touched.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-worker-test.db")

import radar  # noqa: E402
from radar import config  # noqa: E402


class _DummyResult:
    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def scalar(self):
        return None


class _DummySession:
    def execute(self, *a, **k):
        return _DummyResult()

    def add(self, *a, **k):
        pass

    def flush(self):
        pass


@contextmanager
def _fake_sqlite():
    yield _DummySession()


def _install(concurrency: int, classify_one) -> None:
    config.settings.classify_concurrency = concurrency
    # Rebuild the pool so the cap under test is the cap that runs.
    ex = radar._executor
    if ex is not None:
        ex.shutdown(wait=True)
    radar._executor = None
    radar._classify_one = classify_one
    radar.sqlite_session = _fake_sqlite
    radar.clock.now_naive = lambda: datetime(2026, 10, 11, 12, 0, 0)
    radar._spawn_followup_tasks = lambda source: None


def _batch(n: int) -> list[dict]:
    return [{"id": i, "title": f"t{i}", "link": f"http://x/{i}"} for i in range(n)]


def _run(handle: radar.AttemptHandle, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with handle.lock:
            if handle.workers_in_flight == 0 and not handle.has_work():
                return
        time.sleep(0.01)
    raise AssertionError("workers never drained the batch")


def test_each_article_is_classified_exactly_once() -> None:
    """The head article used to be handed to every worker at once."""
    seen: list[int] = []
    lock = threading.Lock()

    def fake(art, task_id, attempt_id, body_chars=None):
        with lock:
            seen.append(art["id"])
        time.sleep(0.02)  # any real latency: the LLM is never instant
        return True, {}, None

    _install(5, fake)
    handle = radar.AttemptHandle(1, 1, "SAP-RSS", "classify", _batch(20))
    radar._replenish(handle)
    _run(handle)

    assert len(seen) == 20, f"expected 20 LLM calls, got {len(seen)}"
    assert sorted(seen) == list(range(20)), "an article was skipped or repeated"
    assert handle.processed == 20, handle.processed
    assert handle.failed == 0


def test_progress_never_exceeds_total() -> None:
    """`processed` must stay within `total`; the UI renders them as x / y."""

    def fake(art, task_id, attempt_id, body_chars=None):
        time.sleep(0.01)
        return True, {}, None

    _install(4, fake)
    handle = radar.AttemptHandle(2, 2, "SAP-RSS", "classify", _batch(12))
    radar._replenish(handle)
    _run(handle)

    assert handle.processed <= len(handle.articles), handle.processed
    assert handle.failed == 0
    assert handle.processed + handle.failed == len(handle.articles)


def test_a_raising_worker_still_settles_the_handle() -> None:
    """An exception must not leave the pool looking permanently full."""
    calls = {"n": 0}

    def fake(art, task_id, attempt_id, body_chars=None):
        calls["n"] += 1
        if art["id"] == 3:
            raise RuntimeError("MySQL server has gone away")
        time.sleep(0.01)
        return True, {}, None

    _install(3, fake)
    finalised: list[int] = []
    real_finalize = radar._finalize_attempt

    def counting_finalize(handle):
        finalised.append(handle.task_id)
        return real_finalize(handle)

    radar._finalize_attempt = counting_finalize
    try:
        handle = radar.AttemptHandle(3, 3, "SAP-RSS", "classify", _batch(9))
        radar._replenish(handle)
        _run(handle)

        assert handle.failed == 1, handle.failed
        assert handle.processed == 8, handle.processed
        assert calls["n"] == 9, f"expected 9 attempts, got {calls['n']}"
        assert finalised == [3], "the task was never finalised"
        with radar._handle_lock:
            assert 3 not in radar._active_attempts
            assert radar._active_by_source.get("SAP-RSS") != 3
    finally:
        radar._finalize_attempt = real_finalize


def test_finalize_runs_exactly_once() -> None:
    def fake(art, task_id, attempt_id, body_chars=None):
        time.sleep(0.01)
        return True, {}, None

    _install(3, fake)
    count: list[int] = []
    real_finalize = radar._finalize_attempt

    def counting_finalize(handle):
        count.append(handle.task_id)
        return real_finalize(handle)

    radar._finalize_attempt = counting_finalize
    try:
        handle = radar.AttemptHandle(4, 4, "SAP-RSS", "classify", _batch(10))
        radar._replenish(handle)
        _run(handle)
        time.sleep(0.2)  # give any stray finaliser a chance to double-fire
        assert count == [4], count
    finally:
        radar._finalize_attempt = real_finalize


def test_finalize_failure_still_frees_the_source() -> None:
    """A failing final SQLite write must not leave the handle registered.

    Otherwise every later run_classify for that source merges into a task the
    UI shows as forever running, and only an API restart could clear it.
    """
    def fake(art, task_id, attempt_id, body_chars=None):
        time.sleep(0.01)
        return True, {}, None

    _install(2, fake)

    @contextmanager
    def exploding_sqlite():
        raise RuntimeError("database is locked")
        yield  # pragma: no cover

    radar.sqlite_session = exploding_sqlite
    try:
        handle = radar.AttemptHandle(5, 5, "SAP-RSS", "classify", _batch(6))
        with radar._handle_lock:
            radar._active_attempts[5] = handle
            radar._active_by_source["SAP-RSS"] = 5
        radar._replenish(handle)
        _run(handle)
        time.sleep(0.2)
        with radar._handle_lock:
            assert 5 not in radar._active_attempts, "handle left registered"
            assert radar._active_by_source.get("SAP-RSS") != 5
    finally:
        with radar._handle_lock:
            radar._active_attempts.pop(5, None)
            radar._active_by_source.pop("SAP-RSS", None)


def test_body_budget_reaches_the_classifier() -> None:
    """`run_classify(body_chars=…)` must survive all the way to the worker.

    The lean budget is what makes the residue/upgrade passes cheaper, so a value
    that stopped at the handle would silently do nothing.
    """
    seen: list = []

    def fake(art, task_id, attempt_id, body_chars=None):
        seen.append(body_chars)
        return True, {}, None

    _install(2, fake)
    handle = radar.AttemptHandle(7, 7, "SAP-RSS", "classify", _batch(4),
                                 body_chars=3000)
    radar._replenish(handle)
    _run(handle)
    assert seen == [3000] * 4, seen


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
