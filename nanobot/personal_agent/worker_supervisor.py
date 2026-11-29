"""User-scoped supervisor for the protected Tart worker lifecycle."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import time
from pathlib import Path
from typing import Any, Callable

from nanobot.personal_agent.worker_readiness import worker_readiness

LOGGER = logging.getLogger(__name__)

_ALLOWED_STATES = {
    "stopped", "starting", "checking_readiness", "ready", "failed", "maintenance",
}
_ALLOWED_REASONS = {
    "policy_disabled", "protected_start_requested", "checking_protected_readiness", "waiting_for_vm",
    "protected_readiness_passed", "protected_start_failed", "maintenance_enabled",
    "protected_shutdown_requested", "protected_shutdown_unavailable", "protected_shutdown_failed",
    "policy_unavailable", "supervisor_stopped", "monitor_failed", "monitor_stopped_unexpectedly",
    "operator_attention_required",
}
_START_FAILURE_CATEGORIES = {
    "launcher_process", "softnet_policy", "dns_readiness", "vm_start", "guest_readiness", "worker_exited",
    "host_resource_shortage", "virtualization_failure",
}
_RETRY_BASE_SECONDS = 1
_RETRY_MAX_SECONDS = 60
_RETRY_MAX_EXPONENT = 7
_STARTUP_READINESS_POLL_SECONDS = 2
_READY_READINESS_POLL_SECONDS = 10
_STABLE_RESET_SECONDS = 600
_PERSISTENT_FAILURE_WINDOW_SECONDS = 3600
_PERSISTENT_FAILURE_THRESHOLD = 3
_PERSISTENT_FAILURE_RETRY_BASE_SECONDS = 900
_PERSISTENT_FAILURE_RETRY_MAX_SECONDS = 3600
_VIRTUALIZATION_FAILURE_SIGNATURE = "macos_virtualization_internal_error"
_MAX_DIAGNOSTIC_TEXT = 1200
_DIAGNOSTIC_FIELDS = (
    "attempt_started_at", "attempt_duration_ms", "retry_count", "next_retry_at",
    "exit_code", "failure_category", "failed_stage", "stdout", "stderr",
    "launch_environment", "vm_state", "softnet_status", "dns_relay_status",
    "worker_ready", "last_readiness_at", "last_successful_readiness_at",
    "last_worker_stopped_observed_at", "last_readiness_vm", "monitor_heartbeat_at",
    "monitor_failures", "monitor_failure_type", "monitor_healthy",
    "persistent_failure_signature", "persistent_failure_count", "persistent_failure_first_seen_at",
    "persistent_failure_last_seen_at", "operator_attention_required",
)
_FAILURE_STAGES = {"launch_environment", "host_preflight", "softnet", "dns", "tart", "guest", "readiness", "launcher"}
_SAFE_PATHS = (
    "/usr/local/bin", "/opt/homebrew/bin", "/Volumes/toothless/Tools/bin",
    "/usr/bin", "/usr/sbin", "/bin", "/sbin",
)
_WORKER_START_PATH = ":".join(_SAFE_PATHS)


def _readiness_poll_interval(worker_ready: bool) -> int:
    """Probe quickly while starting, but limit guest-vsock probes after readiness."""
    return _READY_READINESS_POLL_SECONDS if worker_ready else _STARTUP_READINESS_POLL_SECONDS


def _sanitize_diagnostic_text(value: str, *, home: str | None = None) -> str:
    """Bound launcher output and remove common secret forms before persistence."""
    text = value.replace("\x00", "")
    if home:
        text = text.replace(home, "~")
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(r"(?i)\b(bearer)\s+[^\s,;]+", r"\1 [redacted]", text)
    text = re.sub(
        r"(?i)\b(password|passwd|token|secret|api[_-]?key|authorization|cookie|credential)(\s*[=:]\s*)[^\s,;]+",
        r"\1\2[redacted]", text,
    )
    text = re.sub(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text[-_MAX_DIAGNOSTIC_TEXT:]


def _failure_details(text: str) -> tuple[str, str]:
    lowered = text.lower()
    failure_lines = [line for line in lowered.splitlines() if any(
        token in line for token in (
            "fail", "error", "denied", "timed out", "timeout", "unavailable", "command not found",
            "out of memory", "insufficient memory", "could not allocate memory", "not enough memory",
            "no space left on device", "disk is full", "resource temporarily unavailable",
        )
    ) or "worker startup blocked" in line]
    if not failure_lines:
        return "worker_exited", "launcher"
    lowered = "\n".join(failure_lines)
    if "vzerrordomain" in lowered and "internal virtualization error" in lowered:
        return "virtualization_failure", "tart"
    if any(marker in lowered for marker in (
        "out of memory", "insufficient memory", "could not allocate memory", "not enough memory",
        "no space left on device",
        "disk is full", "resource temporarily unavailable",
    )):
        return "host_resource_shortage", "host_preflight"
    if "softnet" in lowered or "protection policy" in lowered:
        return "softnet_policy", "softnet"
    if "dns" in lowered or "resolver" in lowered:
        return "dns_readiness", "dns"
    if "tart" in lowered or "virtualization" in lowered or "vm start" in lowered:
        return "vm_start", "tart"
    if "guest" in lowered or "opencode" in lowered or "execution agent" in lowered:
        return "guest_readiness", "guest"
    if "preflight" in lowered or "phase 01" in lowered or "command not found" in lowered:
        return "launcher_process", "host_preflight"
    return "launcher_process", "launcher"


def default_state_dir() -> Path:
    return Path.home() / ".local/share/toothless/worker"


def policy_path() -> Path:
    return Path.home() / ".config/toothless/worker-supervisor.json"


def _private_regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise PermissionError("worker supervisor state file must be owner-only (0600)")
    return info


def read_policy(path: Path | None = None) -> dict[str, bool]:
    """Read the owner-controlled always-on and maintenance switches."""
    target = path or policy_path()
    try:
        _private_regular_file(target)
    except FileNotFoundError:
        return {"always_on": False, "maintenance": False}
    data = json.loads(target.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or set(data) != {"always_on", "maintenance"}
            or type(data["always_on"]) is not bool or type(data["maintenance"]) is not bool):
        raise ValueError("worker supervisor policy is invalid")
    return data


def write_policy(path: Path, *, always_on: bool, maintenance: bool) -> None:
    """Atomically persist owner-only lifecycle policy."""
    parent = path.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent_info = parent.lstat()
    if (stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise PermissionError("worker supervisor config directory must be owner-only (0700)")
    if path.exists() or path.is_symlink():
        _private_regular_file(path)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"always_on": always_on, "maintenance": maintenance}, stream, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


def read_status(state_dir: Path | None = None) -> dict[str, Any]:
    """Return bounded, sanitized supervisor state for the web UI and controller."""
    path = (state_dir or default_state_dir()) / "supervisor-status.json"
    try:
        _private_regular_file(path)
        if path.stat().st_size > 8192:
            raise ValueError("worker supervisor status is oversized")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"state": "unavailable", "reason": "supervisor_not_installed"}
    except (OSError, ValueError, json.JSONDecodeError):
        return {"state": "unavailable", "reason": "supervisor_status_unavailable"}
    if not isinstance(data, dict) or data.get("state") not in _ALLOWED_STATES:
        return {"state": "unavailable", "reason": "supervisor_status_unavailable"}
    now = time.time()
    updated = data.get("updated_at")
    if not isinstance(updated, (int, float)) or now - updated > 20 or updated > now + 5:
        return {"state": "unavailable", "reason": "supervisor_status_stale"}
    result: dict[str, Any] = {
        "state": data["state"],
        "reason": data.get("reason") if data.get("reason") in _ALLOWED_REASONS else "status_unavailable",
        "vm": data.get("vm") if data.get("vm") in {"running", "stopped", "unknown"} else "unknown",
        "retry_in_seconds": max(0, min(_PERSISTENT_FAILURE_RETRY_MAX_SECONDS,
                                       int(data.get("retry_in_seconds", 0) or 0))),
        "exit_code": data.get("exit_code") if type(data.get("exit_code")) is int else None,
        "failure_category": data.get("failure_category") if data.get("failure_category") in _START_FAILURE_CATEGORIES else None,
        "updated_at": updated,
    }
    for key in _DIAGNOSTIC_FIELDS:
        value = data.get(key)
        if key in {"stdout", "stderr"} and isinstance(value, str):
            result[key] = _sanitize_diagnostic_text(value)
        elif key in {"attempt_started_at", "next_retry_at"} and isinstance(value, (int, float)):
            result[key] = value
        elif key in {"last_readiness_at", "last_successful_readiness_at", "last_worker_stopped_observed_at"} and isinstance(value, (int, float)):
            result[key] = value
        elif key == "last_readiness_vm" and value in {"running", "stopped", "unknown"}:
            result[key] = value
        elif key == "monitor_heartbeat_at" and isinstance(value, (int, float)):
            result[key] = value
        elif key == "monitor_failures" and type(value) is int:
            result[key] = max(0, min(value, 10_000))
        elif key == "monitor_failure_type" and isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", value):
            result[key] = value
        elif key == "monitor_healthy" and type(value) is bool:
            result[key] = value
        elif key == "attempt_duration_ms" and type(value) is int:
            result[key] = max(0, min(value, 3_600_000))
        elif key == "retry_count" and type(value) is int:
            result[key] = max(0, min(value, 10_000))
        elif key == "persistent_failure_signature" and value == _VIRTUALIZATION_FAILURE_SIGNATURE:
            result[key] = value
        elif key == "persistent_failure_count" and type(value) is int:
            result[key] = max(0, min(value, 10_000))
        elif key in {"persistent_failure_first_seen_at", "persistent_failure_last_seen_at"} and isinstance(value, (int, float)):
            result[key] = value
        elif key == "operator_attention_required" and type(value) is bool:
            result[key] = value
        elif key == "failed_stage" and value in _FAILURE_STAGES:
            result[key] = value
        elif key in {"vm_state", "softnet_status", "dns_relay_status"} and value in {
            "running", "stopped", "ready", "unavailable", "unverified", "unknown", "verified",
        }:
            result[key] = value
        elif key == "worker_ready" and type(value) is bool:
            result[key] = value
        elif key == "failure_category" and value in _START_FAILURE_CATEGORIES:
            result[key] = value
        elif key == "exit_code" and type(value) is int:
            result[key] = value
        elif key == "launch_environment" and isinstance(value, dict):
            # This object contains only booleans, numeric uid, and fixed labels.
            allowed = {"uid", "home_accessible", "working_directory_accessible", "working_directory_is_repository",
                       "path_components", "uv_available", "tart_available", "softnet_available",
                       "tart_home_mounted", "uv_cache_writable", "ssh_directory_private",
                       "ssh_config_readable", "ssh_identity_files_accessible", "ssh_agent_available",
                       "protected_launch_marker", "uv_executable", "tart_executable", "softnet_executable"}
            safe_env = {name: value[name] for name in allowed if type(value.get(name)) in {bool, int}}
            if isinstance(value.get("path_components"), list):
                safe_env["path_components"] = [path for path in value["path_components"] if path in _SAFE_PATHS]
            if value.get("protected_launch_marker") in {"absent", "valid", "stale", "unreadable"}:
                safe_env["protected_launch_marker"] = value["protected_launch_marker"]
            for name in ("uv_executable", "tart_executable", "softnet_executable"):
                if value.get(name) in {"/opt/homebrew/bin/uv", "/usr/local/bin/uv",
                                       "/Volumes/toothless/Tools/bin/tart", "/usr/local/bin/tart",
                                       "/usr/local/libexec/toothless/softnet", "unavailable"}:
                    safe_env[name] = value[name]
            result[key] = safe_env
    if result["state"] == "ready" and result.get("worker_ready") is True:
        # A prior failed-attempt stage can persist in an older supervisor's
        # status file; it is not the current state once protected readiness passes.
        result["failure_category"] = None
        result["failed_stage"] = None
    return result


class ProtectedWorkerSupervisor:
    """Single-flight worker process owner; all VM starts use the approved script."""

    def __init__(
        self,
        start_script: Path,
        *,
        shutdown_script: Path | None = None,
        state_dir: Path | None = None,
        policy_file: Path | None = None,
        readiness: Callable[[], dict[str, Any]] = worker_readiness,
        lifecycle_event_recorder: Callable[[str, str, float, dict[str, object]], None] | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self.start_script = start_script
        self.shutdown_script = shutdown_script
        self.state_dir = state_dir or default_state_dir()
        self.policy_file = policy_file or policy_path()
        self.readiness = readiness
        self.lifecycle_event_recorder = lifecycle_event_recorder
        self.sleep = sleep
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._maintenance = asyncio.Event()
        self._requested = False
        self._process: asyncio.subprocess.Process | None = None
        self._output_tasks: tuple[asyncio.Task[None], ...] = ()
        self._server: asyncio.AbstractServer | None = None
        self._retry_count = 0
        self._retry_until = 0.0
        self._ready_since: float | None = None
        self._lock_fd: int | None = None
        self._startup_failure_category: str | None = None
        self._startup_failed_stage: str | None = None
        self._startup_started_at: float | None = None
        self._startup_started_monotonic: float | None = None
        self._startup_stdout = ""
        self._startup_stderr = ""
        self._last_readiness: dict[str, Any] = {}
        self._diagnostics: dict[str, Any] = {}
        self._lifecycle_event_sequence = 0
        self._last_maintenance_policy: tuple[bool, bool] | None = None
        self._load_diagnostics()

    def _record_lifecycle_event(self, event: str, summary: str, metadata: dict[str, object]) -> None:
        recorder = self.lifecycle_event_recorder
        if recorder is None:
            return
        occurred_at = time.time()
        self._lifecycle_event_sequence += 1
        event_key = f"supervisor:lifecycle:{time.time_ns()}:{self._lifecycle_event_sequence}"
        try:
            recorder(event_key, summary, occurred_at, {**metadata, "event": event})
        except Exception as exc:
            LOGGER.warning("Could not persist worker lifecycle event (error_type=%s)", type(exc).__name__)

    def _lifecycle_metadata(self, **overrides: object) -> dict[str, object]:
        values: dict[str, object] = {
            "state": self._diagnostics.get("state"),
            "reason": self._diagnostics.get("reason"),
            "vm": self._diagnostics.get("vm_state", self._diagnostics.get("last_readiness_vm", "unknown")),
            "worker_ready": self._diagnostics.get("worker_ready"),
            "softnet_status": self._diagnostics.get("softnet_status"),
            "dns_relay_status": self._diagnostics.get("dns_relay_status"),
            "attempt_started_at": self._diagnostics.get("attempt_started_at"),
            "attempt_duration_ms": self._diagnostics.get("attempt_duration_ms"),
            "retry_count": self._retry_count,
            "next_retry_at": self._diagnostics.get("next_retry_at"),
            "exit_code": self._diagnostics.get("exit_code"),
            "failure_category": self._diagnostics.get("failure_category"),
            "failed_stage": self._diagnostics.get("failed_stage"),
            "monitor_failures": self._diagnostics.get("monitor_failures"),
            "monitor_failure_type": self._diagnostics.get("monitor_failure_type"),
            "persistent_failure_count": self._diagnostics.get("persistent_failure_count"),
            "operator_attention_required": self._diagnostics.get("operator_attention_required"),
        }
        values.update(overrides)
        return {key: value for key, value in values.items() if value is not None}

    def _load_diagnostics(self) -> None:
        """Restore the last attempt record so a supervisor reload does not erase it."""
        path = self.state_dir / "supervisor-status.json"
        try:
            _private_regular_file(path)
            if path.stat().st_size > 8192:
                return
            previous = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(previous, dict):
                return
            self._diagnostics = {key: previous[key] for key in _DIAGNOSTIC_FIELDS if key in previous}
            for key in ("stdout", "stderr"):
                if isinstance(self._diagnostics.get(key), str):
                    self._diagnostics[key] = _sanitize_diagnostic_text(self._diagnostics[key], home=str(Path.home()))
            signature = self._diagnostics.get("persistent_failure_signature")
            if signature != _VIRTUALIZATION_FAILURE_SIGNATURE:
                self._diagnostics.pop("persistent_failure_signature", None)
                self._diagnostics.pop("persistent_failure_count", None)
                self._diagnostics.pop("persistent_failure_first_seen_at", None)
                self._diagnostics.pop("persistent_failure_last_seen_at", None)
                self._diagnostics.pop("operator_attention_required", None)
            else:
                count = self._diagnostics.get("persistent_failure_count")
                if type(count) is not int or count < 0:
                    self._diagnostics["persistent_failure_count"] = 0
                elif count > 10_000:
                    self._diagnostics["persistent_failure_count"] = 10_000
            if self._diagnostics.get("failure_category") not in _START_FAILURE_CATEGORIES:
                self._diagnostics.pop("failure_category", None)
            if self._diagnostics.get("failed_stage") not in _FAILURE_STAGES:
                self._diagnostics.pop("failed_stage", None)
            saved_retry_count = self._diagnostics.get("retry_count")
            if type(saved_retry_count) is int:
                self._retry_count = max(0, min(saved_retry_count, 10_000))
            retry_at = self._diagnostics.get("next_retry_at")
            if isinstance(retry_at, (int, float)):
                remaining = min(_PERSISTENT_FAILURE_RETRY_MAX_SECONDS, max(0.0, retry_at - time.time()))
                self._retry_until = time.monotonic() + remaining
        except (OSError, ValueError, json.JSONDecodeError):
            return

    @property
    def socket_path(self) -> Path:
        return self.state_dir / "supervisor.sock"

    async def run(self) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        state_info = self.state_dir.lstat()
        if (stat.S_ISLNK(state_info.st_mode) or not stat.S_ISDIR(state_info.st_mode)
                or state_info.st_uid != os.getuid() or stat.S_IMODE(state_info.st_mode) != 0o700):
            raise PermissionError("worker supervisor state directory must be owner-only (0700)")
        self._lock_fd = os.open(self.state_dir / "supervisor.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        lock_info = os.fstat(self._lock_fd)
        if (not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != os.getuid()
                or stat.S_IMODE(lock_info.st_mode) != 0o600 or lock_info.st_nlink != 1):
            os.close(self._lock_fd)
            self._lock_fd = None
            raise PermissionError("worker supervisor lock must be an owner-only regular file")
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self._lock_fd)
            self._lock_fd = None
            raise RuntimeError("another protected worker supervisor is already active") from exc
        self.socket_path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(self._handle_client, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        self._write_status("stopped", reason="policy_disabled")
        self._wake.set()
        monitor = asyncio.create_task(self._supervise_monitor())
        try:
            await self._stop.wait()
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            if self._process is not None and self._process.returncode is None:
                self._process.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(self._process.wait(), 10)
                except asyncio.TimeoutError:
                    self._process.kill()
                    await self._process.wait()
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
            self.socket_path.unlink(missing_ok=True)
            self._write_status("stopped", reason="supervisor_stopped")
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def request_start(self, reason: str) -> dict[str, Any]:
        if reason not in {"always_on", "authorized_queue"}:
            raise ValueError("worker start reason is not allowed")
        policy = read_policy(self.policy_file)
        if policy["maintenance"]:
            return {"accepted": False, "state": "maintenance", "reason": "maintenance_enabled"}
        self._requested = True
        self._wake.set()
        current = read_status(self.state_dir)
        return {"accepted": True, "state": current["state"], "reason": reason}

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        response: dict[str, Any] = {"accepted": False, "reason": "invalid_request"}
        try:
            raw = await asyncio.wait_for(reader.readline(), 1)
            if len(raw) <= 512:
                request = json.loads(raw)
                if isinstance(request, dict) and request.get("action") == "ensure_running":
                    response = await self.request_start(str(request.get("reason", "")))
        except (OSError, ValueError, json.JSONDecodeError, asyncio.TimeoutError):
            pass
        writer.write((json.dumps(response, separators=(",", ":")) + "\n").encode())
        try:
            await writer.drain()
        except OSError:
            pass
        writer.close()
        await writer.wait_closed()

    async def _monitor(self) -> None:
        while not self._stop.is_set():
            # Consume prior signals before checking policy/state so a signal that
            # arrives during the check remains set for the following wait.
            self._wake.clear()
            try:
                policy = read_policy(self.policy_file)
            except (OSError, ValueError):
                self._write_status("failed", reason="policy_unavailable")
                await self._wait_for_wake(5)
                continue
            policy_state = (policy["always_on"], policy["maintenance"])
            if self._last_maintenance_policy is None or self._last_maintenance_policy != policy_state:
                self._last_maintenance_policy = policy_state
                self._record_lifecycle_event(
                    "maintenance_changed", "Worker supervisor policy changed",
                    {"always_on": policy["always_on"], "maintenance": policy["maintenance"]},
                )
            if policy["maintenance"]:
                self._requested = False
                await self._enter_maintenance()
                await self._wait_for_wake(2)
                continue
            if policy["always_on"]:
                self._requested = True
            if not self._requested:
                self._write_status("stopped", reason="policy_disabled")
                await self._wait_for_wake(2)
                continue
            now = time.monotonic()
            if now < self._retry_until:
                self._write_status("failed", reason="protected_start_failed", retry_in_seconds=self._retry_until - now)
                await self._wait_for_wake(min(1, self._retry_until - now))
                continue
            await self._start_and_watch()

    async def _supervise_monitor(self) -> None:
        """Keep lifecycle reconciliation alive if one monitor pass raises unexpectedly."""
        while not self._stop.is_set():
            if self._diagnostics.get("monitor_healthy") is False:
                self._record_lifecycle_event(
                    "monitor_recovered", "Worker supervisor reconciliation resumed",
                    self._lifecycle_metadata(),
                )
            self._diagnostics["monitor_healthy"] = True
            self._diagnostics.pop("monitor_failure_type", None)
            try:
                await self._monitor()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures = self._diagnostics.get("monitor_failures", 0)
                self._diagnostics["monitor_failures"] = min(10_000, failures + 1) if type(failures) is int else 1
                self._diagnostics["monitor_failure_type"] = type(exc).__name__[:80]
                self._diagnostics["monitor_healthy"] = False
                LOGGER.exception("Protected worker monitor pass failed; restarting reconciliation")
                try:
                    self._write_status("failed", reason="monitor_failed")
                except OSError:
                    LOGGER.exception("Could not persist protected worker monitor failure")
                await self._wait_for_wake(1)
            else:
                if not self._stop.is_set():
                    self._diagnostics["monitor_healthy"] = False
                    self._diagnostics["monitor_failure_type"] = "UnexpectedReturn"
                    failures = self._diagnostics.get("monitor_failures", 0)
                    self._diagnostics["monitor_failures"] = min(10_000, failures + 1) if type(failures) is int else 1
                    self._write_status("failed", reason="monitor_stopped_unexpectedly")
                    await self._wait_for_wake(1)

    async def _start_and_watch(self) -> None:
        resume_existing = self._process is not None and self._process.returncode is None
        if resume_existing:
            output_tasks = self._output_tasks
            was_ready = self._diagnostics.get("worker_ready") is True
            self._startup_started_at = self._diagnostics.get("attempt_started_at")
            self._startup_started_monotonic = None
        else:
            self._startup_failure_category = None
            self._startup_failed_stage = "launch_environment"
            self._startup_started_at = time.time()
            self._startup_started_monotonic = time.monotonic()
            self._startup_stdout = ""
            self._startup_stderr = ""
            self._diagnostics.update({
                "attempt_started_at": self._startup_started_at,
                "attempt_duration_ms": 0,
                "retry_count": self._retry_count,
                "next_retry_at": None,
                "exit_code": None,
                "failure_category": None,
                "failed_stage": self._startup_failed_stage,
                "stdout": "",
                "stderr": "",
                "launch_environment": self._launch_environment_snapshot(),
            })
            self._write_status("starting", reason="protected_start_requested")
            try:
                self._process = await asyncio.create_subprocess_exec(
                    str(self.start_script), stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=4096,
                    env={**os.environ, "PATH": _WORKER_START_PATH},
                )
            except (OSError, ValueError) as exc:
                self._startup_stderr = _sanitize_diagnostic_text(f"{type(exc).__name__}: {exc}", home=str(Path.home()))
                self._diagnostics["stderr"] = self._startup_stderr
                self._startup_failed_stage = "launch_environment"
                self._record_lifecycle_event(
                    "launcher_start", "Protected launcher could not start",
                    self._lifecycle_metadata(failure_category="launcher_process", failed_stage="launch_environment"),
                )
                self._schedule_retry(failure_category="launcher_process")
                return
            self._record_lifecycle_event(
                "launcher_start", "Protected launcher started",
                self._lifecycle_metadata(attempt_started_at=self._startup_started_at),
            )
            output_tasks = (
                asyncio.create_task(self._drain_start_output(self._process.stdout, "stdout")),
                asyncio.create_task(self._drain_start_output(getattr(self._process, "stderr", None), "stderr")),
            )
            self._output_tasks = output_tasks
            was_ready = False
        maintenance_requested = False
        while self._process.returncode is None and not self._stop.is_set():
            try:
                readiness = await asyncio.to_thread(self.readiness)
            except Exception:
                readiness = {"vm": "unknown", "worker_ready": False}
            self._capture_readiness(readiness)
            if readiness.get("worker_ready") is True:
                self._retry_until = 0
                self._ready_since = self._ready_since or time.monotonic()
                if (
                    self._diagnostics.get("persistent_failure_signature") == _VIRTUALIZATION_FAILURE_SIGNATURE
                    and time.monotonic() - self._ready_since >= _PERSISTENT_FAILURE_WINDOW_SECONDS
                ):
                    for key in (
                        "persistent_failure_signature", "persistent_failure_first_seen_at",
                        "persistent_failure_last_seen_at",
                    ):
                        self._diagnostics.pop(key, None)
                    self._diagnostics["persistent_failure_count"] = 0
                    self._diagnostics["operator_attention_required"] = False
                if not was_ready and self._startup_started_monotonic is not None:
                    self._diagnostics.update({
                        "attempt_duration_ms": max(0, int((time.monotonic() - self._startup_started_monotonic) * 1000)),
                        "retry_count": self._retry_count,
                        "next_retry_at": None,
                        "exit_code": None,
                        "failure_category": None,
                        "stdout": self._startup_stdout,
                        "stderr": self._startup_stderr,
                        "failed_stage": None,
                    })
                    self._startup_started_monotonic = None
                self._write_status("ready", reason="protected_readiness_passed", vm="running")
                if not was_ready:
                    was_ready = True
                    await self._notify_dispatcher_ready()
            else:
                previously_ready = was_ready
                was_ready = False
                self._ready_since = None
                vm = readiness.get("vm", "unknown")
                if vm not in {"running", "stopped", "unknown"}:
                    vm = "unknown"
                if vm == "running":
                    self._startup_failed_stage = "readiness"
                self._write_status(
                    "checking_readiness" if vm == "running" else "starting",
                    reason="checking_protected_readiness" if vm == "running" else "waiting_for_vm",
                    vm=str(vm),
                )
                if previously_ready and vm == "stopped":
                    try:
                        maintenance = read_policy(self.policy_file)["maintenance"]
                    except (OSError, ValueError):
                        maintenance = False
                    if not maintenance:
                        LOGGER.warning(
                            "Protected VM stopped while its launcher remained active; recycling the owned launcher"
                        )
                        self._startup_failed_stage = "readiness"
                        self._process.terminate()
            try:
                policy = read_policy(self.policy_file)
                if policy["maintenance"]:
                    maintenance_requested = True
                    break
            except (OSError, ValueError):
                self._write_status("failed", reason="policy_unavailable")
            try:
                await asyncio.wait_for(self._process.wait(), _readiness_poll_interval(was_ready))
            except asyncio.TimeoutError:
                continue
        if maintenance_requested and self._process.returncode is None:
            # The protected launcher is intentionally long-lived and may keep
            # inherited stdout/stderr descriptors open. Do not let pipe EOF
            # block the monitor before it can perform the maintenance shutdown.
            for task in output_tasks:
                task.cancel()
            await asyncio.gather(*output_tasks, return_exceptions=True)
            self._output_tasks = ()
            return
        await asyncio.gather(*output_tasks, return_exceptions=True)
        self._output_tasks = ()
        if not self._stop.is_set():
            try:
                maintenance = read_policy(self.policy_file)["maintenance"]
            except (OSError, ValueError):
                maintenance = False
            if self._ready_since is not None and time.monotonic() - self._ready_since >= _STABLE_RESET_SECONDS:
                self._retry_count = 0
            self._ready_since = None
            if not maintenance:
                self._record_lifecycle_event(
                    "launcher_exit", "Protected launcher exited",
                    self._lifecycle_metadata(
                        exit_code=self._process.returncode if type(self._process.returncode) is int else None,
                    ),
                )
                self._schedule_retry(
                    exit_code=self._process.returncode,
                    failure_category=self._startup_failure_category or "worker_exited",
                )

    async def _drain_start_output(self, stream: asyncio.StreamReader | None, field: str) -> None:
        if stream is None:
            return
        collected = ""
        while chunk := await stream.read(1024):
            collected = _sanitize_diagnostic_text(
                collected + chunk.decode("utf-8", errors="replace"), home=str(Path.home()),
            )
            setattr(self, f"_startup_{field}", collected)
            self._diagnostics[field] = collected
            category, stage = _failure_details(collected)
            if stage != "launcher" or collected:
                self._startup_failure_category = category
                self._startup_failed_stage = stage
                self._diagnostics["failure_category"] = category
                self._diagnostics["failed_stage"] = stage
            self._write_status("starting", reason="protected_start_requested")

    def _capture_readiness(self, readiness: dict[str, Any]) -> None:
        observed_at = time.time()
        self._last_readiness = readiness
        vm_state = readiness.get("vm")
        normalized_vm = vm_state if vm_state in {"running", "stopped", "unknown"} else "unknown"
        previous_vm = self._diagnostics.get("last_readiness_vm")
        previous_softnet = self._diagnostics.get("softnet_status")
        previous_dns = self._diagnostics.get("dns_relay_status")
        previous_ready = self._diagnostics.get("worker_ready")
        self._diagnostics["last_readiness_at"] = observed_at
        self._diagnostics["last_readiness_vm"] = normalized_vm
        self._diagnostics["vm_state"] = vm_state if vm_state in {"running", "stopped", "unknown", "unavailable"} else "unknown"
        if previous_vm == "running" and normalized_vm == "stopped":
            self._diagnostics["last_worker_stopped_observed_at"] = observed_at
        if readiness.get("worker_ready") is True:
            self._diagnostics["last_successful_readiness_at"] = observed_at
        softnet = readiness.get("softnet_policy")
        self._diagnostics["softnet_status"] = softnet if softnet in {"verified", "unverified", "unavailable"} else "unverified"
        dns = readiness.get("dns_relay")
        self._diagnostics["dns_relay_status"] = dns if dns in {"ready", "unavailable", "unverified"} else "unverified"
        self._diagnostics["worker_ready"] = readiness.get("worker_ready") is True
        if any((
            previous_vm != normalized_vm,
            previous_softnet != self._diagnostics["softnet_status"],
            previous_dns != self._diagnostics["dns_relay_status"],
            previous_ready != self._diagnostics["worker_ready"],
        )):
            self._record_lifecycle_event(
                "readiness_transition", "Protected worker readiness changed",
                self._lifecycle_metadata(vm=normalized_vm),
            )

    def _launch_environment_snapshot(self) -> dict[str, Any]:
        """Record launchd context as booleans/labels only; never persist env values."""
        home = Path.home()
        cwd = Path.cwd()
        # start.sh sources config.sh, which prepends the worker tools directory.
        launch_path = os.environ.get("PATH", "")
        effective_path = os.pathsep.join(("/usr/local/bin", "/Volumes/toothless/Tools/bin", launch_path))
        ssh_dir = home / ".ssh"
        ssh_config = ssh_dir / "config"
        try:
            ssh_private = stat.S_IMODE(ssh_dir.stat().st_mode) == 0o700
        except OSError:
            ssh_private = False
        try:
            ssh_config_readable = ssh_config.is_file() and os.access(ssh_config, os.R_OK)
        except OSError:
            ssh_config_readable = False
        ssh_identity_accessible = True
        if ssh_config_readable:
            try:
                for line in ssh_config.read_text(encoding="utf-8", errors="replace").splitlines():
                    match = re.match(r"\s*IdentityFile\s+(.+?)\s*$", line, flags=re.IGNORECASE)
                    if match:
                        identity_text = match.group(1).strip().strip('"\'')
                        if "%" in identity_text:
                            continue
                        identity = Path(identity_text).expanduser()
                        if not identity.is_absolute():
                            identity = home / identity
                        if not identity.is_file() or not os.access(identity, os.R_OK):
                            ssh_identity_accessible = False
                            break
            except OSError:
                ssh_identity_accessible = False
        marker = home / ".local/share/toothless/worker/protected-launch.json"
        marker_state = "absent"
        try:
            marker_data = json.loads(marker.read_text(encoding="utf-8"))
            marker_pid = marker_data.get("pid") if isinstance(marker_data, dict) else None
            if isinstance(marker_pid, int):
                try:
                    os.kill(marker_pid, 0)
                    marker_state = "valid"
                except ProcessLookupError:
                    marker_state = "stale"
                except PermissionError:
                    marker_state = "valid"
        except FileNotFoundError:
            pass
        except (OSError, ValueError, json.JSONDecodeError):
            marker_state = "unreadable"
        tart_home = Path(os.environ.get("TART_HOME", "/Volumes/toothless/Tools/Tart"))
        uv_cache = home / ".cache/uv"
        softnet_path = Path("/usr/local/libexec/toothless/softnet")
        uv_binary = shutil.which("uv", path=effective_path)
        tart_binary = shutil.which("tart", path=effective_path)
        softnet_binary = shutil.which("softnet", path=effective_path)
        uv_binary = uv_binary if uv_binary in {"/opt/homebrew/bin/uv", "/usr/local/bin/uv"} else "unavailable"
        tart_binary = tart_binary if tart_binary in {"/Volumes/toothless/Tools/bin/tart", "/usr/local/bin/tart"} else "unavailable"
        softnet_binary = str(softnet_path) if softnet_binary and os.access(softnet_path, os.X_OK) else "unavailable"
        return {
            "uid": os.getuid(),
            "home_accessible": home.is_dir() and os.access(home, os.R_OK | os.W_OK),
            "working_directory_accessible": cwd.is_dir() and os.access(cwd, os.R_OK | os.X_OK),
            "working_directory_is_repository": (cwd / ".git").exists(),
            "path_components": list(dict.fromkeys(path for path in effective_path.split(os.pathsep) if path in _SAFE_PATHS)),
            "uv_available": uv_binary != "unavailable",
            "tart_available": tart_binary != "unavailable",
            "softnet_available": softnet_binary != "unavailable",
            "uv_executable": uv_binary,
            "tart_executable": tart_binary,
            "softnet_executable": softnet_binary,
            "tart_home_mounted": tart_home.is_dir(),
            "uv_cache_writable": os.access(uv_cache if uv_cache.exists() else uv_cache.parent, os.W_OK),
            "ssh_directory_private": ssh_private,
            "ssh_config_readable": ssh_config_readable,
            "ssh_identity_files_accessible": ssh_identity_accessible,
            "ssh_agent_available": bool(os.environ.get("SSH_AUTH_SOCK")) and os.path.exists(os.environ.get("SSH_AUTH_SOCK", "")),
            "protected_launch_marker": marker_state,
        }

    async def _notify_dispatcher_ready(self) -> None:
        # The signal only wakes the controller; durable queue and grants are re-read there.
        from nanobot.personal_agent.execution_wakeup import wake_dispatcher

        await wake_dispatcher()

    async def _enter_maintenance(self) -> None:
        try:
            readiness = await asyncio.to_thread(self.readiness)
        except Exception:
            readiness = {"vm": "unknown", "worker_ready": False}
        self._capture_readiness(readiness)
        vm = readiness.get("vm", "unknown")
        if vm not in {"running", "stopped", "unknown"}:
            vm = "unknown"
        if vm == "stopped":
            self._write_status("maintenance", reason="maintenance_enabled", vm="stopped")
            return
        if self.shutdown_script is None:
            self._write_status("failed", reason="protected_shutdown_unavailable", vm=str(vm))
            return
        self._write_status("maintenance", reason="protected_shutdown_requested", vm=str(vm))
        try:
            result = await asyncio.create_subprocess_exec(
                str(self.shutdown_script), stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            code = await asyncio.wait_for(result.wait(), 75)
        except (OSError, asyncio.TimeoutError):
            self._write_status("failed", reason="protected_shutdown_failed", vm="running")
            return
        if code == 0:
            process = self._process
            if process is not None and process.returncode is None:
                process.send_signal(signal.SIGTERM)
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
                self._record_lifecycle_event(
                    "launcher_exit", "Protected launcher stopped for maintenance",
                    self._lifecycle_metadata(),
                )
                self._process = None
            self._write_status("maintenance", reason="maintenance_enabled", vm="stopped")
        else:
            self._write_status("failed", reason="protected_shutdown_failed", vm="unknown")

    async def _wait_for_wake(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._wake.wait(), max(0.05, timeout))
        except asyncio.TimeoutError:
            pass

    def _schedule_retry(self, *, exit_code: int | None = None, failure_category: str = "launcher_process") -> None:
        self._retry_count = min(self._retry_count + 1, 10_000)
        delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * (2 ** (min(self._retry_count, _RETRY_MAX_EXPONENT) - 1)))
        now = time.time()
        failure_text = f"{self._startup_stdout}\n{self._startup_stderr}".lower()
        virtualization_failure = (
            "vzerrordomain" in failure_text and "internal virtualization error" in failure_text
        )
        if virtualization_failure:
            previous_at = self._diagnostics.get("persistent_failure_last_seen_at")
            previous_count = self._diagnostics.get("persistent_failure_count", 0)
            same_window = (
                self._diagnostics.get("persistent_failure_signature") == _VIRTUALIZATION_FAILURE_SIGNATURE
                and isinstance(previous_at, (int, float))
                and now - previous_at <= _PERSISTENT_FAILURE_WINDOW_SECONDS
                and type(previous_count) is int
            )
            count = min(10_000, previous_count + 1) if same_window else 1
            first_seen = self._diagnostics.get("persistent_failure_first_seen_at") if same_window else now
            self._diagnostics.update({
                "persistent_failure_signature": _VIRTUALIZATION_FAILURE_SIGNATURE,
                "persistent_failure_count": count,
                "persistent_failure_first_seen_at": first_seen,
                "persistent_failure_last_seen_at": now,
                "operator_attention_required": count >= _PERSISTENT_FAILURE_THRESHOLD,
            })
            failure_category = "virtualization_failure"
            self._startup_failed_stage = "tart"
            if count >= _PERSISTENT_FAILURE_THRESHOLD:
                exponent = min(count - _PERSISTENT_FAILURE_THRESHOLD, 2)
                delay = min(
                    _PERSISTENT_FAILURE_RETRY_MAX_SECONDS,
                    _PERSISTENT_FAILURE_RETRY_BASE_SECONDS * (2 ** exponent),
                )
        self._retry_until = time.monotonic() + delay
        duration_ms = 0
        if self._startup_started_monotonic is not None:
            duration_ms = max(0, int((time.monotonic() - self._startup_started_monotonic) * 1000))
        else:
            duration_ms = int(self._diagnostics.get("attempt_duration_ms", 0) or 0)
        self._diagnostics.update({
            "attempt_started_at": self._startup_started_at,
            "attempt_duration_ms": duration_ms,
            "retry_count": self._retry_count,
            "next_retry_at": now + delay,
            "exit_code": exit_code if type(exit_code) is int else None,
            "failure_category": failure_category if failure_category in _START_FAILURE_CATEGORIES else "launcher_process",
            "failed_stage": self._startup_failed_stage if self._startup_failed_stage in _FAILURE_STAGES else "launcher",
            "stdout": self._startup_stdout,
            "stderr": self._startup_stderr,
        })
        self._write_status(
            "failed",
            reason=("operator_attention_required"
                    if self._diagnostics.get("operator_attention_required") is True
                    else "protected_start_failed"),
            retry_in_seconds=delay,
            exit_code=exit_code,
            failure_category=failure_category if failure_category in _START_FAILURE_CATEGORIES else "launcher_process",
        )
        self._record_lifecycle_event(
            "retry_scheduled", "Protected worker retry scheduled",
            self._lifecycle_metadata(backoff_seconds=delay, retry_count=self._retry_count,
                                     next_retry_at=self._diagnostics["next_retry_at"],
                                     exit_code=self._diagnostics["exit_code"],
                                     failure_category=self._diagnostics["failure_category"],
                                     failed_stage=self._diagnostics["failed_stage"],
                                     persistent_failure_count=self._diagnostics.get("persistent_failure_count"),
                                     operator_attention_required=self._diagnostics.get("operator_attention_required")),
        )
        self._process = None

    def _write_status(
        self, state: str, *, reason: str, vm: str | None = None, retry_in_seconds: float = 0,
        exit_code: int | None = None, failure_category: str | None = None,
    ) -> None:
        if state not in _ALLOWED_STATES:
            raise ValueError("invalid worker lifecycle state")
        target = self.state_dir / "supervisor-status.json"
        temporary = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
        payload = {
            "state": state, "reason": reason,
            "vm": vm if vm is not None else self._diagnostics.get("vm_state", "unknown"),
            "retry_in_seconds": max(0, min(_PERSISTENT_FAILURE_RETRY_MAX_SECONDS,
                                           int(retry_in_seconds))), "updated_at": time.time(),
        }
        self._diagnostics["monitor_heartbeat_at"] = payload["updated_at"]
        # Carry the most recent bounded attempt record forward on every status
        # transition so countdown updates and supervisor restarts cannot erase it.
        previous: dict[str, Any] = {}
        try:
            _private_regular_file(target)
            if target.stat().st_size <= 8192:
                decoded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(decoded, dict):
                    previous = decoded
        except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
            pass
        for key in _DIAGNOSTIC_FIELDS:
            if key in self._diagnostics:
                value = self._diagnostics[key]
                if key in {"stdout", "stderr"} and isinstance(value, str):
                    value = _sanitize_diagnostic_text(value, home=str(Path.home()))
                    self._diagnostics[key] = value
                payload[key] = value
            elif key in previous:
                payload[key] = previous[key]
        payload["retry_count"] = self._retry_count
        if exit_code is not None and type(exit_code) is int:
            payload["exit_code"] = exit_code
        if failure_category in _START_FAILURE_CATEGORIES:
            payload["failure_category"] = failure_category
        self._diagnostics.update({"state": state, "reason": reason})
        if vm is not None:
            self._diagnostics["vm_state"] = vm
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        finally:
            temporary.unlink(missing_ok=True)
        transition_fields = (
            "state", "reason", "vm", "worker_ready", "vm_state", "softnet_status", "dns_relay_status",
        )
        if any(previous.get(key) != payload.get(key) for key in transition_fields):
            metadata = {
                key: payload[key] for key in (
                    "state", "reason", "vm", "worker_ready", "softnet_status", "dns_relay_status",
                    "attempt_started_at", "attempt_duration_ms", "retry_count", "next_retry_at", "exit_code",
                    "failure_category", "failed_stage", "monitor_failures", "monitor_failure_type",
                ) if key in payload
            }
            summary = f"Worker {state}: {reason.replace('_', ' ')}, VM {payload['vm']}"
            self._record_lifecycle_event("state_transition", summary, metadata)


async def request_worker_start(reason: str, *, socket_path: Path | None = None, timeout: float = 0.75) -> dict[str, Any]:
    """Send an authenticated-by-local-permissions wake signal; the supervisor rechecks policy."""
    target = socket_path or default_state_dir() / "supervisor.sock"
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(target)), timeout)
    try:
        writer.write((json.dumps({"action": "ensure_running", "reason": reason}, separators=(",", ":")) + "\n").encode())
        await asyncio.wait_for(writer.drain(), timeout)
        raw = await asyncio.wait_for(reader.readline(), timeout)
        if len(raw) > 512:
            raise ValueError("worker supervisor response is oversized")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("worker supervisor response is invalid")
        return result
    finally:
        writer.close()
        await writer.wait_closed()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Run Toothless's protected worker supervisor")
    parser.add_argument("--start-script", type=Path, required=True)
    parser.add_argument("--shutdown-script", type=Path, required=True)
    args = parser.parse_args()
    event_store = None
    event_recorder = None
    try:
        from nanobot.personal_agent.web_host_state import WebHostStateStore
        from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig

        event_store = WebHostStateStore.open(WebRuntimeConfig.load().host_state_db)

        def record_lifecycle_event(
            event_key: str, summary: str, occurred_at: float, metadata: dict[str, object],
        ) -> None:
            assert event_store is not None
            event_store.record_system_event(
                event_key, "supervisor", "worker_lifecycle", summary,
                occurred_at=occurred_at, metadata=metadata,
            )

        event_recorder = record_lifecycle_event
    except Exception as exc:
        LOGGER.warning("Worker lifecycle history is unavailable (error_type=%s)", type(exc).__name__)
    supervisor = ProtectedWorkerSupervisor(
        args.start_script, shutdown_script=args.shutdown_script,
        lifecycle_event_recorder=event_recorder,
    )
    loop = asyncio.new_event_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, supervisor.stop)
    try:
        loop.run_until_complete(supervisor.run())
    finally:
        loop.close()
        if event_store is not None:
            event_store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
