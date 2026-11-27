"""MCP (Model Context Protocol) server for the radar pipeline.

Exposes the dashboard's data and (opt-in) pipeline triggers to AI clients over
JSON-RPC 2.0 — stdio for desktop clients, HTTP for remote ones. The protocol
layer is stdlib-only; see `protocol.py` for the transport details, `server.py`
for the dispatch table and `tools.py` for what is actually exposed.

Typical use:

    python -m radar.mcp                 # stdio: client spawns it
    MCP_ALLOW_ACTIONS=1 python -m radar.mcp   # also advertise trigger tools

`radar.api` mounts the same server at ``POST /mcp`` unless ``MCP_HTTP=0``.
"""
from __future__ import annotations

from .server import MCPServer, create_server, register_http_routes

__all__ = ["MCPServer", "create_server", "main", "register_http_routes"]


def main(argv: list[str] | None = None) -> int:
    """CLI entry point (``python -m radar.mcp``)."""
    from .__main__ import main as _main

    return _main(argv)
