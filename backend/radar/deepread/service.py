"""Glue between the agent, the cache and the API routes.

The API stays thin: it loads one article and iterates the events below. Cache
reads/writes are sync SQLAlchemy calls pushed to a worker thread so a long
agent run never blocks the event loop on MySQL.
"""
from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime
from typing import Any, AsyncIterator

from .. import clock
from ..classifier import read_quota_state
from ..config import settings
from . import store, visual
from .agent import model_name, stream_agent_events
from .prompts import PROMPT_VERSION
from .search import SearchError, get_search_client


def enabled() -> bool:
    return bool(settings.deepread_enabled)


def _quota_payload() -> dict[str, Any] | None:
    state = read_quota_state()
    if not state:
        return None
    out = dict(state)
    reset_at = out.get("reset_at")
    if isinstance(reset_at, str):
        parsed = clock.parse(reset_at)
        out["reset_at"] = clock.iso(parsed) if parsed else reset_at
    elif isinstance(reset_at, datetime):
        out["reset_at"] = clock.iso(reset_at)
    return out


def status() -> dict[str, Any]:
    quota = _quota_payload()
    return {
        "enabled": enabled(),
        "configured": bool(settings.llm_api_key),
        "model": model_name(),
        "prompt_version": PROMPT_VERSION,
        "search_configured": bool(settings.deepseek_api_key),
        "max_searches": settings.deepread_max_searches,
        "cache_days": settings.deepread_cache_days,
        "visual_available": bool(settings.deepread_visual_enabled and visual.available()),
        "visual_provider": "archify",
        "quota": quota,
    }


def _meta_with_freshness(row: dict[str, Any], freshness: dict[str, Any]) -> dict[str, Any]:
    meta = dict(row.get("meta") or {})
    generated = meta.get("generated_at")
    if isinstance(generated, datetime):
        meta["generated_at"] = clock.iso(generated)
    meta["fresh"] = bool(freshness.get("fresh"))
    meta["cached"] = True
    meta["stale_reason"] = freshness.get("reason")
    meta["model"] = meta.get("model") or model_name()
    meta["prompt_version"] = meta.get("prompt_version") or PROMPT_VERSION
    return meta


def get_cached(article: dict[str, Any]) -> dict[str, Any] | None:
    """The cached report for this article, with freshness already decided."""
    try:
        row = store.load(int(article["id"]))
    except Exception as exc:
        print(f"[deepread] cache read failed: {exc}", file=sys.stderr)
        return None
    if not row:
        return None
    freshness = store.freshness(
        row,
        article,
        model=model_name(),
        prompt_version=PROMPT_VERSION,
        cache_days=settings.deepread_cache_days,
    )
    return {
        "report": row["report"],
        "searches": row.get("searches") or [],
        "meta": _meta_with_freshness(row, freshness),
    }


def render_visual(article: dict[str, Any]) -> dict[str, Any]:
    """Build the on-demand Archify edition from the cached report.

    Deliberately outside the agent run: no model call, no queue, and a missing
    Archify installation is a capability flag rather than a failed reading.
    """
    cached = get_cached(article)
    if not cached:
        raise visual.VisualMissing("这篇文章还没有精读。")
    return visual.generate_for_cached(article, cached)


def save_cached(
    article: dict[str, Any],
    *,
    report: dict[str, Any],
    searches: list[dict[str, Any]],
    usage: dict[str, int],
    elapsed_ms: int,
) -> None:
    store.save(
        int(article["id"]),
        report=report,
        searches=searches,
        content_hash_value=store.content_hash(article),
        model=model_name(),
        prompt_version=PROMPT_VERSION,
        search_count=len(searches),
        input_tokens=int(usage.get("input_tokens") or 0),
        output_tokens=int(usage.get("output_tokens") or 0),
        elapsed_ms=int(elapsed_ms),
    )


def _cached_events(cached: dict[str, Any]) -> list[dict[str, Any]]:
    meta = cached["meta"]
    return [
        {
            "type": "report",
            "report": cached["report"],
            "searches": cached.get("searches") or [],
            "usage": {
                "input_tokens": int(meta.get("input_tokens") or 0),
                "output_tokens": int(meta.get("output_tokens") or 0),
            },
            "elapsed_ms": int(meta.get("elapsed_ms") or 0),
            "cached": True,
            "meta": meta,
        },
        {
            "type": "done",
            "cached": True,
            "elapsed_ms": 0,
            "saved": True,
            "generated_at": meta.get("generated_at"),
        },
    ]


async def stream_deepread(
    article: dict[str, Any], *, force: bool = False
) -> AsyncIterator[dict[str, Any]]:
    """One run as a sequence of JSON events. The API maps these to SSE."""
    article_id = int(article["id"])
    search_configured = bool(settings.deepseek_api_key)
    yield {
        "type": "meta",
        "article_id": article_id,
        "model": model_name(),
        "prompt_version": PROMPT_VERSION,
        "search_configured": search_configured,
        "cached": False,
    }

    if not enabled():
        yield {
            "type": "error",
            "code": "deepread_disabled",
            "message": "精读功能已关闭（DEEPREAD_ENABLED=0）。",
            "retryable": False,
        }
        return
    if not settings.llm_api_key:
        yield {
            "type": "error",
            "code": "llm_not_configured",
            "message": "未配置 LLM_API_KEY，无法运行精读。",
            "retryable": False,
        }
        return
    quota = _quota_payload()
    if quota:
        yield {
            "type": "error",
            "code": "quota_exhausted",
            "message": quota.get("message") or "MiniMax 额度已用完，精读暂时不可用。",
            "retryable": False,
            "reset_at": quota.get("reset_at"),
        }
        return

    if not force:
        cached = await asyncio.to_thread(get_cached, article)
        if cached and cached["meta"].get("fresh"):
            for event in _cached_events(cached):
                yield event
            return

    started = time.perf_counter()
    report_event: dict[str, Any] | None = None
    try:
        async with asyncio.timeout(settings.deepread_timeout_s + 60):
            async for event in stream_agent_events(article):
                if event.get("type") == "report":
                    report_event = event
                    continue
                yield event
                if event.get("type") == "error":
                    return
    except TimeoutError:
        yield {
            "type": "error",
            "code": "timeout",
            "message": "精读超时（模型或搜索没有在限定时间内返回）。",
            "retryable": True,
        }
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # defensive: the generator should have caught its own
        print(f"[deepread] stream failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        yield {
            "type": "error",
            "code": "agent_failed",
            "message": f"精读没有完成（{type(exc).__name__}）。",
            "retryable": True,
        }
        return

    if not report_event:
        yield {
            "type": "error",
            "code": "agent_empty",
            "message": "这次没有生成报告，请重试。",
            "retryable": True,
        }
        return

    elapsed_ms = int((time.perf_counter() - started) * 1000) or int(report_event.get("elapsed_ms") or 0)
    warning = None
    saved = False
    try:
        await asyncio.to_thread(
            save_cached,
            article,
            report=report_event["report"],
            searches=report_event.get("searches") or [],
            usage=report_event.get("usage") or {},
            elapsed_ms=elapsed_ms,
        )
        saved = True
    except Exception as exc:
        print(f"[deepread] cache write failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        warning = "报告已生成，但没有写入缓存；下次打开会重新精读。"

    report_event["elapsed_ms"] = elapsed_ms
    report_event["cached"] = False
    report_event["meta"] = {
        **(report_event.get("meta") or {}),
        "generated_at": clock.iso(clock.now()),
        "fresh": True,
        "stale_reason": "ok",
        "saved": saved,
    }
    yield report_event
    yield {
        "type": "done",
        "cached": False,
        "saved": saved,
        "elapsed_ms": elapsed_ms,
        "usage": report_event.get("usage") or {},
        "generated_at": report_event["meta"]["generated_at"],
        **({"warning": warning} if warning else {}),
    }


class SearchRequestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def search_related(query: str, count: int | None = None) -> list[dict[str, Any]]:
    """Ad-hoc web search from the panel; no LLM call, no cache."""
    client = get_search_client()
    if not client.configured:
        raise SearchRequestError("search_not_configured", "未配置 DeepSeek 搜索密钥。")
    try:
        hits = await client.search(query, count=count or settings.deepread_search_count)
    except SearchError as exc:
        raise SearchRequestError(exc.code, exc.message) from exc
    return [
        {
            "id": f"s{i + 1}",
            "title": h.title,
            "url": h.url,
            "site": h.site,
            "date": h.date,
            "authority": h.authority,
            "rerank": h.rerank,
            "snippet": h.snippet,
            "summary": h.summary,
        }
        for i, h in enumerate(hits)
    ]

