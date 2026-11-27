"""MySQL cache for close-reading reports.

A report costs one MiniMax run plus a handful of DeepSeek searches, so it is
cached next to the article and keyed by the article body it was written from.
A body edit, a model change or a prompt-version bump makes the row stale: the
reader still sees the old report, but the panel offers to regenerate it.
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

from .. import clock
from ..db import mysql_session

TABLE = "article_deepreads"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
  article_id BIGINT UNSIGNED NOT NULL,
  content_hash CHAR(64) NOT NULL,
  prompt_version VARCHAR(24) NOT NULL,
  model VARCHAR(80) NOT NULL,
  report_json LONGTEXT NOT NULL,
  searches_json LONGTEXT NULL,
  search_count INT NOT NULL DEFAULT 0,
  input_tokens INT NOT NULL DEFAULT 0,
  output_tokens INT NOT NULL DEFAULT 0,
  elapsed_ms INT NOT NULL DEFAULT 0,
  generated_at DATETIME NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (article_id),
  KEY idx_deepreads_updated (updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
"""


def ensure_schema(verbose: bool = False) -> dict[str, Any]:
    """Idempotent CREATE TABLE, safe on every boot and on a fresh database."""
    with mysql_session() as s:
        exists = s.execute(text(
            "SELECT COUNT(*) FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=:t"
        ), {"t": TABLE}).scalar()
        s.execute(text(_DDL))
    if verbose and not exists:
        print(f"[schema] + table {TABLE}", file=sys.stderr)
    return {"table": TABLE, "created": not bool(exists)}


def content_hash(article: dict[str, Any]) -> str:
    """Hash exactly the material the report was written from.

    Title and body move together; a corrected title is as much a new reading
    as an edited paragraph. Scores are deliberately excluded — they change
    without the article changing.
    """
    body = (article.get("content") or article.get("content_summary")
            or article.get("summary_zh") or article.get("summary") or "")
    payload = "\u0000".join([
        str(article.get("title") or ""),
        str(article.get("summary_zh") or ""),
        str(body),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load(article_id: int) -> dict[str, Any] | None:
    """Return the cached row as parsed Python, or None."""
    with mysql_session() as s:
        row = s.execute(text(f"SELECT * FROM {TABLE} WHERE article_id=:i"),
                        {"i": int(article_id)}).first()
    if not row:
        return None
    d = dict(row._mapping)
    try:
        report = json.loads(d["report_json"])
    except Exception:
        return None
    try:
        searches = json.loads(d.get("searches_json") or "[]")
    except Exception:
        searches = []
    return {
        "report": report,
        "searches": searches if isinstance(searches, list) else [],
        "meta": {
            "content_hash": d.get("content_hash") or "",
            "prompt_version": d.get("prompt_version") or "",
            "model": d.get("model") or "",
            "search_count": int(d.get("search_count") or 0),
            "input_tokens": int(d.get("input_tokens") or 0),
            "output_tokens": int(d.get("output_tokens") or 0),
            "elapsed_ms": int(d.get("elapsed_ms") or 0),
            "generated_at": d.get("generated_at"),
        },
    }


_UPSERT_SQL = f"""
    INSERT INTO {TABLE}
      (article_id, content_hash, prompt_version, model, report_json,
       searches_json, search_count, input_tokens, output_tokens,
       elapsed_ms, generated_at)
    VALUES (:article_id, :content_hash, :prompt_version, :model,
            :report_json, :searches_json, :search_count, :input_tokens,
            :output_tokens, :elapsed_ms, :generated_at)
    ON DUPLICATE KEY UPDATE
      content_hash=VALUES(content_hash),
      prompt_version=VALUES(prompt_version),
      model=VALUES(model),
      report_json=VALUES(report_json),
      searches_json=VALUES(searches_json),
      search_count=VALUES(search_count),
      input_tokens=VALUES(input_tokens),
      output_tokens=VALUES(output_tokens),
      elapsed_ms=VALUES(elapsed_ms),
      generated_at=VALUES(generated_at)
"""


def save(
    article_id: int,
    *,
    report: dict[str, Any],
    searches: list[dict[str, Any]],
    content_hash_value: str,
    model: str,
    prompt_version: str,
    search_count: int,
    input_tokens: int,
    output_tokens: int,
    elapsed_ms: int,
) -> None:
    now = clock.now_naive()
    payload = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
    search_payload = json.dumps(searches, ensure_ascii=False, separators=(",", ":"))
    with mysql_session() as s:
        s.execute(text(_UPSERT_SQL), {
            "article_id": int(article_id),
            "content_hash": content_hash_value,
            "prompt_version": prompt_version,
            "model": model,
            "report_json": payload,
            "searches_json": search_payload,
            "search_count": int(search_count),
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "elapsed_ms": int(elapsed_ms),
            "generated_at": now,
        })


def delete(article_id: int) -> bool:
    with mysql_session() as s:
        result = s.execute(text(f"DELETE FROM {TABLE} WHERE article_id=:i"),
                           {"i": int(article_id)})
        return bool(result.rowcount)


def freshness(
    row: dict[str, Any] | None,
    article: dict[str, Any],
    *,
    model: str,
    prompt_version: str,
    cache_days: int,
) -> dict[str, Any]:
    """Explain why a cached row is (not) reusable, in one small dict.

    The UI shows the reason on the stale badge (`body_changed`, `model_changed`,
    `prompt_changed`, `expired`), so it never has to guess.
    """
    if not row:
        return {"fresh": False, "reason": "missing"}
    meta = row["meta"]
    if meta.get("content_hash") != content_hash(article):
        return {"fresh": False, "reason": "body_changed"}
    if meta.get("prompt_version") != prompt_version:
        return {"fresh": False, "reason": "prompt_changed"}
    if meta.get("model") != model:
        return {"fresh": False, "reason": "model_changed"}
    generated = meta.get("generated_at")
    if isinstance(generated, datetime):
        if clock.now_naive() - generated > timedelta(days=max(cache_days, 1)):
            return {"fresh": False, "reason": "expired"}
    return {"fresh": True, "reason": "ok"}

