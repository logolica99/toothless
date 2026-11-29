from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "autonomous_tool_broker", Path("ops/worker/autonomous_tool_broker.py"),
)
assert _spec is not None and _spec.loader is not None
autonomous_tool_broker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autonomous_tool_broker)


def test_broker_accepts_only_fixed_operations_and_bounded_local_commands() -> None:
    assert autonomous_tool_broker._valid_request({"operation": "list_files"})
    assert autonomous_tool_broker._valid_request({
        "operation": "run_command", "argv": ["/usr/bin/python3", "-c", "print(1)"],
        "timeout_seconds": 120,
    })
    for request in (
        {"operation": "shell", "command": "id"},
        {"operation": "read_file", "path": "../etc/passwd"},
        {"operation": "read_file", "path": "./secret"},
        {"operation": "write_file", "path": "a//b", "content": "x"},
        {"operation": "run_command", "argv": ["/bin/sh", "-c", "true"]},
        {"operation": "run_command", "argv": ["/usr/bin/python3"], "timeout_seconds": 121},
        {"operation": "read_file", "path": "safe", "unexpected": True},
    ):
        assert not autonomous_tool_broker._valid_request(request)


def test_broker_sandbox_properties_deny_network_and_bound_all_descendants() -> None:
    properties = set(autonomous_tool_broker._unit_properties())
    assert {
        "User=toothless-autonomous", "Group=toothless-autonomous",
        "NoNewPrivileges=yes", "PrivateNetwork=yes",
        "PrivateTmp=no", "ProtectSystem=strict", "ProtectHome=tmpfs",
        "InaccessiblePaths=/etc /root /var /mnt /media /srv /opt",
        "TemporaryFileSystem=/run:ro", "TemporaryFileSystem=/run/user:ro",
        "RestrictAddressFamilies=", "IPAddressDeny=any",
        "SystemCallFilter=~socket socketpair connect bind listen accept accept4 sendto recvfrom sendmsg recvmsg",
        "CapabilityBoundingSet=", "TasksMax=64", "MemoryMax=768M", "CPUQuota=100%",
        "RuntimeMaxSec=120", "KillMode=control-group", "SystemCallArchitectures=native",
    } <= properties
    assert "ReadWritePaths=/home/toothless-agent/workspace" in properties
    inaccessible = next(item for item in properties if item.startswith("InaccessiblePaths="))
    inaccessible_paths = set(inaccessible.partition("=")[2].split())
    assert {"/etc", "/root", "/var", "/mnt", "/media", "/srv", "/opt"} <= inaccessible_paths
    assert not {"/run", "/var/run"} & inaccessible_paths


def test_broker_caps_retained_tool_output() -> None:
    output = bytearray()
    assert autonomous_tool_broker._append_bounded(output, b"a" * autonomous_tool_broker.MAX_RESPONSE)
    assert not autonomous_tool_broker._append_bounded(output, b"b")
    assert len(output) == autonomous_tool_broker.MAX_RESPONSE


def test_broker_diagnostic_sanitizes_secrets_paths_and_bounds_text() -> None:
    value = b"permission denied /run/toothless/broker.sock token=private-value " + b"x" * 400

    result = autonomous_tool_broker._safe_diagnostic(value)

    assert "permission denied" in result
    assert "/run/toothless/broker.sock" not in result
    assert "private-value" not in result
    assert len(result) <= 240
