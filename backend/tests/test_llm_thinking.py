"""Unit tests for the model / thinking-depth ("思考深度") wiring.

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_llm_thinking.py

What is locked down (2026-10-21):

  * the project default is MiniMax-M3.1-Flash with thinking depth `max`;
  * the depth is spelled differently per compatible protocol — `reasoning_effort`
    on the OpenAI endpoint, `output_config.effort` on the Anthropic endpoint
    (https://platform.minimax.cn/docs/api-reference/text-anthropic-api) — and
    both call paths actually put it on the request;
  * `LLM_THINKING_EFFORT=` (empty) omits the field instead of sending an
    invalid depth, and a misspelled level fails fast;
  * cost accounting follows the new M3.1-Flash price table.

No network and no DB: the classifier methods run on an uninitialised instance
with fake SDK clients. The config module itself is never reloaded — modules
import `settings` by value, so a reload would split the suite's view of config.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-llm-thinking-test.db")

from radar import classifier  # noqa: E402
from radar import config as radar_config  # noqa: E402

# ----- config -----

def test_defaults_are_m3_1_flash_with_max_thinking():
    # Class attributes are computed from the environment at import time; the
    # test process sets no LLM_* override, so these are the code defaults.
    assert radar_config.Settings.llm_model == "MiniMax-M3.1-Flash"
    assert radar_config.Settings.llm_thinking_effort == "max"


def test_normalize_thinking_effort_accepts_documented_levels():
    for level in ("low", "medium", "high", "xhigh", "max", "MAX", " xhigh "):
        assert radar_config.normalize_thinking_effort(level) == level.strip().lower()
    # Empty omits the field (provider default applies).
    assert radar_config.normalize_thinking_effort("") == ""
    assert radar_config.normalize_thinking_effort(None) == ""


def test_misspelled_or_disabled_depth_is_refused():
    for bad in ("none", "off", "ultra", "maximum", "high,"):
        try:
            radar_config.normalize_thinking_effort(bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_thinking_depth_helpers_use_each_protocol_spelling():
    s = radar_config.Settings()
    s.llm_thinking_effort = "max"
    assert s.openai_reasoning_extra_body() == {
        "extra_body": {"reasoning_effort": "max"}}
    assert s.anthropic_thinking_extra_body() == {
        "extra_body": {"output_config": {"effort": "max"}}}

    s.llm_thinking_effort = "xhigh"
    assert s.openai_reasoning_extra_body()["extra_body"]["reasoning_effort"] == "xhigh"
    assert s.anthropic_thinking_extra_body()["extra_body"]["output_config"]["effort"] == "xhigh"

    # Empty = do not send a depth at all (lets the provider default apply).
    s.llm_thinking_effort = ""
    assert s.openai_reasoning_extra_body() == {}
    assert s.anthropic_thinking_extra_body() == {}


# ----- classifier request assembly -----

class _Usage:
    input_tokens = 12
    output_tokens = 7
    cache_creation_input_tokens = 0
    cache_read_input_tokens = 3


class _Choice:
    message = SimpleNamespace(content="  ANSWER  ")


def _fake_classifier() -> classifier.Classifier:
    clf = classifier.Classifier.__new__(classifier.Classifier)
    clf.model = "MiniMax-M3.1-Flash"
    clf._stats_lock = threading.Lock()
    clf.cache_read_tokens = 0
    clf.cache_creation_tokens = 0
    clf.fresh_input_tokens = 0
    clf.output_tokens = 0
    clf.total_cost_usd = 0.0
    clf.total_calls = 0
    return clf


def test_openai_path_sends_reasoning_effort():
    clf = _fake_classifier()
    seen: dict = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(choices=[_Choice()], usage=_Usage())

    clf.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert clf._call_llm_openai([{"role": "user", "content": "hi"}], use_schema=False) == "ANSWER"
    assert seen["model"] == "MiniMax-M3.1-Flash"
    assert seen["extra_body"]["reasoning_effort"] == "max"
    assert seen["max_tokens"] > 1400, "thinking tokens need headroom above the old M3 cap"
    assert clf.total_calls == 1


def test_anthropic_path_sends_output_config_effort():
    clf = _fake_classifier()
    seen: dict = {}

    def create(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=" ANSWER ")],
            usage=_Usage(),
        )

    clf._anthropic = SimpleNamespace(messages=SimpleNamespace(create=create))
    text, usage = clf._call_llm_anthropic([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ])
    assert text == "ANSWER"
    assert seen["extra_body"]["output_config"]["effort"] == "max"
    assert "thinking" not in seen, "M3.1-Flash rejects thinking.type=disabled"
    assert seen["max_tokens"] > 1400
    assert usage["input_tokens"] == 12 and usage["cache_read_input_tokens"] == 3


def test_cost_uses_the_m3_1_flash_price_table():
    million = 1_000_000
    clf = _fake_classifier()
    clf._record_usage({"input_tokens": million, "output_tokens": million,
                       "cache_read_input_tokens": 0,
                       "cache_creation_input_tokens": 0})
    # M3.1-Flash: 1 元 input + 4 元 output per Mtok, 0.14 USD/CNY.
    assert abs(clf.total_cost_usd - (1.0 + 4.0) * 0.14) < 1e-9, clf.total_cost_usd

    clf = _fake_classifier()
    clf.model = "MiniMax-M3"
    clf._record_usage({"input_tokens": million, "output_tokens": million,
                       "cache_read_input_tokens": 0,
                       "cache_creation_input_tokens": 0})
    assert abs(clf.total_cost_usd - (2.10 + 8.40) * 0.14) < 1e-9, clf.total_cost_usd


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
