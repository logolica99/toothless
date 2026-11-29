from __future__ import annotations

import asyncio
import json
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from nanobot.personal_agent.worker_supervisor import (
    _WORKER_START_PATH,
    ProtectedWorkerSupervisor,
    _failure_details,
    _readiness_poll_interval,
    read_policy,
    read_status,
    write_policy,
)


def test_worker_policy_is_private_and_defaults_to_disabled(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"

    assert read_policy(policy) == {"always_on": False, "maintenance": False}
    write_policy(policy, always_on=True, maintenance=False)

    assert read_policy(policy) == {"always_on": True, "maintenance": False}
    assert stat.S_IMODE(policy.stat().st_mode) == 0o600


def test_worker_policy_rejects_non_owner_only_directory(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o755)
    config_dir.chmod(0o755)

    with pytest.raises(PermissionError, match="owner-only"):
        write_policy(config_dir / "worker-supervisor.json", always_on=True, maintenance=False)


def test_worker_status_is_sanitized_and_stale_state_is_not_reported(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._write_status("failed", reason="protected_start_failed", retry_in_seconds=17)

    status = read_status(state_dir)
    assert status["state"] == "failed"
    assert status["retry_in_seconds"] == 17

    supervisor._write_status("ready", reason="safe", vm="running")
    path = state_dir / "supervisor-status.json"
    path.write_text('{"state":"ready","reason":"safe","updated_at":0}', encoding="utf-8")
    path.chmod(0o600)
    assert read_status(state_dir) == {"state": "unavailable", "reason": "supervisor_status_stale"}


def test_ready_worker_status_hides_failure_stage_from_an_older_attempt(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._write_status("ready", reason="protected_readiness_passed", vm="running")
    path = state_dir / "supervisor-status.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update({"worker_ready": True, "failure_category": "dns_readiness", "failed_stage": "dns"})
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)

    status = read_status(state_dir)

    assert status["state"] == "ready"
    assert status["worker_ready"] is True
    assert status["failure_category"] is None
    assert status["failed_stage"] is None
    # The raw private status file remains intact for historical diagnosis.
    assert json.loads(path.read_text(encoding="utf-8"))["failed_stage"] == "dns"


def test_worker_start_retries_use_bounded_exponential_backoff(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=False, maintenance=False)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)

    retry_delays = []
    for _ in range(8):
        supervisor._schedule_retry(failure_category="dns_readiness")
        retry_delays.append(read_status(state_dir)["retry_in_seconds"])

    assert retry_delays == [1, 2, 4, 8, 16, 32, 60, 60]
    assert read_status(state_dir)["failure_category"] == "dns_readiness"
    assert read_status(state_dir)["retry_count"] == 8
    assert read_status(state_dir)["next_retry_at"] is not None


def test_worker_retry_deadline_survives_supervisor_restart(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._retry_count = 5
    supervisor._diagnostics.update({"retry_count": 5, "next_retry_at": time.time() + 30})
    supervisor._write_status("failed", reason="protected_start_failed", retry_in_seconds=30)

    restarted = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)

    assert restarted._retry_count == 5
    assert 29 <= restarted._retry_until - time.monotonic() <= 30


def test_readiness_transition_timestamps_record_stop_observation(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._capture_readiness({"vm": "running", "worker_ready": True})
    first_ready = supervisor._diagnostics["last_successful_readiness_at"]

    supervisor._capture_readiness({"vm": "stopped", "worker_ready": False})
    supervisor._write_status("failed", reason="protected_start_failed", vm="stopped")

    status = read_status(state_dir)
    assert supervisor._diagnostics["last_readiness_vm"] == "stopped"
    assert supervisor._diagnostics["last_worker_stopped_observed_at"] >= first_ready
    assert status["last_readiness_vm"] == "stopped"
    assert status["last_worker_stopped_observed_at"] >= first_ready


def test_worker_lifecycle_transition_events_include_readiness_and_startup_metadata(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    events: list[tuple[str, str, float, dict[str, object]]] = []
    supervisor = ProtectedWorkerSupervisor(
        Path("/approved/start.sh"), state_dir=state_dir,
        lifecycle_event_recorder=lambda key, summary, timestamp, metadata: events.append(
            (key, summary, timestamp, metadata)
        ),
    )
    supervisor._diagnostics.update({"attempt_started_at": 1_700_000_000.0, "retry_count": 2})

    supervisor._capture_readiness({"vm": "stopped", "worker_ready": False})
    supervisor._write_status("starting", reason="protected_start_requested", vm="stopped")
    supervisor._capture_readiness({
        "vm": "running", "worker_ready": True, "softnet_policy": "verified", "dns_relay": "ready",
    })
    supervisor._write_status("ready", reason="protected_readiness_passed", vm="running")

    event_types = [event[3]["event"] for event in events]
    assert event_types.count("readiness_transition") == 2
    transitions = [event[3] for event in events if event[3]["event"] == "state_transition"]
    assert [event["state"] for event in transitions] == ["starting", "ready"]
    assert transitions[-1]["worker_ready"] is True
    assert transitions[-1]["softnet_status"] == "verified"
    assert transitions[-1]["dns_relay_status"] == "ready"
    assert transitions[-1]["attempt_started_at"] == 1_700_000_000.0


def test_protected_start_path_includes_macos_system_admin_binaries() -> None:
    assert "/usr/sbin" in _WORKER_START_PATH.split(":")
    assert "/sbin" in _WORKER_START_PATH.split(":")
    installer = Path(__file__).parents[2] / "ops/macos/install-worker-supervisor-launch-agent.sh"
    assert "/usr/sbin" in installer.read_text(encoding="utf-8")
    assert "/sbin" in installer.read_text(encoding="utf-8")


def test_successful_dns_confirmation_is_not_misclassified_as_start_failure() -> None:
    output = "Trusted DNS forwarding active; guest relay re-applied and DNS resolution verified; direct host port 53 blocked."
    assert _failure_details(output) == ("worker_exited", "launcher")


def test_missing_host_utility_is_classified_as_host_preflight_failure() -> None:
    output = "~/Documents/always-on-agent/ops/worker/preflight.sh: line 26: sysctl: command not found"
    assert _failure_details(output) == ("launcher_process", "host_preflight")


def test_virtualization_framework_internal_error_is_classified_at_tart_stage() -> None:
    output = (
        'guest has stopped the virtual machine due to error: Error Domain=VZErrorDomain Code=1 '
        '"The virtual machine stopped unexpectedly." UserInfo={NSLocalizedFailure=Internal Virtualization error.}'
    )
    assert _failure_details(output) == ("virtualization_failure", "tart")


def test_repeated_virtualization_failure_enters_operator_attention_backoff(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._startup_stdout = (
        'Error Domain=VZErrorDomain Code=1 "The virtual machine stopped unexpectedly." '
        "UserInfo={NSLocalizedFailure=Internal Virtualization error.}"
    )

    for _ in range(3):
        supervisor._schedule_retry(exit_code=0, failure_category="vm_start")

    status = read_status(state_dir)
    assert status["failure_category"] == "virtualization_failure"
    assert status["failed_stage"] == "tart"
    assert status["persistent_failure_count"] == 3
    assert status["operator_attention_required"] is True
    assert status["reason"] == "operator_attention_required"
    assert status["retry_in_seconds"] == 900
    assert status["exit_code"] == 0
    assert 899 <= status["next_retry_at"] - time.time() <= 900

    restarted = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    assert restarted._diagnostics["persistent_failure_count"] == 3
    assert restarted._diagnostics["operator_attention_required"] is True
    assert 899 <= restarted._retry_until - time.monotonic() <= 900


def test_memory_and_storage_shortage_is_classified_separately() -> None:
    assert _failure_details("Tart: not enough memory available") == ("host_resource_shortage", "host_preflight")
    assert _failure_details("Tart: no space left on device") == ("host_resource_shortage", "host_preflight")


def test_supervisor_slows_guest_readiness_probes_after_worker_is_ready() -> None:
    assert _readiness_poll_interval(False) == 2
    assert _readiness_poll_interval(True) == 10


def test_worker_diagnostics_are_redacted_bounded_and_survive_supervisor_restart(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    supervisor._startup_started_at = 1234.5
    supervisor._startup_failed_stage = "dns"
    supervisor._startup_stdout = "phase preflight passed"
    supervisor._startup_stderr = "DNS Error password=hunter2 Bearer abcdef"
    supervisor._diagnostics.update({
        "attempt_started_at": 1234.5,
        "attempt_duration_ms": 912,
        "retry_count": 3,
        "next_retry_at": 1300.0,
        "failed_stage": "dns",
        "stdout": "phase preflight passed",
        "stderr": "DNS Error password=hunter2 Bearer abcdef",
        "launch_environment": {
            "uid": 501,
            "home_accessible": True,
            "path_components": ["/opt/homebrew/bin", "/private/secret"],
            "uv_available": True,
            "uv_executable": "/opt/homebrew/bin/uv",
        },
        "vm_state": "stopped",
        "softnet_status": "unverified",
        "dns_relay_status": "unavailable",
        "worker_ready": False,
    })
    supervisor._schedule_retry(exit_code=1, failure_category="dns_readiness")

    status = read_status(state_dir)
    persisted_text = (state_dir / "supervisor-status.json").read_text(encoding="utf-8")
    assert status["attempt_started_at"] == 1234.5
    assert status["attempt_duration_ms"] == 912
    assert status["retry_count"] == 1
    assert status["exit_code"] == 1
    assert status["failed_stage"] == "dns"
    assert "password=[redacted]" in status["stderr"]
    assert "Bearer [redacted]" in status["stderr"]
    assert "hunter2" not in persisted_text

    restarted = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    restarted._write_status("maintenance", reason="maintenance_enabled", vm="stopped")
    persisted = read_status(state_dir)
    assert persisted["stderr"] == status["stderr"]
    assert persisted["failure_category"] == "dns_readiness"
    assert persisted["retry_count"] == 1
    assert persisted["launch_environment"]["path_components"] == ["/opt/homebrew/bin"]


@pytest.mark.asyncio
async def test_failed_start_captures_separate_sanitized_streams_and_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=False, maintenance=False)
    stdout = asyncio.StreamReader()
    stderr = asyncio.StreamReader()
    stdout.feed_data(b"Phase 01 host preflight passed\\n")
    stdout.feed_eof()
    stderr.feed_data(b"Trusted DNS relay failed password=hunter2\\n")
    stderr.feed_eof()

    class FailedProcess:
        returncode: int | None = None

        def __init__(self) -> None:
            self.stdout = stdout
            self.stderr = stderr

        async def wait(self) -> int:
            self.returncode = 17
            return 17

    async def create_process(*_args: Any, **_kwargs: Any) -> FailedProcess:
        return FailedProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    supervisor = ProtectedWorkerSupervisor(
        Path("/approved/start.sh"), state_dir=state_dir, policy_file=policy,
        readiness=lambda: {"vm": "stopped", "softnet_policy": "unverified", "dns_relay": "unverified", "worker_ready": False},
    )
    await supervisor._start_and_watch()

    status = read_status(state_dir)
    assert status["exit_code"] == 17
    assert status["failure_category"] == "dns_readiness"
    assert status["failed_stage"] == "dns"
    assert "Phase 01 host preflight passed" in status["stdout"]
    assert "Trusted DNS relay failed password=[redacted]" in status["stderr"]
    assert "hunter2" not in (state_dir / "supervisor-status.json").read_text(encoding="utf-8")
    assert status["vm_state"] == "stopped"
    assert status["softnet_status"] == "unverified"
    assert status["dns_relay_status"] == "unverified"
    assert status["worker_ready"] is False


@pytest.mark.asyncio
async def test_vm_stop_while_launcher_remains_alive_recycles_protected_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=True, maintenance=False)
    started = asyncio.Event()
    calls: list[tuple[Any, ...]] = []

    class LiveProcess:
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()
        returncode: int | None = None

        def terminate(self) -> None:
            self.returncode = 130
            self.stdout.feed_eof()
            self.stderr.feed_eof()

        async def wait(self) -> int:
            return self.returncode if self.returncode is not None else 0

    process = LiveProcess()

    async def create_process(*args: Any, **_kwargs: Any) -> LiveProcess:
        calls.append(args)
        started.set()
        return process

    probes = iter((
        {"vm": "running", "softnet_policy": "verified", "dns_relay": "ready", "worker_ready": True},
        {"vm": "stopped", "softnet_policy": "unverified", "dns_relay": "unverified", "worker_ready": False},
    ))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    supervisor = ProtectedWorkerSupervisor(
        Path("/approved/ops/worker/start.sh"), state_dir=state_dir, policy_file=policy,
        readiness=lambda: next(probes),
    )
    task = asyncio.create_task(supervisor._start_and_watch())
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.wait_for(task, timeout=1)

    assert calls == [("/approved/ops/worker/start.sh",)]
    assert process.returncode == 130
    status = read_status(state_dir)
    assert status["state"] == "failed"
    assert status["failure_category"] == "worker_exited"
    assert status["last_readiness_vm"] == "stopped"
    assert status["last_worker_stopped_observed_at"] is not None
    assert status["retry_count"] == 1


@pytest.mark.asyncio
async def test_monitor_in_maintenance_does_not_launch_protected_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=True, maintenance=True)
    supervisor = ProtectedWorkerSupervisor(
        Path("/approved/ops/worker/start.sh"), state_dir=state_dir, policy_file=policy,
    )
    launches: list[tuple[Any, ...]] = []

    async def should_not_launch(*args: Any, **_kwargs: Any) -> None:
        launches.append(args)
        raise AssertionError("maintenance must suppress automatic startup")

    async def leave_maintenance() -> None:
        supervisor._write_status("maintenance", reason="maintenance_enabled", vm="stopped")
        supervisor._stop.set()

    async def no_wait(_timeout: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "create_subprocess_exec", should_not_launch)
    monkeypatch.setattr(supervisor, "_enter_maintenance", leave_maintenance)
    monkeypatch.setattr(supervisor, "_wait_for_wake", no_wait)
    await supervisor._monitor()

    assert launches == []
    assert read_status(state_dir)["state"] == "maintenance"


@pytest.mark.asyncio
async def test_supervisor_restarts_failed_monitor_pass_and_reports_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(Path("/approved/start.sh"), state_dir=state_dir)
    calls = 0

    async def fail_then_stop() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("internal monitor failure")
        supervisor.stop()

    async def no_wait(_timeout: float) -> None:
        return None

    monkeypatch.setattr(supervisor, "_monitor", fail_then_stop)
    monkeypatch.setattr(supervisor, "_wait_for_wake", no_wait)

    await supervisor._supervise_monitor()

    status = read_status(state_dir)
    assert calls == 2
    assert status["monitor_healthy"] is False
    assert status["monitor_failures"] == 1
    assert status["monitor_failure_type"] == "RuntimeError"
    assert status["reason"] == "monitor_failed"


@pytest.mark.asyncio
async def test_reconciled_monitor_reuses_its_live_protected_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=True, maintenance=False)
    supervisor = ProtectedWorkerSupervisor(
        Path("/approved/start.sh"), state_dir=state_dir, policy_file=policy,
        readiness=lambda: {"vm": "running", "worker_ready": True},
    )

    class LiveProcess:
        returncode: int | None = None
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            supervisor._stop.set()
            self.returncode = 0
            return 0

    process = LiveProcess()
    supervisor._process = process  # type: ignore[assignment]
    supervisor._diagnostics["worker_ready"] = True

    async def no_new_launcher(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("monitor recovery must reuse, not duplicate, the owned launcher")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_new_launcher)
    await supervisor._start_and_watch()

    assert supervisor._process is process  # type: ignore[comparison-overlap]
    assert read_status(state_dir)["state"] == "ready"


@pytest.mark.asyncio
async def test_authorized_queue_request_starts_only_protected_script_and_wakes_dispatcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=False, maintenance=False)
    start_script = Path("/reviewed/ops/worker/start.sh")
    supervisor = ProtectedWorkerSupervisor(
        start_script, state_dir=state_dir, policy_file=policy,
        readiness=lambda: {"worker_ready": True, "vm": "running"},
    )
    exited = asyncio.Event()
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    notified = asyncio.Event()

    class FakeProcess:
        stdout = asyncio.StreamReader()
        returncode: int | None = None

        async def wait(self) -> int:
            await exited.wait()
            self.returncode = 0
            return 0

    async def create_process(*args: Any, **kwargs: Any) -> FakeProcess:
        calls.append((args, kwargs))
        process = FakeProcess()
        process.stdout.feed_eof()
        return process

    async def notify() -> bool:
        notified.set()
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_process)
    monkeypatch.setattr(supervisor, "_notify_dispatcher_ready", notify)
    result = await supervisor.request_start("authorized_queue")
    assert result["accepted"] is True
    task = asyncio.create_task(supervisor._start_and_watch())
    await asyncio.wait_for(notified.wait(), timeout=1)
    assert calls[0][0] == (str(start_script),)
    assert calls[0][1]["stdout"] == asyncio.subprocess.PIPE
    assert calls[0][1]["stderr"] == asyncio.subprocess.PIPE
    assert "/usr/sbin" in calls[0][1]["env"]["PATH"].split(":")
    exited.set()
    await asyncio.wait_for(task, timeout=1)


@pytest.mark.asyncio
async def test_maintenance_blocks_authorized_worker_start(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=True, maintenance=True)
    supervisor = ProtectedWorkerSupervisor(
        Path("/reviewed/ops/worker/start.sh"), state_dir=state_dir, policy_file=policy,
    )

    result = await supervisor.request_start("authorized_queue")

    assert result == {"accepted": False, "state": "maintenance", "reason": "maintenance_enabled"}
    assert supervisor._process is None


@pytest.mark.asyncio
async def test_maintenance_shuts_down_running_vm_without_launcher_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    supervisor = ProtectedWorkerSupervisor(
        Path("/reviewed/start.sh"), shutdown_script=Path("/reviewed/shutdown.sh"),
        state_dir=state_dir, readiness=lambda: {"vm": "running", "worker_ready": False},
    )
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class ShutdownProcess:
        returncode: int | None = None

        async def wait(self) -> int:
            self.returncode = 0
            return 0

    async def shutdown(*args: Any, **kwargs: Any) -> ShutdownProcess:
        calls.append((args, kwargs))
        return ShutdownProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", shutdown)
    await supervisor._enter_maintenance()

    assert calls == [((str(supervisor.shutdown_script),), {
        "stdout": asyncio.subprocess.DEVNULL, "stderr": asyncio.subprocess.DEVNULL,
    })]
    status = read_status(state_dir)
    assert status["state"] == "maintenance"
    assert status["reason"] == "maintenance_enabled"
    assert status["vm"] == "stopped"


@pytest.mark.asyncio
async def test_maintenance_does_not_wait_for_inherited_launcher_output_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    policy = config_dir / "worker-supervisor.json"
    write_policy(policy, always_on=True, maintenance=False)
    probes = 0

    def readiness() -> dict[str, Any]:
        nonlocal probes
        probes += 1
        if probes == 1:
            write_policy(policy, always_on=True, maintenance=True)
        return {"vm": "running", "worker_ready": True}

    supervisor = ProtectedWorkerSupervisor(
        Path("/reviewed/start.sh"), state_dir=state_dir, policy_file=policy, readiness=readiness,
    )

    class LiveProcess:
        returncode: int | None = None
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            await asyncio.sleep(0)
            return 0

    process = LiveProcess()

    async def launch(*_args: Any, **_kwargs: Any) -> LiveProcess:
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    await asyncio.wait_for(supervisor._start_and_watch(), timeout=1)

    assert supervisor._process is process  # type: ignore[comparison-overlap]
    assert supervisor._output_tasks == ()
    assert read_status(state_dir)["state"] == "ready"


@pytest.mark.asyncio
async def test_worker_supervisor_wake_is_not_cleared_after_signal_arrives() -> None:
    supervisor = ProtectedWorkerSupervisor(Path("/reviewed/ops/worker/start.sh"))
    supervisor._wake.set()

    await asyncio.wait_for(supervisor._wait_for_wake(5), timeout=0.1)

    assert supervisor._wake.is_set()
