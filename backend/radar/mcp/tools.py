"""The MCP surface for the radar pipeline: tools, resources and prompts.

`server.py` publishes the four module-level lists at the bottom of this file.
Every handler delegates to the existing FastAPI business functions in
`radar.api` — no SQL is copied here, so the dashboard and the MCP clients can
never disagree about what "unread" or "eligible" means.

Two rules keep that seam clean:

  * `radar.api` is imported *inside* each handler, never at module scope.
    `api.py` mounts the MCP HTTP endpoint on its own app at import time, so a
    top-level `from radar import api` here would be a circular import — and it
    is also what lets tests monkeypatch `radar.api.<fn>` and have the change
    seen by a call made later;
  * every failure becomes `ToolError`. A `fastapi.HTTPException` is flattened
    to ``HTTP <status>: <detail>`` (dict details are JSON-encoded, so quota
    errors keep their fields); anything else is
    ``<ExceptionType>: <first line>`` truncated to 300 chars. The protocol
    layer turns `ToolError` into an ``isError: true`` result instead of leaking
    FastAPI into JSON-RPC.

Tool output is deliberately compact: list/search/cluster/briefing responses go
through `_compact_article`, which keeps the fields a reader/model needs and
drops the megabyte-scale bodies, so a 30-item search stays a normal tool
result. The one tool that needs the body (`radar_get_article`) truncates it and
says so.
"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any

from .types import Prompt, Resource, ResourceTemplate, Tool, ToolError

# Fields a list/search/cluster/briefing item keeps. Everything else — above all
# `content` and the raw English `summary` — is dropped by `_compact_article`.
_ARTICLE_FIELDS = (
    "id", "title", "source", "category", "link", "pub_date",
    "summary_zh", "recommendation", "rank_score", "attention_score",
    "novelty_signal", "topic_heat", "audience_tags", "tags",
    "cluster_hint", "cluster_label",
)

_SORTABLE = ("rank_score", "rec", "attention", "novelty", "heat", "pub_date")

_ERROR_LIMIT = 300          # chars kept from a non-HTTP exception
_TASK_ERROR_LIMIT = 500     # chars kept from a task/attempt `error` column
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# ----- shared helpers -----

def _is_empty(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return False


def _compact_article(item: Any) -> dict[str, Any]:
    """The shared projection for every article-shaped payload on the surface."""
    if not isinstance(item, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _ARTICLE_FIELDS:
        value = item.get(key)
        if _is_empty(value):
            continue
        out[key] = value
    return out


def _snippet(item: dict[str, Any], chars: int = 160) -> str:
    """One readable line drawn from the Chinese summary (falling back to raw)."""
    for key in ("summary_zh", "summary", "content_summary"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            text = " ".join(value.split())
            return text[:chars] + ("…" if len(text) > chars else "")
    return ""


def _error_text(exc: BaseException) -> str:
    """Render an api-layer failure as a single readable line."""
    status = getattr(exc, "status_code", None)
    detail = getattr(exc, "detail", None)
    if isinstance(status, int) and detail is not None:
        if isinstance(detail, (dict, list)):
            try:
                body = json.dumps(detail, ensure_ascii=False)
            except (TypeError, ValueError):
                body = str(detail)
        else:
            body = str(detail)
        return f"HTTP {status}: {body}"
    text = str(exc).strip()
    first = text.splitlines()[0] if text else ""
    name = type(exc).__name__
    message = f"{name}: {first}" if first else name
    return message[:_ERROR_LIMIT]


def _invoke(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Call into `radar.api`, turning any exception into a visible ToolError."""
    try:
        return fn(*args, **kwargs)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001 - this is the network/DB boundary
        raise ToolError(_error_text(exc)) from None


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):  # NaN / inf cannot be a SQL threshold
        return default
    return number


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    return max(low, min(high, _as_int(value, default)))


def _positive_int(value: Any, field: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ToolError(f"{field} 必须是正整数，收到：{value!r}") from None
    if number <= 0:
        raise ToolError(f"{field} 必须是正整数，收到：{value!r}")
    return number


def _date_string(value: Any, field: str = "date") -> str:
    text = str(value or "").strip()
    if not _DATE_RE.match(text):
        raise ToolError(f"{field} 必须是 YYYY-MM-DD 格式的日期，收到：{text!r}")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ToolError(f"{field} 不是合法日期：{text}") from None
    return text


def _sort_value(value: Any) -> str:
    candidate = _opt_str(value)
    return candidate if candidate in _SORTABLE else "rank_score"


def _trim_error(row: Any) -> Any:
    """Copy one task/attempt row, keeping its `error` column readable."""
    if not isinstance(row, dict):
        return row
    error = row.get("error")
    if isinstance(error, str) and len(error) > _TASK_ERROR_LIMIT:
        row = dict(row)
        row["error"] = error[:_TASK_ERROR_LIMIT] + "…"
    return row


def _stats_blocks() -> dict[str, Any]:
    """health + stats + pipeline_health + quota, each degrading on its own."""
    from radar import api

    blocks: dict[str, Any] = {}
    for label, attr in (
        ("health", "health"),
        ("stats", "stats"),
        ("pipeline_health", "pipeline_health"),
        ("quota", "quota_status"),
    ):
        fn = getattr(api, attr, None)
        if fn is None:
            blocks[label] = {"error": f"api.{attr} 不可用"}
            continue
        try:
            blocks[label] = fn()
        except Exception as exc:  # noqa: BLE001 - partial results by design
            blocks[label] = {"error": _error_text(exc)}
    return blocks


# ----- readonly tool handlers -----

def _tool_search_articles(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    q = _opt_str(args.get("q"))
    if not q:
        raise ToolError("q 不能为空：请提供要搜索的关键词。")
    limit = _clamp_int(args.get("limit"), 1, 30, 10)
    result = _invoke(
        api.articles_search,
        q=q,
        ai=1 if _as_bool(args.get("ai")) else 0,
        source=_opt_str(args.get("source")),
        category=_opt_str(args.get("category")),
        limit=limit,
    )
    result = result if isinstance(result, dict) else {}
    items = [_compact_article(item) for item in (result.get("items") or [])]
    return {
        "q": result.get("q") or q,
        "engine": result.get("engine"),
        "quota_blocked": bool(result.get("quota_blocked")),
        "terms": result.get("terms") or [],
        "count": len(items),
        "items": items,
    }


def _tool_list_articles(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    sort = _sort_value(args.get("sort"))
    limit = _clamp_int(args.get("limit"), 1, 50, 15)
    min_rec = max(0.0, _as_float(args.get("min_rec"), 0.0))
    rows = _invoke(
        api.list_articles,
        source=_opt_str(args.get("source")),
        category=_opt_str(args.get("category")),
        min_rec=min_rec,
        limit=limit,
        sort=sort,
    )
    items = [_compact_article(row) for row in (rows or [])]
    return {"sort": sort, "count": len(items), "items": items}


def _tool_get_article(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    article_id = _positive_int(args.get("article_id"), "article_id")
    include_content = _as_bool(args.get("include_content", True))
    content_chars = _clamp_int(args.get("content_chars"), 1000, 40000, 12000)
    item = _invoke(api.get_article, article_id)
    item = item if isinstance(item, dict) else {}
    out = _compact_article(item)
    if include_content:
        content = item.get("content")
        content = "" if content is None else str(content)
        out["content_total_chars"] = len(content)
        if len(content) > content_chars:
            out["content"] = content[:content_chars]
            out["content_truncated"] = True
        else:
            out["content"] = content
    return out


def _tool_briefing(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    raw_date = _opt_str(args.get("date"))
    date_str = _date_string(raw_date) if raw_date else None
    limit = _clamp_int(args.get("limit"), 1, 40, 12)
    include_script = _as_bool(args.get("include_script", True))

    feed = _invoke(api.briefing_feed, date=date_str, limit=limit)
    feed = feed if isinstance(feed, dict) else {}
    items = [_compact_article(item) for item in (feed.get("items") or [])]
    resolved_date = feed.get("date") or date_str

    out: dict[str, Any] = {
        "date": resolved_date,
        "source": feed.get("source"),
        "rule": feed.get("rule"),
        "count": len(items),
        "sources": feed.get("sources") or {},
        "sources_warn": feed.get("sources_warn"),
        "items": items,
    }
    if include_script:
        script = _invoke(api.briefing_script, date=resolved_date)
        script = script if isinstance(script, dict) else {}
        out["script"] = {
            "date": script.get("date") or resolved_date,
            "available": bool(script.get("available")),
            "chars": _as_int(script.get("chars"), 0),
            "text": script.get("text") or "",
        }
    audio = _invoke(api.briefing_audio_status, date=resolved_date)
    audio = audio if isinstance(audio, dict) else {}
    audio_out: dict[str, Any] = {
        "date": audio.get("date") or resolved_date,
        "available": bool(audio.get("available")),
    }
    for key in ("generated_at", "feed_count", "voice_id",
                "chunk_count", "audio_bytes", "selection"):
        if audio.get(key) is not None:
            audio_out[key] = audio[key]
    out["audio"] = audio_out
    return out


def _tool_clusters(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    limit = _clamp_int(args.get("limit"), 1, 30, 10)
    min_members = _clamp_int(args.get("min_members"), 1, 50, 2)
    rows = _invoke(
        api.articles_clusters,
        source=_opt_str(args.get("source")),
        category=_opt_str(args.get("category")),
        limit=limit,
        min_members=min_members,
    )
    items = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        entry: dict[str, Any] = {
            "cluster_key": row.get("cluster_key"),
            "cluster_label": row.get("cluster_label"),
            "member_count": row.get("member_count"),
            "best": _compact_article(row.get("best")),
        }
        if row.get("last_seen_at"):
            entry["last_seen_at"] = row["last_seen_at"]
        items.append(entry)
    return {"count": len(items), "items": items}


def _tool_stats(args: dict[str, Any]) -> dict[str, Any]:
    return _stats_blocks()


def _tool_analytics(args: dict[str, Any]) -> dict[str, Any]:
    from radar import analytics, api

    days = _clamp_int(
        args.get("days"), analytics.WINDOW_MIN, analytics.WINDOW_MAX, 30,
    )
    return _invoke(api.analytics_state, days=days)


def _tool_list_tasks(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    limit = _clamp_int(args.get("limit"), 1, 100, 10)
    rows = _invoke(
        api.list_tasks,
        limit=limit,
        status=_opt_str(args.get("status")),
        source=_opt_str(args.get("source")),
        kind=_opt_str(args.get("kind")),
    )
    items = [_trim_error(row) for row in (rows or [])]
    return {"count": len(items), "items": items}


def _tool_get_task(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    task_id = _positive_int(args.get("task_id"), "task_id")
    detail = _invoke(api.get_task, task_id)
    if not isinstance(detail, dict):
        return {"task": detail}
    out = {**detail, "task": _trim_error(detail.get("task"))}
    for key in ("attempts", "items"):
        if isinstance(out.get(key), list):
            out[key] = [_trim_error(row) for row in out[key]]
    return out


# ----- write tool handlers (gated behind MCP_ALLOW_ACTIONS) -----

def _tool_trigger_fetch(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    source = _opt_str(args.get("source")) or "SAP-RSS"
    limit_per_feed = _clamp_int(args.get("limit_per_feed"), 1, 200, 50)
    days_lookback = _clamp_int(args.get("days_lookback"), 1, 365, 30)
    request = _invoke(
        api.FetchRequest,
        source=source,
        limit_per_feed=limit_per_feed,
        days_lookback=days_lookback,
    )
    result = _invoke(api.trigger_fetch, request)
    out = dict(result) if isinstance(result, dict) else {"result": result}
    out["message"] = (
        f"已触发抓取：source={source}，每 feed 最多 {limit_per_feed} 条，"
        f"回看 {days_lookback} 天。抓取会访问外网 RSS，结果稍后见任务列表。"
    )
    return out


def _tool_trigger_classify(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    source = _opt_str(args.get("source"))
    if not source:
        raise ToolError("source 必填：例如 SAP-RSS、Vibe-Coding。")
    limit = _clamp_int(args.get("limit"), 1, 200, 20)
    request = _invoke(
        api.ClassifyRequest,
        source=source,
        limit=limit,
        only_unclassified=_as_bool(args.get("only_unclassified", True)),
        require_content=_as_bool(args.get("require_content", False)),
        upgrade_stale=_as_bool(args.get("upgrade_stale", False)),
    )
    result = _invoke(api.trigger_classify, request)
    out = dict(result) if isinstance(result, dict) else {"result": result}
    out["message"] = (
        f"已触发分类：source={source}，最多 {limit} 条。"
        "分类会调用 LLM 并消耗额度，结果稍后见任务列表。"
    )
    return out


def _tool_trigger_rule(args: dict[str, Any]) -> dict[str, Any]:
    from radar import api

    rule_id = _opt_str(args.get("rule_id"))
    if not rule_id:
        raise ToolError("rule_id 必填：例如 fetch-SAP-RSS、classify-SAP-RSS。")
    result = _invoke(api.workflows_trigger, rule_id)
    return result if isinstance(result, dict) else {"result": result}


# ----- resources -----

def _briefing_markdown(feed: dict[str, Any], script: dict[str, Any] | None = None) -> str:
    date = feed.get("date") or ""
    lines = [f"# 雷达早报 {date}".rstrip(), ""]
    meta: list[str] = []
    if feed.get("source"):
        meta.append(f"选集来源：{feed['source']}")
    if feed.get("rule"):
        meta.append(f"选集规则：{feed['rule']}")
    sources = feed.get("sources")
    if isinstance(sources, dict) and sources:
        mix = "、".join(f"{name}×{count}" for name, count in sources.items())
        meta.append(f"来源构成：{mix}")
    if meta:
        lines.extend(f"- {line}" for line in meta)
        lines.append("")
    if feed.get("sources_warn"):
        lines.extend([f"> 注意：{feed['sources_warn']}", ""])

    lines.extend(["## 今日条目", ""])
    items = feed.get("items") or []
    if not items:
        lines.extend(["（今日早报暂无条目。）", ""])
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "（无标题）").strip()
        link = item.get("link")
        head = f"[{title}]({link})" if link else title
        snippet = _snippet(item)
        lines.append(f"{index}. {head}" + (f" — {snippet}" if snippet else ""))
    lines.append("")

    if script and script.get("available") and script.get("text"):
        lines.extend(["## 播报文稿", "", str(script["text"]).strip(), ""])
    return "\n".join(lines).rstrip() + "\n"


def _article_markdown(item: dict[str, Any]) -> str:
    title = str(item.get("title") or "（无标题）").strip()
    lines = [f"# {title}", ""]
    meta: list[str] = []
    for label, key in (("来源", "source"), ("分类", "category"), ("发布时间", "pub_date")):
        if item.get(key):
            meta.append(f"{label}：{item[key]}")
    if meta:
        lines.extend([" · ".join(meta), ""])
    if item.get("link"):
        lines.extend([f"原文链接：{item['link']}", ""])
    scores: list[str] = []
    for label, key in (("推荐度", "recommendation"), ("排序分", "rank_score"),
                       ("关注度", "attention_score")):
        value = item.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            scores.append(f"{label} {value:.2f}")
    if scores:
        lines.extend([" · ".join(scores), ""])
    summary = _snippet(item, chars=10_000)
    if summary:
        lines.extend(["## 摘要", "", summary, ""])
    content = item.get("content")
    lines.extend(["## 原文", ""])
    lines.append(str(content).strip() if content else "（尚未抓取到原文。）")
    return "\n".join(lines).rstrip() + "\n"


def _resource_briefing_today() -> str:
    from radar import api

    feed = _invoke(api.briefing_feed, date=None, limit=12)
    feed = feed if isinstance(feed, dict) else {}
    date_str = feed.get("date")
    script = None
    try:
        script = api.briefing_script(date=date_str) if date_str else None
    except Exception:  # noqa: BLE001 - the script is a bonus section
        script = None
    return _briefing_markdown(feed, script if isinstance(script, dict) else None)


def _resource_stats() -> str:
    blocks = _stats_blocks()
    return json.dumps(blocks, ensure_ascii=False, indent=2, default=str)


def _template_article(variables: dict[str, str]) -> str:
    from radar import api

    raw_id = (variables or {}).get("article_id")
    article_id = _positive_int(raw_id, "article_id")
    item = _invoke(api.get_article, article_id)
    return _article_markdown(item if isinstance(item, dict) else {})


def _template_briefing(variables: dict[str, str]) -> str:
    from radar import api

    date_str = _date_string((variables or {}).get("date"))
    feed = _invoke(api.briefing_feed, date=date_str, limit=12)
    feed = feed if isinstance(feed, dict) else {"date": date_str}
    try:
        script = api.briefing_script(date=date_str)
    except Exception:  # noqa: BLE001 - the script is a bonus section
        script = None
    return _briefing_markdown(feed, script if isinstance(script, dict) else None)


# ----- prompts -----

def _prompt_message(text: str) -> list[dict[str, Any]]:
    return [{"role": "user", "content": {"type": "text", "text": text}}]


def _prompt_daily_digest(args: dict[str, str]) -> list[dict[str, Any]]:
    return _prompt_message(
        "请先读取资源 radar://briefing/today（或调用工具 radar_briefing，"
        "date 留空取今天、include_script=true），基于今日早报写一份中文摘要，"
        "严格使用下面结构：\n"
        "1. 今日概览：2-3 句话说明今天这批文章的整体主题与来源分布；\n"
        "2. 重点 5 条：每条给出 [标题](链接) 和一句「为什么重要」，链接必须来自早报条目；\n"
        "3. 趋势观察：跨条目的共同趋势、新出现的话题或反复出现的公司/人物；\n"
        "4. 建议先读：挑 1 篇说明理由。\n"
        "如果早报为空或条目不足 5 条，如实说明，并可用 radar_list_articles "
        "补充最近文章；不要编造未出现在工具结果里的内容。"
    )


def _prompt_topic_focus(args: dict[str, str]) -> list[dict[str, Any]]:
    topic = _opt_str((args or {}).get("topic"))
    if not topic:
        raise ToolError("topic 是必填参数：请给出要聚焦的主题。")
    return _prompt_message(
        f"请围绕主题「{topic}」做一次聚焦梳理：\n"
        f"1. 先调用工具 radar_search_articles(q=\"{topic}\", ai=true) 检索；"
        "ai=true 会用 LLM 扩词并重排（额度耗尽时会自动降级为普通检索，"
        "此时按关键词结果继续）；\n"
        "2. 如果结果偏少或太旧，再用 radar_list_articles 查看最近的相关文章；\n"
        "3. 输出：该主题的核心进展、2-3 个代表观点（每个保留标题与链接）、"
        "以及值得继续追踪的线索。\n"
        "只依据工具返回的内容归纳；引用时保留原文链接，不要杜撰来源。"
    )


def _prompt_article_review(args: dict[str, str]) -> list[dict[str, Any]]:
    article_id = _opt_str((args or {}).get("article_id"))
    if not article_id:
        raise ToolError("article_id 是必填参数：请给出要点评的文章 id。")
    return _prompt_message(
        f"请先调用工具 radar_get_article(article_id={article_id}, "
        "include_content=true)，读完文章全文后做一份批判性点评：\n"
        "1. 一句话核心主张；\n"
        "2. 证据与论证强度：哪些是事实、数据或一手来源，哪些只是推测或营销话术；\n"
        "3. 遗漏与可疑点：作者回避了什么，结论是否被证据支撑；\n"
        "4. 新意：与同类文章相比提供了什么新信息；\n"
        "5. 结论：是否值得精读，给 0-10 分并说明理由。\n"
        "只依据全文内容评价，不要编造细节；如果 content 为空（原文未抓取），"
        "请直接说明无法点评全文并建议换一篇。"
    )


# ----- published surface -----

TOOLS: list[Tool] = [
    Tool(
        name="radar_search_articles",
        title="搜索文章",
        description=(
            "按关键词搜索雷达收录的文章（标题/摘要/中文摘要）。ai=true 时用 LLM "
            "扩词并重排，效果更好但会消耗额度（额度耗尽自动降级为关键词检索）。"
            "只读，不修改任何数据。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "q": {
                    "type": "string",
                    "description": "搜索关键词（必填）。中英文均可；ai=true 时模型会扩展同义概念。",
                },
                "ai": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否用 LLM 扩词并重排结果。会调用 LLM、消耗额度；额度耗尽时自动退回关键词检索。",
                },
                "source": {
                    "type": "string",
                    "description": "按来源过滤，例如 SAP-RSS、Vibe-Coding；不传则搜索全部来源。",
                },
                "category": {
                    "type": "string",
                    "description": "按分类过滤（精确匹配）；不传则搜索全部分类。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 10,
                    "description": "返回条数，1..30，超出会被钳制。",
                },
            },
            "required": ["q"],
        },
        handler=_tool_search_articles,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_list_articles",
        title="浏览文章列表",
        description=(
            "按指定排序浏览已分类的雷达文章列表，可按来源/分类过滤。只读，"
            "不修改任何数据。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "sort": {
                    "type": "string",
                    "enum": list(_SORTABLE),
                    "default": "rank_score",
                    "description": (
                        "排序字段：rank_score 综合排序（默认）、rec 推荐度、"
                        "attention 关注度、novelty 新颖度、heat 话题热度、"
                        "pub_date 发布时间。"
                    ),
                },
                "source": {
                    "type": "string",
                    "description": "按来源过滤，例如 SAP-RSS、Vibe-Coding；不传则全部来源。",
                },
                "category": {
                    "type": "string",
                    "description": "按分类过滤（精确匹配）；不传则全部分类。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 15,
                    "description": "返回条数，1..50，超出会被钳制。",
                },
                "min_rec": {
                    "type": "number",
                    "default": 0.0,
                    "description": "最低推荐度阈值（0..1），0 表示不过滤。",
                },
            },
        },
        handler=_tool_list_articles,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_get_article",
        title="读取文章详情",
        description=(
            "读取单篇文章的元数据、摘要与正文。正文很长时按 content_chars 截断并"
            "标注 content_truncated；include_content=false 时只返回元数据。只读。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "article_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "文章 id（articles.id，正整数）。",
                },
                "include_content": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否返回正文全文；false 时只返回精简字段。",
                },
                "content_chars": {
                    "type": "integer",
                    "minimum": 1000,
                    "maximum": 40000,
                    "default": 12000,
                    "description": (
                        "正文最多返回多少字符（1000..40000，超出钳制）；"
                        "超出部分截断并标注 content_truncated/content_total_chars。"
                    ),
                },
            },
            "required": ["article_id"],
        },
        handler=_tool_get_article,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_briefing",
        title="读取每日早报",
        description=(
            "读取每日早报：今日（或指定日期 YYYY-MM-DD）的选集条目、来源构成、"
            "播报文稿与音频状态。条目已精简为列表字段。只读。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "pattern": r"^\d{4}-\d{2}-\d{2}$",
                    "description": "日期 YYYY-MM-DD；不传则为今天。",
                },
                "include_script": {
                    "type": "boolean",
                    "default": True,
                    "description": "是否带上播报文稿（script 字段）；false 时省略。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 40,
                    "default": 12,
                    "description": "最多返回多少条早报条目，1..40。",
                },
            },
        },
        handler=_tool_briefing,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_clusters",
        title="浏览同话题聚类",
        description=(
            "浏览同话题聚类：每个聚类给出最佳文章、成员数与标签，"
            "可按来源/分类过滤。只读。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "按来源过滤，例如 SAP-RSS、Vibe-Coding；不传则全部来源。",
                },
                "category": {
                    "type": "string",
                    "description": "按分类过滤（精确匹配）；不传则全部分类。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 30,
                    "default": 10,
                    "description": "最多返回多少个聚类，1..30。",
                },
                "min_members": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 2,
                    "description": "聚类最少成员数，默认 2（至少两条同话题）。",
                },
            },
        },
        handler=_tool_clusters,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_stats",
        title="雷达运行状态",
        description=(
            "一次读取雷达的整体状态：健康检查、文章统计、管线各阶段状态与 LLM "
            "额度。每个块独立降级，某块失败时只在该块返回 error。只读。"
        ),
        input_schema={"type": "object", "properties": {}},
        handler=_tool_stats,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_analytics",
        title="读取统计页数据",
        description="读取统计页的聚合数据（按天窗口，合法区间 7..90 天）。只读。",
        input_schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 7,
                    "maximum": 90,
                    "default": 30,
                    "description": "统计窗口天数，7..90，超出会被钳制。",
                },
            },
        },
        handler=_tool_analytics,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_list_tasks",
        title="任务列表",
        description=(
            "最近的任务（抓取/分类/聚类等）列表，可按状态、来源、类型过滤；"
            "超长错误文本会被截断。只读。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 10,
                    "description": "返回条数，1..100，超出会被钳制。",
                },
                "status": {
                    "type": "string",
                    "description": "按任务状态过滤，例如 done、running、error、pending。",
                },
                "source": {
                    "type": "string",
                    "description": "按来源过滤，例如 SAP-RSS、Vibe-Coding。",
                },
                "kind": {
                    "type": "string",
                    "description": "按任务类型过滤，例如 fetch、classify、cluster、attention。",
                },
            },
        },
        handler=_tool_list_tasks,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_get_task",
        title="任务详情",
        description=(
            "读取单个任务的详情：状态、失败原因、尝试记录与条目结果；"
            "超长错误文本会被截断到 500 字。只读。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "任务 id（tasks.id，正整数）。",
                },
            },
            "required": ["task_id"],
        },
        handler=_tool_get_task,
        read_only=True,
        requires_actions=False,
    ),
    Tool(
        name="radar_trigger_fetch",
        title="触发抓取（写操作）",
        description=(
            "【写操作，默认不广告】立即触发一次 RSS 抓取并写入数据库。"
            "会访问外网 RSS 源，仅当用户明确要求抓取时调用。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "default": "SAP-RSS",
                    "description": "要抓取的来源，例如 SAP-RSS、Vibe-Coding；默认 SAP-RSS。",
                },
                "limit_per_feed": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 50,
                    "description": "每个 feed 最多抓取条数，1..200，超出会被钳制。",
                },
                "days_lookback": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 365,
                    "default": 30,
                    "description": "回看天数，1..365，超出会被钳制。",
                },
            },
        },
        handler=_tool_trigger_fetch,
        read_only=False,
        requires_actions=True,
    ),
    Tool(
        name="radar_trigger_classify",
        title="触发分类（写操作）",
        description=(
            "【写操作，默认不广告】立即触发一次文章分类。会调用 LLM 并消耗 Token "
            "额度（额度耗尽会返回可读错误），仅当用户明确要求分类时调用。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "要分类的来源（必填），例如 SAP-RSS、Vibe-Coding。",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 20,
                    "description": "本次最多分类多少条，1..200，超出会被钳制。",
                },
                "only_unclassified": {
                    "type": "boolean",
                    "default": True,
                    "description": "只处理尚未分类的文章（默认 true）。",
                },
                "require_content": {
                    "type": "boolean",
                    "default": False,
                    "description": "只分类已抓到原文的文章（默认 false，允许按摘要分类）。",
                },
                "upgrade_stale": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否重跑已用摘要评分、如今已有全文的旧条目。",
                },
            },
            "required": ["source"],
        },
        handler=_tool_trigger_classify,
        read_only=False,
        requires_actions=True,
    ),
    Tool(
        name="radar_trigger_rule",
        title="触发调度规则（写操作）",
        description=(
            "【写操作，默认不广告】立即触发一条已配置的调度规则（如 fetch-SAP-RSS、"
            "classify-SAP-RSS）。该规则可能访问外网或调用 LLM 并消耗额度，"
            "仅当用户明确要求时调用。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "rule_id": {
                    "type": "string",
                    "description": "规则 id（必填），例如 fetch-SAP-RSS、classify-Vibe-Coding。",
                },
            },
            "required": ["rule_id"],
        },
        handler=_tool_trigger_rule,
        read_only=False,
        requires_actions=True,
    ),
]


RESOURCES: list[Resource] = [
    Resource(
        uri="radar://briefing/today",
        name="今日早报",
        description=(
            "今日早报的 markdown 渲染：日期、来源构成、每条标题（带链接）与一句摘要，"
            "以及有文稿时的播报文稿全文。"
        ),
        mime_type="text/markdown",
        handler=_resource_briefing_today,
    ),
    Resource(
        uri="radar://stats",
        name="雷达状态快照",
        description=(
            "雷达运行状态的 JSON 快照：文章统计、管线各阶段健康度与 LLM 额度；"
            "单块失败只在该块给出 error。"
        ),
        mime_type="application/json",
        handler=_resource_stats,
    ),
]


RESOURCE_TEMPLATES: list[ResourceTemplate] = [
    ResourceTemplate(
        uri_template="radar://article/{article_id}",
        name="文章全文",
        description=(
            "按文章 id 读取单篇文章的 markdown 全文（元数据 + 摘要 + 原文）；"
            "article_id 必须是正整数，否则报错。"
        ),
        mime_type="text/markdown",
        handler=_template_article,
    ),
    ResourceTemplate(
        uri_template="radar://briefing/{date}",
        name="指定日期早报",
        description=(
            "按日期读取某一天的早报 markdown；{date} 必须是 YYYY-MM-DD 格式的"
            "合法日期，否则报错。"
        ),
        mime_type="text/markdown",
        handler=_template_briefing,
    ),
]


PROMPTS: list[Prompt] = [
    Prompt(
        name="daily_digest",
        description="让我读今日早报并输出中文结构化摘要（概览 / 重点 5 条带链接 / 趋势观察 / 建议先读哪篇）。",
        arguments=[],
        handler=_prompt_daily_digest,
    ),
    Prompt(
        name="topic_focus",
        description="围绕指定主题搜索相关文章并归纳核心进展、代表观点与追踪线索。",
        arguments=[
            {
                "name": "topic",
                "description": "要聚焦的主题，例如「AI 编程工具」或「Jev」。",
                "required": True,
            },
        ],
        handler=_prompt_topic_focus,
    ),
    Prompt(
        name="article_review",
        description="读取指定文章的全文后做批判性点评（主张 / 证据强度 / 遗漏 / 新意 / 是否值得读）。",
        arguments=[
            {
                "name": "article_id",
                "description": "要点评的文章 id（articles.id）。",
                "required": True,
            },
        ],
        handler=_prompt_article_review,
    ),
]
