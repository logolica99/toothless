#!/usr/bin/env python3
"""Bounded, no-inference E2E check of the installed mediated MCP path.

Run only during an explicitly authorized diagnostic window. This starts the
installed broker socket briefly, calls the installed MCP executable as the
orchestrator, and always attempts to disable the socket and remove its fixture.
"""

from __future__ import annotations

import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

MCP = "/usr/local/libexec/toothless/autonomous-tool-mcp"
ORCHESTRATOR = "toothless-agent"
WORKSPACE = Path("/home/toothless-agent/workspace")
SOCKET_UNIT = "toothless-autonomous-tool-broker.socket"
SERVICE_UNIT = "toothless-autonomous-tool-broker.service"
CALL_TIMEOUT = 140
EXECUTABLES = {
    MCP: 0o755,
    "/usr/local/libexec/toothless/autonomous-tool-broker": 0o755,
    "/usr/local/libexec/toothless/autonomous-tool-worker": 0o755,
    "/usr/local/libexec/toothless/verify-autonomous-profile": 0o755,
}
UNIT_FILES = {
    "/etc/systemd/system/toothless-autonomous-tool-broker.socket": 0o644,
    "/etc/systemd/system/toothless-autonomous-tool-broker.service": 0o644,
    "/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf": 0o644,
}


def _safe(value: bytes) -> str:
    text = " ".join(value.decode("utf-8", "replace").split())
    text = re.sub(r"(?i)(password|token|secret|authorization|api[_-]?key)(\s*[=:]\s*)[^\s,;]+", r"\1\2<redacted>", text)
    text = re.sub(r"(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", "<path>", text)
    return text[:240]


def _mcp_call(method: str, params: dict[str, Any]) -> dict[str, Any]:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": method, "params": params},
    ]
    payload = b"".join(json.dumps(item, separators=(",", ":")).encode() + b"\n" for item in messages)
    command = ["/usr/sbin/runuser", "-u", ORCHESTRATOR, "--", "/usr/bin/python3", MCP]
    try:
        process = subprocess.run(command, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=CALL_TIMEOUT, check=False,
                                 env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(WORKSPACE)})
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(json.dumps({"category": "client_timeout", "request_id": 2,
                                       "stdout": _safe(exc.stdout or b""), "stderr": _safe(exc.stderr or b"")})) from None
    records: list[object] = []
    malformed = False
    for line in process.stdout.splitlines():
        try:
            records.append(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError):
            malformed = True
    responses = [item for item in records if isinstance(item, dict)]
    response = next((item for item in responses if item.get("id") == 2), None)
    diag = {
        "request_id": 2, "response_id": response.get("id") if response else None,
        "response_keys": sorted(response) if response else [], "response_count": len(records),
        "mcp_error": response.get("error") if response else None,
        "tool_error": response.get("result", {}).get("isError") if response and isinstance(response.get("result"), dict) else None,
        "exit_status": process.returncode, "stdout_bytes": len(process.stdout),
        "stderr_bytes": len(process.stderr), "stdout_excerpt": _safe(process.stdout),
        "stderr_excerpt": _safe(process.stderr), "malformed_frame": malformed,
    }
    if (process.returncode != 0 or malformed or len(records) != 2 or response is None
            or response.get("jsonrpc") != "2.0"):
        raise RuntimeError(json.dumps(diag, sort_keys=True))
    if method == "tools/list":
        return response["result"]
    result = response.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("content"), list):
        raise RuntimeError(json.dumps(diag, sort_keys=True))
    text = result["content"][0].get("text") if result["content"] and isinstance(result["content"][0], dict) else None
    if not isinstance(text, str):
        raise RuntimeError(json.dumps(diag, sort_keys=True))
    decoded = json.loads(text)
    if not isinstance(decoded, dict):
        raise RuntimeError(json.dumps(diag, sort_keys=True))
    if result.get("isError") is True:
        decoded["_mcp_is_error"] = True
    return decoded


def _mcp_protocol_error(request: bytes, expected_code: int) -> None:
    initialize = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        separators=(",", ":"),
    ).encode()
    payload = initialize + b"\n" + request.rstrip(b"\n") + b"\n"
    command = ["/usr/sbin/runuser", "-u", ORCHESTRATOR, "--", "/usr/bin/python3", MCP]
    try:
        process = subprocess.run(command, input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 timeout=8, check=False,
                                 env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(WORKSPACE)})
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(json.dumps({"category": "protocol_probe_timeout", "stderr": _safe(exc.stderr or b"")})) from None
    records: list[object] = []
    malformed = False
    for line in process.stdout.splitlines():
        try:
            records.append(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError):
            malformed = True
    expected = [item for item in records if isinstance(item, dict) and isinstance(item.get("error"), dict)
                and item["error"].get("code") == expected_code]
    if process.returncode != 0 or malformed or len(records) != 2 or len(expected) != 1:
        raise RuntimeError(json.dumps({"category": "protocol_error_classification", "expected_code": expected_code,
                                       "exit_status": process.returncode, "response_count": len(records),
                                       "stderr": _safe(process.stderr), "malformed_frame": malformed}))


def _tool(name: str, arguments: dict[str, Any], *, expect_error: bool = False) -> dict[str, Any]:
    result = _mcp_call("tools/call", {"name": name, "arguments": arguments})
    is_error = result.pop("_mcp_is_error", False)
    if bool(is_error) != expect_error or bool(result.get("ok")) == expect_error:
        raise RuntimeError(json.dumps({"category": "tool_result_mismatch", "tool": name,
                                       "expected_error": expect_error, "is_error": is_error,
                                       "result_ok": result.get("ok")}))
    return result


def _systemctl(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["/usr/bin/systemctl", *args], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False)


def _broker_journal(since_epoch: int) -> list[dict[str, object]]:
    result = subprocess.run(["/usr/bin/journalctl", "-u", SERVICE_UNIT, "--since", "@" + str(since_epoch),
                             "--no-pager", "-n", "200", "-o", "cat"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=10, check=False)
    if result.returncode != 0:
        raise RuntimeError(json.dumps({"category": "broker_journal_unavailable", "exit_status": result.returncode,
                                       "stderr": _safe(result.stderr)}))
    events: list[dict[str, object]] = []
    for line in result.stdout.splitlines():
        try:
            item = json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(item, dict) or item.get("component") != "autonomous_tool_broker":
            continue
        allowed = {key: item[key] for key in ("event", "operation", "unit", "return_code", "category", "exception", "errno", "stderr") if key in item}
        events.append(allowed)
    return events


def _transient_tool_units() -> list[str]:
    result = subprocess.run(["/usr/bin/systemctl", "list-units", "--all", "--type=service",
                             "toothless-autonomous-tool-*.service", "--no-legend", "--plain"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=8, check=False)
    if result.returncode != 0:
        raise RuntimeError("transient sandbox unit state is unavailable")
    return [line.split()[0] for line in result.stdout.decode("utf-8", "replace").splitlines() if line.split()]


def main() -> int:
    if os.geteuid() != 0:
        print("FAIL: harness must run as root", file=sys.stderr)
        return 2
    if not Path(MCP).is_file() or Path(MCP).is_symlink():
        print("FAIL: installed MCP executable is unavailable", file=sys.stderr)
        return 2
    pwd.getpwnam(ORCHESTRATOR)
    fixture_name = ".toothless-mcp-e2e-" + uuid.uuid4().hex
    fixture = WORKSPACE / fixture_name
    file_name = fixture_name + "/value.txt"
    if fixture.exists() or fixture.is_symlink():
        print("FAIL: unique fixture collision", file=sys.stderr)
        return 2
    socket_started = False
    failures: list[str] = []
    success_summary: dict[str, object] | None = None
    diagnostic_start = int(time.time())
    try:
        before_active = _systemctl("show", "-p", "ActiveState", "--value", SOCKET_UNIT)
        before_enabled = _systemctl("show", "-p", "UnitFileState", "--value", SOCKET_UNIT)
        before_service = _systemctl("show", "-p", "ActiveState", "--value", SERVICE_UNIT)
        if (before_active.returncode != 0 or before_active.stdout.strip() != b"inactive"
                or before_enabled.returncode != 0 or before_enabled.stdout.strip() not in {b"disabled", b"static"}
                or before_service.returncode != 0 or before_service.stdout.strip() != b"inactive"):
            raise RuntimeError("diagnostic broker preflight is not inactive and disabled")
        if _transient_tool_units():
            raise RuntimeError("pre-existing autonomous transient unit prevents an isolated integration probe")
        installed_hashes: dict[str, str] = {}
        for filename, expected_mode in {**EXECUTABLES, **UNIT_FILES}.items():
            path = Path(filename)
            info = path.lstat()
            expected_type = stat.S_ISREG(info.st_mode)
            if (not expected_type or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != expected_mode):
                raise RuntimeError("installed component ownership or mode check failed: " + path.name)
            installed_hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        orchestrator = pwd.getpwnam(ORCHESTRATOR)
        orchestrator_group = grp.getgrgid(orchestrator.pw_gid)
        if orchestrator_group.gr_name != ORCHESTRATOR:
            raise RuntimeError("MCP execution identity primary group does not match the socket group")
        socket_started = True
        start = _systemctl("start", SOCKET_UNIT)
        if start.returncode != 0:
            raise RuntimeError(json.dumps({"category": "socket_start", "exit_status": start.returncode,
                                           "stderr": _safe(start.stderr)}))
        runtime_info = Path("/run/toothless-autonomous-tool").lstat()
        group = grp.getgrnam(ORCHESTRATOR)
        socket_info = Path("/run/toothless-autonomous-tool/broker.sock").lstat()
        if (not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != 0
                or runtime_info.st_gid != group.gr_gid or stat.S_IMODE(runtime_info.st_mode) != 0o750
                or not stat.S_ISSOCK(socket_info.st_mode) or socket_info.st_uid != 0
                or socket_info.st_gid != group.gr_gid or stat.S_IMODE(socket_info.st_mode) != 0o660):
            raise RuntimeError("active broker socket path ownership or mode check failed")
        catalog = _mcp_call("tools/list", {})
        names = {item.get("name") for item in catalog.get("tools", []) if isinstance(item, dict)}
        expected_names = {"list_files", "read_file", "write_file", "edit_file", "run_command"}
        if names != expected_names:
            raise RuntimeError(json.dumps({"category": "mcp_catalog", "tools": sorted(str(x) for x in names)}))

        _mcp_protocol_error(b"{not-json", -32700)
        unauthorized = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                   "params": {"name": "delete_file", "arguments": {"path": file_name}}},
                                  separators=(",", ":")).encode()
        _mcp_protocol_error(unauthorized, -32602)

        written = _tool("write_file", {"path": file_name, "content": "before edit\n"})
        if written.get("result", {}).get("written") is not True:
            raise RuntimeError("write_file did not confirm the fixture write")
        listing = _tool("list_files", {"path": fixture_name})
        if listing.get("result", {}).get("entries") != [{"name": "value.txt", "kind": "file"}]:
            raise RuntimeError("list_files did not return the disposable fixture")
        read = _tool("read_file", {"path": file_name})
        if read.get("result", {}).get("content") != "before edit\n":
            raise RuntimeError("read_file returned incorrect fixture content")
        edited = _tool("edit_file", {"path": file_name, "old_text": "before edit", "new_text": "after edit"})
        if edited.get("result", {}).get("written") is not True:
            raise RuntimeError("edit_file did not confirm the unique replacement")
        command = _tool("run_command", {
            "argv": ["/usr/bin/python3", "-c", "from pathlib import Path; print(Path('value.txt').read_text(), end='')"],
            "cwd": fixture_name, "timeout_seconds": 10,
        })
        if command.get("result", {}).get("exit_code") != 0 or command.get("result", {}).get("stdout") != "after edit\n":
            raise RuntimeError("run_command did not verify the edited fixture")
        missing = _tool("read_file", {"path": fixture_name + "/missing.txt"}, expect_error=True)
        if missing.get("category") != "tool":
            raise RuntimeError("missing-file request did not return a tool-level error")
        traversal = _tool("read_file", {"path": "../etc/passwd"}, expect_error=True)
        if traversal.get("category") != "tool":
            raise RuntimeError("traversal request did not return a tool-level error")
        success_summary = {"status": "PASS", "operations": ["write_file", "list_files", "read_file", "edit_file", "run_command"],
                           "expected_errors": ["malformed_jsonrpc", "unauthorized_operation", "missing_file", "path_traversal"], "fixture": fixture_name,
                           "result_verified": True, "installed_hashes": installed_hashes}
    except Exception as exc:
        failures.append(_safe(str(exc).encode()))
    finally:
        try:
            if fixture.exists() and not fixture.is_symlink():
                shutil.rmtree(fixture)
            if fixture.exists() or fixture.is_symlink():
                failures.append("fixture_cleanup_failed")
        except OSError as cleanup_error:
            failures.append("fixture_cleanup:" + type(cleanup_error).__name__)
        if socket_started:
            for args in (("disable", "--now", SOCKET_UNIT), ("stop", SERVICE_UNIT)):
                result = _systemctl(*args)
                if result.returncode != 0:
                    failures.append(json.dumps({"cleanup": args[0], "exit_status": result.returncode,
                                                "stderr": _safe(result.stderr)}))
    if failures:
        print(json.dumps({"status": "FAIL", "diagnostics": failures[:8]}, sort_keys=True), file=sys.stderr)
        return 1
    socket_state = _systemctl("show", "-p", "ActiveState", "--value", SOCKET_UNIT)
    enabled_state = _systemctl("show", "-p", "UnitFileState", "--value", SOCKET_UNIT)
    service_state = _systemctl("show", "-p", "ActiveState", "--value", SERVICE_UNIT)
    if socket_state.stdout.strip() != b"inactive" or enabled_state.stdout.strip() not in {b"disabled", b"static"} or service_state.stdout.strip() != b"inactive":
        print("FAIL: broker cleanup state could not be verified", file=sys.stderr)
        return 1
    try:
        if _transient_tool_units():
            print("FAIL: transient sandbox units remain after cleanup", file=sys.stderr)
            return 1
    except Exception as exc:
        print("FAIL: " + _safe(str(exc).encode()), file=sys.stderr)
        return 1
    if success_summary is None:
        print("FAIL: integration did not produce a complete result", file=sys.stderr)
        return 1
    try:
        broker_events = _broker_journal(diagnostic_start)
        accepted = [event for event in broker_events if event.get("event") == "request_accepted"]
        accepted_counts: dict[str, int] = {}
        for event in accepted:
            operation = str(event.get("operation"))
            accepted_counts[operation] = accepted_counts.get(operation, 0) + 1
        if accepted_counts != {"write_file": 1, "list_files": 1, "read_file": 2, "edit_file": 1, "run_command": 1}:
            raise RuntimeError("broker journal did not record the exact accepted tool operations")
        unit_events = [event for event in broker_events if event.get("event") in {"sandbox_complete", "tool_rejected"}]
        if (len(unit_events) != 6 or any(not isinstance(event.get("unit"), str) or event.get("return_code") != 0
                                         for event in unit_events)
                or sum(event.get("event") == "sandbox_complete" for event in unit_events) != 5):
            raise RuntimeError("broker journal did not confirm the expected transient unit outcomes")
        if sum(event.get("event") == "request_rejected" for event in broker_events) != 1:
            raise RuntimeError("broker journal did not confirm the path-traversal rejection")
        success_summary["broker_events"] = broker_events
    except Exception as exc:
        print("FAIL: " + _safe(str(exc).encode()), file=sys.stderr)
        return 1
    print(json.dumps(success_summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
