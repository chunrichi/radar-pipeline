"""Tests for the stdlib JSON-RPC 2.0 layer behind the MCP server.

The interesting failures here are framing bugs, not tool behaviour, so these
tests pin down the envelope:

  * version negotiation must echo a known version and fall back to the latest;
  * malformed / batched / non-object messages must never reach the dispatcher;
  * notifications must produce no output at all — one stray line breaks the
    client's parser;
  * a handler exception must become INTERNAL_ERROR without killing the loop.

No DB, no network; plain asserts under pytest.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DB_NAME", "unused")
os.environ.setdefault("SQLITE_PATH", "/tmp/radar-mcp-test.db")

from radar.mcp import protocol

# ----- version + envelope constants -----


def test_protocol_versions_and_latest() -> None:
    assert protocol.PROTOCOL_VERSIONS == ("2025-06-18", "2025-03-26", "2024-11-05")
    assert protocol.LATEST_PROTOCOL_VERSION == "2025-06-18"
    assert protocol.LATEST_PROTOCOL_VERSION == protocol.PROTOCOL_VERSIONS[0]


def test_jsonrpc_error_codes() -> None:
    assert protocol.PARSE_ERROR == -32700
    assert protocol.INVALID_REQUEST == -32600
    assert protocol.METHOD_NOT_FOUND == -32601
    assert protocol.INVALID_PARAMS == -32602
    assert protocol.INTERNAL_ERROR == -32603


def test_negotiate_version_echoes_every_known_version() -> None:
    for version in protocol.PROTOCOL_VERSIONS:
        assert protocol.negotiate_version(version) == version


def test_negotiate_version_falls_back_to_latest() -> None:
    assert protocol.negotiate_version(None) == protocol.LATEST_PROTOCOL_VERSION
    assert protocol.negotiate_version("2026-01-01") == protocol.LATEST_PROTOCOL_VERSION
    assert protocol.negotiate_version("") == protocol.LATEST_PROTOCOL_VERSION


def test_success_response_envelope() -> None:
    assert protocol.success_response(7, {"ok": True}) == {
        "jsonrpc": "2.0", "id": 7, "result": {"ok": True}}


def test_error_response_omits_absent_data() -> None:
    response = protocol.error_response("abc", protocol.METHOD_NOT_FOUND, "nope")
    assert response == {
        "jsonrpc": "2.0", "id": "abc",
        "error": {"code": -32601, "message": "nope"},
    }
    assert "data" not in response["error"]


def test_error_response_keeps_explicit_data() -> None:
    response = protocol.error_response(None, protocol.INVALID_PARAMS, "bad", {"field": "x"})
    assert response["error"]["data"] == {"field": "x"}
    assert response["id"] is None


# ----- parse_message -----


def test_parse_accepts_a_valid_request() -> None:
    line = '{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}'
    message, error = protocol.parse_message(line)
    assert error is None
    assert message is not None
    assert message["method"] == "tools/list"
    assert message["id"] == 3


def test_parse_accepts_legal_id_types() -> None:
    for msg_id in (1, "req-1", None):
        line = json.dumps({"jsonrpc": "2.0", "id": msg_id, "method": "ping"})
        message, error = protocol.parse_message(line)
        assert error is None
        assert message is not None
        assert message["id"] == msg_id


def test_parse_rejects_invalid_json() -> None:
    for line in ("{not json", "", "   "):
        message, error = protocol.parse_message(line)
        assert message is None
        assert error is not None
        assert error["jsonrpc"] == "2.0"
        assert error["id"] is None
        assert error["error"]["code"] == protocol.PARSE_ERROR


def test_parse_rejects_batch_arrays() -> None:
    message, error = protocol.parse_message('[{"jsonrpc":"2.0","id":1,"method":"ping"}]')
    assert message is None
    assert error is not None
    assert error["id"] is None
    assert error["error"]["code"] == protocol.INVALID_REQUEST


def test_parse_rejects_non_object_top_level() -> None:
    for line in ("1", '"ping"', "null", "true"):
        message, error = protocol.parse_message(line)
        assert message is None
        assert error is not None
        assert error["error"]["code"] == protocol.INVALID_REQUEST


def test_parse_rejects_missing_or_wrong_jsonrpc() -> None:
    for line in ('{"id":1,"method":"ping"}',
                 '{"jsonrpc":"1.0","id":1,"method":"ping"}'):
        message, error = protocol.parse_message(line)
        assert message is None
        assert error is not None
        assert error["error"]["code"] == protocol.INVALID_REQUEST


def test_parse_rejects_missing_or_empty_method() -> None:
    for line in ('{"jsonrpc":"2.0","id":1}',
                 '{"jsonrpc":"2.0","id":1,"method":""}',
                 '{"jsonrpc":"2.0","id":1,"method":7}'):
        message, error = protocol.parse_message(line)
        assert message is None
        assert error is not None
        assert error["error"]["code"] == protocol.INVALID_REQUEST


def test_parse_rejects_illegal_id_types() -> None:
    for bad_id in (1.5, True, {}, []):
        line = json.dumps({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
        message, error = protocol.parse_message(line)
        assert message is None
        assert error is not None
        assert error["id"] is None
        assert error["error"]["code"] == protocol.INVALID_REQUEST


def test_parse_error_echoes_a_usable_id() -> None:
    message, error = protocol.parse_message('{"jsonrpc":"1.0","id":"abc","method":"ping"}')
    assert message is None
    assert error is not None
    assert error["id"] == "abc"

    message, error = protocol.parse_message('{"jsonrpc":"2.0","method":""}')
    assert message is None
    assert error is not None
    assert error["id"] is None


def test_parse_notifications_have_no_or_null_id() -> None:
    message, error = protocol.parse_message(
        '{"jsonrpc":"2.0","method":"notifications/initialized"}')
    assert error is None
    assert message is not None and message.get("id") is None

    message, error = protocol.parse_message(
        '{"jsonrpc":"2.0","id":null,"method":"notifications/initialized"}')
    assert error is None
    assert message is not None and message["id"] is None


# ----- encode_message -----


def test_encode_message_is_one_compact_unicode_line() -> None:
    message = {"jsonrpc": "2.0", "id": 1, "result": {"中文": "值"}}
    encoded = protocol.encode_message(message)
    assert encoded == '{"jsonrpc":"2.0","id":1,"result":{"中文":"值"}}'
    assert "\n" not in encoded and "\r" not in encoded
    assert json.loads(encoded) == message


# ----- dispatch_line -----


def _echo_dispatch(message: dict) -> dict | None:
    """Answer requests, stay silent for notifications (as server.py will)."""
    if message.get("id") is None:
        return None
    return protocol.success_response(message["id"], {"method": message["method"]})


def test_dispatch_line_returns_success_response() -> None:
    response = protocol.dispatch_line(
        '{"jsonrpc":"2.0","id":"r1","method":"tools/list"}', _echo_dispatch)
    assert response == protocol.success_response("r1", {"method": "tools/list"})


def test_dispatch_line_notification_returns_none() -> None:
    response = protocol.dispatch_line(
        '{"jsonrpc":"2.0","method":"notifications/initialized"}', _echo_dispatch)
    assert response is None


def test_dispatch_line_parse_error_skips_dispatch() -> None:
    calls: list[dict] = []

    def dispatch(message: dict) -> dict:
        calls.append(message)
        return protocol.success_response(message.get("id"), {})

    response = protocol.dispatch_line("{broken", dispatch)
    assert response is not None
    assert response["error"]["code"] == protocol.PARSE_ERROR
    assert calls == []


def test_dispatch_line_turns_handler_exception_into_internal_error() -> None:
    def dispatch(message: dict) -> dict:
        raise RuntimeError("kaboom")

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        response = protocol.dispatch_line('{"jsonrpc":"2.0","id":9,"method":"boom"}',
                                          dispatch)
    assert response == protocol.error_response(
        9, protocol.INTERNAL_ERROR, "Internal error")
    assert "RuntimeError: kaboom" in stderr.getvalue()


# ----- serve_stdio -----


def test_serve_stdio_roundtrip() -> None:
    seen: list[dict] = []

    def dispatch(message: dict) -> dict | None:
        seen.append(message)
        if message.get("id") is None:
            return None
        return protocol.success_response(message["id"], {"method": message["method"]})

    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"initialize"}\n'
        "\n"
        "   \n"
        '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        '{"jsonrpc":"2.0","id":"two","method":"ping"}\n'
    )
    stdout = io.StringIO()
    code = protocol.serve_stdio(dispatch, stdin=stdin, stdout=stdout)

    assert code == 0
    lines = stdout.getvalue().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first == {"jsonrpc": "2.0", "id": 1,
                     "result": {"method": "initialize"}}
    assert second == {"jsonrpc": "2.0", "id": "two", "result": {"method": "ping"}}
    assert seen == [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": "two", "method": "ping"},
    ]


def test_serve_stdio_empty_input_returns_zero() -> None:
    stdout = io.StringIO()
    assert protocol.serve_stdio(_echo_dispatch, stdin=io.StringIO(""),
                                stdout=stdout) == 0
    assert stdout.getvalue() == ""


def test_serve_stdio_only_notifications_write_nothing() -> None:
    stdin = io.StringIO('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
    stdout = io.StringIO()
    assert protocol.serve_stdio(_echo_dispatch, stdin=stdin, stdout=stdout) == 0
    assert stdout.getvalue() == ""


def test_serve_stdio_survives_handler_exception() -> None:
    def dispatch(message: dict) -> dict:
        if message["method"] == "boom":
            raise ValueError("handler bug")
        return protocol.success_response(message["id"], {"ok": True})

    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"boom"}\n'
        '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    )
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        code = protocol.serve_stdio(dispatch, stdin=stdin, stdout=stdout)

    assert code == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [line["id"] for line in lines] == [1, 2]
    assert lines[0]["error"]["code"] == protocol.INTERNAL_ERROR
    assert lines[1]["result"] == {"ok": True}
    assert "handler bug" in stderr.getvalue()


def test_encode_message_converts_db_native_types():
    """MySQL DECIMAL / datetime must not turn a valid response into HTTP 500.

    pymysql returns DECIMAL columns as `Decimal` and the REST layer relies on
    FastAPI's encoder; the JSON-RPC transport had no equivalent, so a read tool
    that passed scores straight through blew up inside `json.dumps` and the
    client got `500 Internal Server Error` (production incident 2026-10-28).
    """
    from datetime import date, datetime
    from decimal import Decimal

    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "recommendation": Decimal("0.83"),
            "rank_score": Decimal("0.7125"),
            "pub_date": datetime(2026, 10, 28, 19, 5, 0),
            "day": date(2026, 10, 28),
            "blob": b"ok",
            "tags": {"b", "a"},
        },
    }
    encoded = protocol.encode_message(message)
    assert "\n" not in encoded
    data = json.loads(encoded)["result"]
    assert data["recommendation"] == 0.83
    assert isinstance(data["recommendation"], float)
    assert data["rank_score"] == 0.7125
    assert data["pub_date"] == "2026-10-28T19:05:00"
    assert data["day"] == "2026-10-28"
    assert data["blob"] == "ok"
    assert sorted(data["tags"]) == ["a", "b"]
