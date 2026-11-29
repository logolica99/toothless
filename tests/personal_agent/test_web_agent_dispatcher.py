from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from nanobot.personal_agent import web_agent_dispatcher as dispatcher_module
from nanobot.personal_agent.opencode_task import TaskRunResult
from nanobot.personal_agent.task_store import TaskStatus
from nanobot.personal_agent.telegram_controller import UpdateStore
from nanobot.personal_agent.web_agent_dispatcher import WebAgentDispatcher, WorkspaceAutoStartPolicy
from nanobot.worker.fake import FakeWorkerBackend
from nanobot.worker.interface import ExecutionSnapshot, ExecutionStatus, WorkerInterface


class _Store:
    calls = 0

    async def connect(self) -> None:
        self.calls += 1

    async def verify_schema(self) -> None:
        self.calls += 1

    async def verify_agent_execution_schema(self) -> None:
        self.calls += 1


class _RunStore:
    def __init__(self) -> None:
        self.run = {"state": "dispatching"}
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.finished: dict[str, Any] | None = None
        self.reconciled: dict[str, Any] | None = None

    async def get_agent_run(self, _run_id: uuid.UUID) -> dict[str, Any]:
        return self.run

    async def transition_agent_run(self, _run_id: uuid.UUID, state: str, **_kwargs: Any) -> None:
        self.run["state"] = state

    async def acknowledge_agent_run(self, _run_id: uuid.UUID, _execution_id: str) -> dict[str, Any]:
        if self.run["state"] == "dispatching":
            self.run["state"] = "running"
        return self.run

    async def append_next_agent_event(self, _run_id: uuid.UUID, event_type: str, summary: str, **kwargs: Any) -> None:
        self.events.append((event_type, summary, kwargs))

    async def finish_agent_run(self, _run_id: uuid.UUID, state: str, **kwargs: Any) -> None:
        self.finished = {"state": state, **kwargs}
        self.run["state"] = state

    async def reconcile_uncertain_agent_run(
        self, _run_id: uuid.UUID, execution_id: str, state: str, **kwargs: Any,
    ) -> dict[str, Any]:
        self.reconciled = {"execution_id": execution_id, "state": state, **kwargs}
        self.run["state"] = state
        return {"state": state, "duplicate": False}


class _Provider:
    def __call__(self) -> AbstractContextManager[Any]:
        raise AssertionError("disabled dispatcher must not contact the worker")


@pytest.mark.asyncio
async def test_web_agent_dispatcher_is_disabled_without_exact_policy_id() -> None:
    store = _Store()
    dispatcher = WebAgentDispatcher(
        store,  # type: ignore[arg-type]
        object(),  # type: ignore[arg-type]
        _Provider(),
        WorkspaceAutoStartPolicy(),
    )

    await dispatcher.prepare()
    assert await dispatcher.claim_one() is None
    assert store.calls == 0


def test_workspace_policy_requires_exact_reviewed_identifier() -> None:
    assert WorkspaceAutoStartPolicy("vm-autonomous-v1").vm_autonomous_enabled
    assert not WorkspaceAutoStartPolicy("workspace-v1").vm_autonomous_enabled
    assert not WorkspaceAutoStartPolicy("workspace-v1-typo").vm_autonomous_enabled
    assert not WorkspaceAutoStartPolicy(None).vm_autonomous_enabled
    assert not WorkspaceAutoStartPolicy("autonomous-v1").vm_autonomous_enabled
    assert not WorkspaceAutoStartPolicy("autonomous-v1-typo").vm_autonomous_enabled


@pytest.mark.asyncio
async def test_vm_autonomous_claim_uses_workspace_readiness_and_exact_durable_scope(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid.uuid4()
    candidate = {
        "id": str(run_id), "conversation_id": str(uuid.uuid4()), "permission_scope": "vm-autonomous-v1",
        "state": "queued", "objective": "Create a small local file",
    }

    class Store(_Store):
        async def queued_agent_runs(self, *, permission_scope: str, limit: int = 50) -> list[dict[str, Any]]:
            assert permission_scope == "vm-autonomous-v1"
            return [candidate]

        async def claim_fair_agent_run(self, selected: uuid.UUID, *, permission_scope: str) -> dict[str, Any] | None:
            assert selected == run_id
            assert permission_scope == "vm-autonomous-v1"
            return {**candidate, "state": "dispatching", "execution_id": f"opencode-{run_id.hex}"}

    store = Store()
    fairness = UpdateStore(tmp_path / "updates.sqlite3")
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy("vm-autonomous-v1"),
        authorization_store=fairness, owner_id=42,
    )  # type: ignore[arg-type]
    workspace_checks = 0

    async def workspace_ready(*, require_vm_autonomous: bool = False) -> bool:
        nonlocal workspace_checks
        assert require_vm_autonomous
        workspace_checks += 1
        return True

    monkeypatch.setattr(dispatcher, "worker_is_ready", workspace_ready)
    run = await dispatcher.claim_one()
    assert run is not None and run["permission_scope"] == "vm-autonomous-v1"
    assert workspace_checks == 1
    assert dispatcher._active_run == run_id
    fairness.close()


def test_error_category_does_not_confuse_authorized_with_authentication() -> None:
    assert dispatcher_module._safe_error_category(
        "Task runtime did not match the authorized bounded profile."
    ) == "worker_failure"
    assert dispatcher_module._safe_error_category("OpenCode authentication is missing.") == "authentication"
    assert dispatcher_module._safe_error_category(
        "Task request does not match the approved model policy."
    ) == "model_policy_mismatch"


@pytest.mark.asyncio
async def test_claimed_web_run_persists_live_events_result_and_session(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(uuid.uuid4()), "execution_id": f"opencode-{run_id.hex}",
        "objective": "Create a bounded text file", "permission_scope": "workspace-v1-once", "state": "dispatching",
    }
    store = _RunStore()
    host_state = UpdateStore(tmp_path / "updates.sqlite3")

    class _Runner:
        def __init__(self, _provider: Any, **callbacks: Any) -> None:
            self.callbacks = callbacks

        async def execute_conversation(self, request: Any, execution_id: str) -> TaskRunResult:
            assert request.run_id == run_id
            assert request.profile == "workspace"
            await self.callbacks["worker_connected_callback"]()
            await self.callbacks["request_sent_callback"](execution_id)
            await self.callbacks["accepted_callback"](execution_id)
            await self.callbacks["event_callback"]({"type": "opencode_started", "guest_emitted_at_ms": 1_795_485_200_122})
            await self.callbacks["event_callback"]({"type": "assistant_delta", "text": "Done."})
            await self.callbacks["event_callback"]({
                "type": "activity", "status": "waiting_for_subprocess", "elapsed_seconds": 151,
                "last_activity_age_seconds": 140, "process_heartbeat_age_seconds": 0,
                "last_subprocess_progress_age_seconds": 135, "private_payload": "must not persist",
            })
            await self.callbacks["event_callback"]({
                "type": "tool", "tool_name": "write", "status": "completed",
                "guest_emitted_at_ms": 1_795_485_200_123, "host_received_at_ms": 1_795_485_200_124,
            })
            return TaskRunResult(execution_id, TaskStatus.SUCCEEDED, "Created file.", session_id="ses_next")

    monkeypatch.setattr(dispatcher_module, "OpenCodeTaskRunner", _Runner)
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy("workspace-v1"),
        authorization_store=host_state, owner_id=42,
    )  # type: ignore[arg-type]
    async def ready() -> bool:
        return True
    monkeypatch.setattr(dispatcher, "worker_is_ready", ready)

    await dispatcher.dispatch_claimed(run)

    assert store.finished == {"state": "completed", "result": "Created file.", "session_id": "ses_next", "error_category": None}
    assert store.run["state"] == "completed"
    tool_event = next(event for event in store.events if event[0] == "tool_call")
    activity_event = next(
        event for event in store.events
        if event[0] == "run_progress" and event[1] == "Execution status: waiting_for_subprocess."
    )
    assert activity_event[1] == "Execution status: waiting_for_subprocess."
    assert activity_event[2]["safe_metadata"] == {
        "status": "waiting_for_subprocess", "elapsed_seconds": 151,
        "last_activity_age_seconds": 140, "process_heartbeat_age_seconds": 0,
        "last_subprocess_progress_age_seconds": 135,
    }
    assert tool_event[2]["safe_metadata"] == {
        "status": "completed", "guest_emitted_at_ms": 1_795_485_200_123,
        "host_received_at_ms": 1_795_485_200_124,
    }
    assert set(host_state.web_run_timings(str(run_id))) >= {
        "worker_connection_established", "worker_request_sent", "worker_acknowledged",
        "opencode_started", "opencode_first_event", "assistant_first_output",
        "execution_completed", "final_result_persisted",
    }
    host_state.close()
    assert dispatcher._active_run is None


@pytest.mark.asyncio
async def test_uncertain_worker_outcome_does_not_claim_execution_or_result_completed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(uuid.uuid4()), "execution_id": f"opencode-{run_id.hex}",
        "objective": "A harmless bounded check", "permission_scope": "workspace-v1-once", "state": "dispatching",
    }
    store = _RunStore()
    host_state = UpdateStore(tmp_path / "updates.sqlite3")

    class _Runner:
        def __init__(self, _provider: Any, **callbacks: Any) -> None:
            self.callbacks = callbacks

        async def execute_conversation(self, _request: Any, execution_id: str) -> TaskRunResult:
            await self.callbacks["accepted_callback"](execution_id)
            return TaskRunResult(execution_id, TaskStatus.UNKNOWN, None, error="worker unavailable")

    monkeypatch.setattr(dispatcher_module, "OpenCodeTaskRunner", _Runner)
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy("workspace-v1"),
        authorization_store=host_state, owner_id=42,
    )  # type: ignore[arg-type]

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dispatcher, "worker_is_ready", ready)
    await dispatcher.dispatch_claimed(run)

    timings = host_state.web_run_timings(str(run_id))
    assert "execution_outcome_unknown" in timings
    assert "execution_completed" not in timings
    assert "run_outcome_persisted" in timings
    assert "final_result_persisted" not in timings
    assert store.finished is not None and store.finished["state"] == "uncertain"
    host_state.close()


@pytest.mark.asyncio
async def test_running_web_run_observes_durable_cancellation_and_finishes_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = uuid.uuid4()
    running = asyncio.Event()
    run = {
        "id": str(run_id), "conversation_id": str(uuid.uuid4()), "execution_id": f"opencode-{run_id.hex}",
        "objective": "Write a bounded local file", "permission_scope": "workspace-v1-once", "state": "dispatching",
    }
    store = _RunStore()
    store.run = run

    async def transition(_run_id: uuid.UUID, state: str, **_kwargs: Any) -> None:
        store.run["state"] = state
        if state == "running":
            running.set()

    async def acknowledge(_run_id: uuid.UUID, _execution_id: str) -> dict[str, Any]:
        if store.run["state"] == "dispatching":
            store.run["state"] = "running"
            running.set()
        return store.run

    store.transition_agent_run = transition
    store.acknowledge_agent_run = acknowledge

    class _Runner:
        def __init__(self, _provider: Any, **callbacks: Any) -> None:
            self.callbacks = callbacks

        async def execute_conversation(self, _request: Any, execution_id: str) -> TaskRunResult:
            await self.callbacks["accepted_callback"](execution_id)
            while not self.callbacks["cancel_requested"]():
                await asyncio.sleep(0)
            return TaskRunResult(execution_id, TaskStatus.CANCELLED, "Stopped.")

    monkeypatch.setattr(dispatcher_module, "OpenCodeTaskRunner", _Runner)
    dispatcher = WebAgentDispatcher(store, object(), _Provider(), WorkspaceAutoStartPolicy("workspace-v1"))  # type: ignore[arg-type]

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dispatcher, "worker_is_ready", ready)
    dispatch = asyncio.create_task(dispatcher.dispatch_claimed(run))
    await asyncio.wait_for(running.wait(), timeout=1)
    store.run["state"] = "cancelling"
    await asyncio.wait_for(dispatch, timeout=1)

    assert store.finished == {"state": "cancelled", "result": "Stopped.", "session_id": None, "error_category": None}
    assert dispatcher._active_run is None


@pytest.mark.asyncio
async def test_reconciliation_with_missing_host_ledger_marks_uncertain_without_worker_call() -> None:
    run_id = uuid.uuid4()
    store = _RunStore()
    run = {
        "id": str(run_id), "execution_id": f"opencode-{run_id.hex}",
        "permission_scope": "workspace-v1-once",
    }

    class _Ledger:
        def get(self, _execution_id: str) -> None:
            return None

    dispatcher = WebAgentDispatcher(store, _Ledger(), _Provider(), WorkspaceAutoStartPolicy("workspace-v1"))  # type: ignore[arg-type]
    await dispatcher.reconcile_existing(run)
    assert store.finished == {"state": "uncertain", "error_category": "host_ledger_missing"}
    assert dispatcher._active_run is None


@pytest.mark.asyncio
async def test_uncertain_run_recovers_partial_output_from_same_execution_id(tmp_path: Any) -> None:
    run_id = uuid.UUID("03cd5cc7-1479-5e75-a984-5aad59211761")
    execution_id = f"opencode-{run_id.hex}"
    conversation_id = uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(conversation_id), "execution_id": execution_id,
        "objective": "A previously approved bounded request", "permission_scope": "workspace-v1-once",
        "state": "uncertain",
    }
    first = json.dumps({"toothless_event": {"type": "assistant_delta", "text": "Started checking."}}).encode()
    second = json.dumps({"toothless_event": {"type": "assistant_delta", "text": " Found a partial result."}}).encode()
    stdout = first + b"\n" + second + b"\n"
    started = datetime.now(UTC)
    ledger = SimpleNamespace(
        get=lambda _id: SimpleNamespace(
            status=ExecutionStatus.UNKNOWN, stdout=stdout, exit_code=None,
        ),
    )
    backend = FakeWorkerBackend()
    backend.executions[execution_id] = ExecutionSnapshot(
        execution_id, ExecutionStatus.UNKNOWN, None, stdout, b"", False, False, started, started,
    )
    worker = WorkerInterface(backend)
    host_state = UpdateStore(tmp_path / "updates.sqlite3")
    store = _RunStore()
    store.run = run
    dispatcher = WebAgentDispatcher(
        store, ledger, lambda: nullcontext(worker), WorkspaceAutoStartPolicy(),
        authorization_store=host_state, owner_id=42,
    )  # type: ignore[arg-type]

    await dispatcher.reconcile_existing(run)

    assert store.reconciled == {
        "execution_id": execution_id, "state": "incomplete",
        "result": "Started checking. Found a partial result.", "session_id": None,
        "error_category": "worker_interrupted",
    }
    assert backend.submitted_requests == []
    assert dispatcher._active_run is None
    assert host_state.run_reconciliation_due(str(run_id))
    host_state.close()


@pytest.mark.asyncio
async def test_transient_worker_unavailability_defers_same_id_reconciliation(tmp_path: Any) -> None:
    run_id = uuid.uuid4()
    execution_id = f"opencode-{run_id.hex}"
    run = {
        "id": str(run_id), "conversation_id": str(uuid.uuid4()), "execution_id": execution_id,
        "objective": "A bounded request", "permission_scope": "workspace-v1-once", "state": "running",
    }
    ledger = SimpleNamespace(get=lambda _id: SimpleNamespace(status=ExecutionStatus.UNKNOWN))
    backend = FakeWorkerBackend(available=False)
    worker = WorkerInterface(backend)
    host_state = UpdateStore(tmp_path / "updates.sqlite3")
    store = _RunStore()
    store.run = run
    dispatcher = WebAgentDispatcher(
        store, ledger, lambda: nullcontext(worker), WorkspaceAutoStartPolicy(),
        authorization_store=host_state, owner_id=42,
    )  # type: ignore[arg-type]

    await dispatcher.reconcile_existing(run)
    await dispatcher.reconcile_existing(run)

    assert store.finished is None
    assert store.reconciled is None
    assert not host_state.run_reconciliation_due(str(run_id))
    assert backend.submitted_requests == []
    assert dispatcher._active_run is None
    host_state.close()


@pytest.mark.asyncio
async def test_one_shot_host_authorization_dispatches_once_without_auto_policy(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id, conversation_id, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(conversation_id), "client_request_id": str(request_id),
        "execution_id": None, "objective": "Create one local CSV", "permission_scope": "workspace-v1-once",
        "state": "awaiting_approval",
    }
    host_authorizations = UpdateStore(tmp_path / "updates.sqlite3")
    assert host_authorizations.authorize_web_run(run, 42)
    queued = {**run, "state": "queued"}

    class Store(_RunStore):
        claims = 0

        async def queued_one_shot_runs(self) -> list[dict[str, Any]]:
            return [queued]

        async def claim_authorized_agent_run(self, _run_id: uuid.UUID) -> dict[str, Any]:
            self.claims += 1
            return {**queued, "state": "dispatching", "execution_id": f"opencode-{run_id.hex}"}

        async def claim_next_agent_run(self, **_kwargs: Any) -> None:
            raise AssertionError("global auto-start must not be used")

    store = Store()
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy(),
        authorization_store=host_authorizations, owner_id=42,
    )  # type: ignore[arg-type]
    dispatcher._prepared = True

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dispatcher, "worker_is_ready", ready)
    active_run = uuid.uuid4()
    dispatcher.reserve_reconciliation(active_run)
    assert await dispatcher.claim_one() is None
    assert host_authorizations.has_web_run_authorization(queued, 42)
    dispatcher.release(active_run)
    claimed = await dispatcher.claim_one()
    assert claimed is not None and claimed["id"] == str(run_id)
    assert store.claims == 1
    assert not host_authorizations.has_web_run_authorization(queued, 42)
    assert set(host_authorizations.web_run_durations(str(run_id))) >= {
        "dispatch_queue_lookup", "dispatch_authorization_check", "dispatch_readiness_check",
        "dispatch_readiness_cache_hit", "dispatch_durable_claim",
    }
    dispatcher.release(run_id)
    assert await dispatcher.claim_one() is None
    assert store.claims == 1
    host_authorizations.close()


@pytest.mark.asyncio
async def test_one_shot_waits_for_worker_without_consuming_grant(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id, conversation_id, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(conversation_id), "client_request_id": str(request_id),
        "execution_id": None, "objective": "Write a local CSV", "permission_scope": "workspace-v1-once",
        "state": "awaiting_approval",
    }
    queued = {**run, "state": "queued"}
    host_authorizations = UpdateStore(tmp_path / "updates.sqlite3")
    assert host_authorizations.authorize_web_run(run, 42)

    class Store(_RunStore):
        claims = 0

        async def queued_one_shot_runs(self) -> list[dict[str, Any]]:
            return [queued]

        async def claim_authorized_agent_run(self, _run_id: uuid.UUID) -> dict[str, Any] | None:
            self.claims += 1
            return {**queued, "state": "dispatching", "execution_id": f"opencode-{run_id.hex}"}

    store = Store()
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy(),
        authorization_store=host_authorizations, owner_id=42,
    )  # type: ignore[arg-type]
    dispatcher._prepared = True

    async def unavailable() -> bool:
        return False

    monkeypatch.setattr(dispatcher, "worker_is_ready", unavailable)
    assert await dispatcher.claim_one() is None
    assert store.claims == 0
    assert host_authorizations.has_web_run_authorization(queued, 42)
    host_authorizations.close()


@pytest.mark.asyncio
async def test_one_shot_dispatch_round_robins_conversations_without_reordering_each_conversation(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversations = [uuid.uuid4() for _ in range(2)]
    runs = [uuid.uuid4() for _ in range(3)]
    requests = [uuid.uuid4() for _ in runs]
    candidates = [
        {
            "id": str(runs[0]), "conversation_id": str(conversations[0]),
            "client_request_id": str(requests[0]), "execution_id": None,
            "objective": "A first request", "permission_scope": "workspace-v1-once", "state": "queued",
        },
        {
            "id": str(runs[1]), "conversation_id": str(conversations[0]),
            "client_request_id": str(requests[1]), "execution_id": None,
            "objective": "A second request", "permission_scope": "workspace-v1-once", "state": "queued",
        },
        {
            "id": str(runs[2]), "conversation_id": str(conversations[1]),
            "client_request_id": str(requests[2]), "execution_id": None,
            "objective": "B first request", "permission_scope": "workspace-v1-once", "state": "queued",
        },
    ]
    host = UpdateStore(tmp_path / "updates.sqlite3")
    for candidate in candidates:
        assert host.authorize_web_run({**candidate, "state": "awaiting_approval"}, 42)

    class QueueStore(_RunStore):
        def __init__(self) -> None:
            super().__init__()
            self.pending = list(candidates)

        async def queued_one_shot_runs(self) -> list[dict[str, Any]]:
            return list(self.pending)

        async def claim_authorized_agent_run(self, run_id: uuid.UUID) -> dict[str, Any] | None:
            candidate = next((item for item in self.pending if item["id"] == str(run_id)), None)
            if candidate is None:
                return None
            self.pending.remove(candidate)
            return {**candidate, "state": "dispatching", "execution_id": f"opencode-{run_id.hex}"}

    store = QueueStore()
    dispatcher = WebAgentDispatcher(
        store, object(), _Provider(), WorkspaceAutoStartPolicy(), authorization_store=host, owner_id=42,
    )  # type: ignore[arg-type]

    async def ready() -> bool:
        return True

    monkeypatch.setattr(dispatcher, "worker_is_ready", ready)
    first = await dispatcher.claim_one()
    assert first is not None and first["id"] == str(runs[0])
    dispatcher.release(runs[0])
    second = await dispatcher.claim_one()
    assert second is not None and second["id"] == str(runs[2])
    dispatcher.release(runs[2])
    third = await dispatcher.claim_one()
    assert third is not None and third["id"] == str(runs[1])
    host.close()
