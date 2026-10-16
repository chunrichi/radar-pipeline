"""SQLite models: workflow/task/attempt triple, replacing the old Job/JobItem.

Hierarchy:

    Workflow  — a reusable template ("fetch SAP-RSS", "classify Vibe-Coding").
                Stored once; scheduler config references workflows by id.
    Task      — one concrete execution of a workflow ("classify Vibe-Coding
                2026-10-10 12:34 UTC"). The thing the UI lists in "Recent".
    Attempt   — one retry of a task. Each task may have multiple attempts;
                the latest is the live one. SSE subscribers attach to tasks,
                and the active attempt emits events.

Why three layers:
- Workflow = config (intervals, kinds, source filters). Reusable.
- Task = a unit of work the user sees. One row per invocation, even across
  crashes and retries.
- Attempt = each individual execution attempt. Lets us record retry history
  separately from the user-facing status, and pick up where the previous
  attempt left off on restart.
"""
from __future__ import annotations

from datetime import datetime
from sqlalchemy import (
    Column, Integer, String, Text, DateTime, Float, Boolean,
    Index, ForeignKey, JSON,
)
from .db import Base
from . import clock


class Workflow(Base):
    """Reusable pipeline definition. Lives across many task invocations.

    `kind` is a stage tag like 'fetch' / 'classify' / 'attention' / 'cluster'.
    `config_json` is stage-specific knobs (limit, days_lookback, batch, ...).
    """
    __tablename__ = "workflows"

    id = Column(Integer, primary_key=True)
    name = Column(String(64), nullable=False, unique=True)
    kind = Column(String(32), nullable=False, index=True)
    source = Column(String(64), nullable=False, index=True)
    config_json = Column(Text, nullable=False, default="{}")
    enabled = Column(Boolean, nullable=False, default=False)
    interval_min = Column(Integer, default=60)
    last_run_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=clock.now_naive)


class Task(Base):
    """One execution of a workflow. The row the UI shows in Recent Tasks.

    `status` is user-facing (running / done / error / skipped / cancelled).
    `processed` / `failed` mirror the live attempt's progress for fast list
    views (updated via DB trigger or poll inside the runner).
    """
    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True)
    workflow_id = Column(Integer, ForeignKey("workflows.id"), index=True)
    workflow_name = Column(String(64), nullable=False, index=True)
    source = Column(String(64), nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    status = Column(String(16), default="pending", index=True)
    # pending|running|done|error|skipped|cancelled
    total = Column(Integer, default=0)
    processed = Column(Integer, default=0)
    failed = Column(Integer, default=0)
    started_at = Column(DateTime, default=clock.now_naive)
    finished_at = Column(DateTime, nullable=True)
    error = Column(Text, nullable=True)
    # JSON metadata: scheduled=true, rule_id, trigger=manual, noop=true, ...
    extra = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_tasks_started_at", "started_at"),
    )


class Attempt(Base):
    """One execution attempt within a task.

    `status` is runtime: pending|running|ok|error|crashed.
    `attempt_no` is 1-based; the active attempt has the highest number and
    status='running'.
    """
    __tablename__ = "attempts"

    id = Column(Integer, primary_key=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), index=True)
    attempt_no = Column(Integer, nullable=False)
    status = Column(String(16), default="pending")
    # pending|running|ok|error|crashed|interrupted
    started_at = Column(DateTime, default=clock.now_naive)
    finished_at = Column(DateTime, nullable=True)
    error = Column(Text, nullable=True)
    # JSON: which stage produced this attempt, retry_reason, etc.
    extra = Column(JSON, nullable=True)

    __table_args__ = (
        Index("ix_attempts_task_no", "task_id", "attempt_no", unique=True),
    )


class AttemptItem(Base):
    """Per-article progress within an attempt.

    The old JobItem model is gone; this replaces it. Items roll up to task via
    Attempt for in-flight queries.
    """
    __tablename__ = "attempt_items"

    id = Column(Integer, primary_key=True)
    attempt_id = Column(Integer, ForeignKey("attempts.id"), index=True)
    task_id = Column(Integer, ForeignKey("tasks.id"), index=True)
    article_id = Column(Integer, nullable=True, index=True)
    source = Column(String(64), index=True)
    link = Column(String(1024))
    title = Column(String(512))
    status = Column(String(16), default="pending")
    # pending|ok|error|skipped|retry
    score_attention = Column(Float, nullable=True)
    score_novelty = Column(Float, nullable=True)
    score_useful = Column(Float, nullable=True)
    score_rec = Column(Float, nullable=True)
    category = Column(String(64), nullable=True)
    cluster_hint = Column(String(128), nullable=True)
    audience_tags = Column(Text, nullable=True)
    rationale = Column(Text, nullable=True)
    summary_zh = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=clock.now_naive,
                        onupdate=clock.now_naive)

    __table_args__ = (
        Index("ix_attempt_items_task_status", "task_id", "status"),
        Index("ix_attempt_items_attempt_status", "attempt_id", "status"),
    )