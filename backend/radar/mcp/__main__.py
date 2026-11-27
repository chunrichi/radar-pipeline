"""Run the radar MCP server: ``python -m radar.mcp [--transport ...]``.

stdio is the default because that is what desktop clients (Claude Desktop,
Cursor, Claude Code, DeepSeek Harness) launch: the client spawns this process
and talks newline-delimited JSON-RPC on stdin/stdout. HTTP is for clients that
cannot spawn a subprocess — including the `/mcp` endpoint that `radar.api`
mounts on the dashboard process (see `server.register_http_routes`).

Nothing here touches MySQL at startup: the server comes up even when the
database is down, and the first tool call reports the connection failure as an
`isError` result instead of killing the process.
"""
from __future__ import annotations

import argparse
import sys

from . import http as http_transport
from . import protocol
from .server import SERVER_NAME, SERVER_VERSION, create_server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m radar.mcp",
        description="radar-pipeline MCP server (JSON-RPC 2.0, stdlib only)",
    )
    ap.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="stdio = desktop clients (default); http = remote / no subprocess",
    )
    ap.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=9091, help="HTTP port (default 9091)")
    args = ap.parse_args(argv)

    server = create_server()
    visible = server.visible_tools()
    gated = len(server._tools) - len(visible)
    note = f", {gated} 个写操作工具未启用（MCP_ALLOW_ACTIONS=1 打开）" if gated else ""
    print(
        f"[{SERVER_NAME}] v{SERVER_VERSION} ready: "
        f"{len(visible)} tools, {len(server._resources)} resources, "
        f"{len(server._prompts)} prompts{note}",
        file=sys.stderr,
    )

    if args.transport == "stdio":
        return protocol.serve_stdio(server.dispatch)

    print(
        f"[{SERVER_NAME}] listening on http://{args.host}:{args.port}/mcp "
        "(POST one JSON-RPC message per request)",
        file=sys.stderr,
    )
    http_transport.serve_http(server.dispatch, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
