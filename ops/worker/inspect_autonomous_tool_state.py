#!/usr/bin/env python3
"""Read bounded, sanitized state for the autonomous broker acceptance path."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

SOCKET_UNIT = "toothless-autonomous-tool-broker.socket"
SERVICE_UNIT = "toothless-autonomous-tool-broker.service"


def _run(argv: list[str], timeout: int = 8) -> dict[str, Any]:
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=timeout, check=False)
    return {"exit": result.returncode,
            "stdout": result.stdout.decode("utf-8", "replace").strip()[:20000],
            "stderr": result.stderr.decode("utf-8", "replace").strip()[:240]}


def _metadata(path: Path) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {"present": False}
    return {"present": True, "type": "socket" if stat.S_ISSOCK(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "regular" if stat.S_ISREG(info.st_mode) else "other",
            "uid": info.st_uid, "gid": info.st_gid, "mode": oct(stat.S_IMODE(info.st_mode))}


def _sanitize(value: str) -> str:
    value = " ".join(value.split())
    value = re.sub(r"(?i)(password|token|secret|authorization|api[_-]?key)(\s*[=:]\s*)[^\s,;]+", r"\1\2<redacted>", value)
    value = re.sub(r"(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", "<path>", value)
    return value[:300]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(131072), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    if os.geteuid() != 0:
        print("FAIL: run this read-only inspector as root", file=sys.stderr)
        return 2
    runtime = Path("/run/toothless-autonomous-tool")
    out: dict[str, Any] = {
        "runtime_directory": _metadata(runtime),
        "socket_node": _metadata(runtime / "broker.sock"),
        "attestation_present": Path("/etc/toothless/autonomous-security-verified.json").exists(),
        "rollback_pointer": Path("/var/lib/toothless/autonomous-profile-rollback-path").read_text(encoding="utf-8").strip(),
        "fixture_names": sorted(item.name for item in Path("/home/toothless-agent/workspace").glob(".toothless-mcp-e2e-*")),
    }
    correction_root = Path("/var/lib/toothless/autonomous-profile-corrections")
    if correction_root.is_dir():
        transactions = sorted(item for item in correction_root.iterdir() if item.is_dir() and not item.is_symlink())
        if transactions:
            transaction = transactions[-1]
            manifest_path = transaction / "manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            checks: dict[str, bool] = {}
            for target, item in manifest.get("files", {}).items():
                expected = item.get("after")
                if expected is None:
                    continue
                path = Path(target)
                try:
                    info = path.lstat()
                    checks[path.name] = (stat.S_ISREG(info.st_mode) and info.st_uid == expected["uid"]
                        and info.st_gid == expected["gid"] and stat.S_IMODE(info.st_mode) == expected["mode"]
                        and _sha256(path) == expected["sha256"])
                except (FileNotFoundError, OSError, KeyError):
                    checks[path.name] = False
            directory_info = transaction.lstat()
            manifest_info = manifest_path.lstat()
            out["correction_manifest"] = {
                "transaction": transaction.name, "state": manifest.get("state"),
                "uid": directory_info.st_uid, "mode": oct(stat.S_IMODE(directory_info.st_mode)),
                "manifest_uid": manifest_info.st_uid, "manifest_mode": oct(stat.S_IMODE(manifest_info.st_mode)),
                "installed_hashes_match": checks,
            }
    for unit in (SOCKET_UNIT, SERVICE_UNIT):
        out[unit] = {
            "load": _run(["/usr/bin/systemctl", "show", "-pLoadState", "--value", unit]),
            "active": _run(["/usr/bin/systemctl", "show", "-pActiveState", "--value", unit]),
            "enabled": _run(["/usr/bin/systemctl", "show", "-pUnitFileState", "--value", unit]),
            "mainpid": _run(["/usr/bin/systemctl", "show", "-pMainPID", "--value", unit]),
        }
    journal = _run(["/usr/bin/journalctl", "-u", SERVICE_UNIT, "--since", "-20 minutes", "--no-pager", "-n", "100", "-o", "cat"], timeout=10)
    events: list[dict[str, Any]] = []
    if journal["exit"] == 0:
        for line in journal["stdout"].splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and record.get("component") == "autonomous_tool_broker":
                events.append({key: record[key] for key in ("event", "operation", "unit", "return_code", "category", "exception", "errno", "stderr") if key in record})
    out["broker_events"] = events[-40:]
    unit = next((event.get("unit") for event in reversed(events) if isinstance(event.get("unit"), str)), None)
    if unit and re.fullmatch(r"toothless-autonomous-tool-[0-9a-f]{32}\.service", unit):
        out["last_transient_unit"] = unit
        out["last_transient_properties"] = _run([
            "/usr/bin/systemctl", "show", unit, "-pResult", "-pExecMainCode", "-pExecMainStatus",
            "-pStatusErrno", "-pInvocationID", "-pActiveState", "-pSubState",
        ])
        transient_journal = _run([
            "/usr/bin/journalctl", "-u", unit, "--no-pager", "-n", "30", "-o", "cat",
        ], timeout=10)
        relevant = [line for line in transient_journal["stdout"].splitlines()
                    if re.search(r"fail|namespace|denied|not permitted|operation not permitted", line, re.IGNORECASE)]
        out["last_transient_journal"] = [_sanitize(line) for line in relevant[-8:]]
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
