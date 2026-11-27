"""Dispatch-table + HTTP-mount tests for the MCP server.

Everything here runs against hand-built `Tool` / `Resource` / `Prompt` objects,
so the tests describe the *protocol behaviour* (what `tools/list` advertises,
what `tools/call` returns for a success, a `ToolError`, a bug, or a gated
write tool) without touching MySQL or the radar API. The real tool list is
covered by `test_mcp_tools.py`, and the transports by `test_mcp_protocol.py` /
`test_mcp_http.py`.

Run with pytest or plain python:

    cd backend && ../tmp/testvenv/bin/python -m pytest tests/test_mcp_server.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-mcp-server-test.db")

from radar.mcp import protocol
from radar.mcp.server import MCPServer, create_server, register_http_routes
from radar.mcp.types import Prompt, Resource, ResourceTemplate, Tool, ToolError

# ----- fixtures (hand-made, no radar API involved) -----

def _echo_schema() -> dict:
    return {
        "type": "object",
        "properties": {"value": {"type": "string", "description": "echoed back"}},
    }


def _tools() -> list[Tool]:
    return [
        Tool("echo", "echo the arguments", _echo_schema(), lambda a: {"echo": a}),
        Tool("plain", "return a string", {"type": "object", "properties": {}},
             lambda a: "hello 文本"),
        Tool("fail", "raise a ToolError", {"type": "object", "properties": {}},
             lambda a: (_ for _ in ()).throw(ToolError("bad argument: id=0"))),
        Tool("boom", "raise an unexpected exception", {"type": "object", "properties": {}},
             lambda a: (_ for _ in ()).throw(RuntimeError("kaboom"))),
        Tool(
            "write_thing",
            "a gated trigger tool",
            {"type": "object", "properties": {}},
            lambda a: {"triggered": True},
            read_only=False,
            requires_actions=True,
        ),
    ]


def _resources() -> list[Resource]:
    return [
        Resource(
            uri="radar://stats",
            name="stats",
            description="corpus stats",
            mime_type="application/json",
            handler=lambda: {"by_source": [{"source": "SAP-RSS", "c": 3}]},
        ),
        Resource(
            uri="radar://broken",
            name="broken",
            description="raises",
            mime_type="text/plain",
            handler=lambda: (_ for _ in ()).throw(ToolError("resource is gone")),
        ),
    ]


def _templates() -> list[ResourceTemplate]:
    return [
        ResourceTemplate(
            uri_template="radar://article/{article_id}",
            name="article",
            description="one article",
            mime_type="text/markdown",
            handler=lambda variables: f"# article {variables['article_id']}",
        )
    ]


def _prompts() -> list[Prompt]:
    return [
        Prompt("daily_digest", "summarize today", lambda args: [
            {"role": "user", "content": {"type": "text", "text": "读今日早报"}}
        ]),
        Prompt(
            "topic_focus",
            "focus one topic",
            lambda args: [
                {"role": "user", "content": {"type": "text", "text": f"看看 {args['topic']}"}}
            ],
            arguments=[{"name": "topic", "description": "主题", "required": True}],
        ),
    ]


def _server(*, allow_actions: bool = False) -> MCPServer:
    return MCPServer(
        tools=_tools(),
        resources=_resources(),
        templates=_templates(),
        prompts=_prompts(),
        allow_actions=allow_actions,
    )


def _request(server: MCPServer, method: str, params: dict | None = None, msg_id: int | None = 1):
    message: dict = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        message["params"] = params
    return server.dispatch(message)


def _tool_text(response: dict) -> str:
    return response["result"]["content"][0]["text"]


# ----- lifecycle / capabilities -----

def test_initialize_negotiates_version_and_advertises_capabilities():
    server = _server()
    resp = _request(server, "initialize", {
        "protocolVersion": "2024-11-05",
        "clientInfo": {"name": "pytest", "version": "1"},
    })
    result = resp["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "radar-mcp"
    assert set(result["capabilities"]) >= {"tools", "resources", "prompts"}
    assert result["capabilities"]["resources"]["subscribe"] is False
    assert "MCP_ALLOW_ACTIONS" in result["instructions"]
    assert server.client_info == {"name": "pytest", "version": "1"}


def test_initialize_unknown_protocol_falls_back_to_latest():
    server = _server()
    resp = _request(server, "initialize", {"protocolVersion": "1999-01-01"})
    assert resp["result"]["protocolVersion"] == protocol.LATEST_PROTOCOL_VERSION


def test_notifications_get_no_response():
    server = _server()
    assert server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    # An unknown notification is ignored too: only requests may error.
    assert server.dispatch({"jsonrpc": "2.0", "method": "notifications/whatever"}) is None


def test_ping_and_unknown_method():
    server = _server()
    assert _request(server, "ping")["result"] == {}
    resp = _request(server, "no/such/method")
    assert resp["error"]["code"] == protocol.METHOD_NOT_FOUND


# ----- tools -----

def test_tools_list_hides_gated_tools_by_default():
    names = {t["name"] for t in _request(_server(), "tools/list")["result"]["tools"]}
    assert names == {"echo", "plain", "fail", "boom"}
    assert "write_thing" not in names


def test_tools_list_shows_gated_tools_when_actions_enabled():
    tools = _request(_server(allow_actions=True), "tools/list")["result"]["tools"]
    names = {t["name"] for t in tools}
    assert "write_thing" in names
    by_name = {t["name"]: t for t in tools}
    assert by_name["echo"]["annotations"]["readOnlyHint"] is True
    assert by_name["write_thing"]["annotations"]["readOnlyHint"] is False
    assert "inputSchema" in by_name["echo"]


def test_tools_call_success_returns_text_and_structured_content():
    resp = _request(_server(), "tools/call",
                    {"name": "echo", "arguments": {"value": "hi"}})
    result = resp["result"]
    assert result.get("isError") is not True
    assert result["structuredContent"] == {"echo": {"value": "hi"}}
    assert json.loads(_tool_text(resp)) == {"echo": {"value": "hi"}}


def test_tools_call_string_result_is_verbatim_text():
    resp = _request(_server(), "tools/call", {"name": "plain", "arguments": {}})
    assert _tool_text(resp) == "hello 文本"
    assert "structuredContent" not in resp["result"]


def test_tool_error_becomes_iserror_result():
    resp = _request(_server(), "tools/call", {"name": "fail", "arguments": {}})
    assert resp["result"]["isError"] is True
    assert "bad argument" in _tool_text(resp)


def test_unexpected_tool_exception_is_reported_in_band():
    resp = _request(_server(), "tools/call", {"name": "boom", "arguments": {}})
    assert resp["result"]["isError"] is True
    assert "RuntimeError" in _tool_text(resp)


def test_gated_tool_refuses_with_hint_when_actions_disabled():
    resp = _request(_server(), "tools/call",
                    {"name": "write_thing", "arguments": {}})
    assert resp["result"]["isError"] is True
    assert "MCP_ALLOW_ACTIONS=1" in _tool_text(resp)


def test_unknown_tool_is_invalid_params_error():
    resp = _request(_server(), "tools/call", {"name": "nope", "arguments": {}})
    assert resp["error"]["code"] == protocol.INVALID_PARAMS
    assert "nope" in resp["error"]["message"]


def test_tools_call_requires_a_name():
    resp = _request(_server(), "tools/call", {"arguments": {}})
    assert resp["error"]["code"] == protocol.INVALID_PARAMS


# ----- resources -----

def test_resources_list_and_read():
    server = _server()
    listed = {r["uri"] for r in _request(server, "resources/list")["result"]["resources"]}
    assert listed == {"radar://stats", "radar://broken"}
    resp = _request(server, "resources/read", {"uri": "radar://stats"})
    content = resp["result"]["contents"][0]
    assert content["uri"] == "radar://stats"
    assert content["mimeType"] == "application/json"
    assert json.loads(content["text"])["by_source"][0]["source"] == "SAP-RSS"


def test_resource_template_read_extracts_and_unquotes_variables():
    server = _server()
    templates = _request(server, "resources/templates/list")["result"]["resourceTemplates"]
    assert templates[0]["uriTemplate"] == "radar://article/{article_id}"
    resp = _request(server, "resources/read", {"uri": "radar://article/42"})
    assert resp["result"]["contents"][0]["text"] == "# article 42"


def test_resource_unknown_uri_and_handler_failure_are_errors():
    server = _server()
    missing = _request(server, "resources/read", {"uri": "radar://nope"})
    assert missing["error"]["code"] == protocol.INVALID_PARAMS
    broken = _request(server, "resources/read", {"uri": "radar://broken"})
    assert broken["error"]["code"] == protocol.INVALID_PARAMS
    assert "resource is gone" in broken["error"]["message"]


# ----- prompts -----

def test_prompts_list_and_get():
    server = _server()
    prompts = {p["name"]: p for p in _request(server, "prompts/list")["result"]["prompts"]}
    assert set(prompts) == {"daily_digest", "topic_focus"}
    assert prompts["topic_focus"]["arguments"][0]["required"] is True
    resp = _request(server, "prompts/get", {"name": "topic_focus",
                                            "arguments": {"topic": "MCP"}})
    messages = resp["result"]["messages"]
    assert messages[0]["role"] == "user"
    assert messages[0]["content"]["type"] == "text"
    assert "MCP" in messages[0]["content"]["text"]


def test_prompt_missing_required_argument_is_invalid_params():
    resp = _request(_server(), "prompts/get", {"name": "topic_focus", "arguments": {}})
    assert resp["error"]["code"] == protocol.INVALID_PARAMS
    assert "topic" in resp["error"]["message"]


# ----- FastAPI mount (POST /mcp) -----

def test_mcp_http_mount_round_trip():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    register_http_routes(app, server=_server())
    client = TestClient(app)

    resp = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {},
    })
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert {t["name"] for t in resp.json()["result"]["tools"]} >= {"echo"}

    # A notification is accepted with no body (202), per Streamable HTTP.
    note = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert note.status_code == 202
    assert note.content == b""

    bad = client.post("/mcp", content=b"{not json")
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == protocol.PARSE_ERROR

    get = client.get("/mcp")
    assert get.status_code == 405
    assert get.headers["allow"] == "POST"


def test_create_server_uses_real_tool_registry():
    """The default factory must expose the radar tools, not the fixtures."""
    server = create_server(allow_actions=False)
    names = {t.name for t in server.visible_tools()}
    assert "radar_search_articles" in names
    assert "radar_briefing" in names
    assert all(not n.startswith("radar_trigger_") for n in names)
    gated = {t.name for t in server._tools.values() if t.requires_actions}
    assert gated, "trigger tools must exist and stay behind the gate"


def test_read_tool_survives_decimal_scores_from_mysql(monkeypatch):
    """The exact production failure: pymysql DECIMAL scores through a read tool.

    Unit fixtures use floats, but MySQL returns `Decimal` for every DECIMAL
    column (recommendation / rank_score / attention_score). Encoding the
    response then raised TypeError and FastAPI answered 500 instead of a
    JSON-RPC result. This pins the seam end-to-end: real tool registry ->
    tools.call -> encode_message.
    """
    from decimal import Decimal

    from radar import api

    monkeypatch.setattr(
        api,
        "list_articles",
        lambda **kwargs: [
            {
                "id": 16369,
                "title": "MCP 生产事故复盘",
                "source": "SAP-RSS",
                "recommendation": Decimal("0.83"),
                "rank_score": Decimal("0.7125"),
                "attention_score": Decimal("0.5"),
            }
        ],
    )
    server = create_server(allow_actions=False)
    resp = server.dispatch(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "radar_list_articles", "arguments": {"limit": 1}},
        }
    )
    assert resp["result"].get("isError") is not True
    item = resp["result"]["structuredContent"]["items"][0]
    assert item["recommendation"] == 0.83
    assert isinstance(item["recommendation"], float)

    # Text content must also keep numbers as numbers, not "0.83" strings.
    text = json.loads(resp["result"]["content"][0]["text"])
    assert text["items"][0]["rank_score"] == 0.7125

    # And the wire response must be encodable: this is where the 500 happened.
    encoded = protocol.encode_message(resp)
    assert '"recommendation":0.83' in encoded


def test_http_transport_encodes_decimal_tool_result():
    """handle_http_body must return 200 (not raise) for DB-native values."""
    from decimal import Decimal

    from radar.mcp import http as http_transport

    tools = [
        Tool(
            "scores",
            "return DECIMAL-ish scores",
            {"type": "object", "properties": {}},
            lambda args: {"recommendation": Decimal("0.91")},
        )
    ]
    server = MCPServer(tools=tools, resources=[], templates=[], prompts=[])
    raw = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "scores", "arguments": {}},
        }
    )
    status, _headers, body = http_transport.handle_http_body(raw, server.dispatch)
    assert status == 200
    payload = json.loads(body)
    assert payload["result"]["structuredContent"]["recommendation"] == 0.91
