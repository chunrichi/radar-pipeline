"""MCP server: the registry and JSON-RPC dispatch table.

`MCPServer` is deliberately transport-agnostic. `protocol.serve_stdio` and
`http.serve_http` only know how to move JSON-RPC messages; everything that
decides *what* a message means lives here, which is also why the whole dispatch
table is testable with plain dicts and no socket.

Two registration rules keep the surface honest:

  * handlers live in `tools.py` and never touch FastAPI responses — they raise
    `ToolError`, which becomes an `isError: true` tool result (a JSON-RPC
    success, so the model can read the failure and retry differently);
  * `requires_actions` tools are filtered out of `tools/list` unless
    `MCP_ALLOW_ACTIONS=1`. Advertising a tool and then refusing it wastes a
    model turn, and the gate must not depend on the client behaving well.

The same `MCPServer` instance is used by both transports: `python -m radar.mcp`
builds one for stdio, and `radar.api` mounts one at `/mcp` (unless `MCP_HTTP=0`)
so a remote agent piggybacks on the already-running API process.
"""
from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

# FastAPI/Starlette are only needed by `register_http_routes`, but the request
# handler's annotations must resolve against this module's globals: with
# `from __future__ import annotations`, a locally-imported `Request` leaves the
# parameter unresolved and FastAPI turns it into a required query parameter
# (422 on every call). Import them at module scope; both ship with the app.
from fastapi import Request
from starlette.responses import Response

from ..config import settings
from . import protocol
from .types import Prompt, Resource, ResourceTemplate, Tool, ToolError

SERVER_NAME = "radar-mcp"
SERVER_VERSION = "0.1.0"

# Sent in the `initialize` result. Kept short on purpose: the tool descriptions
# already carry the per-argument detail, this is the "what is this server for".
INSTRUCTIONS = (
    "radar-pipeline（中文技术内容雷达）的 MCP 入口。"
    "默认只读：radar_briefing 取每日早报，radar_search_articles 搜索文章，"
    "radar_get_article 读全文，radar_list_articles / radar_clusters 浏览与聚类，"
    "radar_stats / radar_analytics / radar_list_tasks 看运行状态。"
    "写操作（触发抓取/分类等）默认关闭，需服务端设置 MCP_ALLOW_ACTIONS=1。"
    "所有内容为中文，回答时优先引用文章标题与链接。"
)

_TEMPLATE_VAR = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _template_pattern(uri_template: str) -> re.Pattern[str]:
    """Compile `radar://article/{article_id}` into a matching regex.

    Only whole-segment `{var}` placeholders are supported (that is all MCP
    resource templates need here); everything else is matched literally.
    """
    parts: list[str] = []
    last = 0
    for m in _TEMPLATE_VAR.finditer(uri_template):
        parts.append(re.escape(uri_template[last:m.start()]))
        parts.append(f"(?P<{m.group(1)}>[^/]+)")
        last = m.end()
    parts.append(re.escape(uri_template[last:]))
    return re.compile("^" + "".join(parts) + "$")


def _as_text(value: Any) -> tuple[str, dict | None]:
    """Render a handler result as MCP text content + optional structured data.

    Strings are passed through verbatim (tools that build markdown already did
    the formatting); everything else is pretty-printed JSON so the model can
    read it. `structuredContent` is only attached for objects, as the spec
    requires it to be a JSON object rather than an array or scalar.
    """
    if isinstance(value, str):
        return value, None
    text = json.dumps(value, ensure_ascii=False, indent=2,
                      default=protocol.json_default)
    return text, (value if isinstance(value, dict) else None)


class MCPServer:
    """One registry of tools/resources/prompts plus the dispatch table."""

    def __init__(
        self,
        *,
        tools: list[Tool] | None = None,
        resources: list[Resource] | None = None,
        templates: list[ResourceTemplate] | None = None,
        prompts: list[Prompt] | None = None,
        allow_actions: bool | None = None,
    ):
        if tools is None:
            from .tools import TOOLS as tools
        if resources is None:
            from .tools import RESOURCES as resources
        if templates is None:
            from .tools import RESOURCE_TEMPLATES as templates
        if prompts is None:
            from .tools import PROMPTS as prompts

        self.allow_actions = (
            bool(settings.mcp_allow_actions) if allow_actions is None else allow_actions
        )
        self._tools = {t.name: t for t in tools}
        self._resources = {r.uri: r for r in resources}
        self._templates = [(t, _template_pattern(t.uri_template)) for t in templates]
        self._prompts = {p.name: p for p in prompts}
        self.protocol_version = protocol.LATEST_PROTOCOL_VERSION
        self.client_info: dict | None = None

    # ----- descriptors -----

    def capabilities(self) -> dict[str, Any]:
        return {
            "tools": {"listChanged": False},
            "resources": {"subscribe": False, "listChanged": False},
            "prompts": {"listChanged": False},
        }

    def visible_tools(self) -> list[Tool]:
        if self.allow_actions:
            return list(self._tools.values())
        return [t for t in self._tools.values() if not t.requires_actions]

    # ----- dispatch -----

    def dispatch(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one decoded JSON-RPC message.

        Returns the response dict, or None when the message is a notification
        (no reply is allowed). Unknown notifications are ignored silently, as
        the spec requires — only an unknown *request* produces an error.

        MCP forbids null request ids, and a notification is defined by the
        absence of `id`; either way there is nobody to answer. Such a message is
        dropped before any handler runs, so an unaddressable `tools/call`
        cannot fire a write tool whose result nobody can observe.
        """
        msg_id = message.get("id")
        if "id" not in message or msg_id is None:
            return None
        method = message.get("method") or ""
        if not isinstance(method, str):
            return protocol.error_response(
                msg_id, protocol.INVALID_REQUEST, "method must be a string"
            )
        handler = self._handlers().get(method)
        if handler is None:
            return protocol.error_response(
                msg_id, protocol.METHOD_NOT_FOUND, f"Method not found: {method}"
            )
        try:
            result = handler(message.get("params") or {})
        except ToolError as exc:
            return protocol.error_response(msg_id, protocol.INVALID_PARAMS, str(exc))
        except Exception as exc:  # noqa: BLE001 - last-resort boundary
            print(f"[radar-mcp] {method} failed: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return protocol.error_response(
                msg_id, protocol.INTERNAL_ERROR, f"internal error: {type(exc).__name__}"
            )
        return protocol.success_response(msg_id, result)

    def _handlers(self) -> dict[str, Callable[[dict[str, Any]], Any]]:
        # Built per call so `allow_actions` can be flipped in tests (and so a
        # subclass can override a single method without rebuilding the table).
        return {
            "initialize": self._initialize,
            "ping": self._ping,
            "tools/list": self._tools_list,
            "tools/call": self._tools_call,
            "resources/list": self._resources_list,
            "resources/templates/list": self._resources_templates_list,
            "resources/read": self._resources_read,
            "prompts/list": self._prompts_list,
            "prompts/get": self._prompts_get,
            "logging/setLevel": self._noop,
        }

    # ----- method handlers -----

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        self.protocol_version = protocol.negotiate_version(requested)
        client = params.get("clientInfo")
        self.client_info = client if isinstance(client, dict) else None
        return {
            "protocolVersion": self.protocol_version,
            "capabilities": self.capabilities(),
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }

    def _ping(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _noop(self, params: dict[str, Any]) -> dict[str, Any]:
        return {}

    def _tools_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {"tools": [t.descriptor() for t in self.visible_tools()]}

    def _tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise ToolError("tools/call needs a tool name")
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"unknown tool: {name}")
        if tool.requires_actions and not self.allow_actions:
            return _tool_result(
                "写操作默认关闭：服务端需设置 MCP_ALLOW_ACTIONS=1 才能调用 "
                f"{name}。当前任务只提供只读工具。",
                is_error=True,
            )
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ToolError("tools/call arguments must be an object")
        try:
            value = tool.handler(arguments)
        except ToolError as exc:
            return _tool_result(str(exc), is_error=True)
        except Exception as exc:  # noqa: BLE001 - handler boundary
            # A handler blowing up is a server bug, not a model mistake: log the
            # traceback but still answer in-band so the model can continue.
            print(f"[radar-mcp] tool {name} failed: {exc}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            return _tool_result(
                f"工具执行失败（{type(exc).__name__}）：{exc}", is_error=True
            )
        text, structured = _as_text(value)
        return _tool_result(text, structured=structured)

    def _resources_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "resources": [
                {
                    "uri": r.uri,
                    "name": r.name,
                    "description": r.description,
                    "mimeType": r.mime_type,
                }
                for r in self._resources.values()
            ]
        }

    def _resources_templates_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "resourceTemplates": [
                {
                    "uriTemplate": t.uri_template,
                    "name": t.name,
                    "description": t.description,
                    "mimeType": t.mime_type,
                }
                for t, _ in self._templates
            ]
        }

    def _resources_read(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            raise ToolError("resources/read needs a uri")
        resource = self._resources.get(uri)
        if resource is not None:
            text, _ = _as_text(_call_handler(resource.handler))
            return _resource_content(uri, resource.mime_type, text)
        for template, pattern in self._templates:
            m = pattern.match(uri)
            if m:
                variables = {k: unquote(v) for k, v in m.groupdict().items()}
                text, _ = _as_text(_call_handler(template.handler, variables))
                return _resource_content(uri, template.mime_type, text)
        raise ToolError(f"unknown resource: {uri}")

    def _prompts_list(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "prompts": [
                {
                    "name": p.name,
                    "description": p.description,
                    "arguments": p.arguments,
                }
                for p in self._prompts.values()
            ]
        }

    def _prompts_get(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise ToolError("prompts/get needs a prompt name")
        prompt = self._prompts.get(name)
        if prompt is None:
            raise ToolError(f"unknown prompt: {name}")
        raw = params.get("arguments") or {}
        if not isinstance(raw, dict):
            raise ToolError("prompts/get arguments must be an object")
        arguments = {str(k): "" if v is None else str(v) for k, v in raw.items()}
        for spec in prompt.arguments:
            if spec.get("required") and not arguments.get(spec.get("name", "")):
                raise ToolError(
                    f"prompt {name} requires argument: {spec.get('name')}"
                )
        messages = prompt.handler(arguments)
        return {"description": prompt.description, "messages": messages}


def _call_handler(handler: Callable[..., Any], *args: Any) -> Any:
    """Run a resource handler, mapping its failure to a JSON-RPC-visible error."""
    try:
        return handler(*args)
    except ToolError:
        raise
    except Exception as exc:
        print(f"[radar-mcp] resource handler failed: {exc}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        raise ToolError(f"资源读取失败（{type(exc).__name__}）：{exc}") from exc


def _json_native(value: Any) -> Any:
    """Round-trip a value through the same encoder the transport uses.

    `structuredContent` is part of the JSON-RPC payload, so it must already be
    JSON-native (a MySQL DECIMAL must be a float here, not only at write time):
    a client or transport that serializes the dict itself would otherwise hit
    the same TypeError that made read tools answer HTTP 500 in production.
    """
    return json.loads(
        json.dumps(value, ensure_ascii=False, default=protocol.json_default)
    )


def _tool_result(
    text: str,
    *,
    is_error: bool = False,
    structured: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if structured is not None:
        result["structuredContent"] = _json_native(structured)
    if is_error:
        result["isError"] = True
    return result


def _resource_content(uri: str, mime_type: str, text: str) -> dict[str, Any]:
    return {"contents": [{"uri": uri, "mimeType": mime_type, "text": text}]}


def create_server(**kwargs: Any) -> MCPServer:
    """Build the radar MCP server (used by both transports)."""
    return MCPServer(**kwargs)


def describe_server() -> dict[str, Any]:
    """Describe the MCP surface for the dashboard's connection-info page.

    The `/mcp` page renders this dict as-is, so the payload is computed from the
    same registries and gate the server really uses — a hard-coded copy in the
    front-end would drift the moment a tool is added or MCP_ALLOW_ACTIONS is
    flipped. `create_server()` is rebuilt per call for that reason: the action
    gate reads the env-derived settings, so a page refresh is enough after
    changing it (no process restart).

    The `stdio` block tells a desktop client how to spawn `python -m radar.mcp`:
    `cwd` must be `backend/` because `-m radar` resolves the package from it,
    and on the deploy host `PYTHONPATH` points at the vendored dependencies.
    `vendored_python` stays None on dev boxes (there is no `_vendor/bin/python`).
    """
    from ..config import ROOT
    from . import tools as registry

    server = create_server()
    allow_actions = bool(server.allow_actions)
    vendor_dir = ROOT / "_vendor"
    vendor = vendor_dir.is_dir()
    vendored_python = vendor_dir / "bin" / "python"
    pythonpath = ".:_vendor" if vendor else "."
    command = f"cd {ROOT} && PYTHONPATH={pythonpath} {sys.executable} -m radar.mcp"

    return {
        "available": True,
        "enabled": bool(settings.mcp_http),
        "http_path": "/mcp",
        "server": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "protocol": {
            "versions": list(protocol.PROTOCOL_VERSIONS),
            "latest": protocol.LATEST_PROTOCOL_VERSION,
        },
        "allow_actions": allow_actions,
        "instructions": INSTRUCTIONS,
        "stats": {
            "tools": len(registry.TOOLS),
            "readonly": sum(1 for t in registry.TOOLS if t.read_only),
            "actions": sum(1 for t in registry.TOOLS if t.requires_actions),
            "resources": len(registry.RESOURCES),
            "resource_templates": len(registry.RESOURCE_TEMPLATES),
            "prompts": len(registry.PROMPTS),
        },
        "tools": [
            {
                "name": tool.name,
                "title": tool.title,
                "description": tool.description,
                "read_only": bool(tool.read_only),
                "requires_actions": bool(tool.requires_actions),
                # Exactly the visibility rule of `tools/list`: read-only tools
                # are always usable, gated ones only when actions are enabled.
                "available": allow_actions or not tool.requires_actions,
                "input_schema": tool.input_schema,
            }
            for tool in registry.TOOLS
        ],
        "resources": [
            {
                "uri": resource.uri,
                "name": resource.name,
                "description": resource.description,
                "mime_type": resource.mime_type,
            }
            for resource in registry.RESOURCES
        ],
        "resource_templates": [
            {
                "uri_template": template.uri_template,
                "name": template.name,
                "description": template.description,
                "mime_type": template.mime_type,
            }
            for template in registry.RESOURCE_TEMPLATES
        ],
        "prompts": [
            {
                "name": prompt.name,
                "description": prompt.description,
                "arguments": prompt.arguments,
            }
            for prompt in registry.PROMPTS
        ],
        "stdio": {
            "python": sys.executable,
            "cwd": str(ROOT),
            "vendor": vendor,
            "pythonpath": pythonpath,
            "command": command,
            "vendored_python": str(vendored_python) if vendored_python.exists() else None,
        },
    }


# ----- HTTP mounting (FastAPI / Streamable HTTP subset) -----

def register_http_routes(app: Any, path: str = "/mcp", server: MCPServer | None = None) -> MCPServer:
    """Expose the MCP endpoint on an existing FastAPI app.

    Mounted by `radar.api` when `MCP_HTTP=1` (the default) so a remote client
    can speak MCP to the same process that serves the dashboard. The transport
    is the "JSON response" half of Streamable HTTP: each POST carries one
    JSON-RPC message and gets one JSON response. Notifications get 202.

    Session ids are not minted here. The server is stateless, and the spec only
    requires a client to echo a session id the server chose to give it; echoing
    one the client brought is enough for clients that manage their own.
    """
    from . import http as http_transport

    srv = server or create_server()

    # No return annotation on the routes on purpose: with `from __future__
    # import annotations` FastAPI resolves them against module globals, where
    # `Response` is not imported (it is local to this factory), and would treat
    # it as a response_model, answering 422 instead of the JSON-RPC body.
    @app.post(path, include_in_schema=False)
    async def _mcp_post(request: Request):
        raw = await request.body()
        status, headers, payload = http_transport.handle_http_body(
            raw,
            srv.dispatch,
            protocol_version=request.headers.get("mcp-protocol-version"),
            session_id=request.headers.get("mcp-session-id"),
        )
        return Response(
            content=payload,
            status_code=status,
            headers={k: v for k, v in headers.items() if k.lower() != "content-length"},
            media_type=headers.get("Content-Type", "application/json"),
        )

    @app.get(path, include_in_schema=False)
    async def _mcp_get():
        return _method_not_allowed()

    @app.delete(path, include_in_schema=False)
    async def _mcp_delete():
        return _method_not_allowed()

    return srv


def _method_not_allowed() -> Any:
    body = protocol.error_response(
        None, protocol.INVALID_REQUEST, "MCP endpoint accepts POST only"
    )
    return Response(
        content=json.dumps(body, ensure_ascii=False),
        status_code=405,
        headers={"Allow": "POST", "Content-Type": "application/json"},
    )
