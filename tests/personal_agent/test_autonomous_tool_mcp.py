from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "autonomous_tool_mcp", Path("ops/worker/autonomous_tool_mcp.py"),
)
assert _spec is not None and _spec.loader is not None
autonomous_tool_mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autonomous_tool_mcp)


def _call(request_id: int = 17) -> dict[str, object]:
    return {
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": "write_file", "arguments": {"path": "fixture.txt", "content": "probe"}},
    }


def test_mcp_transport_error_returns_correlated_sanitized_tool_error(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def denied(_: dict[str, object]) -> object:
        raise PermissionError(13, "permission denied", "/run/private/socket")

    monkeypatch.setattr(autonomous_tool_mcp, "_broker", denied)
    autonomous_tool_mcp._handle_line(json.dumps(_call()))
    response = json.loads(capsys.readouterr().out)

    assert response["id"] == 17
    assert response["jsonrpc"] == "2.0"
    assert response["result"]["isError"] is True
    detail = json.loads(response["result"]["content"][0]["text"])
    assert detail == {"ok": False, "category": "transport", "error": "broker transport failed", "errno": 13}
    assert "/run/private/socket" not in json.dumps(response)


def test_mcp_rejects_invalid_broker_response_without_leaking_details(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(autonomous_tool_mcp, "_broker", lambda _: {"unexpected": "/secret/path"})
    autonomous_tool_mcp._handle_line(json.dumps(_call()))
    response = json.loads(capsys.readouterr().out)

    assert response["id"] == 17
    assert response["result"]["isError"] is True
    detail = json.loads(response["result"]["content"][0]["text"])
    assert detail == {"ok": False, "category": "tool", "error": "mediated operation failed"}
    assert "/secret/path" not in json.dumps(response)


def test_mcp_does_not_execute_side_effecting_notification(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called = False

    def broker(_: dict[str, object]) -> object:
        nonlocal called
        called = True
        return {"ok": True, "result": {"written": True}}

    monkeypatch.setattr(autonomous_tool_mcp, "_broker", broker)
    request = _call()
    request.pop("id")
    autonomous_tool_mcp._handle_line(json.dumps(request))

    assert called is False
    assert capsys.readouterr().out == ""


def test_mcp_rejects_operation_override_in_tool_arguments(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    called = False

    def broker(_: dict[str, object]) -> object:
        nonlocal called
        called = True
        return {"ok": True, "result": {}}

    monkeypatch.setattr(autonomous_tool_mcp, "_broker", broker)
    request = _call()
    request["params"]["arguments"]["operation"] = "run_command"  # type: ignore[index]
    autonomous_tool_mcp._handle_line(json.dumps(request))
    response = json.loads(capsys.readouterr().out)

    assert called is False
    assert response["id"] == 17
    assert response["error"]["code"] == -32602


def test_mcp_success_preserves_id_and_tool_result(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(autonomous_tool_mcp, "_broker", lambda _: {"ok": True, "result": {"written": True}})
    autonomous_tool_mcp._handle_line(json.dumps(_call(23)))
    response = json.loads(capsys.readouterr().out)

    assert response["id"] == 23
    assert response["result"]["isError"] is False
    assert json.loads(response["result"]["content"][0]["text"]) == {"ok": True, "result": {"written": True}}


def test_mcp_reports_parse_and_invalid_request_errors(capsys: pytest.CaptureFixture[str]) -> None:
    autonomous_tool_mcp._handle_line("{")
    parse_error = json.loads(capsys.readouterr().out)
    assert parse_error == {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}

    autonomous_tool_mcp._handle_line(json.dumps({"id": 4, "method": "tools/list"}))
    invalid_request = json.loads(capsys.readouterr().out)
    assert invalid_request["id"] == 4
    assert invalid_request["error"]["code"] == -32600
