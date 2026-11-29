#!/usr/bin/env python3
"""Apply a recoverable, fixed-file autonomous broker correction overlay as root."""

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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

POINTER = Path("/var/lib/toothless/autonomous-profile-rollback-path")
ORIGINAL_BACKUP = Path("/var/lib/toothless/autonomous-profile-backups/20261129T043811Z-1153976")
CURRENT_BACKUP = Path("/var/lib/toothless/autonomous-profile-backups/20261129T064528Z-1328895")
CORRECTION_ROOT = Path("/var/lib/toothless/autonomous-profile-corrections")
ATTESTATION = Path("/etc/toothless/autonomous-security-verified.json")
SOCKET_UNIT = "toothless-autonomous-tool-broker.socket"
SERVICE_UNIT = "toothless-autonomous-tool-broker.service"
RUNTIME_DIR = Path("/run/toothless-autonomous-tool")

FILES = {
    "opencode_task_runner.py": (Path("/usr/local/libexec/toothless/opencode-task-runner"), 0o755),
    "autonomous_tool_broker.py": (Path("/usr/local/libexec/toothless/autonomous-tool-broker"), 0o755),
    "autonomous_tool_mcp.py": (Path("/usr/local/libexec/toothless/autonomous-tool-mcp"), 0o755),
    "verify_autonomous_profile.py": (Path("/usr/local/libexec/toothless/verify-autonomous-profile"), 0o755),
    "toothless-autonomous-tool-broker.tmpfiles.conf": (
        Path("/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf"), 0o644,
    ),
    "autonomous_tool_integration_harness.py": (
        Path("/usr/local/libexec/toothless/autonomous-tool-integration-harness"), 0o755,
    ),
}
HELPER_NAME = "guest_apply_autonomous_corrective_overlay.py"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(131072), b""):
            digest.update(block)
    return digest.hexdigest()


def _metadata(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError(f"target is not a single-link regular file: {path.name}")
    return {"sha256": _sha256(path), "uid": info.st_uid, "gid": info.st_gid,
            "mode": stat.S_IMODE(info.st_mode), "size": info.st_size}


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    temporary = directory / ".manifest.tmp"
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / "manifest.json")
    os.chmod(directory / "manifest.json", 0o600)
    dir_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _unit_state(unit: str, key: str) -> str:
    result = subprocess.run(["/usr/bin/systemctl", "show", f"-p{key}", "--value", unit],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=8, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"cannot inspect {unit} {key}: exit {result.returncode}")
    return result.stdout.decode("ascii", "replace").strip()


def _preflight(stage: Path) -> dict[str, Path]:
    if os.geteuid() != 0:
        raise RuntimeError("overlay helper must run as root")
    if not re.fullmatch(r"/tmp/toothless-autonomous-overlay-[a-f0-9]{16}", str(stage)):
        raise RuntimeError("staging directory path is not an approved shape")
    info = stage.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != pwd.getpwnam("admin").pw_uid or stat.S_IMODE(info.st_mode) != 0o700:
        raise RuntimeError("staging directory ownership or mode is invalid")
    expected_names = set(FILES) | {HELPER_NAME}
    if {item.name for item in stage.iterdir()} != expected_names:
        raise RuntimeError("staging directory file set does not match the reviewed overlay")
    staged: dict[str, Path] = {}
    for name in expected_names:
        path = stage / name
        source = path.lstat()
        if not stat.S_ISREG(source.st_mode) or source.st_nlink != 1:
            raise RuntimeError(f"staged component is not a single-link regular file: {name}")
        staged[name] = path

    runner_text = staged["opencode_task_runner.py"].read_text(encoding="utf-8")
    bound_sources = {
        "AUTONOMOUS_BROKER_SHA256": "autonomous_tool_broker.py",
        "AUTONOMOUS_MCP_SHA256": "autonomous_tool_mcp.py",
        "AUTONOMOUS_VERIFIER_SHA256": "verify_autonomous_profile.py",
        "AUTONOMOUS_TMPFILES_SHA256": "toothless-autonomous-tool-broker.tmpfiles.conf",
    }
    for constant, source_name in bound_sources.items():
        match = re.search(rf'^{constant} = "([0-9a-f]{{64}})"$', runner_text, re.MULTILINE)
        if match is None or match.group(1) != _sha256(staged[source_name]):
            raise RuntimeError(f"runner hash binding does not match staged component: {source_name}")
    for constant, target in (
        ("AUTONOMOUS_WORKER_SHA256", Path("/usr/local/libexec/toothless/autonomous-tool-worker")),
        ("AUTONOMOUS_SERVICE_SHA256", Path("/etc/systemd/system/toothless-autonomous-tool-broker.service")),
        ("AUTONOMOUS_SOCKET_SHA256", Path("/etc/systemd/system/toothless-autonomous-tool-broker.socket")),
    ):
        match = re.search(rf'^{constant} = "([0-9a-f]{{64}})"$', runner_text, re.MULTILINE)
        if match is None or _sha256(target) != match.group(1):
            raise RuntimeError(f"runner hash binding does not match preserved installed component: {target.name}")

    if not POINTER.is_file() or POINTER.is_symlink() or POINTER.read_text(encoding="utf-8").strip() != str(CURRENT_BACKUP):
        raise RuntimeError("existing rollback pointer does not match the preserved corrective baseline")
    if not ORIGINAL_BACKUP.is_dir() or ORIGINAL_BACKUP.is_symlink() or not CURRENT_BACKUP.is_dir() or CURRENT_BACKUP.is_symlink():
        raise RuntimeError("one or more preserved autonomous backups are unavailable")
    pointer_info = POINTER.stat()
    if pointer_info.st_uid != 0 or pointer_info.st_gid != 0 or stat.S_IMODE(pointer_info.st_mode) != 0o600:
        raise RuntimeError("rollback pointer metadata is unsafe")
    if ATTESTATION.exists() or ATTESTATION.is_symlink():
        raise RuntimeError("attestation must be absent before corrective overlay")
    if _unit_state(SOCKET_UNIT, "LoadState") != "loaded" or _unit_state(SERVICE_UNIT, "LoadState") != "loaded":
        raise RuntimeError("installed broker units are not both loaded")
    if _unit_state(SOCKET_UNIT, "ActiveState") != "inactive" or _unit_state(SERVICE_UNIT, "ActiveState") != "inactive":
        raise RuntimeError("broker must be inactive before overlay")
    if _unit_state(SOCKET_UNIT, "UnitFileState") not in {"disabled", "static"}:
        raise RuntimeError("broker socket must remain disabled before overlay")
    base_info = Path("/var/lib/toothless").lstat()
    if not stat.S_ISDIR(base_info.st_mode) or base_info.st_uid != 0 or base_info.st_gid != 0 or stat.S_IMODE(base_info.st_mode) != 0o700:
        raise RuntimeError("correction state parent is not root:root 0700")
    if RUNTIME_DIR.exists() or RUNTIME_DIR.is_symlink():
        runtime_info = RUNTIME_DIR.lstat()
        if not stat.S_ISDIR(runtime_info.st_mode) or runtime_info.st_uid != 0:
            raise RuntimeError("runtime directory is not a root-owned directory")
    return staged


def _disable_broker() -> list[str]:
    failures: list[str] = []
    for args in (("disable", "--now", SOCKET_UNIT), ("stop", SERVICE_UNIT)):
        try:
            result = subprocess.run(["/usr/bin/systemctl", *args], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            failures.append(f"{args[0]}:{type(exc).__name__}")
            continue
        if result.returncode != 0:
            diagnostic = " ".join(result.stderr.decode("utf-8", "replace").split())[:200]
            failures.append(f"{args[0]}:exit={result.returncode}:{diagnostic}")
    try:
        ATTESTATION.unlink(missing_ok=True)
    except OSError as exc:
        failures.append(f"attestation:{type(exc).__name__}")
    return failures


def apply(stage: Path) -> dict[str, Any]:
    staged = _preflight(stage)
    CORRECTION_ROOT.mkdir(mode=0o700, parents=False, exist_ok=True)
    root_info = CORRECTION_ROOT.lstat()
    if (not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != 0 or root_info.st_gid != 0
            or stat.S_IMODE(root_info.st_mode) != 0o700):
        raise RuntimeError("corrective recovery root is not root:root 0700")
    transaction = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{os.getpid()}"
    recovery = CORRECTION_ROOT / transaction
    recovery.mkdir(mode=0o700)
    os.chown(recovery, 0, 0)
    backup_dir = recovery / "before"
    backup_dir.mkdir(mode=0o700)
    entries: dict[str, Any] = {}
    manifest: dict[str, Any] = {
        "format": 1, "transaction": transaction, "state": "prepared",
        "rollback_pointer": str(CURRENT_BACKUP), "original_baseline": str(ORIGINAL_BACKUP),
        "created_at": datetime.now(UTC).isoformat(), "files": entries,
    }
    for source_name, (target, mode) in FILES.items():
        if not target.parent.is_dir() or target.parent.is_symlink():
            raise RuntimeError(f"target parent is missing or unsafe: {target.parent}")
        source_hash = _sha256(staged[source_name])
        target_entry: dict[str, Any] = {
            "source": source_name, "target": str(target), "expected_mode": mode,
            "source_sha256": source_hash, "before": None, "after": None,
        }
        try:
            before = _metadata(target)
        except FileNotFoundError:
            pass
        else:
            backup_name = f"{len(entries):02d}.before"
            backup_path = backup_dir / backup_name
            shutil.copyfile(target, backup_path, follow_symlinks=False)
            os.chown(backup_path, 0, 0)
            os.chmod(backup_path, 0o600)
            with backup_path.open("rb") as stream:
                os.fsync(stream.fileno())
            target_entry["before"] = before | {"backup": str(backup_path)}
        entries[str(target)] = target_entry
    _write_manifest(recovery, manifest)

    try:
        for source_name, (target, mode) in FILES.items():
            temporary = target.with_name(f".{target.name}.toothless-overlay-{os.getpid()}")
            if temporary.exists() or temporary.is_symlink():
                raise RuntimeError(f"overlay temporary path already exists: {target.name}")
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
            with os.fdopen(fd, "wb") as output, staged[source_name].open("rb") as source:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
            os.chown(temporary, 0, 0, follow_symlinks=False)
            os.chmod(temporary, mode, follow_symlinks=False)
            os.replace(temporary, target)
            entries[str(target)]["after"] = _metadata(target)
        tmpfiles = subprocess.run(["/usr/bin/systemd-tmpfiles", "--create", "/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf"],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=12, check=False)
        if tmpfiles.returncode != 0:
            raise RuntimeError(f"systemd-tmpfiles failed with exit {tmpfiles.returncode}: {tmpfiles.stderr.decode('utf-8','replace').strip()[:240]}")
        runtime = RUNTIME_DIR.lstat()
        gid = grp.getgrnam("toothless-agent").gr_gid
        if not stat.S_ISDIR(runtime.st_mode) or runtime.st_uid != 0 or runtime.st_gid != gid or stat.S_IMODE(runtime.st_mode) != 0o750:
            raise RuntimeError("runtime directory did not become root:toothless-agent mode 0750")
        if ATTESTATION.exists() or ATTESTATION.is_symlink():
            raise RuntimeError("attestation unexpectedly appeared during overlay")
        if POINTER.read_text(encoding="utf-8").strip() != str(CURRENT_BACKUP):
            raise RuntimeError("existing rollback pointer changed during overlay")
        if _unit_state(SOCKET_UNIT, "ActiveState") != "inactive" or _unit_state(SOCKET_UNIT, "UnitFileState") not in {"disabled", "static"}:
            raise RuntimeError("broker socket changed state during overlay")
        manifest["state"] = "applied"
        manifest["applied_at"] = datetime.now(UTC).isoformat()
        _write_manifest(recovery, manifest)
        return {"status": "PASS", "transaction": transaction, "recovery_manifest": str(recovery / "manifest.json"),
                "files": entries, "runtime_directory": {"owner": "root", "group": "toothless-agent", "mode": "0750"},
                "rollback_pointer_preserved": True, "attestation_absent": True, "broker_inactive": True}
    except BaseException:
        cleanup = _disable_broker()
        manifest["state"] = "partial_failure"
        manifest["failure_at"] = datetime.now(UTC).isoformat()
        manifest["cleanup_failures"] = cleanup
        try:
            _write_manifest(recovery, manifest)
        except OSError:
            pass
        raise


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: guest_apply_autonomous_corrective_overlay.py /tmp/toothless-autonomous-overlay-<nonce>", file=sys.stderr)
        return 2
    try:
        result = apply(Path(sys.argv[1]))
    except BaseException as exc:
        print(json.dumps({"status": "FAIL", "category": type(exc).__name__, "diagnostic": str(exc)[:400]}, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
