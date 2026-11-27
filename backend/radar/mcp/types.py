"""Shared model objects for the read-mostly MCP surface.

The MCP layer is deliberately dependency-free: JSON-RPC 2.0 is implemented on
the standard library (see `protocol.py`) instead of pulling in the official
`mcp` SDK. Two reasons, both operational:

  * the deploy host vendors its Python packages in `backend/_vendor/`, and a
    new runtime dependency means a manual re-vendor before `radar-api` can
    restart;
  * the surface we expose is tiny (tools + resources + prompts), and the wire
    format is stable JSON-RPC — reimplementing the framing is cheaper than
    tracking SDK breaking changes.

`tools.py` builds four module-level lists of the objects below; `server.py`
publishes them. Handlers never raise `HTTPException` out of this package (that
would leak FastAPI into the protocol layer) — they raise `ToolError`, which the
server turns into an `isError: true` tool result.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# A tool handler receives the decoded JSON-RPC `arguments` object. The server
# does not validate it against `input_schema` beyond "missing → {}"; handlers
# own their argument handling (clamping, date parsing, ...). The return value is
# either a str (returned verbatim as text content) or anything JSON-serializable
# (pretty-printed + also exposed as `structuredContent`).
ToolHandler = Callable[[dict[str, Any]], Any]

# Resource handlers take no arguments; template handlers receive the extracted
# URI variables (e.g. {"article_id": "42"}). Both return str or JSON-able data.
ResourceHandler = Callable[[], Any]
ResourceTemplateHandler = Callable[[dict[str, str]], Any]

# Prompt handlers receive the prompt arguments and return MCP `messages`.
PromptHandler = Callable[[dict[str, str]], list[dict[str, Any]]]


class ToolError(Exception):
    """A user-visible failure: the message travels to the caller as tool output.

    Raise it for anything the caller can act on (bad article id, unknown
    source, MySQL unreachable, nothing left to classify). Unexpected exceptions
    are reported the same way by the server but additionally logged to stderr,
    so an operator can tell "the model asked for something impossible" apart
    from "the server has a bug".
    """


@dataclass(frozen=True)
class Tool:
    """One callable MCP tool (advertised via `tools/list`)."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    read_only: bool = True
    # Gated tools are only advertised when MCP_ALLOW_ACTIONS=1. Keeping the
    # gate on the descriptor (instead of building two tool lists) means the
    # env var can be flipped without re-importing `tools.py`.
    requires_actions: bool = False
    title: str | None = None

    def descriptor(self) -> dict[str, Any]:
        """The MCP wire shape for this tool."""
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": self.read_only,
                "openWorldHint": False,
            },
        }
        if self.title:
            out["annotations"]["title"] = self.title
        return out


@dataclass(frozen=True)
class Resource:
    """One fixed-URI MCP resource (advertised via `resources/list`)."""

    uri: str
    name: str
    description: str
    mime_type: str
    handler: ResourceHandler


@dataclass(frozen=True)
class ResourceTemplate:
    """A parameterised resource, e.g. `radar://article/{article_id}`."""

    uri_template: str
    name: str
    description: str
    mime_type: str
    handler: ResourceTemplateHandler


@dataclass(frozen=True)
class Prompt:
    """One user-invokable prompt (advertised via `prompts/list`)."""

    name: str
    description: str
    handler: PromptHandler
    arguments: list[dict[str, Any]] = field(default_factory=list)
