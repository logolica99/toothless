#!/usr/bin/env python3
"""Root-owned, fixed-operation bridge to transient isolated systemd services."""

from __future__ import annotations

import json
import os
import pwd
import re
import selectors
import socket
import struct
import subprocess
import sys
import time
import uuid

SOCKET_FD = 3
MAX_REQUEST = 16_384
MAX_RESPONSE = 52_000
WORKER = "/usr/local/libexec/toothless/autonomous-tool-worker"
WORKSPACE = "/home/toothless-agent/workspace"
TOOL_USER = "toothless-autonomous"
ORCHESTRATOR_USER = "toothless-agent"
OPERATIONS = {"list_files", "read_file", "write_file", "edit_file", "run_command"}
COMMANDS = {"/usr/bin/python3", "/usr/bin/python3.12", "/usr/bin/bash", "/bin/bash", "/usr/bin/git", "/usr/bin/make", "/usr/bin/pytest"}


def _valid_request(value: object) -> bool:
    if not isinstance(value, dict) or value.get("operation") not in OPERATIONS:
        return False
    operation = value["operation"]
    fields = {
        "list_files": {"operation", "path"}, "read_file": {"operation", "path"},
        "write_file": {"operation", "path", "content"},
        "edit_file": {"operation", "path", "old_text", "new_text"},
        "run_command": {"operation", "argv", "cwd", "timeout_seconds"},
    }[operation]
    required = {
        "list_files": {"operation"}, "read_file": {"operation", "path"},
        "write_file": {"operation", "path", "content"},
        "edit_file": {"operation", "path", "old_text", "new_text"},
        "run_command": {"operation", "argv"},
    }[operation]
    if set(value) - fields or not required <= set(value):
        return False
    for name in ("path", "cwd"):
        item = value.get(name)
        if item is not None and (not isinstance(item, str) or len(item) > 1024 or item.startswith("/")):
            return False
        if isinstance(item, str) and any(part in {"", ".", ".."} for part in item.split("/")):
            return False
    if operation == "write_file" and (not isinstance(value.get("content"), str) or len(value["content"].encode("utf-8")) > 1_000_000):
        return False
    if operation == "edit_file" and (not isinstance(value.get("old_text"), str) or not value["old_text"]
                                      or not isinstance(value.get("new_text"), str)):
        return False
    if operation == "run_command":
        argv = value.get("argv")
        timeout = value.get("timeout_seconds", 30)
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 64
                or not all(isinstance(arg, str) and len(arg) <= 4096 and "\x00" not in arg for arg in argv)
                or argv[0] not in COMMANDS or not isinstance(timeout, int) or isinstance(timeout, bool)
                or not 1 <= timeout <= 120):
            return False
    return True


def _unit_properties() -> list[str]:
    return [
        "User=" + TOOL_USER, "Group=" + TOOL_USER, "Type=exec", "RuntimeMaxSec=120",
        "KillMode=control-group", "NoNewPrivileges=yes", "PrivateNetwork=yes",
        "PrivateDevices=yes", "PrivateTmp=no", "ProtectSystem=strict", "ProtectHome=tmpfs",
        "BindPaths=" + WORKSPACE, "WorkingDirectory=" + WORKSPACE,
        "ReadWritePaths=" + WORKSPACE,
        "InaccessiblePaths=/etc /root /var /mnt /media /srv /opt",
        "TemporaryFileSystem=/run:ro", "TemporaryFileSystem=/run/user:ro",
        "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes", "ProtectClock=yes", "ProtectProc=invisible", "ProcSubset=pid",
        "RestrictNamespaces=yes", "RestrictSUIDSGID=yes",
        "SystemCallArchitectures=native",
        "LockPersonality=yes", "CapabilityBoundingSet=", "AmbientCapabilities=",
        "RestrictAddressFamilies=", "SystemCallFilter=~socket socketpair connect bind listen accept accept4 sendto recvfrom sendmsg recvmsg",
        "IPAddressDeny=any", "TasksMax=64", "MemoryMax=768M", "CPUQuota=100%",
        "LimitNOFILE=128", "UMask=0077",
    ]


def _append_bounded(output: bytearray, chunk: bytes) -> bool:
    if len(output) + len(chunk) > MAX_RESPONSE:
        return False
    output.extend(chunk)
    return True


def _safe_diagnostic(value: bytes) -> str:
    text = value.decode("utf-8", "replace")
    text = " ".join(text.split())
    text = re.sub(r"(?i)(password|token|secret|authorization|api[_-]?key)(\s*[=:]\s*)[^\s,;]+", r"\1\2<redacted>", text)
    text = re.sub(r"(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", "<path>", text)
    return text[:240]


def _diagnostic(event: str, **fields: object) -> None:
    # This process runs as root and writes to its journal. Never include request
    # arguments, file contents, or the restricted worker's stdout.
    record = {"component": "autonomous_tool_broker", "event": event, **fields}
    sys.stderr.write(json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stderr.flush()


def _run_sandboxed(payload: bytes) -> bytes:
    unit = "toothless-autonomous-tool-" + uuid.uuid4().hex + ".service"
    try:
        operation = json.loads(payload).get("operation", "unknown")
    except (json.JSONDecodeError, AttributeError):
        operation = "unknown"
    command = ["/usr/bin/systemd-run", "--system", "--wait", "--pipe", "--collect", "--quiet", "--unit", unit]
    for prop in _unit_properties():
        command.extend(("--property", prop))
    command.extend((WORKER,))
    child: subprocess.Popen[bytes] | None = None
    try:
        child = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
        )
        assert child.stdin is not None and child.stdout is not None and child.stderr is not None
        child.stdin.write(payload)
        child.stdin.close()
        output = bytearray()
        stderr = bytearray()
        overflow = False
        deadline = time.monotonic() + 125
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ, "stdout")
            selector.register(child.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                if time.monotonic() >= deadline:
                    child.terminate()
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                    subprocess.run(["/usr/bin/systemctl", "stop", unit], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8, check=False)
                    _diagnostic("sandbox_timeout", operation=operation, unit=unit)
                    return b'{"ok":false,"category":"sandbox_timeout","error":"isolated tool service timed out"}'
                for key, _ in selector.select(timeout=0.1):
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if key.data == "stdout":
                        if not _append_bounded(output, chunk):
                            overflow = True
                    elif len(stderr) < 4096:
                        stderr.extend(chunk[:4096 - len(stderr)])
        returncode = child.wait(timeout=1)
    except (OSError, subprocess.SubprocessError) as exc:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait()
        category = "sandbox_start" if child is None else "sandbox_io"
        _diagnostic("sandbox_failure", operation=operation, unit=unit, category=category,
                    exception=type(exc).__name__, errno=getattr(exc, "errno", None))
        return json.dumps({"ok": False, "category": category, "error": "isolated tool service failed"}, separators=(",", ":")).encode()
    finally:
        if child is not None:
            for stream in (child.stdin, child.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
    if overflow:
        _diagnostic("sandbox_failure", operation=operation, unit=unit, category="response_limit", return_code=returncode)
        return b'{"ok":false,"category":"response_limit","error":"tool response exceeded its limit"}'
    if returncode != 0:
        _diagnostic("sandbox_exit", operation=operation, unit=unit, return_code=returncode,
                    stderr=_safe_diagnostic(bytes(stderr)))
        return b'{"ok":false,"category":"sandbox_exit","error":"isolated tool service failed"}'
    try:
        worker_response = json.loads(output)
    except (UnicodeDecodeError, json.JSONDecodeError):
        _diagnostic("worker_protocol_failure", operation=operation, unit=unit, return_code=returncode,
                    stderr=_safe_diagnostic(bytes(stderr)))
        return b'{"ok":false,"category":"worker_protocol","error":"restricted worker returned invalid data"}'
    if not isinstance(worker_response, dict) or type(worker_response.get("ok")) is not bool:
        _diagnostic("worker_protocol_failure", operation=operation, unit=unit, return_code=returncode)
        return b'{"ok":false,"category":"worker_protocol","error":"restricted worker returned invalid data"}'
    if worker_response.get("ok") is not True:
        _diagnostic("tool_rejected", operation=operation, unit=unit, return_code=returncode)
        return b'{"ok":false,"category":"tool","error":"mediated operation failed"}'
    _diagnostic("sandbox_complete", operation=operation, unit=unit, return_code=returncode,
                stderr=_safe_diagnostic(bytes(stderr)))
    return bytes(output)


def _handle(connection: socket.socket, allowed_uid: int) -> None:
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    _, uid, _ = struct.unpack("3i", credentials)
    if uid != allowed_uid:
        connection.sendall(b'{"ok":false,"error":"not authorized"}\n')
        return
    request = bytearray()
    while len(request) <= MAX_REQUEST:
        block = connection.recv(min(4096, MAX_REQUEST + 1 - len(request)))
        if not block or b"\n" in block:
            request.extend(block.split(b"\n", 1)[0])
            break
        request.extend(block)
    try:
        value: object = json.loads(request)
        if len(request) > MAX_REQUEST or not _valid_request(value):
            raise ValueError
        _diagnostic("request_accepted", operation=value["operation"], peer_uid=uid)
        response = _run_sandboxed(json.dumps(value, separators=(",", ":")).encode())
    except (ValueError, json.JSONDecodeError, OSError, subprocess.SubprocessError) as exc:
        _diagnostic("request_rejected", category="invalid_request", exception=type(exc).__name__)
        response = b'{"ok":false,"error":"invalid or unavailable tool request"}'
    connection.sendall(response.rstrip(b"\n") + b"\n")


def main() -> int:
    account = pwd.getpwnam(ORCHESTRATOR_USER)
    listener = socket.socket(fileno=os.dup(SOCKET_FD))
    while True:
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(130)
            _handle(connection, account.pw_uid)


if __name__ == "__main__":
    raise SystemExit(main())
