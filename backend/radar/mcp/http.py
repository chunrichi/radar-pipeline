"""Minimal Streamable HTTP transport for the MCP server.

MCP's Streamable HTTP transport is a POST endpoint that answers with either a
single JSON document or an SSE stream. The radar server only exposes
request/response tools and resources: every dispatch completes immediately and
never pushes server-initiated messages, so there is nothing to stream. This
module implements the single-JSON-document subset:

  POST /mcp
    -> 200 application/json  for a request
    -> 202 empty body        for a notification (JSON-RPC returns no response)
    -> 400 application/json  for malformed JSON / JSON-RPC framing errors

State a full implementation would keep (sessions, resumable SSE ids) is
deliberately absent; `Mcp-Session-Id` and `MCP-Protocol-Version` are only
echoed when the caller of `handle_http_body` supplies them.

Only the standard library: `http.server` is enough, and `radar/api.py` must not
learn about MCP — the stdio transport runs in the same process as the API.
"""
from __future__ import annotations

import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from . import protocol
from .protocol import Dispatch

# Far above any tool call we accept (arguments are short) while still bounding
# what a stray client can make the process buffer.
MAX_REQUEST_BYTES = 4 * 1024 * 1024

_MCP_PATH = "/mcp"
_CONTENT_TYPE = "application/json"


def _encode(message: dict[str, Any]) -> bytes:
    return protocol.encode_message(message).encode("utf-8")


def _json_headers(protocol_version: str | None,
                  session_id: str | None) -> dict[str, str]:
    headers = {"Content-Type": _CONTENT_TYPE}
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if protocol_version:
        headers["MCP-Protocol-Version"] = protocol_version
    return headers


def handle_http_body(raw: bytes | str, dispatch: Dispatch, *,
                     protocol_version: str | None = None,
                     session_id: str | None = None,
                     ) -> tuple[int, dict[str, str], bytes]:
    """Handle one POST /mcp exchange: (status, headers, JSON body).

    Kept separate from `BaseHTTPRequestHandler` so server.py and the tests can
    exercise the protocol rules without a socket. The return status is the
    HTTP one; the JSON-RPC error code lives in the body, which is what lets a
    client tell a parse error (400/-32700) from a batch rejection (400/-32600).
    """
    headers = _json_headers(protocol_version, session_id)

    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return 400, headers, _encode(protocol.error_response(
                None, protocol.PARSE_ERROR, "Parse error: body is not valid UTF-8"))
    else:
        text = raw

    message, error = protocol.parse_message(text)
    if error is not None:
        return 400, headers, _encode(error)
    assert message is not None  # parse_message returns exactly one side

    # Same policy as the stdio transport: a handler bug becomes a JSON-RPC
    # error over HTTP 200 (the exchange itself succeeded) and is logged.
    try:
        response = dispatch(message)
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        response = protocol.error_response(
            message.get("id"), protocol.INTERNAL_ERROR, "Internal error")

    if response is None:
        # Notification: JSON-RPC says don't answer, and the transport maps
        # "accepted, nothing to return" to 202 with an empty body.
        return 202, headers, b""
    return 200, headers, _encode(response)


def _path(raw_path: str) -> str:
    """Path only — drop the query string and the trailing slash clients add."""
    return urlsplit(raw_path).path.rstrip("/") or "/"


def make_http_server(dispatch: Dispatch, host: str = "127.0.0.1",
                     port: int = 9091) -> ThreadingHTTPServer:
    """Build (and bind) the HTTP server; call `serve_forever()` to accept.

    Binding happens in the constructor, so `server.server_address[1]` is the
    real port immediately — that is how tests and `serve_http`'s `ready` event
    get a random port from `port=0`.
    """

    class Handler(BaseHTTPRequestHandler):
        # HTTP/1.1 plus an explicit Content-Length on every response: otherwise
        # keep-alive clients wait for an EOF that never comes.
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            if _path(self.path) != _MCP_PATH:
                # The request body is unread; keeping the connection alive
                # would parse those bytes as the next request line.
                self.close_connection = True
                self._send_not_found()
                return
            if self.headers.get("Transfer-Encoding"):
                # We only read a Content-Length body; with chunked framing the
                # leftover bytes would be parsed as the next request on a
                # keep-alive connection.
                self.close_connection = True
                self._send_json(400, protocol.error_response(
                    None, protocol.INVALID_REQUEST,
                    "Transfer-Encoding is not supported; send Content-Length"))
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(400, protocol.error_response(
                    None, protocol.INVALID_REQUEST, "Invalid Content-Length"))
                return
            if length > MAX_REQUEST_BYTES:
                # Don't drain megabytes just to reject them; closing the socket
                # is the only safe option once we stop reading the body.
                self.close_connection = True
                self._send_json(413, protocol.error_response(
                    None, protocol.INVALID_REQUEST, "Request body too large"))
                return
            body = self.rfile.read(length) if length else b""
            status, headers, payload = handle_http_body(body, dispatch)
            self._send(status, payload, headers)

        def do_GET(self) -> None:
            # A GET here would mean the client expects the SSE stream we don't
            # implement; 405 + Allow is the honest answer.
            self._method_not_allowed_or_not_found()

        def do_PUT(self) -> None:
            self._method_not_allowed_or_not_found()

        def do_DELETE(self) -> None:
            self._method_not_allowed_or_not_found()

        def do_PATCH(self) -> None:
            self._method_not_allowed_or_not_found()

        def _method_not_allowed_or_not_found(self) -> None:
            if _path(self.path) != _MCP_PATH:
                self._send_not_found()
                return
            self._send_json(405, protocol.error_response(
                None, protocol.INVALID_REQUEST,
                "Method not allowed: use POST /mcp"), {"Allow": "POST"})

        def _send_not_found(self) -> None:
            self._send_json(404, protocol.error_response(
                None, protocol.INVALID_REQUEST, f"Not found: {_path(self.path)}"))

        def _send_json(self, status: int, message: dict[str, Any],
                       extra_headers: dict[str, str] | None = None) -> None:
            headers = {"Content-Type": _CONTENT_TYPE}
            if extra_headers:
                headers.update(extra_headers)
            self._send(status, _encode(message), headers)

        def _send(self, status: int, body: bytes,
                  headers: dict[str, str]) -> None:
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def serve_http(dispatch: Dispatch, host: str = "127.0.0.1", port: int = 9091,
               ready: threading.Event | None = None) -> None:
    """Serve until Ctrl-C, then close the listening socket.

    `ready` is set once the socket is bound (constructor returned), which lets
    a supervisor/test wait for availability without polling the port.
    """
    server = make_http_server(dispatch, host=host, port=port)
    if ready is not None:
        ready.set()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Safe from this thread: serve_forever() already set its "stopped"
        # event before unwinding, so shutdown() returns instead of blocking.
        server.shutdown()
        server.server_close()
