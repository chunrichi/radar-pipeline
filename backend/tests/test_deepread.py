"""Offline tests for the close-reading agent, search client and cache keys.

No DB and no network: the DeepSeek client takes an httpx MockTransport, and
the agent is driven by a scripted FunctionModel that calls the same tools the
real model would call. What is pinned here is the contract the UI consumes —
event order, sanitized related links, honest limitations, and error mapping.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-deepread-test.db")
os.environ.setdefault("LLM_API_KEY", "test-key")
os.environ.setdefault("DEEPSEEK_API_KEY", "test-key")

import httpx
import pytest

from radar import clock
from radar.deepread import store
from radar.deepread.models import DeepReadReport, RelatedItem, SearchHit
from radar.deepread.prompts import build_instructions
from radar.deepread.search import (
    DeepSeekSearch,
    SearchAuthError,
    SearchNotConfigured,
    SearchRateLimited,
    SearchUnavailable,
)
import radar.deepread.agent as agent_mod
from radar.deepread.agent import (
    DeepReadDeps,
    _finalize,
    read_article,
    search_web,
    stream_agent_events,
)

from pydantic_ai import Agent, ToolOutput
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel


@pytest.fixture(autouse=True)
def _deepread_settings(monkeypatch):
    """The service reads process-wide settings; pin them for every case.

    Other test modules import radar.config first and may leave LLM_API_KEY
    unset, so relying on the env at import time makes these tests order-
    dependent. The fixture restores the original values afterwards.
    """
    from radar.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "test-key", raising=False)
    monkeypatch.setattr(settings, "deepread_enabled", True, raising=False)
    yield


ARTICLE = {
    "id": 42,
    "title": "把 Agent 的记忆做小：一次上下文预算实验",
    "source": "SAP-RSS",
    "category": "AI-Agent",
    "pub_date": "2026-11-20",
    "link": "https://example.com/article",
    "summary_zh": "作者用一次线上实验说明上下文预算比模型能力更早成为瓶颈。",
    "content": "这是一段正文。" * 800,
    "attention_score": 82.0,
    "recommendation": 88.0,
    "usefulness": 75.0,
}

FINAL = {
    "verdict": "must_read",
    "verdict_reason": "它把预算问题量化了，且给出了可复现的实验。",
    "one_liner": "上下文预算比模型能力更早成为 Agent 的瓶颈。",
    "why_read": "你正在做检索与精读链路，这篇的失败模式与你直接相关。",
    "outline": [
        {"heading": "问题", "summary": "上下文窗口不是越大越好。"},
        {"heading": "实验", "summary": "三组预算下的任务完成率对比。"},
    ],
    "key_points": [
        {"claim": "预算紧时先丢工具返回，不要先丢约束。", "evidence": "「先丢工具返回」", "note": "与常见做法相反。"},
    ],
    "terms": [{"term": "context budget", "gloss": "单次请求可用的上下文配额。"}],
    "caveats": ["样本只有一次实验。"],
    "actions": ["把本文的预算切分策略套到你的检索链路上。"],
    "questions": ["预算与召回率之间的拐点在哪里？"],
    "related": [
        {"title": "真实检索结果", "url": "https://example.com/hit-1", "site": "", "date": "", "why": "同一实验的后续讨论。"},
        {"title": "编造的链接", "url": "https://example.com/made-up", "site": "X", "date": "", "why": "不应出现。"},
    ],
    "limitations": [],
}


class FakeSearch:
    """The subset of DeepSeekSearch the agent tools touch."""

    def __init__(self, configured: bool = True, error: Exception | None = None):
        self.configured = configured
        self.error = error
        self.queries: list[str] = []

    async def search(self, query, *, count=None, ori_question=None):
        self.queries.append(query)
        if self.error:
            raise self.error
        return [
            SearchHit(
                id="", title="真实检索结果", url="https://example.com/hit-1",
                site="Example", date="2026-11-01", authority=3, rerank=2.2,
                snippet="检索摘要", summary="更长的检索摘要",
            ),
            SearchHit(
                id="", title="第二份材料", url="https://example.com/hit-2",
                site="Example", date="2026-11-02", authority=2, rerank=1.8,
                snippet="另一条", summary="另一条摘要",
            ),
        ]


def _script(final: dict | None = None):
    """A streaming model script: search → read → final_result."""

    payload = dict(final or FINAL)

    async def sfn(messages, info):
        returned = [
            part.tool_name
            for message in messages
            for part in getattr(message, "parts", [])
            if isinstance(part, ToolReturnPart)
        ]
        available = {tool.name for tool in info.function_tools}
        if "final_result" in returned:
            yield "done"
            return
        if "search_web" in available and "search_web" not in returned:
            yield {0: DeltaToolCall(
                name="search_web",
                json_args=json.dumps({
                    "query": "context budget agent",
                    "reason": "原文没有解释 context budget 的预算口径",
                }),
            )}
            return
        if "read_article" not in returned:
            yield {0: DeltaToolCall(
                name="read_article", json_args=json.dumps({"offset": 0, "limit": 12000}),
            )}
            return
        yield {0: DeltaToolCall(name="final_result", json_args=json.dumps(payload))}

    return sfn


def _fake_agent_builder(final: dict | None = None, calls: list[str] | None = None):
    script = _script(final)

    def build(search_available: bool):
        if calls is not None:
            calls.append(f"search={search_available}")
        tools = [read_article]
        if search_available:
            tools.append(search_web)
        return Agent(
            FunctionModel(stream_function=script),
            deps_type=DeepReadDeps,
            output_type=ToolOutput(DeepReadReport),
            tools=tools,
            retries=1,
        )

    return build


def _collect(article: dict, client) -> list[dict]:
    async def run():
        out = []
        async for event in stream_agent_events(article, search_client=client):
            out.append(event)
        return out

    return asyncio.run(run())


# ----- cache keys -----------------------------------------------------


def test_content_hash_tracks_reading_material_not_scores() -> None:
    base = store.content_hash(ARTICLE)
    assert base == store.content_hash(dict(ARTICLE))
    assert base != store.content_hash({**ARTICLE, "content": "另一篇正文"})
    assert base != store.content_hash({**ARTICLE, "title": "另一个标题"})
    assert base != store.content_hash({**ARTICLE, "summary_zh": "另一段摘要"})
    # Scores move without the article moving: a cached reading stays valid.
    assert base == store.content_hash({**ARTICLE, "recommendation": 12.0})


def test_freshness_names_the_reason_for_each_miss() -> None:
    now = clock.now_naive()
    meta = {
        "content_hash": store.content_hash(ARTICLE),
        "prompt_version": "dr1",
        "model": "MiniMax-M3.1-Flash",
        "generated_at": now,
    }
    row = {"meta": meta, "report": {}, "searches": []}
    kwargs = dict(model="MiniMax-M3.1-Flash", prompt_version="dr1", cache_days=90)

    assert store.freshness(None, ARTICLE, **kwargs)["reason"] == "missing"
    assert store.freshness(row, ARTICLE, **kwargs)["fresh"] is True
    assert store.freshness(row, {**ARTICLE, "content": "新正文"}, **kwargs)["reason"] == "body_changed"
    assert store.freshness(row, ARTICLE, **{**kwargs, "prompt_version": "dr2"})["reason"] == "prompt_changed"
    assert store.freshness(row, ARTICLE, **{**kwargs, "model": "another"})["reason"] == "model_changed"
    old = {**row, "meta": {**meta, "generated_at": now - timedelta(days=91)}}
    assert store.freshness(old, ARTICLE, **kwargs)["reason"] == "expired"


# ----- DeepSeek Search client ----------------------------------------


def _transport(handler):
    return httpx.MockTransport(handler)


def test_search_parses_and_trims_results() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/tools/search"
        assert request.headers["authorization"] == "Bearer test-key"
        body = json.loads(request.content)
        assert body["query"] == "context budget"
        assert body["need_content"] is False
        return httpx.Response(200, json={"results": [
            {"title": "T", "url": "https://a.example/x", "site_name": "A",
             "snippet": "s", "summary": "m", "authority": 3, "rerank_score": 2.4,
             "date": "2026-11-01T00:00:00+00:00", "content": ""},
            {"title": "dup", "url": "https://a.example/x", "snippet": "dup"},
            {"title": "bad", "url": "javascript:alert(1)"},
        ]})

    client = DeepSeekSearch(
        api_key="test-key", transport=_transport(handler), retry_delays=(0, 0),
    )
    hits = asyncio.run(client.search("context budget", count=3))
    assert [h.url for h in hits] == ["https://a.example/x"]
    assert hits[0].site == "A"
    assert hits[0].authority == 3


def test_search_maps_auth_and_rate_limit() -> None:
    auth = DeepSeekSearch(
        api_key="test-key",
        transport=_transport(lambda request: httpx.Response(401, json={"error": "bad key"})),
        retry_delays=(0, 0),
    )
    try:
        asyncio.run(auth.search("q"))
        raise AssertionError("expected SearchAuthError")
    except SearchAuthError as exc:
        assert exc.code == "search_auth"

    limited = DeepSeekSearch(
        api_key="test-key",
        transport=_transport(lambda request: httpx.Response(429, json={})),
        retry_delays=(0, 0),
    )
    try:
        asyncio.run(limited.search("q"))
        raise AssertionError("expected SearchRateLimited")
    except SearchRateLimited:
        pass


def test_search_requires_a_key() -> None:
    client = DeepSeekSearch(api_key="")
    assert client.configured is False
    try:
        asyncio.run(client.search("q"))
        raise AssertionError("expected SearchNotConfigured")
    except SearchNotConfigured:
        pass


def test_search_retries_server_errors_then_fails() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={})

    client = DeepSeekSearch(
        api_key="test-key", transport=_transport(handler), retry_delays=(0, 0),
    )
    try:
        asyncio.run(client.search("q"))
        raise AssertionError("expected SearchUnavailable")
    except SearchUnavailable:
        pass
    assert calls["n"] == 3


# ----- instructions ---------------------------------------------------


def test_instructions_carry_article_context_and_injection_warning() -> None:
    text = build_instructions(ARTICLE, search_available=False)
    assert ARTICLE["title"] in text
    assert "不可信" in text
    assert "没有可用的联网搜索工具" in text
    assert "read_article" in text
    assert "final_result" in text


def test_instructions_make_search_optional_and_explained() -> None:
    text = build_instructions(ARTICLE, search_available=True)
    assert "不是默认步骤" in text
    assert "多数精读应该 0 次检索" in text
    assert "最多检索 2 次" in text
    assert "reason" in text
    assert "2–3 次" not in text
    assert "按需使用" in text


# ----- agent event stream --------------------------------------------


def test_stream_emits_phase_tool_search_read_and_report(monkeypatch) -> None:
    monkeypatch.setattr(agent_mod, "build_agent", _fake_agent_builder())
    events = _collect(ARTICLE, FakeSearch())
    types = [event["type"] for event in events]

    assert types[0] == "phase"
    assert "search" in types and "read" in types and "report" in types
    search_event = next(e for e in events if e["type"] == "search")
    assert search_event["query"] == "context budget agent"
    assert "预算口径" in search_event["reason"]
    assert len(search_event["results"]) == 2
    report = next(e for e in events if e["type"] == "report")
    assert report["report"]["verdict"] == "must_read"
    # Only URLs the tool actually returned survive; the invented one is dropped.
    urls = [item["url"] for item in report["report"]["related"]]
    assert "https://example.com/made-up" not in urls
    assert "https://example.com/hit-1" in urls
    assert report["meta"]["search_used"] is True
    assert report["searches"][0]["reason"].startswith("原文没有解释")
    assert report["usage"]["requests"] >= 1


def test_stream_without_search_is_honest_in_limitations(monkeypatch) -> None:
    monkeypatch.setattr(agent_mod, "build_agent", _fake_agent_builder())
    events = _collect(ARTICLE, FakeSearch(configured=False))
    report = next(e for e in events if e["type"] == "report")
    assert report["meta"]["search_used"] is False
    assert any("未配置 DeepSeek 搜索" in line for line in report["report"]["limitations"])


def test_stream_survives_search_failure(monkeypatch) -> None:
    monkeypatch.setattr(agent_mod, "build_agent", _fake_agent_builder())
    events = _collect(ARTICLE, FakeSearch(error=SearchUnavailable("搜索挂了")))
    search = next(e for e in events if e["type"] == "search")
    assert search["error"] == "search_unavailable"
    report = next(e for e in events if e["type"] == "report")
    assert any("联网检索未能完成" in line for line in report["report"]["limitations"])


def test_finalize_keeps_only_known_urls_and_flags_truncated_body() -> None:
    deps = DeepReadDeps(article=ARTICLE, content="正文" * 100)
    deps.hits = {
        "https://example.com/hit-1": SearchHit(
            id="s1", title="真实", url="https://example.com/hit-1", site="S",
        )
    }
    report = DeepReadReport(
        verdict="skim", verdict_reason="r", one_liner="o", why_read="w",
        related=[RelatedItem(title="x", url="https://evil.example/x", why="x")],
    )
    out = _finalize(report, deps, search_available=True)
    assert [item.url for item in out.related] == ["https://example.com/hit-1"]
    assert any("正文未读完" in line for line in out.limitations)


def test_no_search_does_not_claim_a_search_failure() -> None:
    deps = DeepReadDeps(article=ARTICLE, content="正文")
    report = DeepReadReport(
        verdict="skim", verdict_reason="r", one_liner="o", why_read="w",
    )
    out = _finalize(report, deps, search_available=True)
    assert not any("联网检索" in line for line in out.limitations)
    assert not any("未配置 DeepSeek 搜索" in line for line in out.limitations)


def test_read_article_tool_refuses_after_budget() -> None:
    class Ctx:
        deps = DeepReadDeps(article=ARTICLE, content="x" * 2000, chunk_chars=1000)

    payload = json.loads(asyncio.run(read_article(Ctx(), offset=0, limit=10)))
    assert payload["total_chars"] == 2000
    assert payload["has_more"] is True
    # Chunks have a floor so a model cannot page through 10 characters at a time.
    assert len(payload["content"]) == 800


def test_search_tool_requires_a_reason() -> None:
    client = FakeSearch()
    deps = DeepReadDeps(article=ARTICLE, content="x", search_client=client)

    class Ctx:
        pass

    ctx = Ctx()
    ctx.deps = deps
    payload = json.loads(asyncio.run(search_web(ctx, "q", reason="  ")))
    assert payload["error"] == "search_reason_required"
    assert client.queries == []
    assert deps.searches == 0


def test_search_tool_records_the_reason() -> None:
    client = FakeSearch()
    deps = DeepReadDeps(article=ARTICLE, content="x", search_client=client)

    class Ctx:
        pass

    ctx = Ctx()
    ctx.deps = deps
    payload = json.loads(asyncio.run(search_web(
        ctx, "context budget", reason="原文没有解释预算口径",
    )))
    assert payload["reason"] == "原文没有解释预算口径"
    assert deps.search_log[0]["reason"] == "原文没有解释预算口径"


def test_search_tool_reports_budget_exhaustion() -> None:
    deps = DeepReadDeps(article=ARTICLE, content="x", search_client=FakeSearch(), max_searches=0)

    class Ctx:
        pass

    ctx = Ctx()
    ctx.deps = deps
    payload = json.loads(asyncio.run(search_web(ctx, "q", reason="原文没有解释预算")))
    assert payload["error"] == "search_budget_exhausted"

# ----- service + API glue ---------------------------------------------


def test_service_emits_report_then_done_and_saves(monkeypatch) -> None:
    import radar.deepread.service as service_mod

    async def fake_agent(article, *, search_client=None):
        yield {"type": "phase", "key": "read", "label": "读"}
        yield {
            "type": "report", "report": {"verdict": "skim"}, "searches": [],
            "usage": {"input_tokens": 10, "output_tokens": 5},
            "elapsed_ms": 7, "meta": {"model": "m"},
        }

    saved: dict = {}

    def fake_save(article, *, report, searches, usage, elapsed_ms) -> None:
        saved.update({"report": report, "elapsed_ms": elapsed_ms, "usage": usage})

    monkeypatch.setattr(service_mod, "stream_agent_events", fake_agent)
    monkeypatch.setattr(service_mod, "get_cached", lambda article: None)
    monkeypatch.setattr(service_mod, "_quota_payload", lambda: None)
    monkeypatch.setattr(service_mod, "save_cached", fake_save)

    async def run():
        return [event async for event in service_mod.stream_deepread(ARTICLE)]

    events = asyncio.run(run())
    assert [e["type"] for e in events] == ["meta", "phase", "report", "done"]
    assert events[-1]["saved"] is True
    assert events[-1]["cached"] is False
    assert saved["report"] == {"verdict": "skim"}
    assert saved["usage"] == {"input_tokens": 10, "output_tokens": 5}


def test_service_returns_fresh_cache_without_running_the_agent(monkeypatch) -> None:
    import radar.deepread.service as service_mod

    cached = {
        "report": {"verdict": "must_read"},
        "searches": [],
        "meta": {
            "fresh": True, "generated_at": "2026-11-27T22:00:00+08:00",
            "elapsed_ms": 9, "input_tokens": 1, "output_tokens": 2,
        },
    }

    monkeypatch.setattr(service_mod, "get_cached", lambda article: cached)
    monkeypatch.setattr(service_mod, "_quota_payload", lambda: None)

    async def explode(*args, **kwargs):
        raise AssertionError("cached report must not start a run")

    monkeypatch.setattr(service_mod, "stream_agent_events", explode)

    async def run():
        return [event async for event in service_mod.stream_deepread(ARTICLE)]

    events = asyncio.run(run())
    assert [e["type"] for e in events] == ["meta", "report", "done"]
    assert events[1]["cached"] is True
    assert events[1]["meta"]["fresh"] is True


def test_service_reports_quota_before_spending(monkeypatch) -> None:
    import radar.deepread.service as service_mod

    monkeypatch.setattr(service_mod, "_quota_payload", lambda: {
        "message": "额度用完了", "reset_at": "2026-11-28T00:00:00+08:00",
    })

    async def run():
        return [event async for event in service_mod.stream_deepread(ARTICLE)]

    events = asyncio.run(run())
    assert events[0]["type"] == "meta"
    assert events[1]["code"] == "quota_exhausted"
    assert events[1]["reset_at"].startswith("2026-11-28")


def test_status_endpoint_reports_capabilities() -> None:
    from radar.api import deepread_status

    body = deepread_status()
    assert body["available"] is True
    assert body["enabled"] is True
    assert "model" in body
    assert "search_configured" in body
    assert isinstance(body["visual_available"], bool)


def test_search_endpoint_normalises_query_and_returns_results(monkeypatch) -> None:
    import radar.deepread as deepread_mod
    from radar.api import DeepReadSearchIn, deepread_search

    async def fake_search(query, count=None):
        assert query == "context budget"
        assert count == 3
        return [{"url": "https://example.com/x", "title": "X"}]

    monkeypatch.setattr(deepread_mod, "search_related", fake_search)
    body = asyncio.run(deepread_search(DeepReadSearchIn(query="  context   budget ", count=3)))
    assert body["query"] == "context budget"
    assert body["results"][0]["url"] == "https://example.com/x"


def test_search_endpoint_rejects_an_empty_query() -> None:
    from fastapi import HTTPException
    from radar.api import DeepReadSearchIn, deepread_search

    try:
        asyncio.run(deepread_search(DeepReadSearchIn(query="   ")))
        raise AssertionError("expected HTTPException")
    except HTTPException as exc:
        assert exc.status_code == 422

# ----- HTTP surface (ASGI, no lifespan, no DB) ------------------------


def test_http_status_endpoint_is_json() -> None:
    import httpx as _httpx
    from radar.api import app

    async def run():
        transport = _httpx.ASGITransport(app=app)
        async with _httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/deepread/status")
            assert response.status_code == 200
            body = response.json()
            assert body["available"] is True
            assert "model" in body

    asyncio.run(run())


def test_http_search_endpoint_validates_and_returns(monkeypatch) -> None:
    import httpx as _httpx
    import radar.deepread as deepread_mod
    from radar.api import app

    async def fake_search(query, count=None):
        return [{"url": "https://example.com/x", "title": "X"}]

    monkeypatch.setattr(deepread_mod, "search_related", fake_search)

    async def run():
        transport = _httpx.ASGITransport(app=app)
        async with _httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            empty = await client.post("/api/deepread/search", json={"query": "   "})
            assert empty.status_code == 422
            ok = await client.post("/api/deepread/search", json={"query": "context budget"})
            assert ok.status_code == 200
            assert ok.json()["query"] == "context budget"
            assert ok.json()["results"][0]["url"] == "https://example.com/x"

    asyncio.run(run())


def test_http_visual_route_returns_the_archify_url(monkeypatch) -> None:
    import types
    import httpx as _httpx
    from radar import api as api_mod

    class VisualMissing(Exception):
        message = "missing"

    class VisualNotWorthy(Exception):
        message = "thin"

    class VisualUnavailable(Exception):
        message = "no cli"

    class VisualRenderError(Exception):
        message = "failed"
        detail = ""

    fake_module = types.SimpleNamespace(
        render_visual=lambda article: {
            "url": "/visuals/deepread/article-42-abc.html",
            "cached": False,
        },
        VisualMissing=VisualMissing,
        VisualNotWorthy=VisualNotWorthy,
        VisualUnavailable=VisualUnavailable,
        VisualRenderError=VisualRenderError,
    )
    monkeypatch.setattr(api_mod, "_deepread_module", lambda: fake_module)
    monkeypatch.setattr(api_mod, "_load_article_for_deepread", lambda article_id: {"id": article_id})

    async def run():
        transport = _httpx.ASGITransport(app=api_mod.app)
        async with _httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/api/articles/42/deepread/visual")
            assert response.status_code == 200
            assert response.json()["url"].endswith(".html")

    asyncio.run(run())


def test_http_cached_route_and_sse_stream(monkeypatch) -> None:
    import types
    import httpx as _httpx
    from radar import api as api_mod

    async def fake_stream(article, *, force=False):
        yield {"type": "meta", "article_id": article["id"], "search_configured": False}
        yield {"type": "report", "report": {"verdict": "skim"}, "searches": [], "meta": {}}
        yield {"type": "done", "saved": True}

    fake_module = types.SimpleNamespace(
        stream_deepread=fake_stream,
        get_cached=lambda article: {
            "report": {"verdict": "must_read"},
            "searches": [],
            "meta": {"fresh": True, "generated_at": "2026-11-27T22:00:00+08:00"},
        },
        SearchRequestError=type("SearchRequestError", (Exception,), {}),
    )
    monkeypatch.setattr(api_mod, "_deepread_module", lambda: fake_module)
    monkeypatch.setattr(api_mod, "_load_article_for_deepread", lambda article_id: {"id": article_id})

    async def run():
        transport = _httpx.ASGITransport(app=api_mod.app)
        async with _httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            cached = await client.get("/api/articles/42/deepread")
            assert cached.status_code == 200
            assert cached.json()["report"]["verdict"] == "must_read"

            stream = await client.post("/api/articles/42/deepread/stream", json={"force": False})
            assert stream.status_code == 200
            text = stream.text
            assert "event: meta" in text
            assert "event: report" in text
            assert "event: done" in text
            assert "saved" in text

    asyncio.run(run())

# ----- store SQL shape (fake session, no MySQL) -----------------------


class _FakeResult:
    def __init__(self, row=None, scalar=0):
        self._row = row
        self._scalar = scalar
        self.rowcount = 1

    def first(self):
        return self._row

    def scalar(self):
        return self._scalar


class _FakeSession:
    def __init__(self, row=None, scalar=0):
        self.calls = []
        self.row = row
        self.scalar_value = scalar

    def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        return _FakeResult(self.row, self.scalar_value)


class _FakeRow:
    def __init__(self, mapping):
        self._mapping = mapping


def _fake_mysql(monkeypatch, session):
    import contextlib
    monkeypatch.setattr(store, "mysql_session", lambda: contextlib.contextmanager(lambda: (yield session))())
    return session


def test_store_ensure_schema_runs_idempotent_ddl(monkeypatch) -> None:
    session = _FakeSession(scalar=0)
    _fake_mysql(monkeypatch, session)
    result = store.ensure_schema()
    assert result["table"] == "article_deepreads"
    assert result["created"] is True
    statements = [sql for sql, _ in session.calls]
    assert any("CREATE TABLE IF NOT EXISTS article_deepreads" in sql for sql in statements)


def test_store_save_sends_the_upsert_and_json(monkeypatch) -> None:
    session = _FakeSession()
    _fake_mysql(monkeypatch, session)
    store.save(
        42,
        report={"verdict": "must_read", "one_liner": "一句话"},
        searches=[{"query": "q", "count": 1, "hits": []}],
        content_hash_value="abc123",
        model="MiniMax-M3.1-Flash",
        prompt_version="dr1",
        search_count=1,
        input_tokens=10,
        output_tokens=5,
        elapsed_ms=900,
    )
    sql, params = session.calls[0]
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert params["article_id"] == 42
    assert params["content_hash"] == "abc123"
    assert json.loads(params["report_json"])["verdict"] == "must_read"
    assert json.loads(params["searches_json"])[0]["query"] == "q"
    assert params["generated_at"].tzinfo is None


def test_store_load_parses_report_and_meta(monkeypatch) -> None:
    row = _FakeRow({
        "content_hash": "abc123",
        "prompt_version": "dr1",
        "model": "MiniMax-M3.1-Flash",
        "report_json": json.dumps({"verdict": "skim"}),
        "searches_json": json.dumps([{"query": "q"}]),
        "search_count": 1,
        "input_tokens": 10,
        "output_tokens": 5,
        "elapsed_ms": 900,
        "generated_at": clock.now_naive(),
    })
    _fake_mysql(monkeypatch, _FakeSession(row=row))
    loaded = store.load(42)
    assert loaded["report"]["verdict"] == "skim"
    assert loaded["searches"][0]["query"] == "q"
    assert loaded["meta"]["content_hash"] == "abc123"
    assert loaded["meta"]["input_tokens"] == 10

def test_save_cached_accepts_keyword_arguments(monkeypatch) -> None:
    import radar.deepread.service as service_mod

    captured = {}

    def fake_save(article_id, **kwargs):
        captured["article_id"] = article_id
        captured.update(kwargs)

    monkeypatch.setattr(service_mod.store, "save", fake_save)
    service_mod.save_cached(
        ARTICLE,
        report={"verdict": "skim"},
        searches=[],
        usage={"input_tokens": 3, "output_tokens": 2},
        elapsed_ms=12,
    )
    assert captured["article_id"] == ARTICLE["id"]
    assert captured["report"] == {"verdict": "skim"}
    assert captured["input_tokens"] == 3
    assert captured["elapsed_ms"] == 12

