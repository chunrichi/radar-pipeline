"""Regression tests for the failure-handling fixes made after the 2026-10-20
upstream-overload incident.

Two defects, both of which made one bad provider hour look much worse:

  * `_finalize_attempt` wrote the per-item failure causes with
    `JSON_SET(extra, ...)`. `extra` is NULL for ad-hoc classify tasks, and in
    SQLite `JSON_SET(NULL, ...)` is NULL — so 失败信箱 showed "N 条失败" with no
    reason at all (and all-failed batches were skipped because the roll-up was
    guarded by `if processed:`);
  * `backfill_classify.py` re-posted the rows a batch had just failed on with no
    cool-down, turning that hour into 78 failures on only 35 distinct articles.

The third fix (HTTP 529/2064 is a transient overload) lives in
`test_classify_provenance.py`, next to the throttle policy it belongs to.

Runs without pytest:

    cd backend && PYTHONPATH=. python tests/test_failure_handling.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-failure-test.db")

from sqlalchemy import create_engine, text                        # noqa: E402
from sqlalchemy.orm import sessionmaker                           # noqa: E402

import radar                                                      # noqa: E402
from radar import models                                          # noqa: E402
from radar.db import Base                                         # noqa: E402


# ----- helpers: a throwaway SQLite DB with the real workflow tables ----------

def _session_factory():
    tmpdir = tempfile.mkdtemp(prefix="radar-failure-")
    engine = create_engine(f"sqlite:///{tmpdir}/state.db")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    @contextmanager
    def session():
        s = Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    return session


_UNSET = object()   # "don't pass extra=" — SQL NULL, matching run_classify()


def _seed(session, task_id: int, attempt_id: int, errors: list[str],
          extra=_UNSET) -> None:
    kwargs = {} if extra is _UNSET else {"extra": extra}
    with session() as s:
        s.add(models.Task(id=task_id, workflow_name="ad-hoc-classify-X",
                          source="Vibe-Coding", kind="cluster",
                          status="running", total=len(errors), **kwargs))
        s.add(models.Attempt(id=attempt_id, task_id=task_id, attempt_no=1,
                             status="running"))
        for i, err in enumerate(errors):
            s.add(models.AttemptItem(task_id=task_id, attempt_id=attempt_id,
                                     article_id=100000 + i, source="Vibe-Coding",
                                     title=f"t{i}", status="error", error=err))


def _handle(task_id: int, attempt_id: int, processed: int, failed: int):
    handle = radar.AttemptHandle(task_id, attempt_id, "Vibe-Coding", "cluster",
                                 [{}] * (processed + failed))
    handle.processed = processed
    handle.failed = failed
    return handle


def _run_finalize(session, handle) -> None:
    original = radar.sqlite_session
    radar.sqlite_session = session
    try:
        radar._finalize_attempt(handle)
    finally:
        radar.sqlite_session = original


def _extra_of(session, task_id: int) -> dict:
    with session() as s:
        raw = s.execute(text("SELECT extra FROM tasks WHERE id=:id"),
                        {"id": task_id}).scalar()
    assert raw is not None, "fail_reasons were never persisted"
    return json.loads(raw)


# ----- fail_reasons roll-up --------------------------------------------------

def test_fail_reasons_are_persisted_when_extra_is_null() -> None:
    session = _session_factory()
    _seed(session, task_id=1, attempt_id=11, errors=[
        "Error code: 529 - {'error': {'type': 'overloaded_error', ... (2064)}}",
        "LLM returned reasoning only (no JSON) — suspected throttle",
        "Quota exhausted (rate_limit, code=2062): 已达到 Token Plan 速率限制",
    ])
    _run_finalize(session, _handle(1, 11, processed=1, failed=3))

    reasons = _extra_of(session, 1)["fail_reasons"]
    assert reasons == {"上游过载": 1, "模型空响应": 1, "上游限流": 1}, reasons


def test_fail_reasons_preserve_existing_task_extra() -> None:
    session = _session_factory()
    _seed(session, task_id=2, attempt_id=21, errors=["upstream overload"],
          extra={"trigger": "manual"})
    _run_finalize(session, _handle(2, 21, processed=0, failed=1))

    extra = _extra_of(session, 2)
    assert extra["trigger"] == "manual", "existing extra metadata was dropped"
    assert extra["fail_reasons"] == {"上游过载": 1}, extra


def test_fail_reasons_recorded_when_every_item_failed() -> None:
    """`if processed:` used to skip the roll-up for exactly the worst batches."""
    session = _session_factory()
    _seed(session, task_id=3, attempt_id=31, errors=["timeout while polling"])
    _run_finalize(session, _handle(3, 31, processed=0, failed=1))
    assert _extra_of(session, 3)["fail_reasons"] == {"超时": 1}


def test_fail_reasons_survive_an_explicit_json_null_extra() -> None:
    """The ORM stores the JSON scalar `null` when a caller passes extra=None
    explicitly; JSON_SET('null', …) would silently stay null."""
    session = _session_factory()
    _seed(session, task_id=4, attempt_id=41, errors=["upstream overload"],
          extra=None)
    _run_finalize(session, _handle(4, 41, processed=1, failed=1))
    assert _extra_of(session, 4)["fail_reasons"] == {"上游过载": 1}


# ----- backfill drain-loop retry policy --------------------------------------

def _load_backfill():
    path = Path(__file__).resolve().parent.parent / "scripts" / "backfill_classify.py"
    spec = importlib.util.spec_from_file_location("backfill_classify_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    # `from __future__ import annotations` + @dataclass: dataclasses resolves the
    # annotations through sys.modules, so the module must be registered first.
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.modules.pop(spec.name, None)
    return mod


def test_failure_cooldown_respects_the_deadline() -> None:
    mod = _load_backfill()
    real_sleep = mod.time.sleep
    slept: list[float] = []
    try:
        mod.time.sleep = lambda s: slept.append(s)
        mod.DEADLINE = 0.0
        assert mod._failure_cooldown(60) == 60
        assert slept == [60]

        assert mod._failure_cooldown(0) == 0 and slept == [60], "0 must disable"

        slept.clear()
        mod.DEADLINE = mod.time.monotonic() + 5
        got = mod._failure_cooldown(60)
        assert 0 < got <= 5 and slept and slept[0] <= 5, (got, slept)

        slept.clear()
        mod.DEADLINE = mod.time.monotonic() - 1
        assert mod._failure_cooldown(60) == 0 and slept == []
    finally:
        mod.time.sleep = real_sleep
        mod.DEADLINE = 0.0


def test_run_pass_cools_down_and_caps_failed_batches() -> None:
    """A failing batch must not be re-posted immediately, and a source must be
    abandoned after N consecutive failures instead of hammering the provider."""
    mod = _load_backfill()
    args = SimpleNamespace(
        api="http://unused", sources=["Vibe-Coding"], batch=20, max_rows=0,
        max_jobs_per_source=0, dry_run=False, wait_for_reset=False,
        deadline_s=0, failure_cooldown_s=60, max_failed_batches=3,
    )
    sleeps: list[float] = []

    mod.DEADLINE = 0.0
    mod.remaining = lambda api, source, pass_: 5      # always more work left
    mod.quota_status = lambda: None
    mod.wait_off_peak = lambda: None
    mod.post_classify = lambda api, source, batch, pass_: {"task_id": 1}
    mod.get_task = lambda api, job_id: {"task": {"processed": 1, "failed": 1}}
    mod._failure_cooldown = lambda seconds: sleeps.append(seconds)
    try:
        total = mod._run_pass(args, mod.Pass(label="body-first"))
    finally:
        mod.DEADLINE = 0.0

    # Three batches ran; the third consecutive failure hit the cap (no further
    # batches, and no third cool-down because there is nothing left to retry).
    assert total == 3, total
    assert sleeps == [60, 60], sleeps


def test_backfill_discovers_sources_instead_of_hardcoding() -> None:
    """A new source must not need a code edit before the drain loop sees it.

    Vibe-Coding-Daily had 326 pending rows while every run iterated the old
    hardcoded list, found 0 eligible and exited immediately.
    """
    mod = _load_backfill()
    original = mod.mysql_engine

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, *_a, **_k):
            return self

        def fetchall(self):
            return [("Vibe-Coding-Daily",), ("SAP-RSS",)]

    class _Engine:
        def connect(self):
            return _Cursor()

    class _BrokenEngine:
        def connect(self):
            raise RuntimeError("no database")

    try:
        mod.mysql_engine = _Engine()
        assert mod.all_sources() == ["SAP-RSS", "Vibe-Coding-Daily"]

        mod.mysql_engine = _BrokenEngine()
        assert "Vibe-Coding-Daily" in mod.all_sources()
    finally:
        mod.mysql_engine = original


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
