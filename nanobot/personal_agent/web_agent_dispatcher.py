"""Single trusted-controller dispatcher for explicitly configured web runs."""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Protocol

from nanobot.personal_agent.opencode_task import (
    AgentExecutionRequest,
    OpenCodeTaskRunner,
    parse_task_result,
)
from nanobot.personal_agent.supabase_store import SupabaseWebStore
from nanobot.personal_agent.task_store import TaskStatus
from nanobot.worker.execution_store import SqliteExecutionStore
from nanobot.worker.interface import (
    ExecutionStatus,
    WorkerErrorCode,
    WorkerInterface,
    WorkerOperationError,
)

LOGGER = logging.getLogger("toothless.web_agent")


@dataclass(frozen=True, slots=True)
class WorkspaceAutoStartPolicy:
    """Opt-in policy ID; constructing the default never enables execution."""

    policy_id: str | None = None

    @property
    def vm_autonomous_enabled(self) -> bool:
        return self.policy_id == "vm-autonomous-v1"


@dataclass(frozen=True, slots=True)
class AgentExecutionLimits:
    """Trusted host limits for VM-autonomous runs; per-call input cannot widen them."""

    max_duration_seconds: int = 7200
    idle_seconds: int = 300
    poll_seconds: int = 7
    stall_grace_seconds: int = 90


class OneShotAuthorizationStore(Protocol):
    def has_web_run_authorization(self, run: dict[str, Any], owner_id: int) -> bool: ...
    def consume_web_run_authorization(self, run: dict[str, Any], owner_id: int) -> bool: ...
    def choose_fair_web_run(self, candidates: list[dict[str, Any]], owner_id: int) -> dict[str, Any] | None: ...
    def record_web_run_dispatch(self, owner_id: int, conversation_id: str) -> None: ...
    def record_web_run_timing(self, run_id: str, stage: str, *, occurred_at: float | None = None) -> None: ...
    def record_web_run_duration(self, run_id: str, stage: str, duration_ms: int) -> None: ...


class WebAgentDispatcher:
    """One controller-owned queue consumer; unresolved runs are reconciled, never replayed."""

    def __init__(
        self,
        store: SupabaseWebStore,
        execution_store: SqliteExecutionStore,
        worker_provider: Callable[[], ContextManager[WorkerInterface]],
        policy: WorkspaceAutoStartPolicy = WorkspaceAutoStartPolicy(),
        authorization_store: OneShotAuthorizationStore | None = None,
        owner_id: int | None = None,
        execution_limits: AgentExecutionLimits = AgentExecutionLimits(),
    ) -> None:
        self.store = store
        self.execution_store = execution_store
        self.worker_provider = worker_provider
        self.policy = policy
        self.authorization_store = authorization_store
        self.owner_id = owner_id
        self.execution_limits = execution_limits
        self._active_run: uuid.UUID | None = None
        self._prepared = False
        self._readiness_expires_at = 0.0
        self._worker_ready_cache = False
        self._vm_autonomous_profile_cache = False
        self.last_readiness_confirmed_at: float | None = None

    async def prepare(self) -> None:
        """Connect and validate schemas once before queue admission."""
        if not self.policy.vm_autonomous_enabled and self.authorization_store is None:
            return
        if self._prepared:
            return
        await self.store.connect()
        await self.store.verify_schema()
        await self.store.verify_agent_execution_schema()
        self._prepared = True

    async def claim_one(self) -> dict[str, Any] | None:
        """Claim one globally approved run, or one exact durable host grant."""
        if self._active_run is not None:
            return None
        run: dict[str, Any] | None = None
        if self.policy.vm_autonomous_enabled:
            if (self.authorization_store is None or self.owner_id is None
                    or not await self.worker_is_ready(require_vm_autonomous=True)):
                return None
            candidates = await self.store.queued_agent_runs(permission_scope="vm-autonomous-v1")
            candidate = self.authorization_store.choose_fair_web_run(candidates, self.owner_id)
            if candidate is not None:
                run = await self.store.claim_fair_agent_run(
                    uuid.UUID(str(candidate["id"])), permission_scope="vm-autonomous-v1",
                )
                if run is not None:
                    self.authorization_store.record_web_run_dispatch(self.owner_id, str(run["conversation_id"]))
        if run is None and self.authorization_store is not None and self.owner_id is not None:
            queue_lookup_started = time.perf_counter()
            candidates = await self.store.queued_one_shot_runs()
            queue_lookup_ms = int((time.perf_counter() - queue_lookup_started) * 1000)
            authorization_started = time.perf_counter()
            authorized_candidates = [
                item for item in candidates
                if self.authorization_store.has_web_run_authorization(item, self.owner_id)
            ]
            authorization_ms = int((time.perf_counter() - authorization_started) * 1000)
            authorized = self.authorization_store.choose_fair_web_run(authorized_candidates, self.owner_id)
            if authorized is None:
                return None
            run_id = str(authorized["id"])
            self._record_dispatch_duration(run_id, "dispatch_queue_lookup", queue_lookup_ms)
            self._record_dispatch_duration(run_id, "dispatch_authorization_check", authorization_ms)
            readiness_cache_hit = asyncio.get_running_loop().time() < self._readiness_expires_at
            readiness_started = time.perf_counter()
            ready = await self.worker_is_ready()
            self._record_dispatch_duration(
                run_id, "dispatch_readiness_check", int((time.perf_counter() - readiness_started) * 1000),
            )
            self._record_dispatch_duration(run_id, "dispatch_readiness_cache_hit", int(readiness_cache_hit))
            if not ready:
                return None
            claim_started = time.perf_counter()
            claimed = await self.store.claim_authorized_agent_run(uuid.UUID(str(authorized["id"])))
            self._record_dispatch_duration(
                run_id, "dispatch_durable_claim", int((time.perf_counter() - claim_started) * 1000),
            )
            if claimed is None:
                return None
            if not self.authorization_store.consume_web_run_authorization(claimed, self.owner_id):
                await self.store.finish_agent_run(
                    uuid.UUID(str(claimed["id"])), "failed", error_category="one_shot_authorization_mismatch",
                )
                return None
            try:
                self.authorization_store.record_web_run_dispatch(
                    self.owner_id, str(claimed["conversation_id"]),
                )
            except Exception as exc:
                # Fairness is advisory; a durable grant and a successful claim remain authoritative.
                LOGGER.warning("Could not persist web queue fairness cursor (error_type=%s)", type(exc).__name__)
            run = claimed
        if run is not None:
            self._active_run = uuid.UUID(str(run["id"]))
        return run

    def _record_dispatch_duration(self, run_id: str, stage: str, duration_ms: int) -> None:
        recorder = getattr(self.authorization_store, "record_web_run_duration", None)
        if callable(recorder):
            recorder(run_id, stage, max(0, duration_ms))

    async def has_eligible_queued_run(self) -> bool:
        """Check durable queue and grants before requesting protected VM startup."""
        if self._active_run is not None:
            return False
        if self.policy.vm_autonomous_enabled and await self.store.queued_agent_runs(
            permission_scope="vm-autonomous-v1", limit=1,
        ):
            return True
        if self.authorization_store is None or self.owner_id is None:
            return False
        candidates = await self.store.queued_one_shot_runs(limit=20)
        return any(
            self.authorization_store.has_web_run_authorization(item, self.owner_id)
            for item in candidates
        )

    def invalidate_readiness(self) -> None:
        """Force the next claim to observe a supervisor-reported readiness transition."""
        self._readiness_expires_at = 0.0

    def release(self, run_id: uuid.UUID) -> None:
        if self._active_run == run_id:
            self._active_run = None

    def reserve_reconciliation(self, run_id: uuid.UUID) -> None:
        if self._active_run is not None and self._active_run != run_id:
            raise RuntimeError("another web run already owns the dispatcher slot")
        self._active_run = run_id

    async def reset_connection(self) -> None:
        await self.store.close()
        self._prepared = False

    def reconciliation_due(self, run_id: uuid.UUID, *, state: str | None = None) -> bool:
        checker = getattr(self.authorization_store, "run_reconciliation_due", None)
        if not callable(checker):
            return True
        try:
            if checker(str(run_id)):
                return True
            exhausted = getattr(self.authorization_store, "run_reconciliation_exhausted", None)
            return bool(state != "uncertain" and callable(exhausted) and exhausted(str(run_id)))
        except (OSError, RuntimeError, ValueError):
            return False

    async def reconcile_existing(self, run: dict[str, Any]) -> None:
        """Reconcile one existing execution ID; this path never submits worker commands."""
        if run.get("permission_scope") not in {"workspace-v1-once", "vm-autonomous-v1"}:
            LOGGER.error("Leaving run untouched because its permission scope is retired (run_id=%s)", run.get("id"))
            return
        run_id = uuid.UUID(str(run["id"]))
        self._active_run = run_id
        try:
            begin = getattr(self.authorization_store, "begin_run_reconciliation", None)
            attempt = begin(str(run_id)) if callable(begin) else 1
            if attempt is None:
                exhausted = getattr(self.authorization_store, "run_reconciliation_exhausted", None)
                if callable(exhausted) and exhausted(str(run_id)) and run.get("state") != "uncertain":
                    await self.store.finish_agent_run(
                        run_id, "uncertain", error_category="reconciliation_exhausted",
                    )
                return
            execution_id = run.get("execution_id")
            if not isinstance(execution_id, str) or not re.fullmatch(r"opencode-[0-9a-f]{32}", execution_id):
                await self.store.finish_agent_run(run_id, "uncertain", error_category="execution_identity_missing")
                self._clear_reconciliation(run_id)
                return
            record = self.execution_store.get(execution_id)
            if record is None:
                await self.store.finish_agent_run(run_id, "uncertain", error_category="host_ledger_missing")
                self._clear_reconciliation(run_id)
                return
            if record.status in {ExecutionStatus.SUCCEEDED, ExecutionStatus.FAILED, ExecutionStatus.CANCELLED, ExecutionStatus.TIMED_OUT}:
                await self._finish_from_record(
                    run_id, execution_id, record.stdout, record.status, record.exit_code,
                    reconcile_uncertain=run.get("state") == "uncertain",
                )
                self._clear_reconciliation(run_id)
                return
            objective = run.get("objective")
            if not isinstance(objective, str):
                await self.store.finish_agent_run(run_id, "uncertain", error_category="objective_missing")
                self._clear_reconciliation(run_id)
                return
            vm_autonomous = run.get("permission_scope") == "vm-autonomous-v1"
            request = AgentExecutionRequest(
                conversation_id=uuid.UUID(str(run["conversation_id"])), run_id=run_id,
                workspace_reference="opencode-task-workspace", objective=objective,
                session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
                profile="vm-autonomous" if vm_autonomous else "workspace",
                timeout_seconds=self.execution_limits.max_duration_seconds if vm_autonomous else 120,
                max_steps=1000 if vm_autonomous else 12,
                idle_timeout_seconds=self.execution_limits.idle_seconds if vm_autonomous else 300,
                stall_grace_seconds=self.execution_limits.stall_grace_seconds if vm_autonomous else 90,
                poll_seconds=self.execution_limits.poll_seconds if vm_autonomous else 1,
                cancellation_id=uuid.uuid5(run_id, "cancellation"),
            )
            await self._poll_existing(
                run_id, execution_id, request, reconcile_uncertain=run.get("state") == "uncertain",
            )
            current = await self.store.get_agent_run(run_id)
            if current is not None and current.get("state") in {"completed", "incomplete", "failed", "cancelled"}:
                self._clear_reconciliation(run_id)
        except Exception as exc:
            LOGGER.warning("Web run reconciliation deferred (error_type=%s)", type(exc).__name__)
            self._defer_reconciliation(run_id, _reconciliation_error_category(exc))
            if self._reconciliation_exhausted(run_id) and run.get("state") != "uncertain":
                try:
                    await self.store.finish_agent_run(
                        run_id, "uncertain", error_category="reconciliation_exhausted",
                    )
                except Exception as persist_exc:
                    LOGGER.warning("Web run uncertainty state could not be saved (error_type=%s)", type(persist_exc).__name__)
        finally:
            self._active_run = None

    async def dispatch_claimed(self, run: dict[str, Any]) -> None:
        run_id = uuid.UUID(str(run["id"]))
        try:
            await self._execute_claimed(run)
        finally:
            self.release(run_id)

    def _record_timing(self, run_id: uuid.UUID, stage: str, *, occurred_at: float | None = None) -> None:
        recorder = getattr(self.authorization_store, "record_web_run_timing", None)
        if callable(recorder):
            try:
                recorder(str(run_id), stage, occurred_at=occurred_at)
            except (OSError, ValueError, RuntimeError):
                LOGGER.info("Web run timing marker unavailable (stage=%s)", stage)

    def _record_duration(self, run_id: uuid.UUID, stage: str, duration_ms: int) -> None:
        recorder = getattr(self.authorization_store, "record_web_run_duration", None)
        if callable(recorder):
            try:
                recorder(str(run_id), stage, duration_ms)
            except (OSError, ValueError, RuntimeError):
                LOGGER.info("Web run duration unavailable (stage=%s)", stage)

    async def _poll_existing(
        self, run_id: uuid.UUID, execution_id: str, request: AgentExecutionRequest,
        *, reconcile_uncertain: bool = False,
    ) -> None:
        cancel_requested = asyncio.Event()
        monitor = asyncio.create_task(self._watch_cancellation(run_id, cancel_requested))
        try:
            with self.worker_provider() as worker:
                snapshot = await worker.reconcile(execution_id)
                started = asyncio.get_running_loop().time()
                deadline = started + request.timeout_seconds + 15
                while snapshot.status is ExecutionStatus.RUNNING and asyncio.get_running_loop().time() < deadline:
                    if cancel_requested.is_set():
                        snapshot = await worker.terminate(execution_id)
                        if snapshot.status is ExecutionStatus.RUNNING:
                            await self.store.finish_agent_run(run_id, "uncertain", error_category="cancellation_unconfirmed")
                            return
                        break
                    await asyncio.sleep(request.poll_seconds)
                    snapshot = await worker.poll(execution_id)
                if snapshot.status is ExecutionStatus.RUNNING:
                    snapshot = await worker.terminate(execution_id)
                    if snapshot.status is ExecutionStatus.RUNNING:
                        await self.store.finish_agent_run(run_id, "uncertain", error_category="execution_still_running")
                        return
            await self._finish_from_record(
                run_id, execution_id, snapshot.stdout, snapshot.status, snapshot.exit_code,
                reconcile_uncertain=reconcile_uncertain,
            )
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    async def _finish_from_record(
        self, run_id: uuid.UUID, execution_id: str, stdout: bytes,
        execution_status: ExecutionStatus, exit_code: int | None, *, reconcile_uncertain: bool = False,
    ) -> None:
        result = parse_task_result(execution_id, stdout, execution_status, exit_code)
        state = {
            TaskStatus.SUCCEEDED: "completed", TaskStatus.INCOMPLETE: "incomplete",
            TaskStatus.FAILED: "failed", TaskStatus.CANCELLED: "cancelled", TaskStatus.UNKNOWN: "uncertain",
        }.get(result.status, "uncertain")
        error_category = _safe_error_category(result.error)
        if reconcile_uncertain:
            reconcile = getattr(self.store, "reconcile_uncertain_agent_run", None)
            if not callable(reconcile):
                raise RuntimeError("store does not support safe uncertain-run reconciliation")
            await reconcile(
                run_id, execution_id, state, result=result.result, session_id=result.session_id,
                error_category=error_category,
            )
        else:
            await self.store.finish_agent_run(
                run_id, state, result=result.result, session_id=result.session_id,
                error_category=error_category,
            )

    def _clear_reconciliation(self, run_id: uuid.UUID) -> None:
        clear = getattr(self.authorization_store, "clear_run_reconciliation", None)
        if callable(clear):
            clear(str(run_id))

    def _defer_reconciliation(self, run_id: uuid.UUID, category: str) -> None:
        defer = getattr(self.authorization_store, "defer_run_reconciliation", None)
        if callable(defer):
            try:
                defer(str(run_id), category)
            except (LookupError, OSError, RuntimeError, ValueError):
                LOGGER.warning("Could not persist bounded reconciliation backoff")

    def _reconciliation_exhausted(self, run_id: uuid.UUID) -> bool:
        exhausted = getattr(self.authorization_store, "run_reconciliation_exhausted", None)
        if not callable(exhausted):
            return False
        try:
            return bool(exhausted(str(run_id)))
        except (OSError, RuntimeError, ValueError):
            return False

    async def worker_is_ready(self, *, require_vm_autonomous: bool = False) -> bool:
        now = asyncio.get_running_loop().time()
        if now < self._readiness_expires_at:
            self.last_readiness_confirmed_at = time.time() if self._worker_ready_cache else None
            return self._worker_ready_cache and (not require_vm_autonomous or self._vm_autonomous_profile_cache)
        readiness = await asyncio.to_thread(_worker_readiness)
        self._worker_ready_cache = bool(readiness.get("worker_ready"))
        self._vm_autonomous_profile_cache = readiness.get("vm_autonomous_profile") == "ready"
        self._readiness_expires_at = asyncio.get_running_loop().time() + 5
        self.last_readiness_confirmed_at = time.time() if self._worker_ready_cache else None
        return self._worker_ready_cache

    async def _execute_claimed(self, run: dict[str, Any]) -> None:
        run_id = uuid.UUID(str(run["id"]))
        execution_id = str(run.get("execution_id") or "")
        expected_execution_id = f"opencode-{run_id.hex}"
        if execution_id != expected_execution_id or run.get("permission_scope") not in {"workspace-v1-once", "vm-autonomous-v1"}:
            await self.store.finish_agent_run(run_id, "failed", error_category="scope_mismatch")
            return
        objective = run.get("objective")
        if not isinstance(objective, str):
            await self.store.finish_agent_run(run_id, "failed", error_category="invalid_objective")
            return
        conversation_id = uuid.UUID(str(run["conversation_id"]))
        cancellation_id = uuid.uuid5(run_id, "cancellation")
        vm_autonomous = run.get("permission_scope") == "vm-autonomous-v1"
        request = AgentExecutionRequest(
            conversation_id=conversation_id,
            run_id=run_id,
            workspace_reference="opencode-task-workspace",
            objective=objective,
            session_id=run.get("session_id") if isinstance(run.get("session_id"), str) else None,
            profile="vm-autonomous" if vm_autonomous else "workspace",
            timeout_seconds=self.execution_limits.max_duration_seconds if vm_autonomous else 120,
            max_steps=1000 if vm_autonomous else 12,
            idle_timeout_seconds=self.execution_limits.idle_seconds if vm_autonomous else 300,
            stall_grace_seconds=self.execution_limits.stall_grace_seconds if vm_autonomous else 90,
            poll_seconds=self.execution_limits.poll_seconds if vm_autonomous else 1,
            cancellation_id=cancellation_id,
        )
        cancel_requested = asyncio.Event()
        monitor = asyncio.create_task(self._watch_cancellation(run_id, cancel_requested))
        first_event_recorded = False
        first_assistant_recorded = False

        async def accepted(_execution_id: str) -> None:
            self._record_timing(run_id, "worker_acknowledged")
            projection_started = asyncio.get_running_loop().time()
            current = await self.store.acknowledge_agent_run(run_id, execution_id)
            projection_ms = int((asyncio.get_running_loop().time() - projection_started) * 1000)
            self._record_duration(run_id, "running_state_projection", projection_ms)
            if current["state"] == "running":
                self._record_timing(run_id, "running_state_published")
            elif current["state"] == "cancelling":
                cancel_requested.set()

        async def worker_connected() -> None:
            self._record_timing(run_id, "worker_connection_established")

        async def request_sent(_execution_id: str) -> None:
            self._record_timing(run_id, "worker_request_sent")

        async def persist_event(event: dict[str, object]) -> None:
            nonlocal first_event_recorded, first_assistant_recorded
            kind = event.get("type")
            if kind == "opencode_started":
                self._record_timing(run_id, "opencode_started")
            if not first_event_recorded and kind in {"assistant_delta", "tool", "progress", "activity", "error"}:
                self._record_timing(run_id, "opencode_first_event")
                first_event_recorded = True
            if kind == "assistant_delta" and not first_assistant_recorded:
                self._record_timing(run_id, "assistant_first_output")
                first_assistant_recorded = True
            event_type = "assistant_text" if kind == "assistant_delta" else "tool_call" if kind == "tool" else "tool_error" if kind == "error" else "run_progress"
            activity_status = event.get("status")
            summary = (
                event.get("text") if kind == "assistant_delta"
                else "OpenCode reported a tool event." if kind == "tool"
                else "OpenCode process started in the protected worker." if kind == "opencode_started"
                else f"Execution status: {activity_status}." if kind == "activity" and isinstance(activity_status, str)
                else "OpenCode reported progress."
            )
            if kind == "error":
                summary = "OpenCode reported a sanitized tool failure."
            metadata: dict[str, Any] = {}
            for source, target in (
                ("status", "status"), ("error_category", "error_category"), ("session_id", "session_id"),
                ("guest_emitted_at_ms", "guest_emitted_at_ms"),
                ("host_received_at_ms", "host_received_at_ms"),
                ("monitoring", "monitoring"),
                ("elapsed_seconds", "elapsed_seconds"),
                ("last_activity_age_seconds", "last_activity_age_seconds"),
                ("process_heartbeat_age_seconds", "process_heartbeat_age_seconds"),
                ("last_tool_activity_age_seconds", "last_tool_activity_age_seconds"),
                ("active_tool_age_seconds", "active_tool_age_seconds"),
                ("last_subprocess_progress_age_seconds", "last_subprocess_progress_age_seconds"),
                ("retry_attempt", "retry_attempt"),
            ):
                value = event.get(source)
                if isinstance(value, str) or (
                    source.endswith("_at_ms") and isinstance(value, int) and not isinstance(value, bool)
                ) or (source.endswith("_seconds") or source == "retry_attempt") and type(value) is int:
                    metadata[target] = value
            tool_name = event.get("tool_name")
            await self.store.append_next_agent_event(
                run_id, event_type, summary if isinstance(summary, str) else "OpenCode event.",
                tool_name=tool_name if isinstance(tool_name, str) else None,
                safe_metadata=metadata,
            )

        try:
            profile_ready = (
                await self.worker_is_ready(require_vm_autonomous=True)
                if vm_autonomous else await self.worker_is_ready()
            )
            if not profile_ready:
                await self.store.finish_agent_run(run_id, "failed", error_category="worker_not_ready")
                return
            runner = OpenCodeTaskRunner(
                self.worker_provider,
                cancel_requested=cancel_requested.is_set,
                event_callback=persist_event,
                accepted_callback=accepted,
                worker_connected_callback=worker_connected,
                request_sent_callback=request_sent,
            )
            result = await runner.execute_conversation(request, execution_id)
            state = {
                TaskStatus.SUCCEEDED: "completed",
                TaskStatus.INCOMPLETE: "incomplete",
                TaskStatus.FAILED: "failed",
                TaskStatus.CANCELLED: "cancelled",
                TaskStatus.UNKNOWN: "uncertain",
            }.get(result.status, "uncertain")
            self._record_timing(
                run_id, "execution_outcome_unknown" if state == "uncertain" else "execution_completed",
            )
            persisted = await self.store.finish_agent_run(
                run_id, state, result=result.result, session_id=result.session_id,
                error_category=_safe_error_category(result.error),
            )
            self._record_timing(run_id, "run_outcome_persisted")
            if result.result and not (isinstance(persisted, dict) and persisted.get("duplicate") is True):
                self._record_timing(run_id, "final_result_persisted")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            record = self.execution_store.get(execution_id)
            if record is None:
                # No host intent is evidence no dispatch was recorded, but do not auto-requeue.
                category = "dispatch_interrupted"
            else:
                category = "execution_reconciliation_required"
            LOGGER.warning("Web run requires reconciliation (error_type=%s)", type(exc).__name__)
            try:
                await self.store.finish_agent_run(run_id, "uncertain", error_category=category)
            except Exception as persistence_exc:
                LOGGER.warning("Web run projection could not be finalized (error_type=%s)", type(persistence_exc).__name__)
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    async def _watch_cancellation(self, run_id: uuid.UUID, requested: asyncio.Event) -> None:
        while not requested.is_set():
            try:
                run = await self.store.get_agent_run(run_id)
                if run is None or run["state"] in {"cancelled", "completed", "incomplete", "failed", "uncertain"}:
                    return
                if run["state"] == "cancelling":
                    requested.set()
                    return
            except Exception:
                pass
            await asyncio.sleep(0.5)

def _worker_readiness() -> dict[str, Any]:
    from nanobot.personal_agent.worker_readiness import worker_readiness

    return worker_readiness()


def _safe_error_category(error: str | None) -> str | None:
    if not error:
        return None
    lowered = error.lower()
    if re.search(r"\b(?:authentication|unauthorized|invalid api key)\b|\bauth(?:[-_ ]required| failed| failure)\b", lowered):
        return "authentication"
    if "timeout" in lowered:
        return "timeout"
    if "stalled" in lowered:
        return "stalled"
    if "network" in lowered or "dns" in lowered:
        return "network"
    if "model policy" in lowered or "profile policy" in lowered:
        return "model_policy_mismatch"
    if "cancel" in lowered:
        return "cancellation"
    if "interrupted" in lowered or "stopped before" in lowered:
        return "worker_interrupted"
    if "incomplete" in lowered:
        return "objective_incomplete"
    return "worker_failure"


def _reconciliation_error_category(error: Exception) -> str:
    if isinstance(error, WorkerOperationError):
        if error.code in {WorkerErrorCode.WORKER_UNAVAILABLE, WorkerErrorCode.EXECUTION_UNKNOWN}:
            return error.code.value
        if error.code is WorkerErrorCode.EXECUTION_NOT_FOUND:
            return "guest_history_unavailable"
        return "worker_reconciliation_error"
    return "reconciliation_unavailable"
