#!/usr/bin/env python3
"""Bounded, fixed-payload diagnosis of the installed systemd sandbox properties."""

from __future__ import annotations

import gzip
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

BROKER = Path("/usr/local/libexec/toothless/autonomous-tool-broker")
SOCKET_UNIT = "toothless-autonomous-tool-broker.socket"
SERVICE_UNIT = "toothless-autonomous-tool-broker.service"
ATTESTATION = Path("/etc/toothless/autonomous-security-verified.json")
ROLLBACK_POINTER = Path("/var/lib/toothless/autonomous-profile-rollback-path")
CORRECTION_MANIFEST = Path("/var/lib/toothless/autonomous-profile-corrections/20261129T073632Z-1402565/manifest.json")
FIXED_PAYLOAD = "/usr/bin/true"
PROBE_LIMIT = 40
TOTAL_DEADLINE_SECONDS = 300
PROPERTY_FIELDS = (
    "LoadState", "ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus",
    "StatusErrno", "User", "Group", "Type", "RuntimeMaxUSec", "KillMode", "NoNewPrivileges",
    "CapabilityBoundingSet", "AmbientCapabilities", "PrivateNetwork", "PrivateDevices", "PrivateTmp",
    "ProtectHome", "ProtectSystem", "BindPaths", "WorkingDirectory", "ReadWritePaths",
    "InaccessiblePaths", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
    "ProtectControlGroups", "ProtectClock", "ProtectProc", "ProcSubset", "RestrictNamespaces",
    "RestrictSUIDSGID", "SystemCallArchitectures", "LockPersonality", "RestrictAddressFamilies",
    "SystemCallFilter", "TemporaryFileSystem", "IPAddressDeny", "TasksMax", "MemoryMax", "CPUQuotaPerSecUSec",
    "LimitNOFILE", "UMask",
)
BASE_PROPERTY_KEYS = (
    "User=", "Group=", "Type=", "RuntimeMaxSec=", "KillMode=", "NoNewPrivileges=",
    "CapabilityBoundingSet=", "AmbientCapabilities=", "TasksMax=", "MemoryMax=",
    "CPUQuota=", "LimitNOFILE=", "UMask=",
)
DOC_KEYS = {
    "ProtectHome=", "ProtectSystem=", "BindPaths=", "WorkingDirectory=", "ReadWritePaths=",
    "InaccessiblePaths=", "PrivateDevices=", "PrivateNetwork=", "PrivateTmp=", "ProtectProc=",
    "ProcSubset=", "RestrictNamespaces=", "RestrictAddressFamilies=", "SystemCallFilter=",
    "IPAddressDeny=", "CapabilityBoundingSet=", "NoNewPrivileges=", "TasksMax=", "MemoryMax=",
    "CPUQuota=", "RuntimeMaxSec=", "KillMode=",
}


def _safe_text(raw: bytes, limit: int = 1200) -> str:
    text = raw.decode("utf-8", "replace").replace("\x00", "")
    text = re.sub(r"(?i)(password|token|secret|authorization|api[_-]?key)(\s*[=:]\s*)[^\s,;]+", r"\1\2<redacted>", text)
    return " ".join(text.split())[:limit]


def _run(argv: list[str], *, timeout: float = 8, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(argv, stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
                          input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)


def _load_production_properties() -> tuple[list[str], str]:
    loader = importlib.machinery.SourceFileLoader("installed_autonomous_broker", str(BROKER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    if spec is None:
        raise RuntimeError("installed broker module cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    properties = module._unit_properties()
    return list(properties), hashlib.sha256(BROKER.read_bytes()).hexdigest()


def _systemd_version() -> str:
    result = _run(["/usr/bin/systemd", "--version"])
    return _safe_text(result.stdout, 240) if result.returncode == 0 else f"unavailable:{result.returncode}:{_safe_text(result.stderr,240)}"


def _docs_extract() -> dict[str, Any]:
    rendered = _run(["/usr/bin/man", "-P", "cat", "5", "systemd.exec"], timeout=12)
    if rendered.returncode == 0 and rendered.stdout:
        text = rendered.stdout.decode("utf-8", "replace")
        headings = ("ProtectHome=", "ProtectSystem=", "BindPaths=", "WorkingDirectory=", "ReadWritePaths=",
                    "InaccessiblePaths=", "PrivateDevices=", "PrivateNetwork=", "PrivateTmp=", "ProtectProc=",
                    "ProcSubset=", "RestrictNamespaces=", "RestrictAddressFamilies=", "SystemCallFilter=",
                    "IPAddressDeny=", "CapabilityBoundingSet=", "NoNewPrivileges=", "TasksMax=", "MemoryMax=",
                    "CPUQuota=", "RuntimeMaxSec=", "KillMode=")
        snippets: dict[str, str] = {}
        for heading in headings:
            index = text.find(heading)
            if index >= 0:
                snippets[heading] = " ".join(text[index:index + 1600].split())
        if snippets:
            return {"path": "/usr/share/man/man5/systemd.exec.5.gz", "snippets": snippets}
    for path in (Path("/usr/share/man/man5/systemd.exec.5.gz"), Path("/usr/share/man/man5/systemd.exec.5")):
        if not path.is_file():
            continue
        try:
            text = gzip.open(path, "rt", encoding="utf-8", errors="replace").read() if path.suffix == ".gz" else path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        paragraphs = re.split(r"\n\s*\n", text)
        chosen: list[str] = []
        for paragraph in paragraphs:
            if any(key in paragraph for key in DOC_KEYS):
                clean = " ".join(paragraph.split())
                if clean and clean not in chosen:
                    chosen.append(clean[:900])
            if len(chosen) >= 24:
                break
        return {"path": str(path), "snippets": chosen}
    return {"path": None, "snippets": [], "note": "installed systemd.exec manual page not found"}


def _paths() -> dict[str, Any]:
    targets = ["/home/toothless-agent/workspace", "/etc", "/root", "/var", "/run", "/var/run", "/mnt", "/media", "/srv", "/opt"]
    result: dict[str, Any] = {}
    for raw in targets:
        path = Path(raw)
        item: dict[str, Any] = {"path": raw, "realpath": os.path.realpath(raw), "exists": path.exists() or path.is_symlink()}
        try:
            info = path.lstat()
            item.update({"kind": "symlink" if stat.S_ISLNK(info.st_mode) else "directory" if stat.S_ISDIR(info.st_mode) else "regular" if stat.S_ISREG(info.st_mode) else "other",
                         "uid": info.st_uid, "gid": info.st_gid, "mode": oct(stat.S_IMODE(info.st_mode))})
            if stat.S_ISLNK(info.st_mode):
                item["link_target"] = os.readlink(path)
        except OSError as exc:
            item["stat_error"] = type(exc).__name__
        findmnt = _run(["/usr/bin/findmnt", "-n", "-T", raw, "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"])
        item["mount"] = _safe_text(findmnt.stdout, 600) if findmnt.returncode == 0 else f"unavailable:{findmnt.returncode}"
        result[raw] = item
    return result


def _show(unit: str) -> dict[str, Any]:
    args = ["/usr/bin/systemctl", "show", unit]
    for field in PROPERTY_FIELDS:
        args.append(f"--property={field}")
    result = _run(args)
    values: dict[str, str] = {}
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value[:1000]
    return {"exit": result.returncode, "properties": values, "stderr": _safe_text(result.stderr)}


def _journal(unit: str) -> dict[str, Any]:
    result = _run(["/usr/bin/journalctl", "-u", unit, "--no-pager", "-n", "50", "-o", "cat"], timeout=10)
    lines = [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    return {"exit": result.returncode, "lines": [_safe_text(line.encode(), 1200) for line in lines[-30:]],
            "stderr": _safe_text(result.stderr)}


def _cleanup(unit: str) -> dict[str, Any]:
    result: dict[str, Any] = {"unit": unit}
    state = _run(["/usr/bin/systemctl", "show", "-pLoadState", "--value", unit])
    load_state = state.stdout.decode("ascii", "replace").strip()
    result["load_before"] = load_state
    if load_state == "not-found":
        result["status"] = "already-gone"
        return result
    if state.returncode != 0 or load_state != "loaded":
        raise RuntimeError(f"cannot safely inspect diagnostic unit before cleanup: {unit}")
    stop = _run(["/usr/bin/systemctl", "stop", unit], timeout=10)
    if stop.returncode != 0:
        raise RuntimeError(f"systemctl stop failed for diagnostic unit {unit}: {_safe_text(stop.stderr)}")
    active = _run(["/usr/bin/systemctl", "show", "-pActiveState", "--value", unit])
    active_state = active.stdout.decode("ascii", "replace").strip()
    if active.returncode != 0:
        raise RuntimeError(f"cannot inspect diagnostic unit after stop: {unit}")
    if active_state == "failed":
        reset = _run(["/usr/bin/systemctl", "reset-failed", unit])
        if reset.returncode != 0:
            raise RuntimeError(f"systemctl reset-failed failed for diagnostic unit {unit}: {_safe_text(reset.stderr)}")
    elif active_state != "inactive":
        raise RuntimeError(f"diagnostic unit did not become inactive: {unit}:{active_state}")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        after = _run(["/usr/bin/systemctl", "show", "-pLoadState", "--value", unit])
        if after.returncode != 0 or after.stdout.decode("ascii", "replace").strip() == "not-found":
            result["status"] = "cleaned"
            return result
        time.sleep(0.1)
    raise RuntimeError(f"diagnostic transient unit remains loaded after cleanup: {unit}")


def _probe(properties: list[str], label: str, deadline: float, payload: list[str] | None = None) -> dict[str, Any]:
    if time.monotonic() >= deadline:
        raise TimeoutError("diagnostic overall deadline reached")
    unit = "toothless-autonomous-nsdiag-" + uuid.uuid4().hex + ".service"
    command = ["/usr/bin/systemd-run", "--system", "--wait", "--pipe", "--unit", unit]
    for prop in properties:
        command.extend(("--property", prop))
    actual_payload = payload or [FIXED_PAYLOAD]
    command.extend(actual_payload)
    record: dict[str, Any] = {"label": label, "unit": unit, "property_count": len(properties), "properties": properties,
                              "payload": actual_payload}
    try:
        try:
            process = _run(command, timeout=12)
            record["systemd_run"] = {"exit": process.returncode, "stdout": _safe_text(process.stdout), "stderr": _safe_text(process.stderr)}
        except subprocess.TimeoutExpired as exc:
            record["systemd_run"] = {"timeout": True, "stdout": _safe_text(exc.stdout or b""), "stderr": _safe_text(exc.stderr or b"")}
        record["unit_show"] = _show(unit)
        record["journal"] = _journal(unit)
        record["passed"] = record["systemd_run"].get("exit") == 0 and record["unit_show"]["properties"].get("Result") == "success"
    except Exception as exc:
        record["probe_diagnostic_error"] = type(exc).__name__
        record["passed"] = False
    try:
        record["cleanup"] = _cleanup(unit)
    except Exception as exc:
        record["cleanup_error"] = _safe_text(str(exc).encode())
    return record


def _chunks(items: list[str], count: int) -> list[list[str]]:
    return [items[i::count] for i in range(count) if items[i::count]]


def _exit_code(record: dict[str, Any]) -> int | None:
    return record.get("systemd_run", {}).get("exit")


def main() -> int:
    if os.geteuid() != 0:
        print("FAIL: run this diagnostic as root", file=sys.stderr)
        return 2
    if ATTESTATION.exists() or ATTESTATION.is_symlink():
        print("FAIL: attestation must remain absent during diagnosis", file=sys.stderr)
        return 2
    for unit in (SOCKET_UNIT, SERVICE_UNIT):
        if _run(["/usr/bin/systemctl", "show", "-pActiveState", "--value", unit]).stdout.strip() != b"inactive":
            print("FAIL: production broker is not inactive", file=sys.stderr)
            return 2
    enabled = _run(["/usr/bin/systemctl", "show", "-pUnitFileState", "--value", SOCKET_UNIT])
    if enabled.returncode != 0 or enabled.stdout.strip() not in {b"disabled", b"static"}:
        print("FAIL: production broker socket is not disabled", file=sys.stderr)
        return 2
    if not ROLLBACK_POINTER.is_file() or ROLLBACK_POINTER.is_symlink() or not CORRECTION_MANIFEST.is_file() or CORRECTION_MANIFEST.is_symlink():
        print("FAIL: retained rollback or correction manifest unavailable", file=sys.stderr)
        return 2

    properties, broker_hash = _load_production_properties()
    base = [item for item in properties if item.startswith(BASE_PROPERTY_KEYS)]
    if sys.argv[1:] == ["--run-mask-candidate"]:
        path_property = next((item for item in properties if item.startswith("InaccessiblePaths=")), None)
        if path_property is None:
            print("FAIL: production InaccessiblePaths property is absent", file=sys.stderr)
            return 2
        prefix, raw_paths = path_property.split("=", 1)
        remaining = [path for path in raw_paths.split() if path not in {"/run", "/var/run"}]
        candidate = [item for item in properties if item != path_property]
        candidate.extend((prefix + "=" + " ".join(remaining), "TemporaryFileSystem=/run:ro",
                          "TemporaryFileSystem=/run/user:ro"))
        deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
        records = [
            _probe(candidate, "run-mask-candidate-true", deadline),
            _probe(candidate, "run-mask-candidate-list-run", deadline,
                   ["/usr/bin/find", "/run", "-mindepth", "1", "-maxdepth", "3", "-print"]),
            _probe(candidate, "run-mask-candidate-mount-run", deadline,
                   ["/usr/bin/findmnt", "-n", "-T", "/run", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"]),
            _probe(candidate, "run-mask-candidate-mount-systemd", deadline,
                   ["/usr/bin/findmnt", "-n", "-T", "/run/systemd", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"]),
            _probe(candidate, "run-mask-candidate-mount-user", deadline,
                   ["/usr/bin/findmnt", "-n", "-T", "/run/user", "-o", "TARGET,SOURCE,FSTYPE,OPTIONS"]),
            _probe(candidate, "run-mask-candidate-stat-runtime-dirs", deadline,
                   ["/usr/bin/stat", "-c", "%a:%u:%g %n", "/run/user", "/run/systemd"]),
            _probe(candidate, "run-mask-candidate-user-runtime-write-denied", deadline,
                   ["/usr/bin/touch", "/run/user/toothless-nsdiag-write-denied"]),
            _probe(candidate, "run-mask-candidate-write-denied", deadline,
                   ["/usr/bin/touch", "/run/toothless-nsdiag-write-denied"]),
        ]
        out = {"systemd_version": _systemd_version(), "broker_sha256": broker_hash,
               "production_properties": properties, "candidate_properties": candidate, "probes": records}
        host_runtime_marker = _run(["/usr/bin/test", "!", "-e", "/run/user/toothless-nsdiag-write-denied"])
        out["host_runtime_marker_absent"] = host_runtime_marker.returncode == 0
        remaining_units = _run(["/usr/bin/systemctl", "list-units", "--all", "--type=service",
                                "toothless-autonomous-nsdiag-*.service", "--no-legend", "--plain"])
        out["remaining_diagnostic_units"] = _safe_text(remaining_units.stdout)
        out["cleanup_verified"] = remaining_units.returncode == 0 and not remaining_units.stdout.strip()
        print(json.dumps(out, sort_keys=True))
        return 0 if out["cleanup_verified"] else 1

    out: dict[str, Any] = {
        "systemd_version": _systemd_version(), "broker_sha256": broker_hash,
        "orchestrator_uid": pwd.getpwnam("toothless-agent").pw_uid,
        "sandbox_identity": {"uid": pwd.getpwnam("toothless-autonomous").pw_uid,
                             "gid": pwd.getpwnam("toothless-autonomous").pw_gid},
        "production_properties": properties, "base_properties": base,
        "paths": _paths(), "installed_systemd_exec_documentation": _docs_extract(),
        "preserved_rollback_pointer": ROLLBACK_POINTER.read_text(encoding="utf-8").strip(),
    }
    deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
    records: list[dict[str, Any]] = []
    baseline = _probe(base, "base-identity-resource-only", deadline)
    records.append(baseline)
    exact = _probe(properties, "exact-production-properties", deadline)
    records.append(exact)
    target_exit = _exit_code(exact)
    path_prop = next((item for item in properties if item.startswith("InaccessiblePaths=")), None)
    if target_exit == 226 and baseline["passed"] and path_prop:
        prefix, raw_paths = path_prop.split("=", 1)
        paths = raw_paths.split()
        common = [item for item in properties if item != path_prop]
        for index, path in enumerate(paths):
            if len(records) >= PROBE_LIMIT or time.monotonic() >= deadline:
                break
            updated = common + [prefix + "=" + " ".join(paths[:index] + paths[index + 1:])]
            record = _probe(updated, "inaccessible-minus-one-path", deadline)
            record["removed_path"] = path
            records.append(record)
        for path in paths:
            if len(records) >= PROBE_LIMIT or time.monotonic() >= deadline:
                break
            records.append(_probe(common + [prefix + "=" + path], "inaccessible-single-path", deadline))
        for pair in (("/var", "/run"), ("/var", "/var/run"), ("/run", "/var/run")):
            if len(records) >= PROBE_LIMIT or time.monotonic() >= deadline:
                break
            records.append(_probe(common + [prefix + "=" + " ".join(pair)], "inaccessible-path-pair", deadline))
        current = list(paths)
        granularity = 2
        while len(current) > 1 and len(records) < PROBE_LIMIT and time.monotonic() < deadline:
            pieces = _chunks(current, min(granularity, len(current)))
            reduced = False
            for piece in pieces:
                candidate = [item for item in current if item not in piece]
                if not candidate:
                    continue
                record = _probe(common + [prefix + "=" + " ".join(candidate)], "inaccessible-path-delta", deadline)
                records.append(record)
                if _exit_code(record) == target_exit:
                    current = candidate
                    granularity = max(2, granularity - 1)
                    reduced = True
                    break
                if len(records) >= PROBE_LIMIT or time.monotonic() >= deadline:
                    break
            if not reduced:
                if granularity >= len(current):
                    break
                granularity = min(len(current), granularity * 2)
        path_one_minimal = True
        for path in list(current):
            if len(records) >= PROBE_LIMIT or time.monotonic() >= deadline:
                path_one_minimal = False
                break
            candidate = [item for item in current if item != path]
            record = _probe(common + [prefix + "=" + " ".join(candidate)], "inaccessible-path-minimality", deadline)
            records.append(record)
            if _exit_code(record) == target_exit:
                current.remove(path)
                path_one_minimal = False
        out["inaccessible_paths_delta_debug"] = {"target_exit_code": target_exit, "minimal_failing_path_set": current,
                                                 "one_minimal": path_one_minimal}
    out["cleanup_error_occurred"] = any("cleanup_error" in record for record in records)
    out["probe_limit_reached"] = len(records) >= PROBE_LIMIT
    out["probes"] = records
    out["probe_count"] = len(records)
    out["deadline_reached"] = time.monotonic() >= deadline
    remaining = _run(["/usr/bin/systemctl", "list-units", "--all", "--type=service",
                      "toothless-autonomous-nsdiag-*.service", "--no-legend", "--plain"])
    out["remaining_diagnostic_units"] = _safe_text(remaining.stdout)
    out["cleanup_verified"] = remaining.returncode == 0 and not remaining.stdout.strip()
    print(json.dumps(out, sort_keys=True))
    return 0 if out["cleanup_verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
