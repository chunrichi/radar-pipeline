"""JSON-RPC 2.0 framing for the MCP server — standard library only.

The deploy host vendors its Python packages and has no network during rollout,
so the official `mcp` SDK (plus its pydantic dependency tree) cannot be added
to `requirements.txt` just to parse three fields of JSON. MCP's wire format is
plain JSON-RPC 2.0, so the framing lives here:

  * `parse_message` validates one inbound line;
  * `dispatch_line` turns a line into a response (or None for a notification);
  * `encode_message` / `serve_stdio` write responses back.

Two protocol decisions worth knowing:

  * Batching was removed from MCP in 2025-06-18; a JSON array is rejected as
    `INVALID_REQUEST` instead of being half-supported.
  * Notifications have no `id` (or a null one) and must never get a response;
    the dispatcher signals that by returning None.

For the stdio transport, `stdout` is the protocol channel: anything written
there that is not one of our JSON lines corrupts the stream for the client, so
logs and tracebacks always go to `stderr`.
"""
from __future__ import annotations

import json
import sys
import traceback
from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from typing import IO, Any

# Newest first: a client that sends an unknown version is answered with
# PROTOCOL_VERSIONS[0] and downgrades on its own side.
PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = PROTOCOL_VERSIONS[0]

# JSON-RPC 2.0 reserved error codes. server.py also uses the two middles for
# unknown tools/resources and bad arguments; the transport emits the others.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# A dispatcher receives the decoded message and returns either a complete
# JSON-RPC response or None for a notification. server.py implements it.
Dispatch = Callable[[dict[str, Any]], dict[str, Any] | None]


def negotiate_version(requested: str | None) -> str:
    """Echo a version we implement, otherwise advertise the newest one.

    Clients may send nothing (older clients) or a version from a future
    revision of the spec; answering with `LATEST_PROTOCOL_VERSION` lets the
    client decide whether it can downgrade, as MCP prescribes.
    """
    if isinstance(requested, str) and requested in PROTOCOL_VERSIONS:
        return requested
    return LATEST_PROTOCOL_VERSION


def success_response(msg_id: Any, result: Any) -> dict[str, Any]:
    """The JSON-RPC 2.0 success envelope (`id` repeats the request id)."""
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def error_response(msg_id: Any, code: int, message: str,
                   data: Any = None) -> dict[str, Any]:
    """The JSON-RPC 2.0 error envelope.

    `data` is omitted (not sent as null) when absent: some clients distinguish
    "no details" from "details are null", and the spec makes the member
    optional anyway.
    """
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def _valid_id(value: Any) -> bool:
    """True for the id types JSON-RPC/MCP allow: string, integer or null.

    `bool` is a subclass of `int` in Python but not a JSON-RPC number, hence
    the special case; JSON `true` must not become an echoed id.
    """
    if value is None:
        return True
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _usable_id(payload: Any) -> int | str | None:
    """Best-effort id for an error response; null when the message has none.

    JSON-RPC wants errors to echo the request id, but a malformed message may
    carry no id or an illegal one (object, array, float) — echo those would
    produce a response the client cannot correlate.
    """
    if isinstance(payload, dict):
        value = payload.get("id")
        if isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool)):
            return value
    return None


def parse_message(line: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Decode and validate one JSON-RPC line.

    Returns `(message, None)` for a well-formed JSON-RPC message or
    `(None, error_response)` for anything else; exactly one side is non-None.
    Validation is intentionally shallow: `params` are left to the dispatcher
    because "required argument" errors belong in `INVALID_PARAMS`, with the
    tool's own message.
    """
    try:
        payload = json.loads(line)
    except (TypeError, ValueError):
        return None, error_response(None, PARSE_ERROR, "Parse error: invalid JSON")

    if isinstance(payload, list):
        # MCP 2025-06-18 dropped JSON-RPC batching; accepting an array here
        # would need a response-array shape the rest of the server never builds.
        return None, error_response(
            None, INVALID_REQUEST, "Invalid request: batch requests are not supported")
    if not isinstance(payload, dict):
        return None, error_response(
            None, INVALID_REQUEST, "Invalid request: expected a JSON object")

    if payload.get("jsonrpc") != "2.0":
        return None, error_response(
            _usable_id(payload), INVALID_REQUEST,
            'Invalid request: "jsonrpc" must be "2.0"')
    if not _valid_id(payload.get("id")):
        return None, error_response(
            None, INVALID_REQUEST,
            'Invalid request: "id" must be a string, an integer or null')
    method = payload.get("method")
    if not isinstance(method, str) or not method:
        return None, error_response(
            _usable_id(payload), INVALID_REQUEST,
            'Invalid request: "method" must be a non-empty string')
    return payload, None


def dispatch_line(line: str, dispatch: Dispatch) -> dict[str, Any] | None:
    """Parse one line, dispatch it, and return the response (None if not needed).

    A handler bug must not kill the transport: the client gets a generic
    `INTERNAL_ERROR` while the traceback goes to stderr for the operator. The
    exception text stays out of the response — it routinely carries SQL,
    upstream URLs and file paths, none of which belong in a model-facing reply.
    """
    message, error = parse_message(line)
    if error is not None:
        return error
    assert message is not None  # parse_message returns exactly one side
    # Any handler bug must become a protocol error instead of killing the loop.
    try:
        return dispatch(message)
    except Exception:  # noqa: BLE001
        traceback.print_exc(file=sys.stderr)
        return error_response(message.get("id"), INTERNAL_ERROR, "Internal error")


def json_default(value: Any) -> Any:
    """Convert the non-JSON Python values a real API payload carries.

    Tool handlers reuse the REST layer, and pymysql returns MySQL `DECIMAL`
    columns (recommendation, rank_score, attention_score, ...) as `Decimal`.
    The REST routes never notice because FastAPI encodes responses; the
    JSON-RPC transport has no such layer, so this is where the conversion
    belongs. It is deliberately *not* a generic `str()` fallback for numbers:
    a score must stay a number in `structuredContent`, not become "0.83".
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, (set, frozenset)):
        return list(value)
    return str(value)


def encode_message(message: dict[str, Any]) -> str:
    """One compact JSON document per line.

    Compact separators keep the message on a single line, and `ensure_ascii=False`
    keeps Chinese tool output readable in the client. `json.dumps` escapes
    control characters, so the result never contains a raw newline.
    `default=json_default` is a correctness guard: a handler that hands back a
    DB-native type must fail in tests, not turn the whole endpoint into HTTP 500
    (that is exactly how `radar_list_articles` broke in production).
    """
    return json.dumps(message, ensure_ascii=False, separators=(",", ":"),
                      default=json_default)


def serve_stdio(dispatch: Dispatch, stdin: IO[str] | None = None,
                stdout: IO[str] | None = None) -> int:
    """Run the line-delimited stdio transport until stdin hits EOF.

    Blank lines are skipped (some clients flush a trailing newline); every
    other line goes through `dispatch_line`, and only actual responses are
    written — an extra blank line would end a client's JSON parser.
    """
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    for line in in_stream:
        if not line.strip():
            continue
        response = dispatch_line(line, dispatch)
        if response is None:
            continue
        out_stream.write(encode_message(response) + "\n")
        out_stream.flush()
    return 0
