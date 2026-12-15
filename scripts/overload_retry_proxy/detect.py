"""Pure detection helpers for OpenAI/ChatGPT server_is_overloaded wire formats."""

from __future__ import annotations

import json
from typing import Any

OVERLOAD_ERROR_CODE = "server_is_overloaded"

PRE_OUTPUT_EVENTS = frozenset({
    "response.created",
    "response.in_progress",
})

TURN_TERMINAL_EVENTS = frozenset({
    "response.completed",
    "response.incomplete",
    "response.failed",
    "error",
})


def parse_json_object(payload: str | bytes | bytearray | None) -> dict[str, Any] | None:
    """Parse a JSON payload and return it if it is a JSON object."""
    if payload is None:
        return None

    if isinstance(payload, (bytes, bytearray)):
        try:
            text = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(payload, str):
        text = payload
    else:
        return None

    text = text.strip()
    if not text:
        return None

    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return None

    return parsed if isinstance(parsed, dict) else None


def _extract_error_code(error_obj: Any) -> str | None:
    if not isinstance(error_obj, dict):
        return None

    code = error_obj.get("code")
    return code if isinstance(code, str) else None


def is_http_overload(status: int, body: str | bytes | bytearray | None) -> bool:
    """Detect Format A: HTTP 503 with {"error": {"code": "server_is_overloaded"}}."""
    if status != 503:
        return False

    data = parse_json_object(body)
    if data is None:
        return False

    return _extract_error_code(data.get("error")) == OVERLOAD_ERROR_CODE


def is_event_overload(event: dict[str, Any] | str | bytes | bytearray | None) -> bool:
    """Detect Format B, C, or D overload events in SSE or WebSocket payloads."""
    data = event if isinstance(event, dict) else parse_json_object(event)
    if data is None:
        return False

    event_type = data.get("type")
    if event_type == "error":
        status = data.get("status", data.get("status_code"))
        if status is not None and status != 503:
            return False

        return _extract_error_code(data.get("error")) == OVERLOAD_ERROR_CODE

    if event_type == "response.failed":
        response_obj = data.get("response")
        if not isinstance(response_obj, dict):
            return False

        return _extract_error_code(response_obj.get("error")) == OVERLOAD_ERROR_CODE

    return False


def extract_event_type(event: dict[str, Any] | str | bytes | bytearray | None) -> str | None:
    """Return the string `type` field of an event object, if present."""
    data = event if isinstance(event, dict) else parse_json_object(event)
    if data is None:
        return None

    event_type = data.get("type")
    return event_type if isinstance(event_type, str) else None


def is_pre_output_event(event_type: str | None) -> bool:
    """Return True if the event precedes any real model output for a turn."""
    return event_type in PRE_OUTPUT_EVENTS


def is_terminal_event(event_type: str | None) -> bool:
    """Return True if the event concludes the current Responses API turn."""
    return event_type in TURN_TERMINAL_EVENTS


def parse_sse_block(block: bytes) -> tuple[bool, dict[str, Any] | None]:
    """Parse one raw SSE event block.

    Returns (has_data, parsed_json_object). Comment-only keepalive blocks return
    (False, None). Non-JSON data lines (such as [DONE]) return (True, None).
    """
    try:
        text = block.decode("utf-8")
    except UnicodeDecodeError:
        return (True, None)

    data_lines: list[str] = []
    for raw_line in text.splitlines():
        if raw_line.startswith("data:"):
            value = raw_line[5:]
            if value.startswith(" "):
                value = value[1:]
            data_lines.append(value)

    if not data_lines:
        return (False, None)

    joined = "\n".join(data_lines).strip()
    if not joined or joined == "[DONE]":
        return (True, None)

    return (True, parse_json_object(joined))
