"""Tests for the minimal Streamable HTTP transport (POST /mcp one-shot JSON).

The transport only has to get four things right, and each is a separate way a
remote MCP client can break:

  * a request answers 200 with a JSON-RPC document (never chunked/SSE);
  * a notification answers 202 with an empty body — writing JSON there confuses
    clients that send fire-and-forget `notifications/initialized`;
  * malformed JSON and JSON-RPC batching answer 400 with the error *in the
    body*, so the client can tell -32700 from -32600;
  * the HTTP surface is tiny: POST /mcp (with or without trailing slash),
    GET -> 405, anything else 404.

A real socket is used for the handler tests (bound to 127.0.0.1 on port 0 with
a 5 s timeout) and the server is always shut down in a finally block. No DB,
no network, plain asserts.
"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-mcp-test.db")

from radar.mcp import http as mcp_http
from radar.mcp import protocol

HOST = "127.0.0.1"
TIMEOUT = 5.0


def _dispatch(message: dict) -> dict | None:
    """Echo the method back; silent for notifications."""
    if message.get("id") is None:
        return None
    return protocol.success_response(message["id"], {"echo": message["method"]})


def _decode(raw: bytes) -> dict:
    return json.loads(raw.decode("utf-8"))


def _start_server() -> tuple[mcp_http.ThreadingHTTPServer, threading.Thread]:
    server = mcp_http.make_http_server(_dispatch, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server: mcp_http.ThreadingHTTPServer,
                 thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=TIMEOUT)


# ----- handle_http_body -----


def test_handle_http_body_request_is_200_json() -> None:
    raw = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    status, headers, body = mcp_http.handle_http_body(raw, _dispatch)

    assert status == 200
    assert headers == {"Content-Type": "application/json"}
    assert isinstance(body, bytes)
    assert _decode(body) == protocol.success_response(1, {"echo": "tools/list"})


def test_handle_http_body_accepts_str_input() -> None:
    status, _, body = mcp_http.handle_http_body(
        '{"jsonrpc":"2.0","id":"a","method":"ping"}', _dispatch)
    assert status == 200
    assert _decode(body)["id"] == "a"


def test_handle_http_body_notification_is_202_empty() -> None:
    raw = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    status, headers, body = mcp_http.handle_http_body(raw, _dispatch)

    assert status == 202
    assert headers["Content-Type"] == "application/json"
    assert body == b""


def test_handle_http_body_invalid_json_is_400_parse_error() -> None:
    status, headers, body = mcp_http.handle_http_body(b"{not json", _dispatch)

    assert status == 400
    assert headers["Content-Type"] == "application/json"
    assert _decode(body)["error"]["code"] == protocol.PARSE_ERROR


def test_handle_http_body_batch_is_400_invalid_request() -> None:
    raw = b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]'
    status, _, body = mcp_http.handle_http_body(raw, _dispatch)

    assert status == 400
    payload = _decode(body)
    assert payload["error"]["code"] == protocol.INVALID_REQUEST
    assert payload["id"] is None


def test_handle_http_body_non_utf8_is_400_parse_error() -> None:
    status, _, body = mcp_http.handle_http_body(b"\xff\xfe{", _dispatch)
    assert status == 400
    assert _decode(body)["error"]["code"] == protocol.PARSE_ERROR


def test_handle_http_body_session_and_version_headers() -> None:
    raw = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    status, headers, _ = mcp_http.handle_http_body(
        raw, _dispatch, protocol_version="2025-06-18", session_id="sess-42")

    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert headers["MCP-Protocol-Version"] == "2025-06-18"
    assert headers["Mcp-Session-Id"] == "sess-42"


def test_handle_http_body_omits_empty_session_headers() -> None:
    _, headers, _ = mcp_http.handle_http_body(
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}', _dispatch,
        protocol_version=None, session_id="")
    assert "MCP-Protocol-Version" not in headers
    assert "Mcp-Session-Id" not in headers


def test_handle_http_body_handler_exception_is_200_internal_error() -> None:
    def boom(message: dict) -> dict:
        raise RuntimeError("transport test boom")

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        status, _, body = mcp_http.handle_http_body(
            b'{"jsonrpc":"2.0","id":5,"method":"boom"}', boom)

    assert status == 200
    payload = _decode(body)
    assert payload["id"] == 5
    assert payload["error"]["code"] == protocol.INTERNAL_ERROR
    assert "transport test boom" in stderr.getvalue()


# ----- make_http_server over a real socket -----


def test_http_server_post_roundtrip_and_notification() -> None:
    server, thread = _start_server()
    try:
        connection = http.client.HTTPConnection(
            HOST, server.server_address[1], timeout=TIMEOUT)
        try:
            connection.request(
                "POST", "/mcp",
                body=json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/list"}),
                headers={"Content-Type": "application/json",
                         "Accept": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            assert response.status == 200
            assert response.getheader("Content-Type") == "application/json"
            assert _decode(raw) == protocol.success_response(
                7, {"echo": "tools/list"})

            # A notification on the same keep-alive connection: 202, no body.
            connection.request(
                "POST", "/mcp",
                body='{"jsonrpc":"2.0","method":"notifications/initialized"}',
                headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            assert response.status == 202
            assert response.read() == b""

            # Trailing slash is accepted too.
            connection.request(
                "POST", "/mcp/",
                body='{"jsonrpc":"2.0","id":8,"method":"ping"}',
                headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            assert response.status == 200
            assert response.read()
        finally:
            connection.close()
    finally:
        _stop_server(server, thread)


def test_http_server_get_mcp_is_405_with_allow_header() -> None:
    server, thread = _start_server()
    try:
        connection = http.client.HTTPConnection(
            HOST, server.server_address[1], timeout=TIMEOUT)
        try:
            connection.request("GET", "/mcp", headers={"Accept": "application/json"})
            response = connection.getresponse()
            body = response.read()
            assert response.status == 405
            assert response.getheader("Allow") == "POST"
            assert response.getheader("Content-Type") == "application/json"
            assert _decode(body)["error"]["code"] == protocol.INVALID_REQUEST
        finally:
            connection.close()
    finally:
        _stop_server(server, thread)


def test_http_server_unknown_path_is_404() -> None:
    server, thread = _start_server()
    try:
        connection = http.client.HTTPConnection(
            HOST, server.server_address[1], timeout=TIMEOUT)
        try:
            for method, path in (("GET", "/nope"), ("GET", "/")):
                connection.request(method, path)
                response = connection.getresponse()
                response.read()
                assert response.status == 404
        finally:
            connection.close()
    finally:
        _stop_server(server, thread)


def test_http_server_invalid_json_is_400_over_socket() -> None:
    server, thread = _start_server()
    try:
        connection = http.client.HTTPConnection(
            HOST, server.server_address[1], timeout=TIMEOUT)
        try:
            connection.request(
                "POST", "/mcp", body="{broken",
                headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read()
            assert response.status == 400
            assert _decode(body)["error"]["code"] == protocol.PARSE_ERROR
        finally:
            connection.close()
    finally:
        _stop_server(server, thread)
