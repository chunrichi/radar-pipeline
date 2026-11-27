"""Unit tests for the MCP tool/resource/prompt surface (radar/mcp/tools.py).

Plain asserts, pytest-runnable, no MySQL / SQLite data / network:

    cd backend && ../tmp/testvenv/bin/python -m pytest tests/test_mcp_tools.py -q

Every handler is tested against a hijacked `radar.api.<function>` (monkeypatch),
which is the same seam the real FastAPI routes use — so these tests pin the
things that can regress without a database:

  * 9 readonly + 3 gated write tools, each with a complete JSON Schema;
  * `_compact_article` drops bodies/raw summaries/empty values and keeps scores,
    including a *measured* 0.0;
  * limit / content_chars / days are clamped before they reach the api layer;
  * `fastapi.HTTPException` (404 / 503 dict detail / 400) becomes a readable
    `ToolError`, and so does any other exception (type + first line, ≤300 chars);
  * `radar_stats` degrades one block at a time instead of failing outright;
  * resources/templates/prompts have the MCP shapes server.py advertises, and
    importing `tools.py` does not import `radar.api` (no circular import).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-mcp-tools-test.db")

from fastapi import HTTPException

from radar import (
    analytics,
    api,
)
from radar.mcp import tools
from radar.mcp.types import (
    Prompt,
    Resource,
    ResourceTemplate,
    Tool,
    ToolError,
)

# ----- helpers -----

def _tool(name: str) -> Tool:
    return next(tool for tool in tools.TOOLS if tool.name == name)


def _handler(name: str):
    return _tool(name).handler


def _resource(uri: str):
    return next(res.handler for res in tools.RESOURCES if res.uri == uri)


def _template(uri: str):
    return next(res.handler for res in tools.RESOURCE_TEMPLATES
                if res.uri_template == uri)


def _prompt(name: str):
    return next(prompt.handler for prompt in tools.PROMPTS if prompt.name == name)


def _article(**overrides):
    """One raw article row as `radar.api` returns it (long fields included)."""
    data = {
        "id": 7,
        "title": "Claude Code 与 Codex 的工程化对比",
        "source": "Vibe-Coding",
        "category": "AI 工具",
        "link": "https://example.com/a/7",
        "pub_date": "2026-10-27 09:00:00",
        "summary": "English raw summary that must be dropped",
        "summary_zh": "中文摘要：两款工具在工程化工作流上的差异。",
        "content": "正文" * 500,
        "content_summary": "长内容摘要（长字段）",
        "recommendation": 0.87,
        "rank_score": 0.75,
        "attention_score": 0.42,
        "novelty_signal": 0.61,
        "topic_heat": 0.55,
        "audience_tags": ["backend", "ai"],
        "tags": "AI,工具",
        "cluster_hint": "cluster-1",
        "cluster_label": "AI 编程工具",
    }
    data.update(overrides)
    return data


# ----- tool descriptors -----


def test_tool_counts_and_gating_flags():
    names = [tool.name for tool in tools.TOOLS]
    assert isinstance(tools.TOOLS, list)
    assert len(names) == len(set(names)) == 12
    assert all(isinstance(tool, Tool) for tool in tools.TOOLS)

    readonly = [tool for tool in tools.TOOLS if tool.read_only]
    assert len(readonly) == 9
    assert all(tool.requires_actions is False for tool in readonly)

    writes = [tool for tool in tools.TOOLS if not tool.read_only]
    assert len(writes) == 3
    assert all(tool.requires_actions is True for tool in writes)
    assert [tool.name for tool in writes] == [
        "radar_trigger_fetch",
        "radar_trigger_classify",
        "radar_trigger_rule",
    ]
    # Exactly the nine read tools the contract lists.
    assert set(names) == {
        "radar_search_articles", "radar_list_articles", "radar_get_article",
        "radar_briefing", "radar_clusters", "radar_stats", "radar_analytics",
        "radar_list_tasks", "radar_get_task",
        "radar_trigger_fetch", "radar_trigger_classify", "radar_trigger_rule",
    }


def test_input_schemas_are_complete_json_schemas():
    for tool in tools.TOOLS:
        schema = tool.input_schema
        assert schema["type"] == "object", tool.name
        assert isinstance(schema["properties"], dict), tool.name
        required = schema.get("required", [])
        assert isinstance(required, list), tool.name
        assert set(required) <= set(schema["properties"]), tool.name
        for prop_name, prop in schema["properties"].items():
            assert isinstance(prop, dict), (tool.name, prop_name)
            assert "type" in prop or "enum" in prop, (tool.name, prop_name)
            assert isinstance(prop.get("description"), str), (tool.name, prop_name)
            assert prop["description"].strip(), (tool.name, prop_name)
        assert tool.description.strip(), tool.name

    search = _tool("radar_search_articles").input_schema
    assert search["required"] == ["q"]
    listing = _tool("radar_list_articles").input_schema
    assert listing["properties"]["sort"]["enum"] == list(tools._SORTABLE)
    assert set(tools._SORTABLE) == {
        "rank_score", "rec", "attention", "novelty", "heat", "pub_date",
    }
    assert _tool("radar_get_article").input_schema["required"] == ["article_id"]
    assert _tool("radar_get_task").input_schema["required"] == ["task_id"]
    assert _tool("radar_trigger_classify").input_schema["required"] == ["source"]
    assert _tool("radar_trigger_rule").input_schema["required"] == ["rule_id"]


def test_write_tool_descriptions_warn_about_side_effects():
    descriptions = {tool.name: tool.description for tool in tools.TOOLS
                    if tool.requires_actions}
    assert "外网" in descriptions["radar_trigger_fetch"]
    assert "额度" in descriptions["radar_trigger_classify"]
    assert "外网" in descriptions["radar_trigger_rule"]
    assert "额度" in descriptions["radar_trigger_rule"]


# ----- compact projection -----


def test_compact_article_drops_long_fields_and_empties():
    raw = _article(summary_zh=None, tags=[], category="", cluster_label="   ",
                   topic_heat=0.0)
    out = tools._compact_article(raw)

    for dropped in ("content", "summary", "content_summary"):
        assert dropped not in out
    for dropped in ("summary_zh", "tags", "category", "cluster_label"):
        assert dropped not in out
    # A measured 0.0 is information, not an empty value.
    assert out["topic_heat"] == 0.0
    assert out["id"] == 7
    assert out["recommendation"] == pytest.approx(0.87)
    assert out["audience_tags"] == ["backend", "ai"]
    assert out["cluster_hint"] == "cluster-1"
    assert tools._compact_article(None) == {}
    assert tools._compact_article("not a dict") == {}


# ----- readonly tools -----


def test_search_articles_clamps_and_compacts(monkeypatch):
    captured: dict = {}

    def fake_search(q, ai=0, source=None, category=None, limit=30, **kwargs):
        captured.update(q=q, ai=ai, source=source, category=category,
                        limit=limit)
        return {
            "q": q, "engine": "ai", "quota_blocked": False,
            "terms": ["AI", "工具"],
            "items": [_article(), _article(id=8, summary_zh=None)],
        }

    monkeypatch.setattr(api, "articles_search", fake_search)
    out = _handler("radar_search_articles")(
        {"q": "AI 工具", "ai": True, "limit": 999, "source": "Vibe-Coding"},
    )
    assert captured == {
        "q": "AI 工具", "ai": 1, "source": "Vibe-Coding",
        "category": None, "limit": 30,
    }
    assert out["count"] == 2
    assert out["q"] == "AI 工具"
    assert out["engine"] == "ai"
    assert out["quota_blocked"] is False
    assert out["terms"] == ["AI", "工具"]
    assert "content" not in out["items"][0]
    assert "summary" not in out["items"][0]
    assert "summary_zh" not in out["items"][1]

    # Empty/blank query is refused before touching the api layer.
    called: list = []
    monkeypatch.setattr(api, "articles_search",
                        lambda **kwargs: called.append(kwargs))
    with pytest.raises(ToolError, match="q 不能为空"):
        _handler("radar_search_articles")({"q": "   "})
    assert called == []


def test_list_articles_clamps_limit_and_sanitizes_sort(monkeypatch):
    calls: list = []

    def fake_list(**kwargs):
        calls.append(kwargs)
        return [_article()]

    monkeypatch.setattr(api, "list_articles", fake_list)
    handler = _handler("radar_list_articles")

    out = handler({"limit": 999, "sort": "bogus", "min_rec": 0.5,
                   "source": None})
    assert calls[-1] == {
        "source": None, "category": None, "min_rec": 0.5,
        "limit": 50, "sort": "rank_score",
    }
    assert out["sort"] == "rank_score"
    assert out["count"] == 1
    assert "content" not in out["items"][0]

    out = handler({"limit": 0, "sort": "heat"})
    assert calls[-1]["limit"] == 1
    assert calls[-1]["sort"] == "heat"
    assert out["sort"] == "heat"


def test_get_article_truncation_and_include_content(monkeypatch):
    monkeypatch.setattr(
        api, "get_article",
        lambda article_id: _article(id=article_id, content="x" * 50000),
    )
    handler = _handler("radar_get_article")

    out = handler({"article_id": 7, "content_chars": 10_000_000})
    assert len(out["content"]) == 40000          # clamped down
    assert out["content_truncated"] is True
    assert out["content_total_chars"] == 50000
    assert out["id"] == 7
    assert "summary" not in out and "content_summary" not in out

    out = handler({"article_id": 7, "content_chars": 10})
    assert len(out["content"]) == 1000           # clamped up
    assert out["content_total_chars"] == 50000

    monkeypatch.setattr(api, "get_article",
                        lambda article_id: _article(content="短正文"))
    short = handler({"article_id": 7})
    assert short["content"] == "短正文"
    assert short["content_total_chars"] == 3
    assert "content_truncated" not in short

    without = handler({"article_id": 7, "include_content": False})
    assert "content" not in without
    assert "content_total_chars" not in without

    monkeypatch.setattr(api, "get_article",
                        lambda **kwargs: pytest.fail("api must not be called"))
    with pytest.raises(ToolError, match="article_id"):
        handler({"article_id": "abc"})
    with pytest.raises(ToolError, match="article_id"):
        handler({"article_id": 0})


def test_briefing_composes_feed_script_and_audio(monkeypatch):
    calls: dict = {}
    feed = {
        "date": "2026-10-28", "source": "audio", "rule": "briefing-v1",
        "sources": {"SAP-RSS": 1, "Vibe-Coding": 1},
        "sources_warn": "单一来源占比偏高",
        "items": [_article(), _article(id=9)],
    }
    script = {"date": "2026-10-28", "available": True, "chars": 12,
              "text": "各位早，欢迎收听。"}
    status = {
        "date": "2026-10-28", "available": True,
        "generated_at": "2026-10-28T07:05:00+08:00", "feed_count": 2,
        "voice_id": "voice-1", "chunk_count": 1, "audio_bytes": 12345,
        "selection": "briefing-v1",
    }

    def fake_feed(date=None, limit=12):
        calls["feed"] = (date, limit)
        return feed

    def fake_script(date=None):
        calls["script"] = date
        return script

    def fake_status(date=None):
        calls["audio"] = date
        return status

    monkeypatch.setattr(api, "briefing_feed", fake_feed)
    monkeypatch.setattr(api, "briefing_script", fake_script)
    monkeypatch.setattr(api, "briefing_audio_status", fake_status)
    handler = _handler("radar_briefing")

    out = handler({"date": "2026-10-28", "limit": 99})
    assert calls == {
        "feed": ("2026-10-28", 40), "script": "2026-10-28",
        "audio": "2026-10-28",
    }
    assert out["date"] == "2026-10-28"
    assert out["source"] == "audio"
    assert out["rule"] == "briefing-v1"
    assert out["sources"] == {"SAP-RSS": 1, "Vibe-Coding": 1}
    assert out["sources_warn"] == "单一来源占比偏高"
    assert out["count"] == 2
    assert "content" not in out["items"][0]
    assert out["script"] == script
    assert out["audio"]["available"] is True
    assert out["audio"]["audio_bytes"] == 12345

    no_script = handler({"include_script": False})
    assert calls["feed"] == (None, 12)
    assert "script" not in no_script

    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        handler({"date": "10/28/2026"})


def test_clusters_compacts_best_article(monkeypatch):
    captured: dict = {}

    def fake_clusters(**kwargs):
        captured.update(kwargs)
        return [{
            "cluster_key": "k1", "cluster_label": "AI 工具",
            "member_count": 3, "last_seen_at": "2026-10-28",
            "best": _article(),
        }]

    monkeypatch.setattr(api, "articles_clusters", fake_clusters)
    out = _handler("radar_clusters")({"limit": 99, "min_members": 0,
                                      "category": "AI 工具"})
    assert captured == {
        "source": None, "category": "AI 工具", "limit": 30,
        "min_members": 1,
    }
    assert out["count"] == 1
    entry = out["items"][0]
    assert entry["cluster_key"] == "k1"
    assert entry["member_count"] == 3
    assert entry["last_seen_at"] == "2026-10-28"
    assert "content" not in entry["best"]
    assert entry["best"]["title"]


def test_stats_degrades_one_block_at_a_time(monkeypatch):
    monkeypatch.setattr(api, "health", lambda: {"status": "ok"})
    monkeypatch.setattr(api, "stats", lambda: {"by_source": [
        {"source": "SAP-RSS", "c": 3}]})

    def broken_pipeline():
        raise RuntimeError("sqlite is locked")

    monkeypatch.setattr(api, "pipeline_health", broken_pipeline)
    monkeypatch.setattr(api, "quota_status", lambda: {"exhausted": False})
    out = _handler("radar_stats")({})
    assert out["health"] == {"status": "ok"}
    assert out["stats"]["by_source"][0]["source"] == "SAP-RSS"
    assert out["pipeline_health"] == {"error": "RuntimeError: sqlite is locked"}
    assert out["quota"] == {"exhausted": False}


def test_analytics_days_use_analytics_window(monkeypatch):
    seen: list = []
    monkeypatch.setattr(api, "analytics_state",
                        lambda days=30: seen.append(days) or {"days": days})
    handler = _handler("radar_analytics")

    assert handler({}) == {"days": 30}
    assert seen[-1] == 30
    assert handler({"days": 9999}) == {"days": analytics.WINDOW_MAX}
    assert seen[-1] == analytics.WINDOW_MAX
    assert handler({"days": 1}) == {"days": analytics.WINDOW_MIN}
    assert seen[-1] == analytics.WINDOW_MIN


def test_list_tasks_clamps_and_truncates_errors(monkeypatch):
    captured: dict = {}
    long_error = "E" * 900

    def fake_tasks(**kwargs):
        captured.update(kwargs)
        return [{"id": 1, "status": "error", "error": long_error},
                {"id": 2, "status": "done", "error": None}]

    monkeypatch.setattr(api, "list_tasks", fake_tasks)
    handler = _handler("radar_list_tasks")
    out = handler({"limit": 1000, "status": "error", "source": "SAP-RSS",
                   "kind": "classify"})
    assert captured == {"limit": 100, "status": "error",
                        "source": "SAP-RSS", "kind": "classify"}
    assert out["count"] == 2
    error = out["items"][0]["error"]
    assert error.startswith("E" * 10)
    assert len(error) == tools._TASK_ERROR_LIMIT + 1
    assert error.endswith("…")
    assert out["items"][1]["error"] is None

    handler({"limit": 0})
    assert captured["limit"] == 1


def test_get_task_truncates_errors_and_validates_id(monkeypatch):
    captured: dict = {}
    detail = {
        "task": {"id": 5, "status": "error", "error": "T" * 900},
        "attempts": [{"id": 1, "error": "A" * 900}],
        "items": [{"id": 2, "error": "I" * 900, "title": "t"}],
    }

    def fake_get_task(task_id):
        captured["id"] = task_id
        return detail

    monkeypatch.setattr(api, "get_task", fake_get_task)
    handler = _handler("radar_get_task")
    out = handler({"task_id": 5})
    assert captured["id"] == 5
    for row in (out["task"], out["attempts"][0], out["items"][0]):
        assert len(row["error"]) == tools._TASK_ERROR_LIMIT + 1
        assert row["error"].endswith("…")
    assert out["items"][0]["title"] == "t"

    with pytest.raises(ToolError, match="task_id"):
        handler({"task_id": "abc"})

    def not_found(task_id):
        raise HTTPException(404, "task not found")

    monkeypatch.setattr(api, "get_task", not_found)
    with pytest.raises(ToolError, match="task not found"):
        handler({"task_id": 999})


# ----- write tools -----


def test_trigger_fetch_builds_request_and_adds_hint(monkeypatch):
    captured: dict = {}

    def fake_trigger(request):
        captured["request"] = request
        return {"fetched": 42, "inserted": 7}

    monkeypatch.setattr(api, "trigger_fetch", fake_trigger)
    handler = _handler("radar_trigger_fetch")
    out = handler({"source": "Vibe-Coding", "limit_per_feed": 9999,
                   "days_lookback": 0})
    request = captured["request"]
    assert isinstance(request, api.FetchRequest)
    assert request.source == "Vibe-Coding"
    assert request.limit_per_feed == 200          # clamped down
    assert request.days_lookback == 1             # clamped up
    assert out["fetched"] == 42
    assert out["inserted"] == 7
    assert "已触发" in out["message"]
    assert "外网" in out["message"]

    handler({})                                   # defaults
    assert captured["request"].source == "SAP-RSS"
    assert captured["request"].limit_per_feed == 50
    assert captured["request"].days_lookback == 30


def test_trigger_classify_builds_request_and_requires_source(monkeypatch):
    captured: dict = {}

    def fake_trigger(request):
        captured["request"] = request
        return {"task_id": 12, "total": 20}

    monkeypatch.setattr(api, "trigger_classify", fake_trigger)
    handler = _handler("radar_trigger_classify")
    out = handler({"source": "SAP-RSS", "limit": 9999,
                   "only_unclassified": False, "require_content": True,
                   "upgrade_stale": True})
    request = captured["request"]
    assert isinstance(request, api.ClassifyRequest)
    assert request.source == "SAP-RSS"
    assert request.limit == 200
    assert request.only_unclassified is False
    assert request.require_content is True
    assert request.upgrade_stale is True
    assert out["task_id"] == 12
    assert "已触发分类" in out["message"]

    handler({"source": "SAP-RSS"})                # defaults
    request = captured["request"]
    assert request.limit == 20
    assert request.only_unclassified is True
    assert request.require_content is False
    assert request.upgrade_stale is False

    called: list = []
    monkeypatch.setattr(api, "trigger_classify",
                        lambda req: called.append(req))
    with pytest.raises(ToolError, match="source 必填"):
        handler({"limit": 5})
    assert called == []


def test_trigger_rule_returns_result_and_maps_http_errors(monkeypatch):
    monkeypatch.setattr(
        api, "workflows_trigger",
        lambda rule_id: {"task_id": 3,
                         "message": f"已按规则 {rule_id} 提交任务 #3。"},
    )
    handler = _handler("radar_trigger_rule")
    out = handler({"rule_id": "classify-SAP-RSS"})
    assert out["task_id"] == 3
    assert "classify-SAP-RSS" in out["message"]

    with pytest.raises(ToolError, match="rule_id"):
        handler({})

    def not_found(rule_id):
        raise HTTPException(404, f"rule not found: {rule_id}")

    monkeypatch.setattr(api, "workflows_trigger", not_found)
    with pytest.raises(ToolError, match="rule not found"):
        handler({"rule_id": "missing-rule"})


# ----- error translation -----


def test_http_exception_404_becomes_tool_error(monkeypatch):
    def not_found(article_id):
        raise HTTPException(404, "article not found")

    monkeypatch.setattr(api, "get_article", not_found)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_get_article")({"article_id": 404})
    text = str(excinfo.value)
    assert "HTTP 404" in text
    assert "article not found" in text


def test_http_exception_dict_detail_is_json_encoded(monkeypatch):
    detail = {
        "quota_exhausted": True, "kind": "5h", "code": "2067",
        "reset_at": "2026-10-28T12:00:00+08:00",
        "message": "Token 额度已用尽",
    }

    def exhausted(request):
        raise HTTPException(503, detail=detail)

    monkeypatch.setattr(api, "trigger_classify", exhausted)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_trigger_classify")({"source": "SAP-RSS"})
    text = str(excinfo.value)
    assert "HTTP 503" in text
    assert "quota_exhausted" in text
    assert "2067" in text
    assert "Token 额度已用尽" in text


def test_http_exception_404_nothing_to_retry(monkeypatch):
    detail = {"code": "nothing_to_retry",
              "message": "SAP-RSS：没有待分类条目。", "source": "SAP-RSS"}

    def nothing_to_retry(request):
        raise HTTPException(404, detail=detail)

    monkeypatch.setattr(api, "trigger_classify", nothing_to_retry)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_trigger_classify")({"source": "SAP-RSS"})
    text = str(excinfo.value)
    assert "nothing_to_retry" in text
    assert "没有待分类条目" in text


def test_http_exception_400_unknown_source(monkeypatch):
    def unknown_source(request):
        raise HTTPException(400, f"unknown source: {request.source}")

    monkeypatch.setattr(api, "trigger_fetch", unknown_source)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_trigger_fetch")({"source": "NOPE"})
    text = str(excinfo.value)
    assert "HTTP 400" in text
    assert "unknown source: NOPE" in text


def test_other_exception_is_type_plus_first_line_truncated(monkeypatch):
    def locked(**kwargs):
        raise RuntimeError("sqlite is locked\n  File \"db.py\", line 1, in x")

    monkeypatch.setattr(api, "list_tasks", locked)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_list_tasks")({})
    text = str(excinfo.value)
    assert text == "RuntimeError: sqlite is locked"
    assert "db.py" not in text

    def verbose(**kwargs):
        raise ValueError("x" * 1000)

    monkeypatch.setattr(api, "list_tasks", verbose)
    with pytest.raises(ToolError) as excinfo:
        _handler("radar_list_tasks")({})
    text = str(excinfo.value)
    assert len(text) == tools._ERROR_LIMIT
    assert text.startswith("ValueError: ")


# ----- resources -----


def test_resources_and_templates_have_mcp_shapes():
    assert [res.uri for res in tools.RESOURCES] == [
        "radar://briefing/today", "radar://stats",
    ]
    assert all(isinstance(res, Resource) for res in tools.RESOURCES)
    assert [res.mime_type for res in tools.RESOURCES] == [
        "text/markdown", "application/json",
    ]
    assert all(callable(res.handler) for res in tools.RESOURCES)
    assert all(res.description.strip() for res in tools.RESOURCES)

    templates = tools.RESOURCE_TEMPLATES
    assert [tmpl.uri_template for tmpl in templates] == [
        "radar://article/{article_id}", "radar://briefing/{date}",
    ]
    assert all(isinstance(tmpl, ResourceTemplate) for tmpl in templates)
    assert all(tmpl.mime_type == "text/markdown" for tmpl in templates)
    assert all(callable(tmpl.handler) for tmpl in templates)


def test_resource_briefing_today_renders_markdown(monkeypatch):
    feed = {
        "date": "2026-10-28", "source": "audio", "rule": "briefing-v1",
        "sources": {"Vibe-Coding": 1},
        "items": [_article()],
    }
    monkeypatch.setattr(api, "briefing_feed",
                        lambda date=None, limit=12: feed)
    monkeypatch.setattr(api, "briefing_script", lambda date=None: {
        "date": "2026-10-28", "available": True, "chars": 9,
        "text": "各位早，欢迎收听。",
    })
    markdown = _resource("radar://briefing/today")()
    assert markdown.startswith("# 雷达早报")
    assert "2026-10-28" in markdown
    assert "[Claude Code 与 Codex 的工程化对比](https://example.com/a/7)" in markdown
    assert "中文摘要" in markdown
    assert "## 播报文稿" in markdown
    assert "各位早，欢迎收听。" in markdown
    assert markdown.endswith("\n")


def test_resource_stats_is_json_snapshot_with_partial_degrade(monkeypatch):
    monkeypatch.setattr(api, "health", lambda: {"status": "ok"})
    monkeypatch.setattr(api, "stats", lambda: {"by_source": []})

    def broken():
        raise RuntimeError("pipeline down")

    monkeypatch.setattr(api, "pipeline_health", broken)
    monkeypatch.setattr(api, "quota_status", lambda: {"exhausted": False})
    raw = _resource("radar://stats")()
    assert isinstance(raw, str)
    data = json.loads(raw)
    assert set(data) == {"health", "stats", "pipeline_health", "quota"}
    assert data["health"] == {"status": "ok"}
    assert data["pipeline_health"] == {"error": "RuntimeError: pipeline down"}
    assert data["quota"] == {"exhausted": False}


def test_template_article_renders_full_text_and_rejects_bad_id(monkeypatch):
    monkeypatch.setattr(api, "get_article",
                        lambda article_id: _article(id=article_id,
                                                    content="这里是全文内容。"))
    handler = _template("radar://article/{article_id}")
    markdown = handler({"article_id": "42"})
    assert markdown.startswith("# Claude Code")
    assert "这里是全文内容。" in markdown
    assert "## 原文" in markdown
    assert "https://example.com/a/7" in markdown

    for bad in ({"article_id": "abc"}, {"article_id": "-3"}, {}):
        with pytest.raises(ToolError, match="article_id"):
            handler(bad)

    def not_found(article_id):
        raise HTTPException(404, "article not found")

    monkeypatch.setattr(api, "get_article", not_found)
    with pytest.raises(ToolError, match="article not found"):
        handler({"article_id": "404"})


def test_template_briefing_validates_date(monkeypatch):
    captured: dict = {}

    def fake_feed(date=None, limit=12):
        captured["feed"] = (date, limit)
        return {
            "date": date, "source": "live",
            "sources": {"Vibe-Coding": 1}, "items": [_article()],
        }

    monkeypatch.setattr(api, "briefing_feed", fake_feed)
    monkeypatch.setattr(api, "briefing_script", lambda date=None: {
        "date": date, "available": False, "chars": 0, "text": "",
    })
    handler = _template("radar://briefing/{date}")
    markdown = handler({"date": "2026-10-27"})
    assert captured["feed"] == ("2026-10-27", 12)
    assert "# 雷达早报 2026-10-27" in markdown
    assert "## 播报文稿" not in markdown

    with pytest.raises(ToolError, match="YYYY-MM-DD"):
        handler({"date": "today"})
    with pytest.raises(ToolError, match="合法日期"):
        handler({"date": "2026-13-01"})
    with pytest.raises(ToolError, match="date"):
        handler({})


# ----- prompts -----


def test_prompts_have_mcp_shapes_and_chinese_messages():
    assert [prompt.name for prompt in tools.PROMPTS] == [
        "daily_digest", "topic_focus", "article_review",
    ]
    assert all(isinstance(prompt, Prompt) for prompt in tools.PROMPTS)
    assert all(prompt.description.strip() for prompt in tools.PROMPTS)

    daily = tools.PROMPTS[0]
    assert daily.arguments == []
    messages = daily.handler({})
    assert isinstance(messages, list) and len(messages) == 1
    assert messages[0]["role"] == "user"
    assert messages[0]["content"]["type"] == "text"
    text = messages[0]["content"]["text"]
    assert "radar://briefing/today" in text
    assert "radar_briefing" in text

    topic = tools.PROMPTS[1]
    assert [arg["name"] for arg in topic.arguments] == ["topic"]
    assert topic.arguments[0]["required"] is True
    assert topic.arguments[0]["description"].strip()
    text = _prompt("topic_focus")({"topic": "AI 编程工具"})[0]["content"]["text"]
    assert "AI 编程工具" in text
    assert "radar_search_articles" in text
    with pytest.raises(ToolError, match="topic"):
        _prompt("topic_focus")({})

    review = tools.PROMPTS[2]
    assert [arg["name"] for arg in review.arguments] == ["article_id"]
    assert review.arguments[0]["required"] is True
    text = _prompt("article_review")({"article_id": "42"})[0]["content"]["text"]
    assert "42" in text
    assert "radar_get_article" in text
    with pytest.raises(ToolError, match="article_id"):
        _prompt("article_review")({})


# ----- import seam -----


def test_importing_tools_does_not_import_radar_api():
    """tools.py must stay importable while api.py is mounting /mcp."""
    code = (
        "import sys\n"
        "import radar.mcp.tools\n"
        "assert 'radar.api' not in sys.modules, sorted(sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        check=False,
        env={**os.environ, "PYTHONPATH": str(BACKEND_DIR)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
