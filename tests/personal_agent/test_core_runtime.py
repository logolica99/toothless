from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from nanobot.personal_agent import core_runtime
from nanobot.personal_agent.runtime_lock import acquire_dispatcher_lock, acquire_web_lock
from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig


class _Store:
    def __init__(self, unresolved: list[dict[str, Any]] | None = None) -> None:
        self.unresolved = unresolved or []

    async def unresolved_agent_runs(self) -> list[dict[str, Any]]:
        return self.unresolved

    async def close(self) -> None:
        return None


class _HostState:
    def __init__(self) -> None:
        self.timings: list[tuple[str, str, float | None]] = []
        self.durations: list[tuple[str, str, int]] = []
        self.title_finished: list[dict[str, Any]] = []

    def record_web_run_timing(self, run_id: str, stage: str, *, occurred_at: float | None = None) -> None:
        self.timings.append((run_id, stage, occurred_at))

    def record_web_run_duration(self, run_id: str, stage: str, duration_ms: int) -> None:
        self.durations.append((run_id, stage, duration_ms))

    def claim_next_title_job(self) -> None:
        return None

    def record_system_event(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_service_heartbeat(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def finish_title_attempt(self, conversation_id: str, **values: Any) -> None:
        self.title_finished.append({"conversation_id": conversation_id, **values})

    def close(self) -> None:
        return None


class _Dispatcher:
    def __init__(self, *, eligible: bool = False, ready: bool = False, run: dict[str, Any] | None = None) -> None:
        self.store = _Store()
        self.eligible = eligible
        self.ready = ready
        self.run = run
        self.prepared = False
        self.claims = 0
        self.dispatched: list[dict[str, Any]] = []
        self.reconciled: list[dict[str, Any]] = []
        self.readiness_invalidations = 0
        self.last_readiness_confirmed_at = 123.0

    async def prepare(self) -> None:
        self.prepared = True

    async def claim_one(self) -> dict[str, Any] | None:
        self.claims += 1
        if not self.ready:
            return None
        result, self.run = self.run, None
        return result

    async def has_eligible_queued_run(self) -> bool:
        return self.eligible

    async def worker_is_ready(self) -> bool:
        return self.ready

    def invalidate_readiness(self) -> None:
        self.readiness_invalidations += 1

    async def dispatch_claimed(self, run: dict[str, Any]) -> None:
        self.dispatched.append(run)

    async def reconcile_existing(self, run: dict[str, Any]) -> None:
        self.reconciled.append(run)

    def reserve_reconciliation(self, _run_id: Any) -> None:
        return None

    def reconciliation_due(self, _run_id: Any, *, state: str | None = None) -> bool:
        return True

    async def reset_connection(self) -> None:
        return None


def test_runtime_configuration_is_separate_from_telegram_secrets(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    database_paths = [data_dir / name for name in ("host.sqlite3", "tasks.sqlite3", "execution.sqlite3")]
    for database in database_paths:
        database.touch(mode=0o600)
        database.chmod(0o600)
    path = config_dir / "web-runtime.env"
    path.write_text(
        "TOOTHLESS_WEB_OWNER_ID=42\n"
        "TOOTHLESS_WEB_REMOTE_ORIGIN=https://machine.tailnet.ts.net\n"
        f"TOOTHLESS_WEB_HOST_STATE_DB={database_paths[0]}\n"
        f"TOOTHLESS_WEB_TASK_DB={database_paths[1]}\n"
        f"TOOTHLESS_CORE_EXECUTION_DB={database_paths[2]}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)

    config = WebRuntimeConfig.load(path)

    assert config.owner_id == 42
    assert config.remote_origin == "https://machine.tailnet.ts.net"
    assert config.host_state_db == database_paths[0]
    assert config.task_db == database_paths[1]


def test_runtime_configuration_rejects_telegram_credentials(tmp_path: Path) -> None:
    config_dir = tmp_path / "config"
    config_dir.mkdir(mode=0o700)
    path = config_dir / "web-runtime.env"
    path.write_text(
        "TOOTHLESS_WEB_OWNER_ID=42\n"
        "TOOTHLESS_WEB_REMOTE_ORIGIN=https://machine.tailnet.ts.net\n"
        "TOOTHLESS_TELEGRAM_BOT_TOKEN=secret\n",
        encoding="utf-8",
    )
    path.chmod(0o600)

    with pytest.raises(ValueError, match="unsupported or duplicate"):
        WebRuntimeConfig.load(path)


def test_core_runtime_does_not_request_worker_without_authorized_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher = _Dispatcher(eligible=False, ready=False)
    starts: list[str] = []
    monkeypatch.setattr(core_runtime, "worker_supervisor_status", lambda: {"state": "stopped"})
    async def start(reason: str) -> dict[str, Any]:
        starts.append(reason)
        return {"accepted": True}

    monkeypatch.setattr(core_runtime, "request_worker_start", start)
    runtime = core_runtime.CoreRuntime(dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]

    asyncio.run(runtime.tick())

    assert dispatcher.prepared is True
    assert dispatcher.dispatched == []
    assert starts == []


def test_core_runtime_requests_protected_start_only_for_granted_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    dispatcher = _Dispatcher(eligible=True, ready=False)
    starts: list[str] = []
    monkeypatch.setattr(core_runtime, "worker_supervisor_status", lambda: {"state": "stopped"})
    async def start(reason: str) -> dict[str, Any]:
        starts.append(reason)
        return {"accepted": True}

    monkeypatch.setattr(core_runtime, "request_worker_start", start)
    runtime = core_runtime.CoreRuntime(dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]

    asyncio.run(runtime.tick())

    assert starts == ["authorized_queue"]
    assert dispatcher.dispatched == []


def test_core_runtime_refreshes_exact_owner_execution_policy_each_tick() -> None:
    dispatcher = _Dispatcher(eligible=False, ready=False)
    configured: str | None = None
    runtime = core_runtime.CoreRuntime(
        dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None,
        execution_policy_provider=lambda: configured,
    )  # type: ignore[arg-type]

    async def check() -> None:
        nonlocal configured
        await runtime.tick()
        assert dispatcher.policy.policy_id is None
        configured = "vm-autonomous-v1"
        await runtime.tick()
        assert dispatcher.policy.vm_autonomous_enabled is True
        configured = "workspace-v1"
        await runtime.tick()
        assert dispatcher.policy.policy_id is None
        assert dispatcher.policy.vm_autonomous_enabled is False
        configured = None
        await runtime.tick()
        assert dispatcher.policy.vm_autonomous_enabled is False
        assert dispatcher.policy.vm_autonomous_enabled is False

    asyncio.run(check())


def test_core_runtime_fails_closed_when_execution_policy_cannot_be_read() -> None:
    dispatcher = _Dispatcher(eligible=False, ready=False)

    def unavailable() -> str | None:
        raise PermissionError("private config is unavailable")

    runtime = core_runtime.CoreRuntime(
        dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None,
        execution_policy_provider=unavailable,
    )  # type: ignore[arg-type]

    asyncio.run(runtime.tick())

    assert dispatcher.policy.policy_id is None
    assert dispatcher.policy.vm_autonomous_enabled is False


def test_core_runtime_dispatches_one_approved_run(monkeypatch: pytest.MonkeyPatch) -> None:
    run = {"id": "e1cd4291-17c4-4f74-a140-30c99cf75669"}
    dispatcher = _Dispatcher(eligible=True, ready=True, run=run)
    host_state = _HostState()
    monkeypatch.setattr(core_runtime, "worker_supervisor_status", lambda: {"state": "ready"})
    runtime = core_runtime.CoreRuntime(dispatcher, host_state, owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]
    wake_received_at = time.time() - 0.05
    runtime._wake_received_at[uuid.UUID(run["id"])] = wake_received_at

    async def check() -> None:
        await runtime.tick()
        assert runtime._active is not None
        await runtime._active

    asyncio.run(check())

    assert dispatcher.dispatched == [run]
    assert [stage for _run_id, stage, _at in host_state.timings] == [
        "worker_ready", "dispatcher_wake_received", "run_claimed",
    ]
    assert host_state.timings[1][2] == wake_received_at
    assert any(stage == "dispatcher_wake_to_claim" and duration >= 50
               for _run_id, stage, duration in host_state.durations)


def test_dispatcher_wakeup_correlates_only_a_canonical_run_id() -> None:
    runtime = core_runtime.CoreRuntime(_Dispatcher(), _HostState(), owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]

    class _Writer:
        def __init__(self) -> None:
            self.response = b""

        def write(self, value: bytes) -> None:
            self.response += value

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

        async def wait_closed(self) -> None:
            return None

    async def send(payload: bytes) -> _Writer:
        reader = asyncio.StreamReader()
        reader.feed_data(payload)
        reader.feed_eof()
        writer = _Writer()
        await runtime._handle_wakeup(reader, writer)  # type: ignore[arg-type]
        return writer

    run_id = "e1cd4291-17c4-4f74-a140-30c99cf75669"
    valid = asyncio.run(send((f'{{"action":"wake","run_id":"{run_id}"}}\n').encode()))
    invalid = asyncio.run(send(b'{"action":"wake","run_id":"not-a-uuid"}\n'))

    assert valid.response == b'{"accepted":true}\n'
    assert uuid.UUID(run_id) in runtime._wake_received_at
    assert invalid.response == b'{"accepted":false}\n'


def test_core_runtime_reuses_just_validated_readiness_for_durable_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = {"id": "e1cd4291-17c4-4f74-a140-30c99cf75669"}

    class _RunAppearsAfterInitialScan(_Dispatcher):
        def __init__(self) -> None:
            super().__init__(eligible=True, ready=False)
            self.readiness_checks = 0

        async def claim_one(self) -> dict[str, Any] | None:
            self.claims += 1
            return run if self.claims == 2 else None

        async def worker_is_ready(self) -> bool:
            self.readiness_checks += 1
            return True

    dispatcher = _RunAppearsAfterInitialScan()
    monkeypatch.setattr(core_runtime, "worker_supervisor_status", lambda: {"state": "ready"})
    runtime = core_runtime.CoreRuntime(dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]

    async def check() -> None:
        await runtime.tick()
        assert runtime._active is not None
        await runtime._active

    asyncio.run(check())

    assert dispatcher.readiness_invalidations == 1
    assert dispatcher.readiness_checks == 1
    assert dispatcher.dispatched == [run]


def test_core_runtime_reconciles_uncertain_run_instead_of_abandoning_it(monkeypatch: pytest.MonkeyPatch) -> None:
    run = {"id": "e1cd4291-17c4-4f74-a140-30c99cf75669", "state": "uncertain"}
    dispatcher = _Dispatcher()
    dispatcher.store = _Store([run])
    runtime = core_runtime.CoreRuntime(dispatcher, _HostState(), owner_id=42, worker_provider=lambda: None)  # type: ignore[arg-type]

    async def check() -> None:
        await runtime.tick()
        assert runtime._active is not None
        await runtime._active

    asyncio.run(check())
    assert dispatcher.reconciled == [run]


def test_dispatcher_lock_is_exclusive_and_released_by_owner(tmp_path: Path) -> None:
    lock_dir = tmp_path / "worker"
    lock_dir.mkdir(mode=0o700)
    lock_path = lock_dir / "dispatcher.lock"
    first = acquire_dispatcher_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match="already owns"):
            acquire_dispatcher_lock(lock_path)
    finally:
        os.close(first)
    second = acquire_dispatcher_lock(lock_path)
    os.close(second)


def test_web_service_lock_is_independent_and_exclusive(tmp_path: Path) -> None:
    lock_dir = tmp_path / "web"
    lock_dir.mkdir(mode=0o700)
    lock_path = lock_dir / "web.lock"
    first = acquire_web_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match="private web service"):
            acquire_web_lock(lock_path)
    finally:
        os.close(first)
