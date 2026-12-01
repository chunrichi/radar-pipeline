"""The close-reading agent: PydanticAI runtime + two tools + MiniMax output.

Event contract (consumed by `service.stream_deepread` and the SSE route):
    phase  {key, label}
    tool   {name, status, ...}
    read   {offset, end, total, has_more}
    search {query, results, error?, message?, total_unique}
    report {report, searches, usage, elapsed_ms, meta}
    error  {code, message, retryable, reset_at?}
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

from pydantic_ai import Agent, RunContext, ToolOutput
from pydantic_ai.messages import (
    FinalResultEvent,
    FunctionToolCallEvent,
    FunctionToolResultEvent,
)
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.run import AgentRunResultEvent
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

from .. import clock
from ..classifier import QuotaExhaustedError
from ..config import settings
from .models import DeepReadReport, RelatedItem, SearchHit
from .prompts import PROMPT_VERSION, build_instructions, build_user_prompt
from .search import DeepSeekSearch, SearchError, get_search_client


class DeepReadConfigError(Exception):
    code = "llm_not_configured"


# The phase rail is monotonic: a model that searches before reading, or reads
# again after searching, must not send the reader's progress bar backwards.
_PHASE_RANK = {"read": 0, "search": 1, "write": 2}


@dataclass
class DeepReadDeps:
    """Everything one run is allowed to know or spend."""

    article: dict[str, Any]
    content: str
    search_client: DeepSeekSearch | None = None
    max_searches: int = 2
    max_content: int = 60000
    chunk_chars: int = 12000
    reads: int = 0
    searches: int = 0
    read_until: int = 0
    search_log: list[dict[str, Any]] = field(default_factory=list)
    hits: dict[str, SearchHit] = field(default_factory=dict)
    search_errors: list[str] = field(default_factory=list)


def _payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or ""))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


async def read_article(
    ctx: RunContext[DeepReadDeps], offset: int = 0, limit: int = 0
) -> str:
    """读取文章正文的一段。文章很长，必须从 offset=0 开始分块读完。

    offset 是字符偏移，limit 是本次最多返回的字符数（上限由服务端决定）。
    返回 JSON：content 是正文片段，next_offset 是下一段起点（null 表示读完），
    has_more 表示后面是否还有内容，total_chars 是本次可读的总字符数。
    """
    deps = ctx.deps
    content = deps.content[: deps.max_content]
    total = len(content)
    if total == 0:
        return json.dumps(
            {"error": "article_empty", "message": "这篇文章没有可读正文，请依据摘要完成精读并在 limitations 中说明。"},
            ensure_ascii=False,
        )
    if deps.reads >= 6:
        return json.dumps(
            {"error": "read_budget_exhausted", "message": "正文读取次数已用完，请基于已读到的内容调用 final_result。"},
            ensure_ascii=False,
        )
    try:
        start = max(0, min(int(offset or 0), total))
    except (TypeError, ValueError):
        start = 0
    try:
        size = int(limit or deps.chunk_chars)
    except (TypeError, ValueError):
        size = deps.chunk_chars
    size = max(800, min(size, deps.chunk_chars))
    chunk = content[start:start + size]
    end = start + len(chunk)
    deps.reads += 1
    deps.read_until = max(deps.read_until, end)
    return json.dumps(
        {
            "offset": start,
            "next_offset": end if end < total else None,
            "offset_end": end,
            "total_chars": total,
            "source_total_chars": len(deps.content),
            "truncated": len(deps.content) > total,
            "has_more": end < total,
            "content": chunk,
        },
        ensure_ascii=False,
    )


async def search_web(
    ctx: RunContext[DeepReadDeps], query: str, reason: str = "", count: int = 0
) -> str:
    """按需联网检索与文章相关的资料（DeepSeek 搜索）。

    不是默认步骤。只有原文有一处关键术语/事实/版本/结论说不清，或内容值得
    扩展且会改变读者的下一步时才调用。reason 要写清是哪一种、卡在哪一句；
    没有理由的检索会被拒绝。query 用一句具体的检索词，一次只覆盖一个角度。
    返回 JSON：results 是去重后的结果列表（id/title/url/site/date/snippet/summary），
    error 非空表示这次搜索失败（不要重复重试同一查询）。每次运行最多 2 次
    （DEEPREAD_MAX_SEARCHES），多数精读应 0 次。
    """
    deps = ctx.deps
    if not deps.search_client or not deps.search_client.configured:
        message = "未配置 DeepSeek 搜索，跳过联网步骤。"
        deps.search_errors.append(message)
        return json.dumps({"error": "search_not_configured", "message": message}, ensure_ascii=False)
    q = " ".join(str(query or "").split())[:128]
    if not q:
        return json.dumps({"error": "empty_query", "message": "搜索词为空。"}, ensure_ascii=False)
    why = " ".join(str(reason or "").split())[:200]
    if len(why) < 6:
        return json.dumps({
            "error": "search_reason_required",
            "message": "先写清这次检索要解决原文的哪个不清楚之处，或要扩展什么；没有理由就不要搜。",
        }, ensure_ascii=False)
    if deps.searches >= deps.max_searches:
        return json.dumps(
            {
                "error": "search_budget_exhausted",
                "message": f"本次最多搜索 {deps.max_searches} 次，请基于已有结果继续。",
            },
            ensure_ascii=False,
        )
    try:
        n = max(1, min(int(count or settings.deepread_search_count), 8))
    except (TypeError, ValueError):
        n = settings.deepread_search_count
    deps.searches += 1
    try:
        hits = await deps.search_client.search(
            q, count=n, ori_question=str(deps.article.get("title") or "")[:128]
        )
    except SearchError as exc:
        message = exc.message
        deps.search_errors.append(message)
        deps.search_log.append({"query": q, "reason": why, "count": 0, "error": message, "hits": []})
        return json.dumps(
            {"error": exc.code, "message": message, "query": q, "reason": why}, ensure_ascii=False
        )
    except Exception as exc:  # never take the run down for a search failure
        message = f"搜索失败：{type(exc).__name__}"
        deps.search_errors.append(message)
        deps.search_log.append({"query": q, "reason": why, "count": 0, "error": message, "hits": []})
        return json.dumps({"error": "search_failed", "message": message, "query": q}, ensure_ascii=False)

    fresh: list[SearchHit] = []
    for hit in hits:
        if hit.url in deps.hits:
            continue
        hit.id = f"s{len(deps.hits) + 1}"
        deps.hits[hit.url] = hit
        fresh.append(hit)
    deps.search_log.append({
        "query": q,
        "reason": why,
        "count": len(fresh),
        "error": None,
        "hits": [h.model_dump() for h in fresh],
    })
    return json.dumps(
        {
            "query": q,
            "reason": why,
            "results": [
                {
                    "id": h.id,
                    "title": h.title,
                    "url": h.url,
                    "site": h.site,
                    "date": h.date,
                    "authority": h.authority,
                    "snippet": h.snippet,
                    "summary": h.summary,
                }
                for h in fresh
            ],
            "total_unique": len(deps.hits),
        },
        ensure_ascii=False,
    )


def model_name() -> str:
    return settings.deepread_model or settings.llm_model


def _model_settings() -> ModelSettings:
    kwargs: dict[str, Any] = {
        "max_tokens": settings.deepread_max_tokens,
        "timeout": max(settings.deepread_timeout_s, 60),
    }
    if settings.llm_thinking_effort:
        # MiniMax M3.1 takes reasoning_effort on the OpenAI-compatible wire.
        kwargs["extra_body"] = {"reasoning_effort": settings.llm_thinking_effort}
    return ModelSettings(**kwargs)


def build_model() -> OpenAIChatModel:
    if not settings.llm_api_key:
        raise DeepReadConfigError("未配置 LLM_API_KEY，无法运行精读。")
    provider = OpenAIProvider(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
    )
    return OpenAIChatModel(model_name(), provider=provider, settings=_model_settings())


def build_agent(search_available: bool) -> Agent[DeepReadDeps, DeepReadReport]:
    tools = [read_article]
    if search_available:
        tools.append(search_web)
    return Agent(
        build_model(),
        deps_type=DeepReadDeps,
        output_type=ToolOutput(DeepReadReport),
        tools=tools,
        retries=2,
        name="radar-deepread",
    )


def _finalize(
    report: DeepReadReport, deps: DeepReadDeps, search_available: bool
) -> DeepReadReport:
    report = report.tidy()
    valid = {h.url: h for h in deps.hits.values()}
    related: list[RelatedItem] = []
    seen: set[str] = set()
    for item in report.related:
        hit = valid.get(item.url)
        if not hit or item.url in seen:
            continue
        seen.add(item.url)
        related.append(item.model_copy(update={
            "title": item.title or hit.title,
            "site": item.site or hit.site,
            "date": item.date or hit.date,
        }))
    # The model is allowed to cite only what the tool actually returned. If it
    # cited nothing, fill the shelf with the strongest retrieved results so the
    # "延伸阅读" section is not empty after a successful search.
    if search_available and len(related) < 3:
        for hit in deps.hits.values():
            if hit.url in seen:
                continue
            seen.add(hit.url)
            related.append(RelatedItem(
                title=hit.title, url=hit.url, site=hit.site, date=hit.date,
                why="检索到的相关材料",
            ))
            if len(related) >= 4:
                break
    report.related = related[:6]

    limitations = list(report.limitations)
    if not search_available:
        limitations.append("未配置 DeepSeek 搜索，本次精读只基于原文。")
    elif deps.search_errors:
        limitations.append(f"联网检索未能完成：{deps.search_errors[0]}")
    elif deps.search_log and not deps.hits:
        limitations.append("联网检索没有返回可用结果，报告主要依据原文。")
    if len(deps.content) > deps.max_content:
        limitations.append(f"正文超过 {deps.max_content} 字，只读了前 {deps.max_content} 字。")
    elif deps.read_until < len(deps.content):
        limitations.append(f"正文未读完（读到 {deps.read_until}/{len(deps.content)} 字）。")
    report.limitations = list(dict.fromkeys(limitations))[:4]
    return report


def _usage(result: Any) -> dict[str, int]:
    try:
        usage = result.usage  # property in pydantic-ai 2.x
        if usage is None:
            return {}
    except Exception:
        return {}
    out: dict[str, int] = {}
    for key in ("requests", "tool_calls", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_write_tokens"):
        value = getattr(usage, key, 0)
        if isinstance(value, int):
            out[key] = value
    return out


async def stream_agent_events(
    article: dict[str, Any], *, search_client: DeepSeekSearch | None = None
) -> AsyncIterator[dict[str, Any]]:
    """Run the agent once and translate its events for the panel.

    The caller owns the cache and the final `done` event; this generator only
    emits phase/tool/read/search/report/error. Cancelling the consumer cancels
    the run through the context manager.
    """
    client = search_client if search_client is not None else get_search_client()
    search_available = bool(client and client.configured)
    content = str(article.get("content") or article.get("content_summary") or "")
    deps = DeepReadDeps(
        article=article,
        content=content,
        search_client=client,
        max_searches=settings.deepread_max_searches,
        max_content=settings.deepread_max_content_chars,
        chunk_chars=settings.deepread_read_chunk_chars,
    )
    try:
        agent = build_agent(search_available)
    except DeepReadConfigError as exc:
        yield {"type": "error", "code": exc.code, "message": str(exc), "retryable": False}
        return

    started = time.perf_counter()
    phase = "read"
    yield {"type": "phase", "key": "read", "label": "正在通读全文"}

    def phase_event(key: str, label: str) -> dict[str, Any] | None:
        nonlocal phase
        if phase == key:
            return None
        if _PHASE_RANK.get(key, 0) < _PHASE_RANK.get(phase, 0):
            return None
        phase = key
        return {"type": "phase", "key": key, "label": label}

    try:
        async with agent.run_stream_events(
            user_prompt=build_user_prompt(article, search_available=search_available),
            instructions=build_instructions(article, search_available=search_available),
            deps=deps,
            usage_limits=UsageLimits(request_limit=24, tool_calls_limit=24),
        ) as events:
            async for event in events:
                if isinstance(event, FunctionToolCallEvent):
                    name = event.part.tool_name
                    try:
                        args = event.part.args_as_dict()
                    except Exception:
                        args = event.part.args if isinstance(event.part.args, dict) else {}
                    if name == "read_article":
                        evt = phase_event("read", "正在通读全文")
                        if evt:
                            yield evt
                        yield {
                            "type": "tool", "name": "read_article", "status": "running",
                            "offset": args.get("offset", 0),
                        }
                    elif name == "search_web":
                        evt = phase_event("search", "正在检索相关材料")
                        if evt:
                            yield evt
                        yield {
                            "type": "tool", "name": "search_web", "status": "running",
                            "query": str(args.get("query") or ""),
                            "reason": str(args.get("reason") or ""),
                        }
                    elif name == "final_result":
                        evt = phase_event("write", "正在组织精读")
                        if evt:
                            yield evt
                elif isinstance(event, FunctionToolResultEvent):
                    name = event.part.tool_name
                    payload = _payload(getattr(event.part, "content", ""))
                    if name == "read_article" and payload:
                        yield {
                            "type": "read",
                            "offset": payload.get("offset", 0),
                            "end": payload.get("offset_end", 0),
                            "total": payload.get("total_chars", 0),
                            "has_more": bool(payload.get("has_more")),
                        }
                    elif name == "search_web":
                        yield {
                            "type": "search",
                            "query": payload.get("query", ""),
                            "reason": payload.get("reason", ""),
                            "results": payload.get("results", []) or [],
                            "error": payload.get("error"),
                            "message": payload.get("message", ""),
                            "total_unique": payload.get("total_unique", 0),
                        }
                elif isinstance(event, FinalResultEvent):
                    evt = phase_event("write", "正在组织精读")
                    if evt:
                        yield evt
                elif isinstance(event, AgentRunResultEvent):
                    report = _finalize(event.result.output, deps, search_available)
                    elapsed_ms = int((time.perf_counter() - started) * 1000)
                    yield {
                        "type": "report",
                        "report": report.model_dump(mode="json"),
                        "searches": deps.search_log,
                        "usage": _usage(event.result),
                        "elapsed_ms": elapsed_ms,
                        "meta": {
                            "model": model_name(),
                            "prompt_version": PROMPT_VERSION,
                            "search_count": len(deps.search_log),
                            "search_used": bool(deps.hits),
                            "read_chars": deps.read_until,
                            "content_chars": len(content),
                        },
                    }
                    return
    except QuotaExhaustedError as exc:
        reset_at = getattr(exc, "reset_at", None)
        yield {
            "type": "error",
            "code": "quota_exhausted",
            "message": str(exc),
            "retryable": False,
            "reset_at": clock.iso(reset_at) if reset_at else None,
        }
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print("[deepread] agent run failed:", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        yield {
            "type": "error",
            "code": "agent_failed",
            "message": f"精读没有完成（{type(exc).__name__}）。",
            "retryable": True,
        }

