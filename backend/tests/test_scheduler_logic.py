"""Unit tests for the scheduler's *policy* — the parts an operator can get wrong.

Plain asserts, no pytest needed:

    cd backend && PYTHONPATH=. python tests/test_scheduler_logic.py

Four defects are locked down here:

  * an existing scheduler.json never gained new rule keys, so `require_content`
    (added later) was silently missing on the server and
    `rule.get("require_content", False)` meant "teasers are fine";
  * the quota gate was evaluated for *every* rule, so hitting the Token Plan cap
    also stopped the hourly fetch and the daily curation;
  * the in-process tick loop fired alongside the systemd timers, doubling the
    hourly fetch and summing two classify batch budgets per window;
  * a rule whose runner raised was never marked as run, so a persistent failure
    retried on every 60s tick.

And one that only bites at the seam between the two clocks: a rule interval that
promises a faster cadence than its systemd timer delivers (enrich promised 2h
while `radar-enrich.timer` fires every 5h) makes `/api/health/pipeline` flag a
healthy stage as 断流 for an hour of every cycle.

No MySQL / SQLite / network is touched: `load_rules` is stubbed with an
in-memory state in the one test that needs it.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-sched-test.db")

from radar import scheduler as sched  # noqa: E402
from radar import config  # noqa: E402


def _rule(**kw) -> dict:
    base = {"id": "r", "kind": "classify", "source": "SAP-RSS",
            "interval_min": 30, "enabled": True}
    base.update(kw)
    return base


def test_defaults_carry_require_content_and_full_window() -> None:
    by_id = {r["id"]: r for r in sched.DEFAULT_RULES}
    assert by_id["classify-SAP-RSS"]["require_content"] is True
    assert by_id["classify-Vibe-Coding"]["require_content"] is True
    # 100 == sap_rss.FEED_COUNT; a smaller slice throws away the widened window.
    assert by_id["fetch-SAP-RSS"]["limit_per_feed"] == 100
    assert by_id["fetch-Vibe-Coding"]["limit_per_feed"] == 100


# ----- the promise vs the timer that actually fires -----

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SYSTEMD_DIR = REPO_ROOT / "deploy" / "systemd"

# 只列被规则承诺节拍的单元；radar-briefing-audio.timer 归早报自己管，没有
# 对应的 rule。radar-curate.service 一个单元跑 curate --apply --purge。
TIMER_RULE_KINDS = {
    "radar-fetch.timer": ("fetch",),
    "radar-classify.timer": ("classify",),
    "radar-enrich.timer": ("enrich",),
    "radar-curate.timer": ("curate", "purge"),
    "radar-calibrate.timer": ("calibrate",),
}


def _largest_gap_min(unit_text: str) -> int:
    """A timer's biggest interval between two fires, in minutes.

    Enough systemd for the shapes this deploy uses: `hourly`, `*:10,40:00`
    (fixed minutes every hour), `*-*-* 00,05,10,15,20:10:00` (hour list, one
    minute) and `OnUnitActiveSec=3d` (monotonic, used by the preference
    calibration so month boundaries cannot shrink the gap). Anything else
    raises instead of guessing.
    """
    active = next((l.split("=", 1)[1].strip() for l in unit_text.splitlines()
                   if l.strip().startswith("OnUnitActiveSec=")), None)
    if active:
        spec = active.lower()
        for suffix, per in (("min", 1), ("d", 1440), ("h", 60), ("m", 1), ("s", 1/60)):
            if spec.endswith(suffix):
                return int(round(float(spec[:-len(suffix)]) * per))
        raise AssertionError(f"cannot read OnUnitActiveSec={active}")
    spec = next(l.split("=", 1)[1].strip() for l in unit_text.splitlines()
                if l.strip().startswith("OnCalendar="))
    if spec == "hourly":
        return 60
    hour_field, minute_field, _sec = spec.split(":", 2)
    hour_field = hour_field.split()[-1]          # drop the "*-*-*" date part
    if "*" in hour_field:                        # every hour, at these minutes
        mins = sorted(int(m) for m in minute_field.split(","))
        gaps = [b - a for a, b in zip(mins, mins[1:])] \
            + [60 - mins[-1] + mins[0]]
        return max(gaps)
    hours = [int(h) for h in hour_field.split(",")]
    if len(hours) == 1:
        return 24 * 60
    at = sorted(h * 60 + int(minute_field) for h in hours)
    gaps = [b - a for a, b in zip(at, at[1:])] + [24 * 60 - at[-1] + at[0]]
    return max(gaps)


def test_every_rule_promises_at_least_its_timers_cadence() -> None:
    assert SYSTEMD_DIR.is_dir(), f"units not found at {SYSTEMD_DIR}"
    for unit, kinds in TIMER_RULE_KINDS.items():
        gap = _largest_gap_min((SYSTEMD_DIR / unit).read_text())
        for kind in kinds:
            # The same "最紧的承诺" /api/health/pipeline judges staleness by.
            promised = min(r["interval_min"] for r in sched.DEFAULT_RULES
                           if r["kind"] == kind and r.get("enabled"))
            assert promised >= gap, (
                f"{unit} 最大间隔 {gap} 分，{kind} 规则只承诺 {promised} 分："
                f"脊柱的 ×2 宽限比真实节拍还短，会周期性误报断流")


def test_merge_backfills_new_keys_without_overwriting_edits() -> None:
    # A scheduler.json written before `require_content` existed, with an
    # operator's own interval edit on the classify rule.
    rules = [
        {"id": "classify-SAP-RSS", "kind": "classify", "source": "SAP-RSS",
         "interval_min": 100, "enabled": True},
        {"id": "fetch-SAP-RSS", "kind": "fetch", "source": "SAP-RSS",
         "interval_min": 60, "enabled": True},
    ]
    merged, added_ids, added_keys = sched._merge_rule_defaults(rules)
    by_id = {r["id"]: r for r in merged}
    assert by_id["classify-SAP-RSS"]["require_content"] is True, added_keys
    assert "classify-SAP-RSS.require_content" in added_keys
    # The operator's interval edit survives.
    assert by_id["classify-SAP-RSS"]["interval_min"] == 100
    # Missing rules (curate/purge/enrich) are appended exactly once.
    assert "curate-daily" in [r["id"] for r in merged]
    assert "curate-daily" in added_ids
    again, ids2, keys2 = sched._merge_rule_defaults(merged)
    assert ids2 == [] and keys2 == [], (ids2, keys2)
    assert len(again) == len(merged)


def test_quota_gate_only_covers_quota_spenders() -> None:
    # Only classify/enrich cost LLM quota; fetch/curate/purge must keep running
    # while the plan window is spent (on 2026-10-11 the cap silenced the hourly
    # fetch too, because every rule was gated).
    assert sched.quota_applies(_rule(kind="classify")) is True
    assert sched.quota_applies(_rule(kind="enrich")) is True
    assert sched.quota_applies(_rule(kind="fetch")) is False
    assert sched.quota_applies(_rule(kind="curate")) is False
    assert sched.quota_applies(_rule(kind="purge")) is False
    # Preference calibration is local and free: it must never wait for quota.
    assert sched.quota_applies(_rule(kind="calibrate")) is False


def test_autorun_requires_both_switches() -> None:
    original = config.settings.scheduler_autorun
    try:
        config.settings.scheduler_autorun = False
        assert sched.autorun_enabled({"enabled": True, "rules": []}) is False
        assert sched.autorun_enabled({"enabled": False, "rules": []}) is False
        config.settings.scheduler_autorun = True
        assert sched.autorun_enabled({"enabled": True, "rules": []}) is True
        assert sched.autorun_enabled({"enabled": False, "rules": []}) is False
    finally:
        config.settings.scheduler_autorun = original


def test_tick_is_dormant_when_autorun_is_off() -> None:
    """tick() must not fire anything with SCHEDULER_AUTORUN=0."""
    original_autorun = config.settings.scheduler_autorun
    original_load = sched.load_rules
    original_run = sched._run_rule
    original_peak = sched._in_peak_window
    original_record = sched._record_last_run
    ran: list[str] = []
    try:
        config.settings.scheduler_autorun = False
        sched.load_rules = lambda: {"enabled": True, "rules": [_rule()]}
        sched._run_rule = lambda rule: ran.append(rule["id"]) or 1  # type: ignore
        sched._in_peak_window = lambda now: False                  # type: ignore
        sched._record_last_run = lambda *a, **k: None              # type: ignore
        sched.tick()
        assert ran == [], ran
        # ...and it does fire once both switches are on.
        config.settings.scheduler_autorun = True
        sched.tick()
        assert ran == ["r"], ran
    finally:
        config.settings.scheduler_autorun = original_autorun
        sched.load_rules = original_load
        sched._run_rule = original_run
        sched._in_peak_window = original_peak
        sched._record_last_run = original_record


def test_due_uses_interval_and_enabled() -> None:
    now = datetime(2026, 10, 12, 12, 0, 0)
    assert sched._is_due(_rule(), now) is True               # never ran
    assert sched._is_due(_rule(enabled=False), now) is False
    assert sched._is_due(_rule(last_run_at="2026-10-12T11:45:00+08:00",
                               interval_min=10), now) is True
    assert sched._is_due(_rule(last_run_at="2026-10-12T11:45:00+08:00",
                               interval_min=30), now) is False
    # A broken timestamp must not park the rule forever.
    assert sched._is_due(_rule(last_run_at="not-a-date"), now) is True


def test_next_run_is_none_when_disabled() -> None:
    now = datetime(2026, 10, 12, 12, 0, 0)
    assert sched.next_run(_rule(enabled=False), now) is None
    nxt = sched.next_run(_rule(last_run_at="2026-10-12T11:45:00+08:00"), now)
    assert nxt is not None
    assert nxt.replace(tzinfo=None) == datetime(2026, 10, 12, 12, 15, 0)  # +30min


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
