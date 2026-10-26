"""Regression tests for task-level retry.

The deployed bug: the Jobs page retried a failed run by calling the stage
endpoint with the first enabled rule of that kind. A Vibe-Coding classify
failure was therefore re-submitted as SAP-RSS + `require_content=True`, which
answered "no pending articles for this source/filter" even though the failed
articles were still unclassified.

These tests exercise the decision logic — which items count as retryable, which
parameters a retry inherits, and what the operator is told when nothing is left.
They use no database.

Runs without pytest:

    cd backend && PYTHONPATH=. python tests/test_retry_logic.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-retry-test.db")

from radar import retry                                     # noqa: E402


@contextmanager
def _patched(obj, name, value):
    original = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, original)


class _Scalar:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _FakeSqlite:
    def __init__(self, total=0):
        self.total = total

    def execute(self, *_a, **_k):
        return _Scalar(self.total)

    def add(self, *_a, **_k):
        pass

    def flush(self):
        pass


@contextmanager
def _fake_sqlite_session(total=0):
    yield _FakeSqlite(total)


# ----- item selection --------------------------------------------------------

def test_only_unfinished_items_are_retryable() -> None:
    items = [
        {"article_id": 1, "status": "error"},
        {"article_id": 2, "status": "ok"},
        {"article_id": 3, "status": "pending"},
        {"article_id": 1, "status": "error"},       # duplicate from a re-run
        {"article_id": 4, "status": "skipped"},
        {"article_id": None, "status": "error"},
        {"article_id": 5, "status": "retry"},
    ]
    assert retry._failed_article_ids(items) == [1, 3, 5]


def test_classify_mode_comes_from_extra_or_workflow_name() -> None:
    assert retry._classify_mode(
        {"workflow_name": "ad-hoc-upgrade-SAP-RSS"}, {}) == (True, False)
    assert retry._classify_mode(
        {"workflow_name": "ad-hoc-extract-SAP-RSS"}, {}) == (False, True)
    assert retry._classify_mode(
        {"workflow_name": "ad-hoc-classify-SAP-RSS"}, {}) == (False, False)
    assert retry._classify_mode(
        {"workflow_name": "anything"},
        {"upgrade_stale": True, "missing_extract": True}) == (True, True)


# ----- classify retry inherits the failed task's own params -----------------

def test_classify_retry_uses_the_failed_tasks_source_and_items() -> None:
    captured: dict = {}

    def fake_run_classify(**kwargs):
        captured.update(kwargs)
        return 99

    task = {
        "id": 3938, "workflow_name": "ad-hoc-classify-Vibe-Coding",
        "source": "Vibe-Coding", "kind": "classify", "status": "error",
        "total": 4,
        "extra": {"only_unclassified": True, "require_content": True,
                  "limit": 30, "body_chars": 6000},
    }
    items = [{"article_id": 142698, "status": "error"},
             {"article_id": 142699, "status": "error"},
             {"article_id": 142700, "status": "ok"}]

    import radar
    with _patched(radar, "run_classify", fake_run_classify), \
         _patched(retry, "sqlite_session", lambda: _fake_sqlite_session(2)):
        outcome = retry._retry_classify(task, items)

    assert captured["source"] == "Vibe-Coding", captured
    assert captured["article_ids"] == [142698, 142699], captured
    assert captured["require_content"] is True, captured
    assert captured["trigger"] == "retry" and captured["retry_of"] == 3938
    assert outcome.task_id == 99 and outcome.total == 2
    assert "2 条失败条目" in outcome.message, outcome.message


def test_classify_retry_without_items_uses_the_original_batch_size() -> None:
    captured: dict = {}

    def fake_run_classify(**kwargs):
        captured.update(kwargs)
        return 100

    task = {"id": 5, "workflow_name": "ad-hoc-classify-SAP-RSS",
            "source": "SAP-RSS", "kind": "classify", "status": "error",
            "total": 30, "extra": {}}
    import radar
    with _patched(radar, "run_classify", fake_run_classify), \
         _patched(retry, "sqlite_session", _fake_sqlite_session):
        retry._retry_classify(task, [])

    assert captured["limit"] == 30, captured
    assert captured["article_ids"] is None, captured


def test_nothing_left_says_why_instead_of_no_pending() -> None:
    def fake_run_classify(**_kwargs):
        return 0

    task = {"id": 3938, "workflow_name": "ad-hoc-classify-Vibe-Coding",
            "source": "Vibe-Coding", "kind": "classify", "status": "error",
            "total": 4, "extra": {"require_content": True}}
    items = [{"article_id": 1, "status": "error"}]

    import radar
    with _patched(radar, "run_classify", fake_run_classify), \
         _patched(retry, "_pending_counts",
                  lambda *_a, **_k: {"alive": 1, "pending": 0, "with_body": 0}):
        try:
            retry._retry_classify(task, items)
        except retry.RetryNotPossible as e:
            assert "已被后续运行处理完成" in e.message, e.message
            assert e.detail["code"] == "nothing_to_retry"
        else:
            raise AssertionError("expected RetryNotPossible")


def test_require_content_without_bodies_is_explained() -> None:
    def fake_run_classify(**_kwargs):
        return 0

    task = {"id": 44, "workflow_name": "ad-hoc-classify-SAP-RSS",
            "source": "SAP-RSS", "kind": "classify", "status": "error",
            "total": 30, "extra": {"require_content": True}}
    import radar
    with _patched(radar, "run_classify", fake_run_classify), \
         _patched(retry, "_pending_counts",
                  lambda *_a, **_k: {"pending": 6, "with_body": 0}):
        try:
            retry._retry_classify(task, [])
        except retry.RetryNotPossible as e:
            assert "都没有抓到原文" in e.message, e.message
        else:
            raise AssertionError("expected RetryNotPossible")


# ----- other stages use the matching rule, not the first one ---------------

def test_fetch_retry_prefers_the_tasks_own_rule() -> None:
    calls: list[dict] = []

    def fake_fetch(**kwargs):
        calls.append(kwargs)
        return {"fetched": 12, "inserted": 3}

    rules = [
        {"id": "fetch-SAP-RSS", "kind": "fetch", "source": "SAP-RSS",
         "days_lookback": 30, "limit_per_feed": 100},
        {"id": "fetch-Vibe-Coding", "kind": "fetch", "source": "Vibe-Coding",
         "days_lookback": 7, "limit_per_feed": 50},
    ]
    task = {"id": 7, "kind": "fetch", "source": "Vibe-Coding"}

    with _patched(retry.fetchers, "REGISTRY",
                  {"Vibe-Coding": fake_fetch}), \
         _patched(retry.sched, "load_rules", lambda: {"rules": rules}), \
         _patched(retry.sched, "record_run", lambda *_a, **_k: 77):
        outcome = retry._retry_fetch(task)

    assert calls == [{"days_lookback": 7, "limit_per_feed": 50}], calls
    assert outcome.task_id == 77 and outcome.total == 12
    assert "Vibe-Coding" in outcome.message


def test_running_task_is_not_retried() -> None:
    def fake_load(_task_id):
        return ({"id": 9, "kind": "classify", "source": "SAP-RSS",
                 "status": "running", "extra": {}}, [])

    with _patched(retry, "_load_task", fake_load):
        try:
            retry.retry_task(9)
        except retry.RetryNotPossible as e:
            assert e.detail["code"] == "still_running", e.detail
            assert "仍在运行" in e.message
        else:
            raise AssertionError("expected RetryNotPossible")


def test_quota_exhaustion_refuses_the_retry_up_front() -> None:
    from radar import classifier

    path = Path(tempfile.mkdtemp(prefix="radar-quota-")) / "quota_state.json"
    path.write_text(json.dumps({
        "code": "2067",
        "kind": "plan",
        "reset_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat(),
        "message": "plan cap",
    }))
    with _patched(classifier, "QUOTA_STATE_PATH", path):
        try:
            retry._quota_block()
        except retry.RetryNotPossible as e:
            assert e.detail["quota_exhausted"] is True, e.detail
            assert "额度已耗尽" in e.message, e.message
        else:
            raise AssertionError("expected RetryNotPossible")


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
