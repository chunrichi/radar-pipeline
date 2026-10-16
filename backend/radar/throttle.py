"""Process-wide "upstream is struggling, slow down" signal.

Why this module exists
----------------------
MiniMax answers an overloaded Token Plan window with *empty content* (or a
reasoning-only `<think>` block) instead of an error, and with error code 2062
when the RPM/TPM limit trips. Retrying each article in isolation turns one
overloaded minute into N failed articles and N doomed requests:

  * before this, an empty answer was retried once after 2s inside `classify()`
    and then counted as a per-article failure;
  * the classify pool (`CLASSIFY_CONCURRENCY` workers) kept feeding the same
    upstream while every worker discovered the same thing.

When any worker sees that signal it calls `mark()`; every worker then waits out
the shared deadline before claiming the next article, so the whole pool backs
off together instead of hammering in lockstep. The deadline is deliberately
process-local and monotonic: it is a pacing hint, not persisted state (a restart
should not inherit a stale backoff).
"""
from __future__ import annotations

import threading
import time

_lock = threading.Lock()
_until: float = 0.0  # time.monotonic() deadline


def mark(seconds: float) -> float:
    """Push the shared deadline at least `seconds` into the future.

    Never shortens an existing deadline (two workers seeing the same overload
    should not cut each other's backoff). Returns the remaining seconds.
    """
    global _until
    delay = max(0.0, float(seconds))
    with _lock:
        _until = max(_until, time.monotonic() + delay)
        return max(0.0, _until - time.monotonic())


def remaining() -> float:
    """Seconds until the current backoff expires (0.0 when clear)."""
    with _lock:
        return max(0.0, _until - time.monotonic())


def wait(max_seconds: float | None = None) -> float:
    """Block until the backoff expires. Returns seconds actually slept."""
    slept = 0.0
    while True:
        left = remaining()
        if max_seconds is not None:
            budget = max(0.0, max_seconds - slept)
            if left > budget:
                left = budget
        if left <= 0:
            return slept
        time.sleep(left)
        slept += left


def reset() -> None:
    """Clear the backoff (tests / after an explicit quota reset)."""
    global _until
    with _lock:
        _until = 0.0
