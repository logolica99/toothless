from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest

_spec = importlib.util.spec_from_file_location(
    "autonomous_tool_integration_harness", Path("ops/worker/autonomous_tool_integration_harness.py"),
)
assert _spec is not None and _spec.loader is not None
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)


def test_harness_binds_tool_response_to_id_two_and_expected_mcp_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    stdout = b"\n".join((
        b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2024-11-05"}}',
        b'{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"{\\"ok\\":true}"}],"isError":false}}',
    )) + b"\n"
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: object) -> CompletedProcess[bytes]:
        calls.append(command)
        return CompletedProcess(command, 0, stdout, b"")

    monkeypatch.setattr(harness.subprocess, "run", run)

    result = harness._mcp_call("tools/call", {"name": "read_file", "arguments": {"path": "fixture.txt"}})

    assert result == {"ok": True}
    assert calls[0][:4] == ["/usr/sbin/runuser", "-u", "toothless-agent", "--"]


def test_harness_reports_missing_response_id_exit_and_sanitized_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    command = ["/usr/sbin/runuser", "-u", "toothless-agent", "--", "/usr/bin/python3", harness.MCP]
    stdout = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'
    monkeypatch.setattr(harness.subprocess, "run", lambda *_args, **_kwargs: CompletedProcess(
        command, 0, stdout, b"permission denied /run/toothless-autonomous-tool/broker.sock",
    ))

    with pytest.raises(RuntimeError) as failure:
        harness._mcp_call("tools/call", {"name": "write_file", "arguments": {"path": "fixture.txt", "content": "x"}})

    diagnostic = json.loads(str(failure.value))
    assert diagnostic["request_id"] == 2
    assert diagnostic["response_id"] is None
    assert diagnostic["exit_status"] == 0
    assert "permission denied" in diagnostic["stderr_excerpt"]
    assert "/run/toothless" not in diagnostic["stderr_excerpt"]


def test_harness_distinguishes_expected_tool_error_from_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(harness, "_mcp_call", lambda *_args, **_kwargs: {
        "ok": False, "category": "tool", "_mcp_is_error": True,
    })

    assert harness._tool("read_file", {"path": "missing"}, expect_error=True)["category"] == "tool"
