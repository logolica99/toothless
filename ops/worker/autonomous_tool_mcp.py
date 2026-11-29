#!/usr/bin/env python3
"""Minimal stdio MCP server exposing only root-brokered workspace operations."""

from __future__ import annotations

import json
import socket
import sys
from typing import Any, cast

BROKER_SOCKET = "/run/toothless-autonomous-tool/broker.sock"
MAX_LINE = 16_384
TOOLS = [
    ("list_files", "List workspace entries", {"type": "object", "properties": {"path": {"type": "string"}}, "additionalProperties": False}),
    ("read_file", "Read a UTF-8 workspace file", {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False}),
    ("write_file", "Write a UTF-8 workspace file", {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"], "additionalProperties": False}),
    ("edit_file", "Replace one unique text occurrence in a workspace file", {"type": "object", "properties": {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}}, "required": ["path", "old_text", "new_text"], "additionalProperties": False}),
    ("run_command", "Run an allowlisted local command in the workspace", {"type": "object", "properties": {"argv": {"type": "array", "items": {"type": "string"}, "maxItems": 64}, "cwd": {"type": "string"}, "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 120}}, "required": ["argv"], "additionalProperties": False}),
]


def _broker(request: dict[str, Any]) -> object:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(130)
        client.connect(BROKER_SOCKET)
        client.sendall(json.dumps(request, separators=(",", ":")).encode() + b"\n")
        response = bytearray()
        while len(response) <= 52_000:
            chunk = client.recv(min(4096, 52_001 - len(response)))
            if not chunk or b"\n" in chunk:
                response.extend(chunk.split(b"\n", 1)[0])
                break
            response.extend(chunk)
    try:
        decoded = json.loads(response)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("broker returned invalid JSON") from exc
    if not isinstance(decoded, dict) or type(decoded.get("ok")) is not bool:
        raise ValueError("broker returned an invalid response shape")
    return decoded


def _reply(message_id: object, result: object = None, error: dict[str, object] | None = None) -> None:
    payload: dict[str, object] = {"jsonrpc": "2.0", "id": message_id}
    payload["error" if error is not None else "result"] = error if error is not None else ({} if result is None else result)
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _tool_error(category: str, message: str, error_number: int | None = None) -> dict[str, object]:
    detail: dict[str, object] = {"ok": False, "category": category, "error": message}
    if error_number is not None:
        detail["errno"] = error_number
    return {"content": [{"type": "text", "text": json.dumps(detail, separators=(",", ":"))}], "isError": True}


def _handle_line(raw: str) -> None:
    try:
        message: object = json.loads(raw)
    except json.JSONDecodeError:
        _reply(None, error={"code": -32700, "message": "parse error"})
        return
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        _reply(message.get("id") if isinstance(message, dict) else None, error={"code": -32600, "message": "invalid request"})
        return

    request = cast(dict[str, Any], message)
    method, request_id = request["method"], request.get("id")
    if method == "notifications/initialized":
        return
    if method == "initialize":
        params = request.get("params", {})
        protocol_version = params.get("protocolVersion", "2024-11-05") if isinstance(params, dict) else "2024-11-05"
        _reply(request_id, {"protocolVersion": protocol_version, "capabilities": {"tools": {}}, "serverInfo": {"name": "toothless-autonomous-tools", "version": "1"}})
    elif method == "tools/list":
        _reply(request_id, {"tools": [{"name": name, "description": description, "inputSchema": schema} for name, description, schema in TOOLS]})
    elif method == "tools/call":
        if request_id is None:
            # A tool call is side-effecting; never execute a JSON-RPC notification.
            return
        params = request.get("params", {})
        name = params.get("name") if isinstance(params, dict) else None
        args = params.get("arguments", {}) if isinstance(params, dict) else {}
        if name not in {item[0] for item in TOOLS} or not isinstance(args, dict) or "operation" in args:
            _reply(request_id, error={"code": -32602, "message": "unsupported tool request"})
            return
        try:
            result = _broker({"operation": name, **args})
        except OSError as exc:
            _reply(request_id, _tool_error("transport", "broker transport failed", exc.errno))
            return
        except (ValueError, UnicodeError):
            _reply(request_id, _tool_error("protocol", "broker response was invalid"))
            return
        assert isinstance(result, dict)
        if result.get("ok") is True:
            tool_result = {"ok": True, "result": result.get("result")}
            _reply(request_id, {"content": [{"type": "text", "text": json.dumps(tool_result, ensure_ascii=False)}], "isError": False})
        else:
            # Do not surface worker exception strings or filesystem paths to the caller.
            category = result.get("category") if result.get("category") in {
                "sandbox_start", "sandbox_io", "sandbox_timeout", "sandbox_exit", "worker_protocol", "response_limit", "tool",
            } else "tool"
            message = "isolated tool service failed" if category.startswith("sandbox_") else "mediated operation failed"
            _reply(request_id, _tool_error(str(category), message))
    elif method == "ping":
        _reply(request_id, {})
    elif request_id is not None:
        _reply(request_id, error={"code": -32601, "message": "unsupported method"})


def main() -> int:
    for raw in sys.stdin:
        if len(raw) > MAX_LINE:
            _reply(None, error={"code": -32600, "message": "request exceeds size limit"})
            continue
        _handle_line(raw)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
