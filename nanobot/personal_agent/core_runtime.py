"""Channel-independent durable web-run and title dispatcher service."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import stat
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from nanobot.personal_agent.conversation_title import (
    fallback_conversation_title,
    generate_conversation_title,
)
from nanobot.personal_agent.execution_wakeup import dispatcher_socket_path
from nanobot.personal_agent.runtime_lock import acquire_dispatcher_lock
from nanobot.personal_agent.supabase_store import SupabaseWebStore, owner_uuid
from nanobot.personal_agent.web_agent_dispatcher import (
    AgentExecutionLimits,
    WebAgentDispatcher,
    WorkspaceAutoStartPolicy,
)
from nanobot.personal_agent.web_console_config import WebConsoleConfig
from nanobot.personal_agent.web_host_state import WebHostStateStore
from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig
from nanobot.personal_agent.worker_connection import remote_worker
from nanobot.personal_agent.worker_supervisor import read_status as worker_supervisor_status
from nanobot.personal_agent.worker_supervisor import request_worker_start
from nanobot.worker.execution_store import SqliteExecutionStore
from nanobot.worker.interface import WorkerInterface

LOGGER = logging.getLogger("toothless.core")


class CoreRuntime:
    """Own one dispatcher, title queue, and narrowly scoped wake socket."""

    def __init__(
        self,
        dispatcher: WebAgentDispatcher,
        host_state: WebHostStateStore,
        *,
        owner_id: int,
        worker_provider: Callable[[], AbstractContextManager[WorkerInterface]],
        execution_policy_provider: Callable[[], str | None] | None = None,
        loop_interval: float = 1.0,
    ) -> None:
        self.dispatcher = dispatcher
        self.host_state = host_state
        self.owner_id = owner_id
        self.worker_provider = worker_provider
        self.execution_policy_provider = execution_policy_provider
        self.loop_interval = loop_interval
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._active: asyncio.Task[None] | None = None
        self._server: asyncio.AbstractServer | None = None
        self._socket_path: Path | None = None
        self._socket_identity: tuple[int, int] | None = None
        self._prepared = False
        self._retry_after = 0.0
        self._started_at = time.time()
        self._last_heartbeat_at = 0.0
        self._wake_received_at: dict[uuid.UUID, float] = {}

    @classmethod
    def from_environment(cls) -> CoreRuntime:
        config = WebRuntimeConfig.load()
        web_config = WebConsoleConfig()
        dsn = web_config.get_dsn()
        if not dsn:
            raise RuntimeError("web database configuration is unavailable")
        store = SupabaseWebStore(
            dsn, owner_uuid(config.owner_id), ssl_context=web_config.create_ssl_context(),
        )
        host_state = WebHostStateStore.open(config.host_state_db)
        execution_store = SqliteExecutionStore(config.execution_db)
        dispatcher = WebAgentDispatcher(
            store, execution_store,
            lambda: remote_worker(config.execution_db),
            WorkspaceAutoStartPolicy(),
            authorization_store=host_state, owner_id=config.owner_id,
            execution_limits=AgentExecutionLimits(
                max_duration_seconds=config.vm_autonomous_max_seconds,
                idle_seconds=config.vm_autonomous_idle_seconds,
                poll_seconds=config.vm_autonomous_poll_seconds,
                stall_grace_seconds=config.vm_autonomous_stall_grace_seconds,
            ),
        )
        return cls(
            dispatcher, host_state, owner_id=config.owner_id,
            worker_provider=lambda: remote_worker(config.execution_db),
            execution_policy_provider=lambda: _restricted_execution_policy(web_config),
        )

    async def run(self) -> None:
        await self._start_wakeup_server()
        self.host_state.record_system_event(
            f"core:start:{os.getpid()}:{int(self._started_at)}", "core", "service_start",
            "Core service started", occurred_at=self._started_at,
        )
        self._wake.set()
        try:
            while not self._stop.is_set():
                self._record_heartbeat()
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOGGER.warning("Core dispatch tick deferred (error_type=%s)", type(exc).__name__)
                    self._retry_after = asyncio.get_running_loop().time() + 5
                    try:
                        await self.dispatcher.reset_connection()
                    except Exception as reset_exc:
                        LOGGER.warning("Core database reconnect deferred (error_type=%s)", type(reset_exc).__name__)
                    self._prepared = False
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self.loop_interval)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
        finally:
            await self.close()

    async def tick(self) -> None:
        """Run one non-overlapping reconciliation/dispatch/title scheduling pass."""
        tick_started = asyncio.get_running_loop().time()
        if asyncio.get_running_loop().time() < self._retry_after:
            return
        if self._active is not None and not self._active.done():
            return
        self._active = None
        self._refresh_execution_policy()
        if not self._prepared:
            await self.dispatcher.prepare()
            self._prepared = True
            self.host_state.record_system_event(
                f"core:database-connected:{os.getpid()}:{int(self._started_at)}", "core", "database_connected",
                "Core database connected",
            )
        unresolved = await self.dispatcher.store.unresolved_agent_runs()
        if unresolved:
            run = unresolved[0]
            run_id = uuid.UUID(str(run["id"]))
            if not self.dispatcher.reconciliation_due(run_id, state=str(run.get("state"))):
                return
            self.dispatcher.reserve_reconciliation(run_id)
            self._set_active(asyncio.create_task(
                self.dispatcher.reconcile_existing(run), name=f"toothless-core-reconcile-{run_id}",
            ))
            return
        run = await self.dispatcher.claim_one()
        if run is None and await self.dispatcher.has_eligible_queued_run():
            if worker_supervisor_status().get("state") == "ready":
                self.dispatcher.invalidate_readiness()
            if not await self.dispatcher.worker_is_ready():
                try:
                    await request_worker_start("authorized_queue")
                except (OSError, asyncio.TimeoutError, ValueError):
                    LOGGER.info("Protected worker start request unavailable; approved run remains queued")
                return
            run = await self.dispatcher.claim_one()
        if run is not None:
            run_id = uuid.UUID(str(run["id"]))
            self.host_state.record_web_run_timing(
                str(run_id), "worker_ready", occurred_at=self.dispatcher.last_readiness_confirmed_at,
            )
            wake_received_at = self._wake_received_at.pop(run_id, None)
            if wake_received_at is not None:
                self.host_state.record_web_run_timing(
                    str(run_id), "dispatcher_wake_received", occurred_at=wake_received_at,
                )
                self.host_state.record_web_run_duration(
                    str(run_id), "dispatcher_wake_to_claim",
                    max(0, int((time.time() - wake_received_at) * 1000)),
                )
            self.host_state.record_web_run_duration(
                str(run_id), "core_dispatch_tick_to_claim",
                int((asyncio.get_running_loop().time() - tick_started) * 1000),
            )
            self.host_state.record_web_run_timing(str(run_id), "run_claimed")
            self._set_active(asyncio.create_task(
                self.dispatcher.dispatch_claimed(run), name=f"toothless-core-run-{run_id.hex}",
            ))
        elif await self.dispatcher.worker_is_ready():
            title_job = self.host_state.claim_next_title_job()
            if title_job is not None:
                conversation_id = uuid.UUID(title_job["conversation_id"])
                self._set_active(asyncio.create_task(
                    self._execute_title(title_job), name=f"toothless-core-title-{conversation_id.hex}",
                ))

    def _refresh_execution_policy(self) -> None:
        """Apply only restricted autonomy; invalid or broader policy fails closed."""
        if self.execution_policy_provider is None:
            return
        try:
            policy_id = self.execution_policy_provider()
            if policy_id not in {None, "vm-autonomous-v1"}:
                raise ValueError("core automatic execution only accepts vm-autonomous-v1")
            policy = WorkspaceAutoStartPolicy(policy_id)
        except (OSError, ValueError, RuntimeError) as exc:
            LOGGER.warning("Web execution policy unavailable (error_type=%s)", type(exc).__name__)
            policy = WorkspaceAutoStartPolicy()
        self.dispatcher.policy = policy

    def _set_active(self, task: asyncio.Task[None]) -> None:
        self._active = task
        task.add_done_callback(lambda _task: self._wake.set())

    def _record_heartbeat(self) -> None:
        now = time.time()
        if now - self._last_heartbeat_at < 5:
            return
        self.host_state.record_service_heartbeat(
            "core", os.getpid(), now=now, metadata={"profile": "web-one-shot"},
        )
        self._last_heartbeat_at = now

    async def _execute_title(self, title_job: dict[str, str]) -> None:
        conversation_id = title_job["conversation_id"]
        started_at = time.time()
        succeeded = False
        generated = None
        try:
            store = self.dispatcher.store
            current = await store.get_conversation(uuid.UUID(conversation_id))
            if current is None:
                succeeded = True
                return
            generated = await generate_conversation_title(
                title_job["first_message"], title_job["model"], self.worker_provider,
                execution_id=f"opencode-title-{uuid.UUID(conversation_id).hex}",
            )
            if generated is None or generated.title is None:
                return
            from datetime import datetime

            await store.update_generated_conversation_title(
                uuid.UUID(conversation_id), generated.title,
                expected_title=fallback_conversation_title(title_job["first_message"]),
                expected_updated_at=datetime.fromisoformat(str(current["updated_at"])),
            )
            succeeded = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("OpenCode title generation failed (error_type=%s)", type(exc).__name__)
        finally:
            self.host_state.finish_title_attempt(
                conversation_id, succeeded=succeeded,
                input_tokens=generated.input_tokens if generated else None,
                output_tokens=generated.output_tokens if generated else None,
                reasoning_tokens=generated.reasoning_tokens if generated else None,
                opencode_step_count=generated.opencode_step_count if generated else None,
                provider_response_count=generated.provider_response_count if generated else None,
                finish_reason=generated.finish_reason if generated else None,
                usage_status=generated.usage_status if generated else "not_captured",
                latency_ms=generated.latency_ms if generated else None,
            )
            self.host_state.record_system_event(
                f"title:{conversation_id}:{int(time.time() * 1000)}", "core", "title_attempt",
                "Conversation title completed" if succeeded else "Conversation title failed",
                metadata={
                    "model": title_job["model"], "state": "completed" if succeeded else "failed",
                    "latency_ms": generated.latency_ms if generated else int((time.time() - started_at) * 1000),
                    "input_tokens": generated.input_tokens if generated else 0,
                    "output_tokens": generated.output_tokens if generated else 0,
                    "reasoning_tokens": generated.reasoning_tokens if generated else 0,
                    "opencode_step_count": generated.opencode_step_count if generated else 0,
                    "provider_response_count": generated.provider_response_count if generated else 0,
                },
            )

    async def _start_wakeup_server(self) -> None:
        path = dispatcher_socket_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = path.parent.lstat()
        if (stat.S_ISLNK(parent.st_mode) or parent.st_uid != os.getuid()
                or stat.S_IMODE(parent.st_mode) != 0o700):
            raise PermissionError("dispatcher wake directory must be owner-only")
        if path.exists() or path.is_symlink():
            info = path.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise PermissionError("refusing to replace an untrusted dispatcher wake path")
            path.unlink()
        self._server = await asyncio.start_unix_server(self._handle_wakeup, path=str(path))
        os.chmod(path, 0o600)
        info = path.lstat()
        self._socket_path = path
        self._socket_identity = info.st_dev, info.st_ino

    async def _handle_wakeup(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        accepted = False
        try:
            request = await asyncio.wait_for(reader.readline(), timeout=0.5)
            payload = json.loads(request) if len(request) <= 256 else None
            accepted = isinstance(payload, dict) and payload.get("action") == "wake" and set(payload) <= {
                "action", "run_id",
            }
            if accepted:
                raw_run_id = payload.get("run_id")
                if raw_run_id is not None:
                    try:
                        parsed_run_id = uuid.UUID(raw_run_id) if isinstance(raw_run_id, str) else None
                    except ValueError:
                        parsed_run_id = None
                    if parsed_run_id is None or str(parsed_run_id) != raw_run_id:
                        accepted = False
                    else:
                        if len(self._wake_received_at) >= 128:
                            self._wake_received_at.pop(next(iter(self._wake_received_at)))
                        self._wake_received_at[parsed_run_id] = time.time()
            if accepted:
                self._wake.set()
        except (OSError, asyncio.TimeoutError, ValueError, json.JSONDecodeError):
            pass
        writer.write(b'{"accepted":true}\n' if accepted else b'{"accepted":false}\n')
        try:
            await writer.drain()
        except OSError:
            pass
        writer.close()
        await writer.wait_closed()

    async def close(self) -> None:
        self._stop.set()
        self.host_state.record_system_event(
            f"core:stop:{os.getpid()}:{int(time.time())}", "core", "service_stop", "Core service stopped",
        )
        if self._active is not None and not self._active.done():
            self._active.cancel()
            await asyncio.gather(self._active, return_exceptions=True)
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        path, identity = self._socket_path, self._socket_identity
        try:
            info = path.lstat() if path is not None else None
            if info is not None and stat.S_ISSOCK(info.st_mode) and identity == (info.st_dev, info.st_ino):
                path.unlink()
        except FileNotFoundError:
            pass
        try:
            await asyncio.wait_for(self.dispatcher.store.close(), timeout=5)
        except asyncio.TimeoutError:
            LOGGER.warning("Core database pool did not close before the shutdown bound")
        self.host_state.close()


async def _run() -> None:
    runtime = CoreRuntime.from_environment()
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    if task is None:
        raise RuntimeError("core runtime has no owning task")
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await runtime.run()
    except asyncio.CancelledError:
        LOGGER.info("Core runtime received SIGTERM and is reconcilable on restart")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def _restricted_execution_policy(config: WebConsoleConfig) -> str | None:
    """Core accepts only the explicit VM-native standing policy."""
    policy_id = config.get_execution_policy()
    if policy_id not in {None, "vm-autonomous-v1"}:
        raise ValueError("core automatic execution only accepts vm-autonomous-v1")
    return policy_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the channel-independent Toothless core dispatcher")
    parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    lock_fd = acquire_dispatcher_lock()
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        LOGGER.info("Core runtime stopped")
    except Exception as exc:
        LOGGER.error("Core runtime stopped (error_type=%s)", type(exc).__name__)
        raise SystemExit(1) from None
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    main()
