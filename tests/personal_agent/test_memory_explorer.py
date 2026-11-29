from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from nanobot.personal_agent.memory_explorer import (
    _APP_CSRF_KEY,
    _SESSION_KEY,
    _WEB_PERSISTENT_SESSION,
    _WEB_RUNTIME_KEY,
    _hash,
    _install_web_store_lifecycle,
    _load_web_console_runtime,
    _maintain_web_store_connection,
    _web_console_owner_raw,
    _WebStoreRuntime,
    create_app,
)
from nanobot.personal_agent.memory_store import MemoryStore
from nanobot.personal_agent.remote_sessions import RemoteSessionStore
from nanobot.personal_agent.supabase_store import owner_uuid, validate_supabase_dsn
from nanobot.personal_agent.task_store import TaskStatus, TaskStore
from nanobot.personal_agent.telegram_controller import (
    TelegramConfig,
    TelegramController,
    UpdateStore,
)
from nanobot.personal_agent.web_console_config import WebConsoleConfig
from nanobot.personal_agent.web_host_state import WebHostStateStore
from nanobot.worker.execution_store import SqliteExecutionStore


@pytest.mark.asyncio
async def test_web_approval_requires_persistent_session_csrf_and_is_replay_safe(tmp_path: Path) -> None:
    run_id, conversation_id, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    run = {
        "id": str(run_id), "conversation_id": str(conversation_id), "client_request_id": str(request_id),
        "objective": "Create a local test file", "permission_scope": "workspace-v1-once",
        "state": "awaiting_approval",
    }

    class Store:
        async def prepare_one_shot_approval(self, _run_id: uuid.UUID, **_kwargs: object):
            return run.copy()

        async def get_agent_run(self, _run_id: uuid.UUID):
            return run.copy()

        async def transition_agent_run(self, _run_id: uuid.UUID, state: str, **_kwargs):
            run["state"] = state
            return run.copy()

        async def finish_agent_run(self, _run_id: uuid.UUID, state: str, **_kwargs):
            run["state"] = state
            return run.copy()

    host = WebHostStateStore.open(tmp_path / "updates.sqlite3")
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), web_store=Store(), web_host_state=host,
        authorization_owner_id=42, remote_origin="https://toothless.test",
    )
    route = next(route for route in app.router.routes() if str(route.resource).endswith("/approve>"))
    request = make_mocked_request(
        "POST", f"/app/api/runs/{run_id}/approve",
        headers={
            "Origin": "https://toothless.test",
            "Cookie": "toothless_web=owner-session; toothless_web_csrf=csrf-token",
            "X-Toothless-CSRF": "csrf-token",
        },
    )
    request.match_info["run_id"] = str(run_id)
    with pytest.raises(web.HTTPForbidden):
        await route.handler(request)

    request = make_mocked_request(
        "POST", f"/app/api/runs/{run_id}/approve",
        headers={
            "Origin": "https://toothless.test", "Cookie": "toothless_web=owner-session; toothless_web_csrf=csrf-token",
        },
    )
    request.match_info["run_id"] = str(run_id)
    request[_WEB_PERSISTENT_SESSION] = True
    with pytest.raises(web.HTTPForbidden):
        await route.handler(request)

    request = make_mocked_request(
        "POST", f"/app/api/runs/{run_id}/approve",
        headers={
            "Origin": "https://toothless.test",
            "Cookie": "toothless_web=owner-session; toothless_web_csrf=csrf-token",
            "X-Toothless-CSRF": "csrf-token",
        },
    )
    request.match_info["run_id"] = str(run_id)
    request[_WEB_PERSISTENT_SESSION] = True
    response = await route.handler(request)
    assert response.status == 200
    queued = {**run, "state": "queued"}
    assert host.consume_web_run_authorization(queued, 42)
    assert not host.consume_web_run_authorization(queued, 42)

    stale = make_mocked_request(
        "POST", f"/app/api/runs/{run_id}/approve",
        headers={
            "Origin": "https://toothless.test",
            "Cookie": "toothless_web=owner-session; toothless_web_csrf=csrf-token",
            "X-Toothless-CSRF": "csrf-token",
        },
    )
    stale.match_info["run_id"] = str(run_id)
    stale[_WEB_PERSISTENT_SESSION] = True
    with pytest.raises(web.HTTPConflict):
        await route.handler(stale)
    host.close()


@pytest.mark.asyncio
async def test_web_store_recovers_after_transient_startup_failure() -> None:
    class Store:
        attempts = 0
        closes = 0

        async def connect(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("temporary connection failure")

        async def verify_schema(self) -> None:
            return None

        async def close(self) -> None:
            self.closes += 1

    app = web.Application()
    app[_WEB_RUNTIME_KEY] = _WebStoreRuntime(None, "connecting")
    store = Store()

    await _maintain_web_store_connection(app, store, retry_seconds=0.001)

    assert store.attempts == 2
    assert store.closes == 1
    assert app[_WEB_RUNTIME_KEY].store is store
    assert app[_WEB_RUNTIME_KEY].state == "connected"


@pytest.mark.asyncio
async def test_web_listener_starts_while_supabase_connection_is_pending(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    class SlowStore:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.closed = False
            self.connect_calls = 0

        async def connect(self) -> None:
            self.connect_calls += 1
            self.started.set()
            await self.release.wait()

        async def verify_schema(self) -> None:
            return None

        async def close(self) -> None:
            self.closed = True

    store = SlowStore()
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth",
        MemoryStore(tmp_path / "memory.sqlite3"), TaskStore(tmp_path / "tasks.sqlite3"),
        web_store=store, web_store_state="connecting",
    )
    _install_web_store_lifecycle(app, store)
    client = TestClient(TestServer(app))
    try:
        await client.start_server()
        await asyncio.wait_for(store.started.wait(), timeout=1)
        await app.on_startup[0](app)
        await asyncio.sleep(0)
        assert store.connect_calls == 1
        page = await client.get("/app/login")
        assert page.status == 200
        assert app[_WEB_RUNTIME_KEY].store is None
        store.release.set()
        for _ in range(20):
            if app[_WEB_RUNTIME_KEY].state == "connected":
                break
            await asyncio.sleep(0.01)
        assert app[_WEB_RUNTIME_KEY].store is store
        assert app[_WEB_RUNTIME_KEY].state == "connected"
    finally:
        await client.close()
    assert store.closed


@pytest.mark.asyncio
async def test_web_store_retries_failed_connection_and_recovers(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    class Store:
        attempts = 0
        closes = 0

        async def connect(self) -> None:
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("temporary database outage")

        async def verify_schema(self) -> None:
            return None

        async def close(self) -> None:
            self.closes += 1

    store = Store()
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth",
        MemoryStore(tmp_path / "memory.sqlite3"), TaskStore(tmp_path / "tasks.sqlite3"),
        web_store=store, web_store_state="connecting",
    )
    _install_web_store_lifecycle(app, store, retry_seconds=0.001)
    client = TestClient(TestServer(app))
    try:
        await client.start_server()
        for _ in range(100):
            if app[_WEB_RUNTIME_KEY].state == "connected":
                break
            await asyncio.sleep(0.01)
        assert store.attempts == 2
        assert store.closes == 1
        assert app[_WEB_RUNTIME_KEY].store is store
        assert app[_WEB_RUNTIME_KEY].state == "connected"
    finally:
        await client.close()
    assert store.closes == 2


@pytest.mark.asyncio
async def test_web_store_connection_is_cancelled_and_closed_on_shutdown(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    class Store:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.cancelled = False
            self.closed = False

        async def connect(self) -> None:
            self.started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

        async def verify_schema(self) -> None:
            return None

        async def close(self) -> None:
            self.closed = True

    store = Store()
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth",
        MemoryStore(tmp_path / "memory.sqlite3"), TaskStore(tmp_path / "tasks.sqlite3"),
        web_store=store, web_store_state="connecting",
    )
    _install_web_store_lifecycle(app, store)
    client = TestClient(TestServer(app))
    await client.start_server()
    await asyncio.wait_for(store.started.wait(), timeout=1)
    await client.close()
    assert store.cancelled
    assert store.closed


def test_unavailable_keychain_does_not_disable_configured_web_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nanobot.personal_agent.memory_explorer as memory_explorer

    def unavailable_vault(*, service: bytes) -> None:
        raise RuntimeError("Keychain integration unavailable")

    monkeypatch.setattr(memory_explorer, "MacOSKeychainVault", unavailable_vault)
    config = WebConsoleConfig(tmp_path / "toothless" / "web-console.env")
    config.set_dsn("postgresql://toothless_runtime:private@db.abc123.supabase.co:5432/postgres")

    vault, owner, store, state = _load_web_console_runtime(config, "42")

    assert vault is None
    assert owner == owner_uuid(42)
    assert store is not None
    assert state == "configured"


def test_web_runtime_owner_does_not_depend_on_telegram_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.delenv("TOOTHLESS_OWNER_ID", raising=False)
    assert _web_console_owner_raw(SimpleNamespace(owner_id=42)) == "42"
    monkeypatch.setenv("TOOTHLESS_OWNER_ID", "17")
    assert _web_console_owner_raw(None) == "17"


def test_supabase_connection_target_and_tls_options_are_restricted() -> None:
    validate_supabase_dsn("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres")
    validate_supabase_dsn("postgresql://toothless:secret@aws-0-us-west-1.pooler.supabase.com:5432/postgres")
    assert owner_uuid(42) == owner_uuid(42)
    for dsn in (
        "postgresql://u:p@localhost:5432/postgres",
        "postgresql://u:p@127.0.0.1:5432/postgres",
        "postgresql://u:p@example.com:5432/postgres",
        "postgresql://u:p@db.abc123.supabase.co:5432/postgres?sslmode=disable",
    ):
        with pytest.raises(ValueError):
            validate_supabase_dsn(dsn)


@pytest.mark.asyncio
async def test_autonomous_policy_requires_owner_csrf_and_verified_guest_profile(tmp_path: Path, monkeypatch) -> None:
    from nanobot.personal_agent import memory_explorer
    from nanobot.personal_agent.web_console_config import WebConsoleConfig

    origin = "https://toothless.test"
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    config = WebConsoleConfig(tmp_path / "web-console.env")
    code = sessions.issue("web_console", 42, 42)
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions, remote_origin=origin,
        base_path="/memory", web_config=config, authorization_owner_id=42,
    )
    from aiohttp.test_utils import TestClient, TestServer

    client = TestClient(TestServer(app))
    await client.start_server()
    headers = {"Host": "toothless.test", "Origin": origin}
    try:
        login = await client.post("/memory/app/authorize", json={"code": code}, headers=headers)
        cookie = login.cookies["toothless_web"].value
        csrf = login.cookies["toothless_web_csrf"].value
        cookies = f"toothless_web={cookie}; toothless_web_csrf={csrf}"
        assert (await client.post(
            "/memory/app/api/autonomous-policy", json={"enabled": True},
            headers={**headers, "Cookie": cookies},
        )).status == 403

        protected_headers = {**headers, "Cookie": cookies, "X-Toothless-CSRF": csrf}
        monkeypatch.setattr(memory_explorer, "worker_readiness", lambda: {
            "worker_ready": True, "workspace_profile": "unavailable",
            "opencode_auth": "ready", "execution_agent": "ready",
        })
        refused = await client.post(
            "/memory/app/api/autonomous-policy", json={"enabled": True}, headers=protected_headers,
        )
        assert refused.status == 409
        assert config.get_execution_policy() is None

        monkeypatch.setattr(memory_explorer, "worker_readiness", lambda: {
            "worker_ready": True, "workspace_profile": "ready",
            "opencode_auth": "ready", "execution_agent": "ready",
        })
        enabled = await client.post(
            "/memory/app/api/autonomous-policy", json={"enabled": True}, headers=protected_headers,
        )
        assert enabled.status == 200
        assert config.get_execution_policy() == "vm-autonomous-v1"

        revoked = await client.post(
            "/memory/app/api/autonomous-policy", json={"enabled": False}, headers=protected_headers,
        )
        assert revoked.status == 200
        assert config.get_execution_policy() is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_web_console_has_separate_authenticated_one_use_login(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    origin = "https://toothless.test"
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    code = sessions.issue("web_console", 42, 42)
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions,
        remote_origin=origin, base_path="/memory",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    headers = {"Host": "toothless.test", "Origin": origin}
    try:
        assert (await client.get("/memory/app/api/status", headers=headers)).status == 401
        page = await client.get("/memory/app/", headers={"Host": headers["Host"]})
        assert page.status == 200
        assert b"Connect your project database" in await page.read()
        login = await client.post("/memory/app/authorize", json={"code": code}, headers=headers)
        assert login.status == 200
        cookie = login.cookies["toothless_web"].value
        api_headers = {**headers, "Cookie": f"toothless_web={cookie}"}
        status = await client.get("/memory/app/api/status", headers=api_headers)
        assert status.status == 200
        assert (await status.json())["automatic_low_risk_start"] is False
        assert (await client.get("/memory/app/api/system-status", headers=headers)).status == 401
        assert (await client.get("/memory/app/api/projects", headers=api_headers)).status == 503
        csrf = login.cookies["toothless_web_csrf"].value
        connect = await client.post(
            "/memory/app/api/connect",
            json={"dsn": "postgresql://u:p@db.abc123.supabase.co:5432/postgres"},
            headers={**headers, "Cookie": f"toothless_web={cookie}; toothless_web_csrf={csrf}", "X-Toothless-CSRF": csrf},
        )
        assert connect.status == 503
        assert "configuration" in (await connect.text())
        setup = await client.get("/memory/app/setup", headers={"Host": headers["Host"]})
        assert setup.status == 503
        assert setup.headers["X-Toothless-Store-State"] == "not_configured"
        assert (await client.post("/memory/app/authorize", json={"code": code}, headers=headers)).status == 401
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_system_status_is_owner_authenticated_cached_and_truthful(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from nanobot.personal_agent import memory_explorer

    readiness_calls = 0

    def readiness() -> dict[str, object]:
        nonlocal readiness_calls
        readiness_calls += 1
        return {
            "vm": "stopped", "worker_ready": False, "softnet_policy": "unverified",
            "dns_relay": "unverified", "guest_dns": "unverified", "opencode_auth": "unavailable",
            "execution_agent": "unavailable", "workspace_profile": "unavailable", "browser_profile": "unavailable",
        }

    monkeypatch.setattr(memory_explorer, "worker_readiness", readiness)
    monkeypatch.setattr(memory_explorer, "worker_supervisor_status", lambda: {
        "state": "failed", "reason": "operator_attention_required", "monitor_healthy": True,
        "vm": "stopped", "worker_ready": False,
        "softnet_status": "unverified", "dns_relay_status": "unverified",
        "failure_category": "virtualization_failure", "failed_stage": "tart",
        "persistent_failure_count": 3, "operator_attention_required": True,
    })
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    code = sessions.issue("web_console", 42, 42)
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions,
        remote_origin="https://toothless.test", base_path="/memory",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    headers = {"Host": "toothless.test", "Origin": "https://toothless.test"}
    try:
        page = await client.get("/memory/app/status", headers={"Host": "toothless.test"})
        page_html = await page.read()
        assert page.status == 200 and b"System status" in page_html
        assert b'id="account-avatar"' in page_html and b'id="theme-toggle"' in page_html
        assert b"/memory/assets/toothless-pet.js" in page_html
        assert (await client.get("/memory/assets/status.js", headers={"Host": "toothless.test"})).status == 200
        login = await client.post("/memory/app/authorize", json={"code": code}, headers=headers)
        cookie = login.cookies["toothless_web"].value
        owner_headers = {**headers, "Cookie": f"toothless_web={cookie}"}
        first = await client.get("/memory/app/api/system-status", headers=owner_headers)
        second = await client.get("/memory/app/api/system-status", headers=owner_headers)
        assert first.status == second.status == 200
        payload = await first.json()
        assert payload["health"] == "unknown"
        assert payload["worker"]["vm"] == "stopped"
        assert payload["worker"]["ready"] is False
        assert payload["worker"]["guest_resources"] is None
        assert payload["supervisor"]["reason"] == "operator_attention_required"
        assert payload["supervisor"]["failure_category"] == "virtualization_failure"
        assert payload["supervisor"]["persistent_failure_count"] == 3
        assert payload["supervisor"]["operator_attention_required"] is True
        assert readiness_calls == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_operations_history_endpoints_are_owner_authenticated_and_paginated(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from nanobot.personal_agent import memory_explorer
    from nanobot.personal_agent.web_host_state import WebHostStateStore

    class ReadOnlyStore:
        async def valid_web_session(self, _token_hash: str, _csrf_hash: str) -> bool:
            return False

        async def agent_run_history(self, *, cursor=None, limit=25, since=None):
            return {"runs": [{
                "id": run_id, "conversation_id": conversation_id, "execution_id": "opencode-test",
                "objective": "smoke test", "state": "completed", "started_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
                "error_category": None,
            }], "next_cursor": "page-2" if cursor is None and since is None else None}

    sessions = RemoteSessionStore(tmp_path / "remote.sqlite3")
    host_state = WebHostStateStore.open(tmp_path / "host-state.sqlite3")
    run_id = str(uuid.uuid4())
    conversation_id = str(uuid.uuid4())
    timing_now = time.time()
    host_state.record_web_run_timing(run_id, "run_queued", occurred_at=timing_now)
    host_state.record_web_run_timing(run_id, "run_claimed", occurred_at=timing_now + .2)
    host_state.record_web_run_timing(run_id, "opencode_started", occurred_at=timing_now + .5)
    host_state.record_web_run_timing(run_id, "opencode_first_event", occurred_at=timing_now + 1)
    host_state.claim_title_attempt(conversation_id, "opencode-go/glm-5.3-flash", "private first message")
    host_state.record_system_event("core:test:1", "core", "service_start", "Core service started")
    host_state.record_system_event(
        "supervisor:lifecycle:test", "supervisor", "worker_lifecycle", "Worker ready: protected readiness passed, VM running",
        metadata={"event": "state_transition", "state": "ready", "vm": "running", "worker_ready": True},
    )
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions,
        remote_origin="https://toothless.test", base_path="/memory", web_store=ReadOnlyStore(),
        web_host_state=host_state,
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        unauthorized = await client.get("/memory/app/api/system-status/history", headers={"Host": "toothless.test"})
        assert unauthorized.status == 401
        cookie = "owner-cookie"
        token_hash = memory_explorer._hash(cookie)
        app[memory_explorer._SESSION_KEY][token_hash] = (time.time() + 300, sessions.epoch())
        headers = {"Host": "toothless.test", "Cookie": f"toothless_web={cookie}"}
        history_response = await client.get("/memory/app/api/system-status/history?limit=10", headers=headers)
        history = await history_response.json()
        assert history_response.status == 200
        assert history["next_cursor"] == "page-2"
        assert history["runs"][0]["timings"]["queued_to_dispatching_seconds"] == .2
        performance_response = await client.get("/memory/app/api/system-status/performance", headers=headers)
        performance = await performance_response.json()
        assert performance_response.status == 200
        assert performance["windows"]["7d"]["time_to_first_activity_seconds"]["count"] == 1
        title_response = await client.get("/memory/app/api/system-status/titles", headers=headers)
        title_data = await title_response.json()
        assert title_response.status == 200
        assert title_data["titles"][0]["model"] == "opencode-go/glm-5.3-flash"
        assert "first_message" not in title_data["titles"][0]
        events_response = await client.get("/memory/app/api/system-status/events", headers=headers)
        assert events_response.status == 200
        events = (await events_response.json())["events"]
        event_summaries = {event["summary"] for event in events}
        assert {"Core service started", "Web service started"} <= event_summaries
        lifecycle = next(event for event in events if event["category"] == "worker_lifecycle")
        assert lifecycle["metadata"]["worker_ready"] is True
    finally:
        await client.close()
        host_state.close()


@pytest.mark.asyncio
async def test_system_status_serves_cached_guest_telemetry_without_blocking_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    from nanobot.personal_agent import memory_explorer

    readiness = {
        "vm": "running", "worker_ready": True, "softnet_policy": "verified", "dns_relay": "ready",
        "guest_dns": "ready", "opencode_auth": "ready", "execution_agent": "ready",
        "workspace_profile": "ready", "browser_profile": "ready",
    }
    telemetry = {
        "allocated_vcpus": 4, "cpu_utilization_percent": 18.0, "load_average": [0.1, 0.2, 0.3],
        "memory_total_bytes": 1000, "memory_available_bytes": 400, "memory_used_bytes": 600,
        "swap_total_bytes": 200, "swap_used_bytes": 20, "disk_total_bytes": 5000,
        "disk_used_bytes": 3000, "disk_free_bytes": 2000, "uptime_seconds": 123.0,
        "process_count": 32, "network_rx_bytes": 44, "network_tx_bytes": 55,
    }
    sampled = asyncio.Event()
    telemetry_calls = 0

    async def collect(_readiness: dict[str, object]) -> dict[str, object]:
        nonlocal telemetry_calls
        telemetry_calls += 1
        sampled.set()
        return telemetry

    readiness_calls = 0

    def unexpected_readiness_probe() -> dict[str, object]:
        nonlocal readiness_calls
        readiness_calls += 1
        raise AssertionError("system status must use the supervisor readiness snapshot")

    monkeypatch.setattr(memory_explorer, "worker_readiness", unexpected_readiness_probe)
    monkeypatch.setattr(memory_explorer, "read_guest_telemetry", collect)
    monkeypatch.setattr(memory_explorer, "worker_supervisor_status", lambda: {
        "state": "ready", "vm": "running", "worker_ready": True,
        "softnet_status": "verified", "dns_relay_status": "ready",
        "monitor_healthy": True, "monitor_heartbeat_at": time.time(),
    })
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    code = sessions.issue("web_console", 42, 42)
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions,
        remote_origin="https://toothless.test", base_path="/memory",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    headers = {"Host": "toothless.test", "Origin": "https://toothless.test"}
    try:
        login = await client.post("/memory/app/authorize", json={"code": code}, headers=headers)
        cookie = login.cookies["toothless_web"].value
        owner_headers = {**headers, "Cookie": f"toothless_web={cookie}"}
        first = await client.get("/memory/app/api/system-status", headers=owner_headers)
        assert first.status == 200
        first_payload = await first.json()
        assert first_payload["worker"]["guest_resources"] is None
        assert first_payload["worker"]["ready"] is True
        assert first_payload["worker"]["readiness"]["guest_dns"] == "unverified"

        await asyncio.wait_for(sampled.wait(), timeout=1)
        await asyncio.sleep(0)
        app[memory_explorer._SYSTEM_STATUS_CACHE_KEY]["updated_at"] = 0
        second = await client.get("/memory/app/api/system-status", headers=owner_headers)
        payload = await second.json()
        assert payload["worker"]["guest_resources"] == telemetry
        assert telemetry_calls == 1
        assert readiness_calls == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_conversation_routes_use_owner_session_csrf_and_conflict_states(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    class ConversationStore:
        def __init__(self) -> None:
            self.record = {
                "id": str(uuid.uuid4()), "project_id": None, "title": "A saved note",
                "created_at": datetime.now(UTC).isoformat(), "updated_at": datetime.now(UTC).isoformat(),
            }
            self.deleted = False
            self.active = True
            self.persistent_valid = False
            self.failed_run = {
                "id": str(uuid.uuid4()), "conversation_id": self.record["id"],
                "objective": "Create a harmless local file", "state": "failed",
                "permission_scope": "workspace-v1-once",
            }

        async def valid_web_session(self, *_args: object) -> bool:
            return self.persistent_valid

        async def get_agent_run(self, run_id: uuid.UUID):
            return self.failed_run if run_id == uuid.UUID(self.failed_run["id"]) else None

        async def get_conversation(self, conversation_id: uuid.UUID):
            return self.record if conversation_id == uuid.UUID(self.record["id"]) and not self.deleted else None

        async def messages(self, conversation_id: uuid.UUID, before: str | None = None):
            if await self.get_conversation(conversation_id) is None:
                return None
            return {"messages": [], "next_cursor": None}

        async def verify_agent_execution_schema(self) -> None:
            return None

        async def create_conversation(
            self, title: str, project_id: uuid.UUID | None = None, conversation_id: uuid.UUID | None = None
        ) -> uuid.UUID:
            identifier = conversation_id or uuid.uuid4()
            self.created_conversation = {
                "id": str(identifier), "project_id": str(project_id) if project_id else None,
                "title": title, "created_at": datetime.now(UTC).isoformat(),
                "updated_at": datetime.now(UTC).isoformat(),
            }
            return identifier

        async def admit_message_for_approval(self, conversation_id: uuid.UUID, request_id: uuid.UUID, content: str):
            run = {
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"test:{conversation_id}:{request_id}")),
                "conversation_id": str(conversation_id), "objective": content,
                "state": "awaiting_approval", "permission_scope": "workspace-v1-once",
            }
            return {
                "message": {"id": str(uuid.uuid4()), "role": "user", "content": content,
                            "status": "awaiting_approval", "associated_run_id": run["id"]},
                "run": run,
            }

        async def rename_conversation(self, conversation_id: uuid.UUID, title: str, _expected: datetime):
            self.record["title"] = title
            self.record["updated_at"] = datetime.now(UTC).isoformat()
            return self.record

        async def delete_conversation(self, _conversation_id: uuid.UUID) -> bool:
            if self.active:
                raise RuntimeError("conversation has an active or unresolved run; cancel and reconcile it before deleting")
            if self.deleted:
                return False
            self.deleted = True
            return True

    origin = "https://toothless.test"
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    store = ConversationStore()
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions, remote_origin=origin,
        base_path="/memory", web_store=store, web_owner=owner_uuid(42),
    )
    token = "owner-session-cookie"
    csrf = "owner-csrf-token"
    token_hash = _hash(token)
    app[_SESSION_KEY][token_hash] = (time.time() + 300, sessions.epoch())
    app[_APP_CSRF_KEY][token_hash] = csrf
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        conversation_id = store.record["id"]
        page = await client.get(f"/memory/app/chat/{conversation_id}")
        assert page.status == 200
        page_body = await page.text()
        assert "/memory/assets/web_console.css" in page_body
        assert "/memory/assets/toothless-pet.js" in page_body
        assert "/memory/assets/marked.umd.js" in page_body
        stylesheet = await client.get("/memory/assets/web_console.css")
        script = await client.get("/memory/assets/web_console.js")
        pet_script = await client.get("/memory/assets/toothless-pet.js")
        marked_script = await client.get("/memory/assets/marked.umd.js")
        assert stylesheet.status == script.status == pet_script.status == marked_script.status == 200
        assert stylesheet.headers["Content-Type"].split(";", 1)[0] == "text/css"
        assert script.headers["Content-Type"].split(";", 1)[0] == "text/javascript"
        assert pet_script.headers["Content-Type"].split(";", 1)[0] == "text/javascript"
        assert marked_script.headers["Content-Type"].split(";", 1)[0] == "text/javascript"
        assert stylesheet.headers["Cache-Control"] == script.headers["Cache-Control"] == pet_script.headers["Cache-Control"] == marked_script.headers["Cache-Control"] == "no-store"
        pet_source = await pet_script.text()
        assert "data:image/png;base64," in pet_source and "Pet me" not in pet_source
        assert "fly() { return false; }" in pet_source
        denied = await client.get(f"/memory/app/api/conversations/{conversation_id}", headers={"Origin": origin})
        assert denied.status == 401
        headers = {"Origin": origin, "Cookie": f"toothless_web={token}; toothless_web_csrf={csrf}"}
        requested_id = uuid.uuid4()
        created = await client.post(
            "/memory/app/api/conversations",
            json={"id": str(requested_id), "title": "First message", "project_id": None},
            headers={**headers, "X-Toothless-CSRF": csrf},
        )
        assert created.status == 201
        assert (await created.json())["id"] == str(requested_id)
        assert store.created_conversation["title"] == "First message"
        invalid_id = await client.post(
            "/memory/app/api/conversations", json={"id": "not-a-uuid"},
            headers={**headers, "X-Toothless-CSRF": csrf},
        )
        assert invalid_id.status == 400
        detail = await client.get(f"/memory/app/api/conversations/{conversation_id}", headers=headers)
        assert detail.status == 200 and (await detail.json())["conversation"]["title"] == "A saved note"
        missing = await client.get(f"/memory/app/api/conversations/{uuid.uuid4()}/messages", headers=headers)
        assert missing.status == 404
        rejected = await client.patch(
            f"/memory/app/api/conversations/{conversation_id}", json={"title": "Updated", "expected_updated_at": store.record["updated_at"]}, headers=headers,
        )
        assert rejected.status == 403
        headers["X-Toothless-CSRF"] = csrf
        renamed = await client.patch(
            f"/memory/app/api/conversations/{conversation_id}", json={"title": "Updated", "expected_updated_at": store.record["updated_at"]}, headers=headers,
        )
        assert renamed.status == 200 and (await renamed.json())["conversation"]["title"] == "Updated"
        submitted = await client.post(
            f"/memory/app/api/conversations/{conversation_id}/messages",
            json={"content": "Create one harmless local file", "client_request_id": str(uuid.uuid4())},
            headers=headers,
        )
        submitted_body = await submitted.json()
        assert submitted.status == 202 and submitted_body["execution"] == "awaiting_approval"
        assert submitted_body["run"]["state"] == "awaiting_approval"
        assert submitted_body["run"]["permission_scope"] == "workspace-v1-once"
        retry_id = uuid.uuid4()
        failed_run_id = store.failed_run["id"]
        denied_retry = await client.post(
            f"/memory/app/api/runs/{failed_run_id}/retry",
            json={"client_request_id": str(retry_id)}, headers=headers,
        )
        assert denied_retry.status == 403
        store.persistent_valid = True
        retry = await client.post(
            f"/memory/app/api/runs/{failed_run_id}/retry",
            json={"client_request_id": str(retry_id)}, headers=headers,
        )
        retry_body = await retry.json()
        assert retry.status == 202
        assert retry_body["execution"] == "awaiting_approval"
        assert retry_body["run"]["state"] == "awaiting_approval"
        assert retry_body["run"]["permission_scope"] == "workspace-v1-once"
        assert retry_body["retry_of_run_id"] == failed_run_id
        duplicate_retry = await client.post(
            f"/memory/app/api/runs/{failed_run_id}/retry",
            json={"client_request_id": str(retry_id)}, headers=headers,
        )
        assert duplicate_retry.status == 202
        assert (await duplicate_retry.json())["run"]["id"] == retry_body["run"]["id"]
        store.failed_run["state"] = "completed"
        retry_completed = await client.post(
            f"/memory/app/api/runs/{failed_run_id}/retry",
            json={"client_request_id": str(uuid.uuid4())}, headers=headers,
        )
        assert retry_completed.status == 409
        blocked = await client.delete(f"/memory/app/api/conversations/{conversation_id}", headers=headers)
        assert blocked.status == 409
        store.active = False
        deleted = await client.delete(f"/memory/app/api/conversations/{conversation_id}", headers=headers)
        assert deleted.status == 200 and (await deleted.json())["deleted"] is True
        repeated_delete = await client.delete(f"/memory/app/api/conversations/{conversation_id}", headers=headers)
        assert repeated_delete.status == 200 and (await repeated_delete.json())["deleted"] is True
        assert (await client.get(f"/memory/app/api/conversations/{conversation_id}", headers=headers)).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_mounted_blog_setup_uses_absolute_asset_paths_without_trailing_slash(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    origin = "https://toothless.test"
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"), remote_store=sessions,
        remote_origin=origin, base_path="/memory",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        page = await client.get("/memory/blog-setup", headers={"Host": "toothless.test"})
        assert page.status == 200
        body = await page.text()
        assert '/memory/assets/carbon.css' in body
        assert '/memory/assets/blog_setup.css' in body
        assert '/memory/assets/blog_setup.js' in body
        assert "../assets/" not in body
        for asset in ("carbon.css", "blog_setup.css", "blog_setup.js"):
            response = await client.get(
                f"/memory/assets/{asset}", headers={"Host": "toothless.test"}
            )
            assert response.status == 200
            assert response.headers["Content-Type"].split(";", 1)[0] == (
                "text/javascript" if asset.endswith(".js") else "text/css"
            )
            assert response.headers["Cache-Control"] == "no-store"
            assert len(await response.read()) > 0
    finally:
        await client.close()


def test_web_console_config_is_private_atomic_and_refuses_overwrite(tmp_path: Path) -> None:
    parent = tmp_path / "toothless"
    path = parent / "web-console.env"
    config = WebConsoleConfig(path)
    dsn = "postgresql://toothless_web_login:private@db.abc123.supabase.co:5432/postgres"
    config.set_dsn(dsn)
    assert config.get_dsn() == dsn
    assert parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        config.migrate_keychain_dsn("postgresql://other:secret@db.abc123.supabase.co:5432/postgres")
    assert config.get_dsn() == dsn


def test_web_execution_policy_is_disabled_by_default_and_accepts_only_exact_id(tmp_path: Path) -> None:
    config = WebConsoleConfig(tmp_path / "toothless" / "web-console.env")
    assert config.get_execution_policy() is None
    config.set_execution_policy("vm-autonomous-v1")
    assert config.get_execution_policy() == "vm-autonomous-v1"
    with pytest.raises(ValueError, match="unsupported web execution policy"):
        config.set_execution_policy("workspace-v1")
    with pytest.raises(ValueError, match="unsupported web execution policy"):
        config.set_execution_policy("autonomous-v1")
    with pytest.raises(ValueError, match="unsupported web execution policy"):
        config.set_execution_policy("workspace-v2")


def test_web_title_model_is_pinned_to_protected_opencode_model(tmp_path: Path) -> None:
    config = WebConsoleConfig(tmp_path / "toothless" / "web-console.env")
    assert config.get_title_model() == "opencode-go/glm-5.3-flash"
    dsn = "postgresql://toothless_runtime:private@db.abc123.supabase.co:5432/postgres"
    config.set_dsn(dsn)
    config.set_title_model("opencode-go/glm-5.3-flash")
    assert config.get_dsn() == dsn
    assert config.get_title_model() == "opencode-go/glm-5.3-flash"
    with pytest.raises(ValueError, match="reviewed OpenCode Go model"):
        config.set_title_model("gemini/gemini-3.1-flash-lite")
    config_path = tmp_path / "toothless" / "web-console.env"
    config_path.write_text(
        f"TOOTHLESS_SUPABASE_DSN={dsn}\nTOOTHLESS_TITLE_MODEL=gemini/gemini-3.1-flash-lite\n",
        encoding="utf-8",
    )
    config_path.chmod(0o600)
    with pytest.raises(ValueError, match="reviewed OpenCode Go model"):
        config.get_title_model()


def test_web_console_config_rejects_broad_permissions_and_unexpected_keys(tmp_path: Path) -> None:
    parent = tmp_path / "toothless"
    parent.mkdir(mode=0o700)
    path = parent / "web-console.env"
    path.write_text("TOOTHLESS_SUPABASE_DSN=private\nOTHER=value\n", encoding="utf-8")
    path.chmod(0o600)
    config = WebConsoleConfig(path)
    with pytest.raises(ValueError):
        config.get_dsn()
    path.write_text("TOOTHLESS_SUPABASE_DSN=private\n", encoding="utf-8")
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        config.get_dsn()


@pytest.mark.asyncio
async def test_remote_memory_mount_uses_one_use_code_secure_cookie_and_restart_epoch(tmp_path: Path) -> None:
    from aiohttp.test_utils import TestClient, TestServer

    origin = "https://toothless.test"
    sessions = RemoteSessionStore(tmp_path / "remote-sessions.sqlite3")
    code = sessions.issue("memory", 42, 42)
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    memory.create_project(1, "mechanochemistry", "Simulation project")
    memory.remember(2, "Uses FEM and QM/MD", project_name="mechanochemistry")
    tasks = TaskStore(tmp_path / "tasks.sqlite3")
    app = create_app(
        "test-token-that-is-long-enough-for-api-auth", memory, tasks,
        remote_store=sessions, remote_origin=origin, base_path="/memory",
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        headers = {"Host": "toothless.test"}
        page = await client.get("/memory/", headers=headers)
        assert page.status == 200
        assert (await client.get("/memory", headers=headers)).status == 200
        assert (await client.get("/", headers=headers)).status == 200
        assert b"/memory/assets/app.js" in await page.read()
        assert (await client.get("/memory/api/projects", headers={**headers, "Origin": origin})).status == 401
        assert (await client.get(
            "/memory/api/projects", headers={**headers, "Origin": origin,
            "Authorization": "Bearer test-token-that-is-long-enough-for-api-auth"},
        )).status == 401
        login = await client.post(
            "/memory/authorize", json={"code": code}, headers={**headers, "Origin": origin},
        )
        assert login.status == 200
        cookie_header = login.headers["Set-Cookie"]
        assert "Secure" in cookie_header and "HttpOnly" in cookie_header and "SameSite=Strict" in cookie_header
        assert "Path=/memory/" in cookie_header
        cookie = login.cookies["toothless_memory"].value
        api_headers = {**headers, "Origin": origin, "Cookie": f"toothless_memory={cookie}"}
        assert (await client.get("/memory/api/projects", headers=api_headers)).status == 200
        graph = await client.get(
            "/memory/api/graph?q=mechanochemistry", headers=api_headers,
        )
        graph_payload = await graph.json()
        assert graph.status == 200
        assert any(node["label"] == "mechanochemistry" for node in graph_payload["nodes"])
        assert any(node["type"] == "memory" for node in graph_payload["nodes"])
        assert (await client.post(
            "/memory/authorize", json={"code": code}, headers={**headers, "Origin": origin},
        )).status == 401
        stripped_code = sessions.issue("memory", 42, 42)
        stripped_login = await client.post(
            "/authorize", json={"code": stripped_code}, headers={**headers, "Origin": origin},
        )
        assert stripped_login.status == 200
        stripped_cookie = stripped_login.cookies["toothless_memory"].value
        stripped_api_headers = {
            **headers, "Origin": origin, "Cookie": f"toothless_memory={stripped_cookie}",
        }
        assert (await client.get("/api/projects", headers=stripped_api_headers)).status == 200
        stripped_graph = await client.get("/api/graph?q=mechanochemistry", headers=stripped_api_headers)
        assert stripped_graph.status == 200
        assert any(node["label"] == "mechanochemistry" for node in (await stripped_graph.json())["nodes"])
        assert (await client.post("/logout", headers=stripped_api_headers)).status == 200
        sessions.advance_epoch()
        assert (await client.get("/memory/api/projects", headers=api_headers)).status == 401
        assert (await client.post("/memory/logout", headers=api_headers)).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_memory_explorer_is_authenticated_read_only_and_shows_graph_sources(tmp_path: Path) -> None:
    tasks = TaskStore(tmp_path / "tasks.sqlite3")
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    project, _, _ = memory.create_project(1, "Mechanochemistry", "Simulation research")
    memory_id, _, _ = memory.remember(2, "Uses FEM and QM/MD", project_name="Mechanochemistry")
    task, _ = tasks.create_from_update(1, "Analyze number.csv")
    tasks.add_attachment(
        task.task_id, telegram_file_id="test-file", filename="number.csv", mime_type="text/csv",
        size_bytes=17, storage_key="safe-storage-key", caption="Analyze this file",
    )
    memory.sync_task(
        task.task_id, parent_task_id=None, files=((f"inputs/{task.task_id}/number.csv", "number.csv"),),
        artifacts=(), created_at=task.created_at.isoformat(),
    )
    memory.remember_task(
        3, "Mechanochemistry", task_id=task.task_id, summary=f"Completed task {task.task_id}.",
        references=(("file", "number.csv", "number.csv"),),
    )
    api_memory = MemoryStore(tmp_path / "memory.sqlite3", read_only=True)
    api_tasks = TaskStore(tmp_path / "tasks.sqlite3", read_only=True)
    app = create_app("test-token-that-is-long-enough-for-api-auth", api_memory, api_tasks)

    class LoopbackTransport:
        @staticmethod
        def get_extra_info(name: str) -> tuple[str, int] | None:
            return ("127.0.0.1", 12345) if name == "peername" else None

    async def invoke(path: str, *, authorized: bool = True):
        headers = {"Host": "127.0.0.1:8768"}
        if authorized:
            headers["Authorization"] = "Bearer test-token-that-is-long-enough-for-api-auth"
        request = make_mocked_request("GET", path, headers=headers, app=app, transport=LoopbackTransport())
        match = await app.router.resolve(request)
        request._match_info = match
        local_only, authenticate = app.middlewares
        try:
            return await local_only(request, lambda req: authenticate(req, match.handler))
        except web.HTTPException as exc:
            return exc

    denied = await invoke("/api/projects", authorized=False)
    assert denied.status == 401
    projects = await invoke("/api/projects")
    assert projects.status == 200
    assert any(item["id"] == project.project_id for item in json.loads(projects.body)["projects"])
    graph = await invoke(f"/api/graph?q=number.csv&project={project.project_id}&depth=2&limit=32")
    payload = json.loads(graph.body)
    assert graph.status == 200
    assert any(item["label"] == "number.csv" for item in payload["nodes"])
    node = await invoke(f"/api/node?id=task:{task.task_id}")
    detail = json.loads(node.body)
    assert detail["task"]["task_id"] == task.task_id
    assert detail["task"]["files"] == ["number.csv"]
    memory_detail = await invoke(f"/api/node?id=memory:{memory_id}")
    assert json.loads(memory_detail.body)["content"] == "Uses FEM and QM/MD"
    assert tasks.get(task.task_id) is not None
    assert memory.get(memory_id or "").content == "Uses FEM and QM/MD"
    with pytest.raises(sqlite3.OperationalError):
        api_memory.remember(4, "This API must not write")


@pytest.mark.asyncio
async def test_memory_explorer_accepts_the_authenticated_console_session(tmp_path: Path) -> None:
    class WebSessions:
        async def valid_web_session(self, token_hash: str, csrf_hash: str) -> bool:
            return token_hash == _hash("console-session") and csrf_hash == _hash("console-csrf")

    app = create_app(
        "test-token-that-is-long-enough-for-api-auth",
        MemoryStore(tmp_path / "memory.sqlite3"),
        TaskStore(tmp_path / "tasks.sqlite3"),
        web_store=WebSessions(),
    )

    class LoopbackTransport:
        @staticmethod
        def get_extra_info(name: str) -> tuple[str, int] | None:
            return ("127.0.0.1", 12345) if name == "peername" else None

    async def invoke(cookie: str):
        request = make_mocked_request(
            "GET", "/api/projects",
            headers={
                "Host": "127.0.0.1:8768", "Origin": "http://127.0.0.1:8768", "Cookie": cookie,
            },
            app=app, transport=LoopbackTransport(),
        )
        match = await app.router.resolve(request)
        request._match_info = match
        local_only, authenticate = app.middlewares
        try:
            return await local_only(request, lambda req: authenticate(req, match.handler))
        except web.HTTPException as exc:
            return exc

    accepted = await invoke("toothless_web=console-session; toothless_web_csrf=console-csrf")
    assert accepted.status == 200
    rejected = await invoke("toothless_web=console-session")
    assert rejected.status == 401


def test_telegram_callbacks_are_owner_message_bound_and_single_use(tmp_path: Path) -> None:
    store = UpdateStore(tmp_path / "updates.sqlite3")
    payload = store.create_callback("task_approve", "task-" + "a" * 32, 42, 42)
    assert store.consume_callback(payload, owner_id=7, chat_id=42, message_id=100) is None
    assert store.consume_callback(payload, owner_id=42, chat_id=42, message_id=100) is None
    store.bind_callbacks((payload,), 100)
    expected = {"action": "task_approve", "target_id": "task-" + "a" * 32, "data": ""}
    assert store.consume_callback(payload, owner_id=42, chat_id=42, message_id=101) is None
    store.close()
    store = UpdateStore(tmp_path / "updates.sqlite3")
    assert store.consume_callback(payload, owner_id=42, chat_id=42, message_id=100) == expected
    assert store.consume_callback(payload, owner_id=42, chat_id=42, message_id=100) is None
    store.close()


def test_web_run_authorization_is_exact_owner_bound_and_single_use(tmp_path: Path) -> None:
    store = UpdateStore(tmp_path / "updates.sqlite3")
    run = {
        "id": str(uuid.uuid4()), "conversation_id": str(uuid.uuid4()),
        "client_request_id": str(uuid.uuid4()), "objective": "Create a local CSV",
        "state": "awaiting_approval", "permission_scope": "workspace-v1-once",
    }
    assert store.authorize_web_run(run, 42)
    assert store.has_web_run_authorization(run, 42)
    assert not store.has_web_run_authorization(run, 7)
    assert not store.has_web_run_authorization({**run, "objective": "Different action"}, 42)
    assert not store.has_web_run_authorization({**run, "conversation_id": str(uuid.uuid4())}, 42)
    assert store.consume_web_run_authorization(run, 42)
    assert not store.consume_web_run_authorization(run, 42)
    store.close()


@pytest.mark.asyncio
async def test_task_approval_button_is_single_use_and_message_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tasks = TaskStore(tmp_path / "tasks.sqlite3")
    app = TelegramController(
        TelegramConfig("test-token", 42, tmp_path / "updates.sqlite3"), client=client,
        execution_store=SqliteExecutionStore(tmp_path / "executions.sqlite3"), task_store=tasks,
    )
    task, _ = tasks.create_from_update(1, "Reply with exactly READY")
    tasks.create_pending_approval(task.task_id, 42)
    tasks.bind_approval_prompt(task.task_id, 42, 100)
    payload = app.store.create_callback("task_approve", task.task_id, 42, 42)
    app.store.bind_callbacks((payload,), 100)
    started: list[str] = []
    monkeypatch.setattr(app, "_start_task_reply", lambda task_id, _chat_id: started.append(task_id) or "dispatch approved")
    query = {
        "id": "callback-1", "from": {"id": 42}, "data": payload,
        "message": {"message_id": 100, "chat": {"id": 42, "type": "private"}},
    }
    await app._handle({"update_id": 9, "callback_query": query})
    assert started == [task.task_id]
    assert requests.count("/bottest-token/editMessageText") == 1
    await app._handle({"update_id": 9, "callback_query": {**query, "id": "callback-duplicate"}})
    assert started == [task.task_id]
    assert requests.count("/bottest-token/answerCallbackQuery") == 2
    await app.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_web_run_approval_creates_exact_single_use_host_grant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = TelegramController(
        TelegramConfig("test-token", 42, tmp_path / "updates.sqlite3"), client=client,
        execution_store=SqliteExecutionStore(tmp_path / "executions.sqlite3"),
        task_store=TaskStore(tmp_path / "tasks.sqlite3"),
    )
    run: dict[str, object] = {
        "id": str(uuid.uuid4()), "conversation_id": str(uuid.uuid4()),
        "client_request_id": str(uuid.uuid4()), "objective": "Create a local CSV",
        "state": "awaiting_approval", "permission_scope": "workspace-v1-once",
    }

    class Store:
        async def get_agent_run(self, _run_id: uuid.UUID) -> dict[str, object]:
            return run

        async def transition_agent_run(self, _run_id: uuid.UUID, state: str, **_kwargs: object) -> None:
            calls.append(f"state:{state}")
            run["state"] = state

        async def finish_agent_run(self, _run_id: uuid.UUID, state: str) -> None:
            calls.append(f"state:{state}")
            run["state"] = state

        async def close(self) -> None:
            return None

    async def open_store() -> Store:
        return Store()

    monkeypatch.setattr(app, "_open_web_agent_store", open_store)
    payload = app.store.create_callback("web_run_approve", str(run["id"]), 42, 42, ttl_seconds=600)
    app.store.bind_callbacks((payload,), 123)
    callback = {
        "id": "web-approve-1", "from": {"id": 42}, "data": payload,
        "message": {"message_id": 123, "chat": {"id": 42, "type": "private"}},
    }
    await app._handle({"update_id": 501, "callback_query": callback})
    assert run["state"] == "queued"
    assert calls.count("state:queued") == 1
    assert app.store.has_web_run_authorization(run, 42)
    await app._handle({"update_id": 502, "callback_query": {**callback, "id": "web-approve-replay"}})
    assert calls.count("state:queued") == 1
    assert app.store.has_web_run_authorization(run, 42)
    await app.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_schedule_inline_pause_and_resume_recheck_authoritative_state(tmp_path: Path) -> None:
    payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.content:
            payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = TelegramController(
        TelegramConfig("test-token", 42, tmp_path / "updates.sqlite3"), client=client,
        execution_store=SqliteExecutionStore(tmp_path / "executions.sqlite3"),
        task_store=TaskStore(tmp_path / "tasks.sqlite3"),
    )
    zone = ZoneInfo("America/Los_Angeles")
    local_start = (datetime.now(UTC) + timedelta(days=2)).astimezone(zone).replace(tzinfo=None).isoformat()
    schedule = app.schedule_store.create_pending(
        source_update_id=501, owner_id=42, chat_id=42, description="daily research",
        action="research only", timezone="America/Los_Angeles", local_start=local_start,
        recurrence="daily", profile="browser",
    )
    active = app.schedule_store.approve(schedule.schedule_id, owner_id=42, chat_id=42)
    assert active is not None and active.state == "active"
    pause_data = app._new_callback("schedule_pause", schedule.schedule_id, 42)
    app.store.bind_callbacks((pause_data,), 200)
    await app._handle({"update_id": 20, "callback_query": {
        "id": "pause-1", "from": {"id": 42}, "data": pause_data,
        "message": {"message_id": 200, "chat": {"id": 42, "type": "private"}},
    }})
    paused = app.schedule_store.get(schedule.schedule_id, owner_id=42, chat_id=42)
    assert paused is not None and paused.state == "paused"
    edit = next(item for item in reversed(payloads) if "reply_markup" in item)
    resume_data = edit["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert isinstance(resume_data, str)
    await app._handle({"update_id": 21, "callback_query": {
        "id": "resume-1", "from": {"id": 42}, "data": resume_data,
        "message": {"message_id": 200, "chat": {"id": 42, "type": "private"}},
    }})
    resumed = app.schedule_store.get(schedule.schedule_id, owner_id=42, chat_id=42)
    assert resumed is not None and resumed.state == "active"
    await app._handle({"update_id": 22, "callback_query": {
        "id": "pause-stale", "from": {"id": 42}, "data": pause_data,
        "message": {"message_id": 200, "chat": {"id": 42, "type": "private"}},
    }})
    still_active = app.schedule_store.get(schedule.schedule_id, owner_id=42, chat_id=42)
    assert still_active is not None and still_active.state == "active"
    await app.close()
    await client.aclose()


@pytest.mark.asyncio
async def test_source_callback_shows_persisted_urls_and_stale_press_is_safe(tmp_path: Path) -> None:
    payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tasks = TaskStore(tmp_path / "tasks.sqlite3")
    app = TelegramController(
        TelegramConfig("test-token", 42, tmp_path / "updates.sqlite3"), client=client,
        execution_store=SqliteExecutionStore(tmp_path / "executions.sqlite3"), task_store=tasks,
    )
    task, _ = tasks.create_from_update(1, "Research public Python release notes")
    execution_id = "opencode-" + "b" * 32
    tasks.claim_for_dispatch(task.task_id, execution_id)
    tasks.mark_worker_accepted(execution_id)
    tasks.finish_execution(
        execution_id, TaskStatus.SUCCEEDED,
        result="Release details from https://www.python.org/downloads/",
    )
    tasks.record_sources(task.task_id, (("Python downloads", "https://www.python.org/downloads/"),))
    callback = app._new_callback("sources_page", task.task_id, 42, data="0")
    app.store.bind_callbacks((callback,), 300)
    update = {"callback_query": {
        "id": "source-1", "from": {"id": 42}, "data": callback,
        "message": {"message_id": 300, "chat": {"id": 42, "type": "private"}},
    }}
    await app._handle({"update_id": 30, **update})
    edit = next(item for item in payloads if item.get("message_id") == 300)
    keyboard = edit["reply_markup"]["inline_keyboard"]
    assert any(button.get("url") == "https://www.python.org/downloads/" for row in keyboard for button in row)
    assert tasks.get(task.task_id).execution_ids == (execution_id,)
    edits_before_stale = sum(item.get("message_id") == 300 for item in payloads)
    await app._handle({"update_id": 31, **update})
    assert sum(item.get("message_id") == 300 for item in payloads) == edits_before_stale
    await app.close()
    await client.aclose()
