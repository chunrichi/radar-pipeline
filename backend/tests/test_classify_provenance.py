"""Unit tests for classification provenance, prompt trimming and throttle policy.

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_classify_provenance.py

Four things are locked down; each was a real gap:

  * a row scored on the RSS teaser could never be re-scored once its body
    arrived, because nothing recorded *what* the model read — the provenance
    columns and `schema.upgrade_filter()` now make that population queryable
    (and, before the migration, the predicate must degrade to "nothing" rather
    than raise);
  * the model's own category label was silently rewritten into the 14-value enum
    with no trace (`category_raw` keeps it, so drift is measurable);
  * the body budget was hard-coded at 6000 characters, so no sweep could trade a
    little quality for ~40% fewer input tokens;
  * an empty / reasoning-only answer was retried once after 2s and then counted
    as a per-article failure, turning one overloaded minute into N failures.

No network and no DB: the LLM client is never constructed (methods are called on
an uninitialised instance) and `schema._caps` is patched directly.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-classify-test.db")

from radar import classifier, schema, throttle  # noqa: E402


def _clf() -> classifier.Classifier:
    """An instance without __init__ (no OpenAI client, no anthropic probe)."""
    return classifier.Classifier.__new__(classifier.Classifier)


def test_prompt_version_is_derived_and_stable() -> None:
    v = classifier.PROMPT_VERSION
    assert isinstance(v, str) and len(v) == 12
    assert v == classifier._prompt_version()          # deterministic
    # Changing the prompt must change the fingerprint.
    original = classifier.SYSTEM_PROMPT
    try:
        classifier.SYSTEM_PROMPT = original + "\n- extra rule"
        assert classifier._prompt_version() != v
    finally:
        classifier.SYSTEM_PROMPT = original


def test_body_budget_trims_the_user_message() -> None:
    body = "x" * 9000
    full = classifier.build_user_message("t", "s", "tags", body)
    lean = classifier.build_user_message("t", "s", "tags", body, body_chars=3000)
    assert "x" * 6000 in full and "x" * 6001 not in full   # settings default
    assert "x" * 3000 in lean and "x" * 3001 not in lean
    assert len(lean) < len(full)
    # The title / summary / tags scaffolding survives the trim.
    assert "标题: t" in lean and "标签: tags" in lean


def test_teaser_article_has_no_body_block() -> None:
    msg = classifier.build_user_message("只有标题", summary="一段摘要")
    assert "正文" not in msg
    assert "摘要: 一段摘要" in msg


def test_empty_and_reasoning_only_answers_are_throttle_not_failure() -> None:
    for raw in ("", "   ", "<think>let me think about this</think>"):
        try:
            _clf()._extract_json(raw)
            raise AssertionError(f"expected SuspectedThrottleError for {raw!r}")
        except classifier.SuspectedThrottleError:
            pass
    # A malformed-but-present answer is still a plain ValueError (format retry).
    try:
        _clf()._extract_json("no json here at all")
        raise AssertionError("expected ValueError")
    except classifier.SuspectedThrottleError:
        raise AssertionError("plain format failure misread as a throttle")
    except ValueError:
        pass
    # A good answer still parses.
    assert _clf()._extract_json('{"a": 1}') == {"a": 1}


def test_shared_throttle_backoff() -> None:
    throttle.reset()
    try:
        assert throttle.remaining() == 0.0
        throttle.mark(0.2)
        assert throttle.remaining() > 0.0
        slept = throttle.wait()
        assert slept > 0.0
        assert throttle.remaining() == 0.0
        # mark() never shortens an existing deadline.
        throttle.mark(0.5)
        first = throttle.remaining()
        throttle.mark(0.1)
        assert throttle.remaining() >= first - 0.05
        # wait(max_seconds) is bounded, so a worker cannot block forever.
        assert throttle.wait(max_seconds=0.05) <= 0.06
    finally:
        throttle.reset()


def test_cluster_overload_is_transient_not_quota() -> None:
    """2026-10-20: 48 rows failed on HTTP 529 / code 2064, which is the provider
    being overloaded — not an exhausted token window. It must be retryable."""
    class Overloaded(Exception):
        status_code = 529
        body = {"type": "error", "http_code": "529", "error": {
            "type": "overloaded_error",
            "message": "当前服务集群负载较高，请稍后重试，感谢您的耐心等待。 (2064)"}}

    assert classifier._detect_quota_error(Overloaded("529")) is None, \
        "2064 overload must not be persisted as a quota window"
    assert classifier._detect_overload(Overloaded("529"))

    class OverloadedBare(Exception):
        status_code = 529

    assert classifier._detect_overload(OverloadedBare("529"))

    class RateLimited(Exception):
        body = {"error": {"message": "已达到 Token Plan 速率限制 … (2062)"}}

    q = classifier._detect_quota_error(RateLimited("x"))
    assert q is not None and q.kind == "rate_limit"
    assert classifier._detect_overload(RateLimited("x")) is False

    class BadRequest(Exception):
        status_code = 400

    assert classifier._detect_overload(BadRequest("bad request")) is False


def test_upstream_contract_turns_529_into_throttle() -> None:
    throttle.reset()
    classifier.clear_quota_state()
    try:
        class Overloaded(Exception):
            status_code = 529
            body = {"error": {"type": "overloaded_error",
                              "message": "overloaded_error (529)"}}

        try:
            classifier._raise_upstream_contract(Overloaded("529"))
        except classifier.SuspectedThrottleError:
            pass
        else:
            raise AssertionError("529 must surface as SuspectedThrottleError")

        assert throttle.remaining() > 0, "overload must back off the whole pool"
        assert not classifier.QUOTA_STATE_PATH.exists(), \
            "an overload must not arm the persisted quota refusal"
    finally:
        throttle.reset()
        classifier.clear_quota_state()


def _cached_classifier() -> classifier.Classifier:
    """A Classifier with the cached path enabled, without calling __init__."""
    c = classifier.Classifier.__new__(classifier.Classifier)
    c.use_cache = True
    c._anthropic = object()
    return c


def test_call_once_keeps_cache_on_transient_failures() -> None:
    """The first 529 of 2026-10-20 permanently disabled prompt caching for the
    process; a transient failure must not do that."""
    c = _cached_classifier()
    messages = [{"role": "system", "content": "s"},
                {"role": "user", "content": "u"}]

    def overload(*_a, **_k):
        raise classifier.SuspectedThrottleError("upstream overload")

    c._call_llm_anthropic = overload
    try:
        c._call_once(messages)
        raise AssertionError("expected SuspectedThrottleError")
    except classifier.SuspectedThrottleError:
        pass
    assert c.use_cache is True, "transient overload disabled the cached backend"

    # A generic (non-auth) failure falls back for this call only.
    def connection_reset(*_a, **_k):
        raise RuntimeError("connection reset by peer")

    c._call_llm_anthropic = connection_reset
    c._call_llm_openai = lambda *_a, **_k: "openai-ok"
    assert c._call_once(messages) == "openai-ok"
    assert c.use_cache is True, "a generic failure disabled the cached backend"


def test_call_once_disables_cache_on_auth_failure_only() -> None:
    c = _cached_classifier()

    class AuthError(Exception):
        status_code = 401
        body = {"error": {"message": "authentication_error: invalid api key"}}

    def auth_failure(*_a, **_k):
        raise AuthError("401")

    c._call_llm_anthropic = auth_failure
    c._call_llm_openai = lambda *_a, **_k: "openai-ok"
    assert c._call_once([{"role": "system", "content": "s"},
                         {"role": "user", "content": "u"}]) == "openai-ok"
    assert c.use_cache is False


def test_classify_retries_short_rate_limit() -> None:
    """2062 is a short RPM/TPM window: back off and retry instead of failing the
    article (it produced 6 failed rows on 2026-10-20)."""
    c = classifier.Classifier.__new__(classifier.Classifier)
    c.use_cache = False
    calls = {"n": 0}
    good = ('{"development_value":0.5,"novelty_llm":0.5,"usefulness":0.5,'
            '"recommendation":0.5,"attention_score":0.5,"audience_tags":["x"],'
            '"cluster_hint":"","category":"Tutorial",'
            '"category_options":[{"category":"Tutorial","probability":1.0}],'
            '"rationale":"r","summary":"s","content_summary":""}')

    def fake_call_once(*_a, **_k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise classifier.QuotaExhaustedError(
                "2062", "rate limit", classifier.clock.now(), "rate_limit")
        return good

    c._call_once = fake_call_once
    real_sleep = classifier.time.sleep
    classifier.time.sleep = lambda _s: None
    throttle.reset()
    try:
        result = c.classify("title", content="body")
    finally:
        classifier.time.sleep = real_sleep
        throttle.reset()
    assert calls["n"] == 3, calls
    assert result.category == "Tutorial"


def test_category_raw_keeps_the_model_label() -> None:
    out = _clf()._normalize_fields({
        "category": "News",
        "category_options": [{"category": "News", "probability": 0.9},
                             {"category": "Analysis", "probability": 0.1}],
    })
    # Snapped to the nearest enum entry ...
    assert out["category"] == "News-Update", out["category"]
    # ... but the original label is kept, so drift is measurable.
    assert out["category_raw"] == "News"


def test_category_raw_defaults_to_the_stored_label() -> None:
    out = _clf()._normalize_fields({
        "category": "Integration",
        "category_options": [{"category": "Integration", "probability": 1.0}],
    })
    assert out["category_raw"] == "Integration"


def _caps(columns) -> set:
    schema._caps = set(columns)
    return set(columns)


def test_upgrade_filter_degrades_before_the_migration() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content"})
        frag, params = schema.upgrade_filter()
        assert frag == "1=0" and params == {}
    finally:
        schema._caps = original


def test_upgrade_filter_selects_teaser_rows_with_a_body() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content", "classify_input"})
        frag, params = schema.upgrade_filter()
        assert "classify_input = 'teaser'" in frag
        assert "CHAR_LENGTH(content) > 0" in frag
        assert params == {}          # prompt-version case is opt-in only
    finally:
        schema._caps = original


def test_upgrade_filter_prompt_version_is_explicit() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content",
               "classify_input", "prompt_version"})
        frag, params = schema.upgrade_filter(prompt_version="abc123")
        assert ":prompt_version" in frag
        assert params == {"prompt_version": "abc123"}
    finally:
        schema._caps = original


def test_extract_filter_targets_only_legacy_body_rows() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content",
               "content_summary", "prompt_version"})
        frag = schema.needs_extract()
        assert "CHAR_LENGTH(content) > 0" in frag              # needs the body
        assert "content_summary" in frag                        # ... and no digest
        assert "prompt_version" in frag                         # legacy only
        # Every row this pass processes gains a prompt_version, so it leaves the
        # population even when the model returns no extraction — without that
        # bound the pass would re-ask the same rows on every timer round.
        assert "IS NULL" in frag
    finally:
        schema._caps = original


def test_extract_filter_degrades_without_the_column() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content"})
        assert schema.needs_extract() == "1=0"
    finally:
        schema._caps = original


def test_queue_predicates_share_one_definition() -> None:
    original = schema._caps
    try:
        _caps({"deleted_at", "fetch_status", "category", "content"})
        assert "category IS NULL" in schema.needs_classify()
        assert "CHAR_LENGTH(content) > 0" in schema.has_body()
        # eligible() excludes soft-deleted and 403/404 body failures only.
        assert "deleted_at IS NULL" in schema.eligible()
        assert "NOT IN (403, 404)" in schema.eligible()
    finally:
        schema._caps = original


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
