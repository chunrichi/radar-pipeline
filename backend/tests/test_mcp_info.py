"""Tests for the MCP connection-info payload (`describe_server` + GET /api/mcp).

The `/mcp` page renders this payload verbatim, so the tests pin the parts the
front-end depends on: counts that must add up, per-tool availability that tracks
the MCP_ALLOW_ACTIONS gate, and a copy-pasteable stdio command. No DB and no
network — `describe_server()` only reads the in-process registries, and the
FastAPI route is exercised with `TestClient`, which does not run the startup
migrations.

Run with pytest:

    cd backend && ../tmp/testvenv/bin/python -m pytest tests/test_mcp_info.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-mcp-info-test.db")

from radar import config
from radar.mcp import protocol
from radar.mcp.server import (
    INSTRUCTIONS,
    SERVER_NAME,
    SERVER_VERSION,
    describe_server,
)

EXPECTED_TOOL_COUNT = 12
EXPECTED_READONLY = 9
EXPECTED_ACTIONS = 3
TRIGGER_TOOLS = ("radar_trigger_fetch", "radar_trigger_classify", "radar_trigger_rule")


def _client():
    """A TestClient for the dashboard app, imported here to keep collection light."""
    from fastapi.testclient import TestClient

    from radar import api

    return TestClient(api.app)


# ----- describe_server(): shape + counts -----


def test_describe_server_structure_and_counts():
    info = describe_server()

    assert info["available"] is True
    assert info["http_path"] == "/mcp"
    assert info["enabled"] == config.settings.mcp_http
    assert info["server"] == {"name": SERVER_NAME, "version": SERVER_VERSION}
    assert info["protocol"] == {
        "versions": list(protocol.PROTOCOL_VERSIONS),
        "latest": protocol.LATEST_PROTOCOL_VERSION,
    }
    assert info["instructions"] == INSTRUCTIONS

    stats = info["stats"]
    assert stats == {
        "tools": EXPECTED_TOOL_COUNT,
        "readonly": EXPECTED_READONLY,
        "actions": EXPECTED_ACTIONS,
        "resources": 2,
        "resource_templates": 2,
        "prompts": 3,
    }
    # The counts are derived from the lists, so both sides must agree — that is
    # what keeps the stat cards honest when a tool/resource is added.
    assert len(info["tools"]) == stats["tools"]
    assert sum(tool["read_only"] for tool in info["tools"]) == stats["readonly"]
    assert sum(tool["requires_actions"] for tool in info["tools"]) == stats["actions"]
    assert len(info["resources"]) == stats["resources"]
    assert len(info["resource_templates"]) == stats["resource_templates"]
    assert len(info["prompts"]) == stats["prompts"]


def test_resource_and_prompt_entries_have_documented_fields():
    info = describe_server()

    for resource in info["resources"]:
        assert set(resource) == {"uri", "name", "description", "mime_type"}
        assert resource["uri"].startswith("radar://")
        assert resource["mime_type"]
    for template in info["resource_templates"]:
        assert set(template) == {"uri_template", "name", "description", "mime_type"}
        assert "{" in template["uri_template"]
        assert template["mime_type"]
    for prompt in info["prompts"]:
        assert set(prompt) == {"name", "description", "arguments"}
        assert isinstance(prompt["arguments"], list)


# ----- describe_server(): tools + action gate -----


def test_tool_order_fields_and_default_gate(monkeypatch):
    monkeypatch.setattr(config.settings, "mcp_allow_actions", False)
    info = describe_server()

    assert info["allow_actions"] is False
    names = [tool["name"] for tool in info["tools"]]
    assert names[0] == "radar_search_articles"
    assert [n for n in names if n.startswith("radar_trigger_")] == list(TRIGGER_TOOLS)

    for tool in info["tools"]:
        assert set(tool) == {
            "name",
            "title",
            "description",
            "read_only",
            "requires_actions",
            "available",
            "input_schema",
        }
        assert isinstance(tool["input_schema"], dict)
        assert tool["input_schema"]["type"] == "object"
        # The page greys out gated tools; read-only ones are always usable.
        assert tool["available"] is (tool["name"] not in TRIGGER_TOOLS)


def test_allow_actions_gate_flips_tool_availability(monkeypatch):
    monkeypatch.setattr(config.settings, "mcp_allow_actions", True)
    info = describe_server()

    assert info["allow_actions"] is True
    assert all(tool["available"] is True for tool in info["tools"])
    assert info["stats"]["actions"] == len(TRIGGER_TOOLS)


def test_enabled_follows_mcp_http_setting(monkeypatch):
    monkeypatch.setattr(config.settings, "mcp_http", False)
    assert describe_server()["enabled"] is False

    monkeypatch.setattr(config.settings, "mcp_http", True)
    assert describe_server()["enabled"] is True


# ----- describe_server(): stdio block -----


def test_stdio_block_is_copy_pasteable():
    info = describe_server()
    stdio = info["stdio"]

    assert set(stdio) == {
        "python",
        "cwd",
        "vendor",
        "pythonpath",
        "command",
        "vendored_python",
    }
    python = stdio["python"]
    assert os.path.isabs(python)
    assert os.path.exists(python)

    cwd = stdio["cwd"]
    assert os.path.isdir(cwd)
    assert Path(cwd).name == "backend"

    assert stdio["vendor"] is (Path(cwd) / "_vendor").is_dir()
    assert stdio["pythonpath"] == (".:_vendor" if stdio["vendor"] else ".")

    command = stdio["command"]
    assert command.startswith(f"cd {cwd} && ")
    assert "-m radar.mcp" in command
    assert python in command

    expected_vendored = Path(cwd) / "_vendor" / "bin" / "python"
    assert stdio["vendored_python"] == (
        str(expected_vendored) if expected_vendored.exists() else None
    )

    # The whole payload must survive the JSON response without a custom encoder.
    assert json.dumps(info, ensure_ascii=False)


# ----- GET /api/mcp -----


def test_api_mcp_route_returns_payload():
    response = _client().get("/api/mcp")

    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True
    assert body["http_path"] == "/mcp"
    assert len(body["tools"]) == EXPECTED_TOOL_COUNT


def test_api_mcp_route_degrades_when_mcp_import_fails(monkeypatch):
    from radar.mcp import server as mcp_server

    def _unavailable():
        raise ImportError("radar.mcp not deployed")

    monkeypatch.setattr(mcp_server, "describe_server", _unavailable)
    response = _client().get("/api/mcp")

    assert response.status_code == 200
    assert response.json() == {
        "available": False,
        "enabled": False,
        "error": "radar.mcp not deployed",
    }
