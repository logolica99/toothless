"""Authenticated localhost-only API and static UI for the host memory graph."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, TypedDict, cast
from urllib.parse import urlsplit

from aiohttp import web
from argon2 import PasswordHasher
from argon2 import exceptions as argon2_errors

from nanobot.personal_agent.blog_setup import (
    MAX_SECRET_CHARS,
    BlogProviderClient,
    BlogSetupStore,
    CredentialVault,
    MacOSKeychainVault,
    ProviderError,
)
from nanobot.personal_agent.execution_wakeup import wake_dispatcher
from nanobot.personal_agent.guest_telemetry import read_guest_telemetry
from nanobot.personal_agent.memory_store import (
    EntityType,
    GraphEntity,
    GraphRelationship,
    GraphSearchResult,
    MemoryStore,
)
from nanobot.personal_agent.remote_sessions import RemoteSessionStore
from nanobot.personal_agent.runtime_lock import acquire_web_lock
from nanobot.personal_agent.supabase_store import SupabaseWebStore, owner_uuid
from nanobot.personal_agent.task_store import TaskStore
from nanobot.personal_agent.web_console_config import TITLE_MODEL, WebConsoleConfig
from nanobot.personal_agent.web_host_state import WebHostStateStore
from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig
from nanobot.personal_agent.worker_readiness import worker_readiness
from nanobot.personal_agent.worker_supervisor import read_status as worker_supervisor_status
from nanobot.personal_agent.worker_supervisor import request_worker_start

LOGGER = logging.getLogger("toothless.memory_explorer")
STATIC_ROOT = Path(__file__).with_name("memory_explorer_static")
MAX_QUERY = 200
MAX_GRAPH_NODES = 64
_ALLOWED_TYPES = {item.value for item in EntityType}
_TOKEN_KEY = web.AppKey("token", str)
_MEMORY_STORE_KEY = web.AppKey("memory_store", MemoryStore)
_TASK_STORE_KEY = web.AppKey("task_store", TaskStore)
_SESSION_KEY = web.AppKey("sessions", dict[str, tuple[float, int]])
_BLOG_CSRF_KEY = web.AppKey("blog_csrf", dict[str, str])
_BLOG_STORE_KEY = web.AppKey("blog_store", object)
_BLOG_VAULT_KEY = web.AppKey("blog_vault", object)
_APP_CSRF_KEY = web.AppKey("app_csrf", dict[str, str])


@dataclass(slots=True)
class _WebStoreRuntime:
    store: object | None
    state: str


_WEB_RUNTIME_KEY = web.AppKey("web_store_runtime", _WebStoreRuntime)
_WEB_VAULT_KEY = web.AppKey("web_vault", object)
_WEB_OWNER_KEY = web.AppKey("web_owner", object)
_WEB_CONFIG_KEY = web.AppKey("web_config", object)
_WEB_PERSISTENT_SESSION = web.RequestKey[bool]("web_persistent_session")
_WEB_SESSION_VALIDATION_MS = web.RequestKey[int]("web_session_validation_ms")
_WEB_HOST_STATE_KEY = web.AppKey("web_host_state", WebHostStateStore)
_WEB_AUTHORIZATION_OWNER_KEY = web.AppKey("web_authorization_owner", int)
_WEB_EXECUTION_POLICY_KEY = web.AppKey("web_execution_policy", object)
REMOTE_ORIGIN = os.environ.get(
    "TOOTHLESS_REMOTE_ORIGIN", "https://toothless.invalid"
).rstrip("/")
REMOTE_BASE_PATH = os.environ.get("TOOTHLESS_MEMORY_BASE_PATH", "/memory").rstrip("/")
REMOTE_SESSION_SECONDS = 1800
WEB_SESSION_SECONDS = 12 * 60 * 60
_PASSWORDS = PasswordHasher()
_DUMMY_PASSWORD_HASH = _PASSWORDS.hash(secrets.token_urlsafe(32))
_WEB_USERNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{2,63}$")
_WEB_STORE_RETRY_SECONDS = 5
_SYSTEM_STATUS_CACHE_KEY = web.AppKey("system_status_cache", dict[str, Any])
_SYSTEM_STATUS_LOCK_KEY = web.AppKey("system_status_lock", asyncio.Lock)


class _GuestTelemetryCache(TypedDict):
    updated_at: float
    last_attempt_at: float
    payload: dict[str, int | float | list[float]] | None
    task: asyncio.Task[None] | None


_GUEST_TELEMETRY_CACHE_KEY = web.AppKey("guest_telemetry_cache", _GuestTelemetryCache)


def _record_approval_database_metrics(
    host_state: WebHostStateStore, run_id: uuid.UUID, phase: str, metrics: dict[str, int],
) -> None:
    metric_stages = {
        "connection_acquire_ms": "connection_acquire",
        "transaction_begin_ms": "transaction_begin",
        "owner_session_setup_ms": "owner_session_setup",
        "sql_round_trip_wall_ms": "sql_round_trip_wall",
        "transaction_commit_ms": "transaction_commit",
    }
    for metric, suffix in metric_stages.items():
        if metric in metrics:
            host_state.record_web_run_duration(
                str(run_id), f"approval_supabase_{phase}_{suffix}", metrics[metric],
            )


def _run_timing_breakdown(stages: dict[str, float]) -> dict[str, float]:
    pairs = {
        "approval_processing_seconds": ("approval_received", "approval_persisted"),
        "queued_to_dispatching_seconds": ("run_queued", "run_claimed"),
        "queued_to_running_seconds": ("run_queued", "worker_acknowledged"),
        "dispatching_to_running_seconds": ("run_claimed", "worker_acknowledged"),
        "worker_startup_seconds": ("worker_connection_established", "worker_acknowledged"),
        "opencode_startup_seconds": ("worker_acknowledged", "opencode_started"),
        "time_to_first_activity_seconds": ("opencode_started", "opencode_first_event"),
        "time_to_first_output_seconds": ("opencode_started", "assistant_first_output"),
        "execution_runtime_seconds": ("opencode_started", "execution_completed"),
        "result_persistence_seconds": ("execution_completed", "final_result_persisted"),
        "execution_to_final_persistence_seconds": ("opencode_started", "final_result_persisted"),
    }
    return {
        label: round(stages[end] - stages[start], 3)
        for label, (start, end) in pairs.items()
        if start in stages and end in stages and stages[end] >= stages[start]
    }


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * percentile + .5)))
    return round(ordered[index], 3)


class _WebStoreLifecycle(Protocol):
    async def connect(self) -> None: ...

    async def verify_schema(self) -> None: ...

    async def close(self) -> None: ...


async def _maintain_web_store_connection(
    app: web.Application, store: _WebStoreLifecycle, *, retry_seconds: float = _WEB_STORE_RETRY_SECONDS,
) -> None:
    """Keep the configured store available after temporary startup/network failures."""
    delay = retry_seconds
    while True:
        await asyncio.sleep(delay)
        try:
            await store.connect()
            await store.verify_schema()
        except Exception as exc:
            runtime = app[_WEB_RUNTIME_KEY]
            runtime.store = None
            runtime.state = f"retrying:{type(exc).__name__}"
            LOGGER.warning("Supabase web store unavailable; retrying (error_type=%s)", type(exc).__name__)
            try:
                await store.close()
            except Exception as close_exc:
                LOGGER.warning("Supabase web store cleanup failed (error_type=%s)", type(close_exc).__name__)
            delay = min(delay * 2, 60)
            continue
        runtime = app[_WEB_RUNTIME_KEY]
        runtime.store = store
        runtime.state = "connected"
        return


async def _connect_web_store_once(app: web.Application, store: _WebStoreLifecycle) -> bool:
    try:
        await store.connect()
        await store.verify_schema()
    except Exception as exc:
        runtime = app[_WEB_RUNTIME_KEY]
        runtime.store = None
        runtime.state = f"retrying:{type(exc).__name__}"
        LOGGER.warning("Supabase web store unavailable; retrying (error_type=%s)", type(exc).__name__)
        try:
            await store.close()
        except Exception as close_exc:
            LOGGER.warning("Supabase web store cleanup failed (error_type=%s)", type(close_exc).__name__)
        return False
    runtime = app[_WEB_RUNTIME_KEY]
    runtime.store = store
    runtime.state = "connected"
    return True


async def _connect_web_store_in_background(
    app: web.Application, store: _WebStoreLifecycle, *, retry_seconds: float,
) -> None:
    """Connect independently of HTTP listener startup, retrying temporary failures."""
    if not await _connect_web_store_once(app, store):
        await _maintain_web_store_connection(app, store, retry_seconds=retry_seconds)


def _install_web_store_lifecycle(
    app: web.Application, store: _WebStoreLifecycle, *, retry_seconds: float = _WEB_STORE_RETRY_SECONDS,
) -> None:
    retry_task: asyncio.Task[None] | None = None
    runtime = app[_WEB_RUNTIME_KEY]
    runtime.store = None
    runtime.state = "connecting"

    async def connect_web_store(_app: web.Application) -> None:
        nonlocal retry_task
        if runtime.store is store and runtime.state == "connected":
            return
        if retry_task is not None and not retry_task.done():
            return
        # Do not make the listener wait on remote database TLS/auth/schema
        # checks. The console has an explicit unavailable state and can
        # serve its login/setup pages while the managed store reconnects.
        retry_task = asyncio.create_task(
            _connect_web_store_in_background(_app, store, retry_seconds=retry_seconds),
            name="toothless-web-store-connect",
        )

    async def close_web_store(_app: web.Application) -> None:
        if retry_task is not None:
            retry_task.cancel()
            await asyncio.gather(retry_task, return_exceptions=True)
        await store.close()

    app.on_startup.append(connect_web_store)
    app.on_cleanup.append(close_web_store)


def _task_store_path() -> Path:
    raw = os.environ.get("TOOTHLESS_WEB_TASK_DB") or os.environ.get("TOOTHLESS_TASK_DB")
    if raw:
        return Path(raw).expanduser()
    update_path = Path(os.environ.get(
        "TOOTHLESS_TELEGRAM_DB", "~/.local/share/toothless/telegram/updates.sqlite3"
    )).expanduser()
    return update_path.parent / "tasks.sqlite3"


def _load_web_console_runtime(
    web_config: WebConsoleConfig, owner_raw: str,
) -> tuple[CredentialVault | None, uuid.UUID | None, SupabaseWebStore | None, str]:
    """Load the DB runtime independently from optional legacy Keychain support."""
    try:
        web_vault: CredentialVault | None = MacOSKeychainVault(service=b"com.toothless.supabase")
    except (OSError, RuntimeError, ValueError) as exc:
        LOGGER.warning("Legacy Supabase Keychain migration unavailable (error_type=%s)", type(exc).__name__)
        web_vault = None

    web_owner = owner_uuid(int(owner_raw)) if owner_raw.isdigit() else None
    web_store: SupabaseWebStore | None = None
    state = "missing_dsn_or_owner"
    try:
        runtime_dsn = web_config.get_dsn()
        if runtime_dsn and web_owner is not None:
            web_store = SupabaseWebStore(runtime_dsn, web_owner, ssl_context=web_config.create_ssl_context())
            state = "configured"
    except (OSError, RuntimeError, ValueError, PermissionError) as exc:
        LOGGER.warning("Owner-only web console configuration is unavailable (error_type=%s)", type(exc).__name__)
        state = f"configuration_error:{type(exc).__name__}"
    return web_vault, web_owner, web_store, state


def _web_console_owner_raw(runtime_config: WebRuntimeConfig | None) -> str:
    if runtime_config is not None:
        return str(runtime_config.owner_id)
    return os.environ.get("TOOTHLESS_OWNER_ID", "")


def create_app(
    token: str, memory_store: MemoryStore, task_store: TaskStore,
    *, remote_store: RemoteSessionStore | None = None, remote_origin: str = REMOTE_ORIGIN,
    base_path: str = REMOTE_BASE_PATH, blog_store: BlogSetupStore | None = None,
    blog_vault: CredentialVault | None = None, blog_provider: BlogProviderClient | None = None,
    web_store: SupabaseWebStore | None = None, web_vault: CredentialVault | None = None,
    web_owner: Any = None, web_config: WebConsoleConfig | None = None,
    web_store_state: str = "not_configured",
    web_execution_policy: str | None = None,
    web_host_state: WebHostStateStore | None = None,
    authorization_owner_id: int | None = None,
) -> web.Application:
    if web_execution_policy not in {None, "vm-autonomous-v1"}:
        raise ValueError("unsupported web execution policy")
    title_model = web_config.get_title_model() if web_config is not None else TITLE_MODEL
    if len(token) < 32:
        raise ValueError("explorer token must contain at least 32 characters")
    app = web.Application(client_max_size=16 * 1024)
    app[_TOKEN_KEY] = token
    app[_MEMORY_STORE_KEY] = memory_store
    app[_TASK_STORE_KEY] = task_store
    app[_SESSION_KEY] = {}
    app[_BLOG_CSRF_KEY] = {}
    app[_BLOG_STORE_KEY] = blog_store
    app[_BLOG_VAULT_KEY] = blog_vault
    app[_APP_CSRF_KEY] = {}
    app[_WEB_RUNTIME_KEY] = _WebStoreRuntime(
        store=web_store, state="connecting" if web_store is not None else web_store_state,
    )
    app[_WEB_VAULT_KEY] = web_vault
    app[_WEB_OWNER_KEY] = web_owner
    app[_WEB_CONFIG_KEY] = web_config
    if web_host_state is not None:
        app[_WEB_HOST_STATE_KEY] = web_host_state
    app[_WEB_AUTHORIZATION_OWNER_KEY] = authorization_owner_id or 0
    app[_WEB_EXECUTION_POLICY_KEY] = web_execution_policy
    app[_SYSTEM_STATUS_CACHE_KEY] = {"updated_at": 0.0, "payload": None}
    app[_SYSTEM_STATUS_LOCK_KEY] = asyncio.Lock()
    telemetry_cache: _GuestTelemetryCache = {
        "updated_at": 0.0, "last_attempt_at": 0.0, "payload": None, "task": None,
    }
    app[_GUEST_TELEMETRY_CACHE_KEY] = telemetry_cache

    heartbeat_task: asyncio.Task[None] | None = None
    if web_host_state is not None:
        service_started_at = time.time()

        async def start_web_heartbeat(_app: web.Application) -> None:
            nonlocal heartbeat_task
            web_host_state.record_system_event(
                f"web:start:{os.getpid()}:{int(service_started_at)}", "web", "service_start",
                "Web service started", occurred_at=service_started_at,
            )
            web_host_state.record_service_heartbeat("web", os.getpid(), now=service_started_at,
                                                    metadata={"profile": "memory-explorer"})

            async def heartbeat_loop() -> None:
                while True:
                    await asyncio.sleep(5)
                    web_host_state.record_service_heartbeat(
                        "web", os.getpid(), metadata={"profile": "memory-explorer"},
                    )

            heartbeat_task = asyncio.create_task(heartbeat_loop(), name="toothless-web-heartbeat")

        async def stop_web_heartbeat(_app: web.Application) -> None:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            web_host_state.record_system_event(
                f"web:stop:{os.getpid()}:{int(time.time())}", "web", "service_stop", "Web service stopped",
            )

        app.on_startup.append(start_web_heartbeat)
        app.on_cleanup.append(stop_web_heartbeat)

    async def close_guest_telemetry(_app: web.Application) -> None:
        telemetry_task = app[_GUEST_TELEMETRY_CACHE_KEY]["task"]
        if telemetry_task is not None and not telemetry_task.done():
            telemetry_task.cancel()
            await asyncio.gather(telemetry_task, return_exceptions=True)

    app.on_cleanup.append(close_guest_telemetry)
    def schedule_title_if_first(conversation_id: uuid.UUID, content: str, admission: dict[str, Any]) -> bool:
        if admission.get("first_user_message") is not True or web_config is None:
            return False
        host_state = app.get(_WEB_HOST_STATE_KEY)
        if host_state is None:
            return False
        return host_state.claim_title_attempt(str(conversation_id), title_model, content[:600]) is not None
    base_path = base_path.rstrip("/") if remote_store is not None else ""

    @web.middleware
    async def local_only(request: web.Request, handler: Any) -> web.StreamResponse:
        peer = request.transport.get_extra_info("peername") if request.transport else None
        try:
            if not peer or not ipaddress.ip_address(peer[0]).is_loopback:
                raise web.HTTPForbidden(text="localhost access only")
        except ValueError as exc:
            raise web.HTTPForbidden(text="localhost access only") from exc
        host_header = request.headers.get("Host", "")
        host = host_header.split(":", 1)[0].strip("[]").lower()
        remote_host = urlsplit(remote_origin).netloc.lower()
        if host not in {"127.0.0.1", "localhost", "::1"} and host_header.lower() != remote_host:
            raise web.HTTPMisdirectedRequest(text="invalid host")
        origin = request.headers.get("Origin")
        local_origins = {f"http://{host_header}", "http://localhost:8768", "http://127.0.0.1:8768"}
        if origin and origin not in local_origins | {remote_origin}:
            raise web.HTTPForbidden(text="cross-origin requests are not allowed")
        response = await handler(request)
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    app.middlewares.append(local_only)

    def require_same_origin(request: web.Request) -> None:
        origin = request.headers.get("Origin")
        allowed = {remote_origin, f"http://{request.headers.get('Host', '')}", "http://localhost:8768", "http://127.0.0.1:8768"}
        if origin not in allowed:
            raise web.HTTPForbidden(text="same-origin request required")

    @web.middleware
    async def authenticate(request: web.Request, handler: Any) -> web.StreamResponse:
        path = _local_path(request.path, base_path)
        if path is None:
            raise web.HTTPNotFound()
        if path.startswith("/app/api/"):
            if path in {"/app/api/auth/login", "/app/api/auth/bootstrap", "/app/api/auth/session"}:
                return await handler(request)
            supplied = request.cookies.get("toothless_web", "")
            csrf_cookie = request.cookies.get("toothless_web_csrf", "")
            token_hash = _hash(supplied) if supplied else ""
            store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
            validation_started = asyncio.get_running_loop().time()
            persistent_session = bool(
                supplied and csrf_cookie and store is not None
                and await store.valid_web_session(token_hash, _hash(csrf_cookie))
            )
            request[_WEB_SESSION_VALIDATION_MS] = int(
                (asyncio.get_running_loop().time() - validation_started) * 1000
            )
            session = app[_SESSION_KEY].get(token_hash) if supplied else None
            generation = remote_store.epoch() if remote_store is not None else 0
            legacy_session = bool(session and session[0] > time.time() and session[1] == generation)
            if not persistent_session and not legacy_session:
                raise web.HTTPUnauthorized()
            request[_WEB_PERSISTENT_SESSION] = persistent_session
        elif path.startswith("/api/"):
            supplied = request.headers.get("Authorization", "")
            cookie = request.cookies.get("toothless_memory", "")
            session = app[_SESSION_KEY].get(_hash(cookie)) if cookie else None
            generation = remote_store.epoch() if remote_store is not None else 0
            if session and (session[0] <= time.time() or session[1] != generation):
                app[_SESSION_KEY].pop(_hash(cookie), None)
                session = None
            bearer_ok = supplied.startswith("Bearer ") and hmac.compare_digest(supplied[7:], app[_TOKEN_KEY])
            remote_request = request.headers.get("Origin") == remote_origin
            web_cookie = request.cookies.get("toothless_web", "")
            web_csrf = request.cookies.get("toothless_web_csrf", "")
            web_session_ok = False
            if web_cookie and web_csrf:
                web_hash = _hash(web_cookie)
                store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
                if store is not None:
                    web_session_ok = await store.valid_web_session(web_hash, _hash(web_csrf))
                if not web_session_ok:
                    legacy_web = app[_SESSION_KEY].get(web_hash)
                    web_session_ok = bool(
                        legacy_web and legacy_web[0] > time.time() and legacy_web[1] == generation
                        and hmac.compare_digest(app[_APP_CSRF_KEY].get(web_hash, ""), web_csrf)
                    )
            if not session and not web_session_ok and not (bearer_ok and not remote_request):
                raise web.HTTPUnauthorized()
        if path.startswith("/blog-setup/api/"):
            supplied = request.cookies.get("toothless_blog_setup", "")
            session = app[_SESSION_KEY].get(_hash(supplied)) if supplied else None
            generation = remote_store.epoch() if remote_store is not None else 0
            if not session or session[0] <= time.time() or session[1] != generation:
                raise web.HTTPUnauthorized()
        return await handler(request)

    app.middlewares.append(authenticate)

    async def index(_request: web.Request) -> web.Response:
        content = (STATIC_ROOT / "index.html").read_text(encoding="utf-8")
        content = content.replace("__BASE_PATH__", base_path)
        return web.Response(text=content, content_type="text/html")

    async def web_console_page(_request: web.Request) -> web.Response:
        content = (STATIC_ROOT / "web_console.html").read_text(encoding="utf-8")
        content = content.replace("__BASE_PATH__", base_path)
        return web.Response(text=content, content_type="text/html")

    async def status_page(_request: web.Request) -> web.Response:
        content = (STATIC_ROOT / "status.html").read_text(encoding="utf-8")
        content = content.replace("__BASE_PATH__", base_path)
        return web.Response(text=content, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def web_console_chat_page(request: web.Request) -> web.Response:
        try:
            uuid.UUID(request.match_info["conversation_id"])
        except ValueError:
            raise web.HTTPNotFound(text="conversation was not found") from None
        return await web_console_page(request)

    async def web_console_setup_page(_request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(
                text="Supabase runtime connection is not ready",
                headers={"X-Toothless-Store-State": app[_WEB_RUNTIME_KEY].state},
            )
        if await store.has_admin():
            raise web.HTTPNotFound(text="Administrator setup is already complete")
        content = (STATIC_ROOT / "web_console_setup.html").read_text(encoding="utf-8")
        content = content.replace("__BASE_PATH__", base_path)
        return web.Response(text=content, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def static_asset(request: web.Request) -> web.FileResponse:
        name = request.match_info["name"]
        if name not in {"carbon.css", "app.js", "app.css", "app-extras.css", "cytoscape.umd.js", "CYTOSCAPE-LICENSE.txt", "blog_setup.js", "blog_setup.css", "web_console.js", "web_console.css", "web_console_setup.js", "toothless-pet.js", "marked.umd.js", "MARKED-LICENSE.md", "status.js", "status.css"}:
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC_ROOT / name)

    def entity_json(entity: GraphEntity) -> dict[str, str]:
        return {
            "id": entity.entity_id, "type": entity.entity_type.value, "label": entity.label,
            "state": entity.state.value, "source_type": entity.source_type, "source_id": entity.source_id,
            "created_at": entity.created_at, "updated_at": entity.updated_at,
        }

    def relationship_json(edge: GraphRelationship) -> dict[str, str]:
        return {
            "id": edge.relationship_id, "source": edge.source_entity_id,
            "target": edge.target_entity_id, "type": edge.relationship_type.value,
            "source_type": edge.source_type, "source_id": edge.source_id,
            "created_at": edge.created_at, "updated_at": edge.updated_at,
        }

    def graph_json(result: Any, *, type_filter: str = "") -> dict[str, object]:
        entities = (*result.matched, *result.connected)
        if type_filter:
            entities = tuple(entity for entity in entities if entity.entity_type.value == type_filter)
        ids = {entity.entity_id for entity in entities}
        edges = tuple(edge for edge in result.relationships if edge.source_entity_id in ids and edge.target_entity_id in ids)
        return {
            "nodes": [entity_json(entity) for entity in entities],
            "edges": [relationship_json(edge) for edge in edges],
            "source_ids": list(result.source_ids[:64]),
            "bounded": True,
        }

    async def projects(_request: web.Request) -> web.Response:
        rows = [item for item in memory_store.graph_entities(limit=500) if item.entity_type is EntityType.PROJECT]
        payload: list[dict[str, str]] = []
        for row in rows:
            project = memory_store.get_project(row.external_id)
            if project is not None:
                payload.append({"id": project.project_id, "name": project.name, "description": project.description})
        return web.json_response({"projects": payload[:100]})

    async def graph(request: web.Request) -> web.Response:
        query = request.query.get("q", "")[:MAX_QUERY]
        type_filter = request.query.get("type", "")
        project_id = request.query.get("project", "")
        depth = _bounded_int(request.query.get("depth", "2"), 1, 3, 2)
        limit = _bounded_int(request.query.get("limit", "32"), 1, MAX_GRAPH_NODES, 32)
        if type_filter and type_filter not in _ALLOWED_TYPES:
            raise web.HTTPBadRequest(text="unsupported entity filter")
        if project_id:
            project = memory_store.get_project(project_id)
            if project is None:
                raise web.HTTPBadRequest(text="unknown project filter")
            base = memory_store.graph_search(project.name, max_depth=3, max_nodes=limit)
            entities = (*base.matched, *base.connected)
            if query.strip():
                terms = set(re.findall(r"[\w-]+", query.casefold()))
                matches = tuple(
                    item for item in entities
                    if terms <= set(re.findall(r"[\w-]+", item.label.casefold()))
                )
                included = {item.entity_id: item for item in matches}
                frontier = set(included)
                relationships: dict[str, GraphRelationship] = {}
                available = {item.entity_id: item for item in entities}
                for _ in range(depth):
                    if not frontier or len(included) >= limit:
                        break
                    next_frontier: set[str] = set()
                    for edge in base.relationships:
                        if edge.source_entity_id not in frontier and edge.target_entity_id not in frontier:
                            continue
                        relationships[edge.relationship_id] = edge
                        for entity_id in (edge.source_entity_id, edge.target_entity_id):
                            if entity_id in included or entity_id not in available or len(included) >= limit:
                                continue
                            included[entity_id] = available[entity_id]
                            next_frontier.add(entity_id)
                    frontier = next_frontier
                result = GraphSearchResult(
                    matches, tuple(item for key, item in included.items() if key not in {m.entity_id for m in matches}),
                    tuple(relationships.values()), tuple(base.source_ids[:64]),
                )
            else:
                result = base
        elif query.strip():
            result = memory_store.graph_search(query, max_depth=depth, max_nodes=limit)
        else:
            result = memory_store.graph_search("mechanochemistry", max_depth=depth, max_nodes=limit)
        payload = graph_json(result, type_filter=type_filter)
        if project_id:
            # Keep only the selected project and nodes reached from its bounded neighborhood.
            payload["project_id"] = project_id
        return web.json_response(payload)

    async def expand(request: web.Request) -> web.Response:
        entity_id = request.query.get("id", "")
        result = memory_store.graph_expand(entity_id, max_nodes=_bounded_int(request.query.get("limit", "24"), 1, 64, 24))
        if not result.matched:
            raise web.HTTPNotFound(text="graph node was not found")
        return web.json_response(graph_json(result))

    async def node(request: web.Request) -> web.Response:
        entity_id = request.query.get("id", "")
        entity = memory_store.graph_entity(entity_id)
        if entity is None:
            raise web.HTTPNotFound(text="graph node was not found")
        detail: dict[str, object] = {"entity": entity_json(entity)}
        if entity.entity_type is EntityType.PROJECT:
            project = memory_store.get_project(entity.external_id)
            if project:
                detail["description"] = project.description
        elif entity.entity_type is EntityType.MEMORY:
            memory = memory_store.get(entity.external_id)
            if memory and memory.deleted_at is None:
                detail["content"] = memory.content
                detail["references"] = [
                    {"type": kind, "id": reference_id, "label": label}
                    for kind, reference_id, label in memory_store.references(memory.memory_id)[:20]
                ]
                detail["history"] = [
                    {"id": record.memory_id, "kind": record.kind, "content": record.content,
                     "state": "superseded" if record.superseded_by else "current", "source_id": record.source_id,
                     "updated_at": record.updated_at}
                    for record in memory_store.graph_history(memory.memory_id)[:16]
                ]
        elif entity.entity_type is EntityType.TASK:
            task = task_store.get(entity.external_id)
            if task:
                detail["task"] = {
                    "task_id": task.task_id, "status": task.status.value,
                    "request": task.request[:500], "created_at": task.created_at.isoformat(),
                    "updated_at": task.updated_at.isoformat(),
                    "files": [item.filename for item in task.attachments[:20]],
                    "artifacts": [item.filename for item in task_store.list_artifacts(task.task_id)[:20]],
                    "execution_ids": list(task.execution_ids[:8]),
                }
        neighborhood = memory_store.graph_expand(entity_id, max_nodes=24)
        detail["relationships"] = [relationship_json(edge) for edge in neighborhood.relationships[:48]]
        detail["related"] = [entity_json(item) for item in neighborhood.connected[:24]]
        detail["source_ids"] = list(neighborhood.source_ids[:64])
        return web.json_response(detail)

    async def authorize(request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in {remote_origin, f"http://{request.headers.get('Host', '')}", "http://localhost:8768", "http://127.0.0.1:8768"}:
            raise web.HTTPForbidden(text="same-origin login required")
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        code = data.get("code", "")
        remote_ok = isinstance(code, str) and remote_store is not None and remote_store.consume("memory", code)
        legacy_ok = isinstance(code, str) and hmac.compare_digest(code, app[_TOKEN_KEY])
        if not remote_ok and not legacy_ok:
            raise web.HTTPUnauthorized(text="one-time access code is invalid or expired")
        session_token = secrets.token_urlsafe(32)
        generation = remote_store.epoch() if remote_store is not None else 0
        app[_SESSION_KEY][_hash(session_token)] = (time.time() + REMOTE_SESSION_SECONDS, generation)
        response = web.json_response({"ok": True})
        is_remote = origin == remote_origin
        response.set_cookie(
            "toothless_memory", session_token, httponly=True, secure=is_remote, samesite="Strict",
            path=base_path + "/" if is_remote else "/", max_age=REMOTE_SESSION_SECONDS,
        )
        return response

    async def web_console_authorize(request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in {remote_origin, f"http://{request.headers.get('Host', '')}", "http://localhost:8768", "http://127.0.0.1:8768"}:
            raise web.HTTPForbidden(text="same-origin login required")
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        code = data.get("code", "")
        if not isinstance(code, str) or remote_store is None or not remote_store.consume("web_console", code):
            raise web.HTTPUnauthorized(text="one-time web console code is invalid or expired")
        old_token = request.cookies.get("toothless_web", "")
        if old_token:
            old_hash = _hash(old_token)
            store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
            if store is not None:
                await store.revoke_web_session(old_hash)
            app[_SESSION_KEY].pop(old_hash, None)
            app[_APP_CSRF_KEY].pop(old_hash, None)
        session_token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        generation = remote_store.epoch()
        session_hash = _hash(session_token)
        app[_SESSION_KEY][session_hash] = (time.time() + REMOTE_SESSION_SECONDS, generation)
        app[_APP_CSRF_KEY][session_hash] = csrf
        response = web.json_response({"ok": True})
        is_remote = origin == remote_origin
        response.set_cookie("toothless_web", session_token, httponly=True, secure=is_remote,
                            samesite="Strict", path=base_path + "/" if is_remote else "/",
                            max_age=REMOTE_SESSION_SECONDS)
        response.set_cookie("toothless_web_csrf", csrf, httponly=False, secure=is_remote,
                            samesite="Strict", path=base_path + "/" if is_remote else "/",
                            max_age=REMOTE_SESSION_SECONDS)
        return response

    async def web_auth_session(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        authenticated = False
        if store is not None:
            token = request.cookies.get("toothless_web", "")
            csrf = request.cookies.get("toothless_web_csrf", "")
            if token and csrf:
                authenticated = await store.valid_web_session(_hash(token), _hash(csrf))
        if not authenticated:
            token = request.cookies.get("toothless_web", "")
            legacy = app[_SESSION_KEY].get(_hash(token)) if token else None
            generation = remote_store.epoch() if remote_store is not None else 0
            authenticated = bool(legacy and legacy[0] > time.time() and legacy[1] == generation)
        return web.json_response({
            "authenticated": authenticated,
            "storage": "connected" if store is not None else "not_configured",
            "administrator_configured": await store.has_admin() if store is not None else False,
        })

    async def web_auth_login(request: web.Request) -> web.Response:
        require_same_origin(request)
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        owner = cast(uuid.UUID | None, app[_WEB_OWNER_KEY])
        if store is None or owner is None:
            raise web.HTTPServiceUnavailable(text="Supabase authentication storage is unavailable")
        if request.content_length is None or request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        username = data.get("username", "")
        password = data.get("password", "")
        username = username.strip() if isinstance(username, str) else ""
        password = password if isinstance(password, str) else ""
        normalized = username.casefold()
        username_key = hashlib.sha256(normalized.encode("utf-8")[:256]).hexdigest()
        if await store.login_is_limited(username_key):
            raise web.HTTPUnauthorized(text="Username or password is incorrect")
        stored_hash = await store.admin_password_hash(normalized)
        checked_hash = stored_hash or _DUMMY_PASSWORD_HASH
        valid = False
        try:
            valid = len(password) <= 1024 and await asyncio.to_thread(_PASSWORDS.verify, checked_hash, password)
        except (argon2_errors.VerificationError, argon2_errors.InvalidHashError, ValueError):
            valid = False
        if not stored_hash or not valid:
            await store.record_login_failure(username_key)
            raise web.HTTPUnauthorized(text="Username or password is incorrect")
        await store.record_login_success(username_key)
        response = await _persistent_login_response(request, store)
        return response

    async def web_auth_bootstrap(request: web.Request) -> web.Response:
        require_same_origin(request)
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        owner = cast(uuid.UUID | None, app[_WEB_OWNER_KEY])
        if store is None or owner is None or remote_store is None:
            raise web.HTTPServiceUnavailable(text="Supabase setup and owner authorization are required")
        if request.content_length is None or request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        code, username, password = data.get("code"), data.get("username"), data.get("password")
        if (not isinstance(code, str) or not remote_store.consume("web_console", code)
                or not isinstance(username, str) or not isinstance(password, str)):
            raise web.HTTPUnauthorized(text="Owner setup authorization is invalid or expired")
        username = username.strip()
        normalized = username.casefold()
        if not _WEB_USERNAME.fullmatch(username) or not 12 <= len(password) <= 1024:
            raise web.HTTPBadRequest(text="Choose a valid username and a password of at least 12 characters")
        password_hash = await asyncio.to_thread(_PASSWORDS.hash, password)
        created = await store.bootstrap_admin(username, normalized, password_hash)
        if not created:
            raise web.HTTPConflict(text="Administrator setup is already complete")
        return await _persistent_login_response(request, store)

    async def web_auth_logout(request: web.Request) -> web.Response:
        require_web_csrf(request)
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        token = request.cookies.get("toothless_web", "")
        session_hash = _hash(token) if token else ""
        if store is not None and request.get(_WEB_PERSISTENT_SESSION, False):
            await store.revoke_web_session(session_hash)
        else:
            app[_SESSION_KEY].pop(session_hash, None)
            app[_APP_CSRF_KEY].pop(session_hash, None)
        return _clear_web_cookies(request, web.json_response({"ok": True}))

    async def web_auth_logout_all(request: web.Request) -> web.Response:
        require_web_csrf(request)
        if not request.get(_WEB_PERSISTENT_SESSION, False):
            raise web.HTTPForbidden(text="Password-authenticated session required")
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Supabase authentication storage is unavailable")
        await store.revoke_all_web_sessions()
        return _clear_web_cookies(request, web.json_response({"ok": True}))

    async def web_auth_password_change(request: web.Request) -> web.Response:
        require_web_csrf(request)
        if not request.get(_WEB_PERSISTENT_SESSION, False):
            raise web.HTTPForbidden(text="Password-authenticated session required")
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Supabase authentication storage is unavailable")
        if request.content_length is None or request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        current, replacement = data.get("current_password"), data.get("new_password")
        credentials = await store.admin_credentials()
        valid = False
        if credentials and isinstance(current, str) and len(current) <= 1024:
            try:
                valid = await asyncio.to_thread(_PASSWORDS.verify, credentials[1], current)
            except (argon2_errors.VerificationError, argon2_errors.InvalidHashError, ValueError):
                valid = False
        if not valid:
            raise web.HTTPUnauthorized(text="Current password is incorrect")
        if not isinstance(replacement, str) or not 12 <= len(replacement) <= 1024:
            raise web.HTTPBadRequest(text="New password must contain at least 12 characters")
        password_hash = await asyncio.to_thread(_PASSWORDS.hash, replacement)
        await store.change_admin_password(password_hash)
        return await _persistent_login_response(request, store, replace_existing=False)

    def _clear_web_cookies(request: web.Request, response: web.Response) -> web.Response:
        is_remote = request.headers.get("Origin") == remote_origin
        path = base_path + "/" if is_remote else "/"
        response.del_cookie("toothless_web", path=path, secure=is_remote, httponly=True, samesite="Strict")
        response.del_cookie("toothless_web_csrf", path=path, secure=is_remote, samesite="Strict")
        return response

    async def _persistent_login_response(
        request: web.Request, store: SupabaseWebStore, *, replace_existing: bool = True,
    ) -> web.Response:
        old_token = request.cookies.get("toothless_web", "")
        if old_token and replace_existing:
            old_hash = _hash(old_token)
            if request.get(_WEB_PERSISTENT_SESSION, False):
                await store.revoke_web_session(old_hash)
            app[_SESSION_KEY].pop(old_hash, None)
            app[_APP_CSRF_KEY].pop(old_hash, None)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        await store.create_web_session(
            _hash(token), _hash(csrf), datetime.now(UTC) + timedelta(seconds=WEB_SESSION_SECONDS),
        )
        response = web.json_response({"ok": True, "expires_in": WEB_SESSION_SECONDS})
        is_remote = request.headers.get("Origin") == remote_origin
        path = base_path + "/" if is_remote else "/"
        response.set_cookie("toothless_web", token, httponly=True, secure=is_remote,
                            samesite="Strict", path=path, max_age=WEB_SESSION_SECONDS)
        response.set_cookie("toothless_web_csrf", csrf, httponly=False, secure=is_remote,
                            samesite="Strict", path=path, max_age=WEB_SESSION_SECONDS)
        return response

    def require_web_csrf(request: web.Request) -> int:
        validation_started = asyncio.get_running_loop().time()
        origin = request.headers.get("Origin")
        cookie = request.cookies.get("toothless_web", "")
        csrf_cookie = request.cookies.get("toothless_web_csrf", "")
        session_hash = _hash(cookie) if cookie else ""
        session = app[_SESSION_KEY].get(session_hash)
        legacy_valid = bool(session and session[0] > time.time()
                            and hmac.compare_digest(app[_APP_CSRF_KEY].get(session_hash, ""), csrf_cookie))
        persistent_valid = request.get(_WEB_PERSISTENT_SESSION, False)
        if (origin != remote_origin or not (legacy_valid or persistent_valid)
                or not csrf_cookie
                or not hmac.compare_digest(csrf_cookie, request.headers.get("X-Toothless-CSRF", ""))):
            raise web.HTTPForbidden(text="web console session expired or request origin is invalid")
        return int((asyncio.get_running_loop().time() - validation_started) * 1000)

    async def wake_authorized_queue(run_id: str | None = None) -> None:
        # Signals are only hints; the controller reloads the durable queue and checks grants.
        loop = asyncio.get_running_loop()
        notification_started = loop.time()
        notified = await wake_dispatcher(run_id=run_id)
        notification_ms = int((loop.time() - notification_started) * 1000)
        if run_id is not None and notified:
            cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY]).record_web_run_timing(run_id, "dispatcher_notified")
        if run_id is not None:
            cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY]).record_web_run_duration(
                run_id, "approval_dispatcher_notification", notification_ms,
            )
        start_started = loop.time()
        try:
            start_result = await request_worker_start("authorized_queue")
            if run_id is not None and start_result.get("accepted") is True:
                cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY]).record_web_run_timing(run_id, "worker_start_requested")
        except (OSError, asyncio.TimeoutError, ValueError):
            LOGGER.info("Protected worker supervisor unavailable; durable authorized run remains queued")
        finally:
            if run_id is not None:
                cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY]).record_web_run_duration(
                    run_id, "approval_worker_start_request", int((loop.time() - start_started) * 1000),
                )

    async def web_console_status(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        policy = app[_WEB_EXECUTION_POLICY_KEY]
        execution_enabled = policy == "vm-autonomous-v1"
        return web.json_response({
            "database": "connected" if store is not None else app[_WEB_RUNTIME_KEY].state,
            "agent_execution": "enabled" if execution_enabled and store is not None else "disabled_pending_approval",
            "automatic_low_risk_start": execution_enabled and store is not None,
            "execution_policy": policy or "disabled",
            "worker_lifecycle": worker_supervisor_status(),
            "message": "VM-native requests enter the durable queue without per-run approval; the Ubuntu workspace profile has shell tools, public egress, and guest-local OpenCode credentials." if policy == "vm-autonomous-v1" and store is not None else "Each web request needs your one-time approval here; automatic execution is disabled.",
        })

    async def system_status(request: web.Request) -> web.Response:
        """Owner-authenticated, read-only operational snapshot with bounded cache."""
        cache = app[_SYSTEM_STATUS_CACHE_KEY]
        now = time.time()
        if cache["payload"] is not None and now - float(cache["updated_at"]) < 5:
            return web.json_response(cache["payload"], headers={"Cache-Control": "no-store"})
        async with app[_SYSTEM_STATUS_LOCK_KEY]:
            now = time.time()
            if cache["payload"] is not None and now - float(cache["updated_at"]) < 5:
                return web.json_response(cache["payload"], headers={"Cache-Control": "no-store"})
            store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
            lifecycle = worker_supervisor_status()
            policy: dict[str, bool] | None
            try:
                from nanobot.personal_agent.worker_supervisor import read_policy

                policy = await asyncio.to_thread(read_policy)
            except (OSError, ValueError, json.JSONDecodeError):
                policy = None
            lifecycle_ready = lifecycle.get("state") == "ready" and lifecycle.get("worker_ready") is True
            readiness = {
                "vm": lifecycle.get("vm") if lifecycle.get("vm") in {"running", "stopped"} else "unknown",
                "worker_ready": lifecycle_ready,
                "softnet_policy": lifecycle.get("softnet_status", "unverified"),
                "dns_relay": lifecycle.get("dns_relay_status", "unverified"),
                "guest_dns": lifecycle.get("guest_dns", "unverified"),
                "opencode_auth": lifecycle.get("opencode_auth", "unverified"),
                "execution_agent": lifecycle.get("execution_agent", "unverified"),
                "workspace_profile": lifecycle.get("workspace_profile", "unverified"),
                "browser_profile": lifecycle.get("browser_profile", "unverified"),
                "runtime_metadata": lifecycle.get("runtime_metadata", {}),
            }
            telemetry_cache = app[_GUEST_TELEMETRY_CACHE_KEY]
            telemetry_now = time.time()
            if readiness.get("worker_ready") is True:
                active_sample = telemetry_cache["task"]
                if (active_sample is None or active_sample.done()) and (
                    telemetry_now - float(telemetry_cache["last_attempt_at"]) >= 10
                ):
                    telemetry_cache["last_attempt_at"] = telemetry_now

                    async def refresh_guest_telemetry() -> None:
                        try:
                            telemetry_cache["payload"] = await read_guest_telemetry(readiness)
                            telemetry_cache["updated_at"] = time.time()
                        except Exception as exc:
                            LOGGER.warning("Guest telemetry collection failed (error_type=%s)", type(exc).__name__)
                            telemetry_cache["payload"] = None
                            telemetry_cache["updated_at"] = time.time()
                        finally:
                            telemetry_cache["task"] = None

                    telemetry_cache["task"] = asyncio.create_task(refresh_guest_telemetry())
            else:
                telemetry_cache["payload"] = None
                telemetry_cache["updated_at"] = telemetry_now
            try:
                disk = shutil.disk_usage("/")
                host_disk = {"total_bytes": disk.total, "used_bytes": disk.used, "free_bytes": disk.free}
            except OSError:
                host_disk = None
            try:
                load = [round(float(value), 2) for value in os.getloadavg()]
            except (AttributeError, OSError):
                load = None
            historical_telegram = cast(TaskStore, app[_TASK_STORE_KEY]).list_latest(100)
            telegram_records = [{
                "id": task.task_id, "status": task.status.value, "description": task.request[:240],
                "created_at": task.created_at.isoformat(), "updated_at": task.updated_at.isoformat(),
                "approved": task.approved_at is not None,
                "execution_ids": list(task.execution_ids[:5]),
            } for task in historical_telegram]
            web_runs: list[dict[str, Any]] = []
            approval_count: int | None = None
            unresolved_count: int | None = None
            if store is not None:
                try:
                    pending, queued, unresolved = await asyncio.gather(
                        store.pending_agent_run_approvals(limit=20),
                        store.queued_one_shot_runs(limit=20),
                        store.unresolved_agent_runs(),
                    )
                    approval_count = len(pending)
                    unresolved_count = len(unresolved)
                    by_id: dict[str, dict[str, Any]] = {}
                    for item in (*pending, *queued, *unresolved):
                        by_id[str(item.get("id", ""))] = item
                    web_runs = [{
                        "id": str(run.get("id", "")),
                        "conversation_id": str(run.get("conversation_id", "")),
                        "status": str(run.get("state", "unknown")),
                        "phase": str(run.get("phase", "unknown")),
                        "description": str(run.get("objective", ""))[:240],
                        "updated_at": run.get("updated_at"),
                        "execution_id": run.get("execution_id"),
                        "permission_scope": run.get("permission_scope"),
                        "error_category": run.get("error_category"),
                        "queue_reason": (
                            "Owner one-run approval required" if run.get("state") == "awaiting_approval"
                            else "Protected worker is not ready" if run.get("state") == "queued" and readiness.get("worker_ready") is not True
                            else "Waiting for the core dispatcher to claim this run" if run.get("state") == "queued"
                            else "Execution is in progress" if run.get("state") in {"dispatching", "running", "working", "cancelling"}
                            else None
                        ),
                    } for run in by_id.values() if run.get("id")]
                except Exception as exc:
                    LOGGER.warning("System status run query failed (error_type=%s)", type(exc).__name__)
                    approval_count = unresolved_count = None
            vm_state = str(readiness.get("vm", "unknown"))
            worker_ready = readiness.get("worker_ready") is True
            heartbeat_at = lifecycle.get("monitor_heartbeat_at")
            heartbeat_age = max(0, int(now - heartbeat_at)) if isinstance(heartbeat_at, (int, float)) else None
            supervisor_fresh = (
                lifecycle.get("state") != "unavailable"
                and heartbeat_age is not None and heartbeat_age <= 20
                and lifecycle.get("monitor_healthy") is True
            )
            host_state = app.get(_WEB_HOST_STATE_KEY)
            title_attempts = host_state.title_attempt_history(limit=1) if host_state is not None else []
            observed_title_model = str(title_attempts[0].get("model", "unknown")) if title_attempts else "not observed"
            heartbeat_rows = host_state.runtime_service_heartbeats() if host_state is not None else []
            recorded_services = {
                str(item["service"]): {
                    "pid": item["pid"], "started_at": item["started_at"],
                    "heartbeat_at": item["heartbeat_at"],
                    "heartbeat_age_seconds": max(0, int(now - float(item["heartbeat_at"]))),
                    "uptime_seconds": max(0, int(now - float(item["started_at"]))),
                    "state": "healthy" if now - float(item["heartbeat_at"]) <= 15 else "stale",
                    "metadata": item["metadata"],
                } for item in heartbeat_rows
            }
            services = {
                name: recorded_services.get(name, {
                    "pid": None, "started_at": None, "heartbeat_at": None,
                    "heartbeat_age_seconds": None, "uptime_seconds": None,
                    "state": "unavailable", "metadata": {},
                }) for name in ("core", "web")
            }
            services.update({name: value for name, value in recorded_services.items() if name not in services})
            core_web_fresh = all(services[name]["state"] == "healthy" for name in ("core", "web"))
            health = "healthy" if worker_ready and supervisor_fresh and store is not None and core_web_fresh else (
                "degraded" if supervisor_fresh or store is not None or any(
                    service["state"] != "unavailable" for service in services.values()
                ) else "unknown"
            )
            payload: dict[str, object] = {
                "generated_at": now,
                "health": health,
                "host": {"state": "available", "load_average": load, "disk": host_disk, "uptime_seconds": None},
                "services": services,
                "worker": {
                    "vm": vm_state if vm_state in {"running", "stopped"} else "unknown",
                    "ready": worker_ready,
                    "guest_resources": (
                        telemetry_cache.get("payload")
                        if worker_ready and now - float(telemetry_cache["updated_at"]) <= 30 else None
                    ),
                    "readiness": {key: readiness.get(key) for key in (
                        "softnet_policy", "dns_relay", "guest_dns", "opencode_auth", "execution_agent",
                        "workspace_profile", "browser_profile",
                    )},
                    "runtime_metadata": readiness.get("runtime_metadata", {}),
                },
                "supervisor": {
                    "state": lifecycle.get("state", "unknown"),
                    "reason": lifecycle.get("reason", "status_unavailable"),
                    "updated_at": lifecycle.get("updated_at"),
                    "retry_count": lifecycle.get("retry_count"),
                    "next_retry_at": lifecycle.get("next_retry_at"),
                    "attempt_duration_ms": lifecycle.get("attempt_duration_ms"),
                    "exit_code": lifecycle.get("exit_code"),
                    "failure_category": lifecycle.get("failure_category"),
                    "failed_stage": lifecycle.get("failed_stage"),
                    "monitor_heartbeat_at": lifecycle.get("monitor_heartbeat_at"),
                    "monitor_healthy": lifecycle.get("monitor_healthy"),
                    "heartbeat_age_seconds": heartbeat_age,
                    "monitor_failures": lifecycle.get("monitor_failures"),
                    "monitor_failure_type": lifecycle.get("monitor_failure_type"),
                    "persistent_failure_count": lifecycle.get("persistent_failure_count"),
                    "operator_attention_required": lifecycle.get("operator_attention_required", False),
                    "last_failure_message": str(lifecycle.get("stderr") or lifecycle.get("stdout") or "")[-300:],
                    "policy": policy,
                },
                "database": app[_WEB_RUNTIME_KEY].state if store is None else "connected",
                "execution_policy": app[_WEB_EXECUTION_POLICY_KEY] or "disabled",
                "execution_configuration": {
                    "profile": (readiness.get("runtime_metadata", {}).get("active_profile")
                                if isinstance(readiness.get("runtime_metadata"), dict) else None) or "not_reported_by_worker",
                    "timeout_seconds": (readiness.get("runtime_metadata", {}).get("timeout_seconds")
                                        if isinstance(readiness.get("runtime_metadata"), dict) else None),
                    "max_steps": (readiness.get("runtime_metadata", {}).get("max_steps")
                                  if isinstance(readiness.get("runtime_metadata"), dict) else None),
                    "opencode_version": (readiness.get("runtime_metadata", {}).get("opencode_version")
                                         if isinstance(readiness.get("runtime_metadata"), dict) else None) or "not captured",
                    "effective_model": (readiness.get("runtime_metadata", {}).get("effective_model")
                                        if isinstance(readiness.get("runtime_metadata"), dict) else None) or "not reported",
                    "last_observed_title_model": observed_title_model,
                },
                "counts": {
                    "web_awaiting_approval": approval_count,
                    "web_unresolved": unresolved_count,
                    "telegram_historical_records": len(telegram_records),
                },
                "telegram": {"state": "disabled", "detail": "Telegram runtime is intentionally inactive after the web-first cutover; historical records are read-only and are not part of the web queue."},
                "telegram_historical_tasks": telegram_records,
                "web_runs": web_runs,
                "limitations": [
                    "The displayed title model is from the last observed title attempt; the effective title profile is not probed in the hot worker-readiness path.",
                    "Guest resources are available only when the existing guest telemetry sample is fresh.",
                    "Historical Telegram task display is a read-only latest-100 window and is never used by the web dispatcher.",
                    "Supervisor process uptime and supervisor/worker event history are not captured; only supervisor heartbeat freshness and worker telemetry uptime are available.",
                ],
            }
            cache["updated_at"] = now
            cache["payload"] = payload
            return web.json_response(payload, headers={"Cache-Control": "no-store"})

    async def system_status_history(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        host_state = app.get(_WEB_HOST_STATE_KEY)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Execution history is unavailable while Supabase is disconnected")
        try:
            page = await store.agent_run_history(
                cursor=request.query.get("cursor"),
                limit=int(request.query.get("limit", "25")),
            )
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="Invalid execution history page") from None
        run_ids = {str(run.get("id")) for run in page["runs"]}
        timings = {
            run_id: host_state.web_run_timings(run_id)
            for run_id in run_ids
        } if host_state is not None else {}
        durations = {
            run_id: host_state.web_run_durations(run_id)
            for run_id in run_ids
        } if host_state is not None else {}
        runs = []
        for run in page["runs"]:
            stages = timings.get(str(run.get("id")), {})
            runs.append({**run, "timings": _run_timing_breakdown(stages),
                         "operation_durations_ms": durations.get(str(run.get("id")), {})})
        return web.json_response({"runs": runs, "next_cursor": page["next_cursor"]}, headers={"Cache-Control": "no-store"})

    async def system_status_performance(_request: web.Request) -> web.Response:
        host_state = app.get(_WEB_HOST_STATE_KEY)
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if host_state is None or store is None:
            return web.json_response({"windows": {}, "note": "Timing data is unavailable until host timing and Supabase are connected."})
        now = time.time()
        timing_map = host_state.run_timing_history(since=now - 7 * 86400, limit=10_000)
        since = datetime.fromtimestamp(now - 7 * 86400, UTC)
        history = await store.agent_run_history(limit=100, since=since)
        run_records = list(history["runs"])
        pages = 1
        while history["next_cursor"] and pages < 10:
            history = await store.agent_run_history(limit=100, cursor=history["next_cursor"], since=since)
            run_records.extend(history["runs"])
            pages += 1
        runs = {str(item["id"]): item for item in run_records}
        windows: dict[str, object] = {}
        for label, duration in (("24h", 86400), ("7d", 7 * 86400)):
            samples: dict[str, list[float]] = {}
            for run_id, stages in timing_map.items():
                run = runs.get(run_id)
                created = run.get("started_at") or run.get("updated_at") if run else None
                if not isinstance(created, str):
                    continue
                try:
                    parsed_created = datetime.fromisoformat(created)
                    created_at = (parsed_created.replace(tzinfo=UTC) if parsed_created.tzinfo is None
                                  else parsed_created.astimezone(UTC)).timestamp()
                except ValueError:
                    continue
                if created_at < now - duration:
                    continue
                values = _run_timing_breakdown(stages)
                for key, seconds in values.items():
                    if isinstance(seconds, (int, float)):
                        samples.setdefault(key, []).append(float(seconds))
            windows[label] = {
                key: {"count": len(values), "median_seconds": _percentile(values, .5), "p95_seconds": _percentile(values, .95)}
                for key, values in samples.items()
            }
        return web.json_response({"windows": windows, "sample_count": len(run_records),
                                  "sample_capped": bool(history["next_cursor"]),
                                  "note": "Percentiles use recorded lifecycle timestamps only; absent stages are omitted. The scan is capped at 1,000 recent runs."}, headers={"Cache-Control": "no-store"})

    async def system_status_titles(request: web.Request) -> web.Response:
        host_state = app.get(_WEB_HOST_STATE_KEY)
        if host_state is None:
            return web.json_response({"titles": [], "next_before": None})
        try:
            before = float(request.query["before"]) if "before" in request.query else None
            limit = max(1, min(100, int(request.query.get("limit", "25"))))
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid title history page") from None
        titles = host_state.title_attempt_history(before_updated_at=before, limit=limit)
        return web.json_response({"titles": titles, "next_before": titles[-1]["updated_at"] if len(titles) == limit else None}, headers={"Cache-Control": "no-store"})

    async def system_status_events(request: web.Request) -> web.Response:
        host_state = app.get(_WEB_HOST_STATE_KEY)
        if host_state is None:
            return web.json_response({"events": [], "next_before": None})
        try:
            before = int(request.query["before"]) if "before" in request.query else None
            limit = max(1, min(100, int(request.query.get("limit", "25"))))
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid event history page") from None
        events = host_state.runtime_system_events(before_id=before, limit=limit)
        return web.json_response({"events": events, "next_before": events[-1]["event_id"] if len(events) == limit else None}, headers={"Cache-Control": "no-store"})

    async def web_console_autonomous_policy(request: web.Request) -> web.Response:
        require_web_csrf(request)
        config = app[_WEB_CONFIG_KEY]
        if not isinstance(config, WebConsoleConfig):
            raise web.HTTPServiceUnavailable(text="Managed execution settings are unavailable")
        if request.content_length is None or request.content_length > 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=1024, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        enabled = data.get("enabled")
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest(text="enabled must be true or false")
        current = config.get_execution_policy()
        if enabled:
            readiness = await asyncio.to_thread(worker_readiness)
            if not (readiness.get("worker_ready") is True
                    and readiness.get("workspace_profile") == "ready"
                    and readiness.get("opencode_auth") == "ready"
                    and readiness.get("execution_agent") == "ready"):
                raise web.HTTPConflict(text="The protected VM workspace profile is not ready; authorization was not changed")
            config.set_execution_policy("vm-autonomous-v1")
            app[_WEB_EXECUTION_POLICY_KEY] = "vm-autonomous-v1"
        else:
            if current != "vm-autonomous-v1":
                return web.json_response({"execution_policy": current or "disabled"})
            config.set_execution_policy(None)
            app[_WEB_EXECUTION_POLICY_KEY] = None
        return web.json_response({"execution_policy": app[_WEB_EXECUTION_POLICY_KEY] or "disabled"})

    async def web_console_projects(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        if request.method == "GET":
            return web.json_response({"projects": await store.list_projects()})
        require_web_csrf(request)
        if request.content_length is None or request.content_length > 8 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=8 * 1024, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        try:
            project_id = await store.create_project(str(data.get("name", "")), str(data.get("description", "")))
        except ValueError as exc:
            raise web.HTTPBadRequest(text=str(exc)) from None
        return web.json_response({"id": str(project_id)}, status=201)

    async def web_console_conversations(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        if request.method == "GET":
            try:
                limit = int(request.query.get("limit", "50"))
            except ValueError:
                raise web.HTTPBadRequest(text="conversation limit is invalid") from None
            try:
                page = await store.list_conversations(limit=limit, cursor=request.query.get("cursor"))
            except ValueError:
                raise web.HTTPBadRequest(text="conversation cursor is invalid") from None
            return web.json_response(page)
        require_web_csrf(request)
        if request.content_length is None or request.content_length > 8192:
            raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        try:
            project_id = data.get("project_id")
            identifier = uuid.UUID(project_id) if isinstance(project_id, str) and project_id else None
            requested_id = data.get("id")
            if requested_id is not None and not isinstance(requested_id, str):
                raise ValueError("invalid conversation identifier")
            conversation_id = uuid.UUID(requested_id) if isinstance(requested_id, str) else None
            conversation_id = await store.create_conversation(
                str(data.get("title", "New conversation")), identifier, conversation_id
            )
        except LookupError:
            raise web.HTTPConflict(text="conversation could not be created") from None
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="invalid conversation request") from None
        return web.json_response({"id": str(conversation_id)}, status=201)

    async def web_console_conversation(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        try:
            conversation_id = uuid.UUID(request.match_info["conversation_id"])
        except ValueError:
            raise web.HTTPNotFound(text="conversation was not found") from None
        if request.method == "GET":
            record = await store.get_conversation(conversation_id)
            if record is None:
                raise web.HTTPNotFound(text="conversation was not found")
            return web.json_response({"conversation": record})
        if request.method == "PATCH":
            require_web_csrf(request)
            if request.content_length is None or request.content_length > 8 * 1024:
                raise web.HTTPRequestEntityTooLarge(max_size=8 * 1024, actual_size=request.content_length or 0)
            raw_data: object = await request.json()
            data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
            try:
                title = data.get("title")
                expected = data.get("expected_updated_at")
                if not isinstance(title, str) or not isinstance(expected, str):
                    raise ValueError
                updated_at = datetime.fromisoformat(expected)
                if updated_at.tzinfo is None:
                    raise ValueError
                record = await store.rename_conversation(conversation_id, title, updated_at)
            except LookupError:
                raise web.HTTPNotFound(text="conversation was not found") from None
            except RuntimeError:
                raise web.HTTPConflict(text="conversation changed elsewhere; reload before renaming") from None
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="title or version is invalid") from None
            return web.json_response({"conversation": record})
        require_web_csrf(request)
        try:
            await store.delete_conversation(conversation_id)
        except RuntimeError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        # DELETE is idempotent and deliberately does not reveal whether an inaccessible ID exists.
        return web.json_response({"deleted": True})

    async def web_console_messages(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        try:
            conversation_id = uuid.UUID(request.match_info["conversation_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid conversation id") from None
        if request.method == "GET":
            try:
                page = await store.messages(conversation_id, request.query.get("before"))
            except ValueError:
                raise web.HTTPBadRequest(text="message cursor is invalid") from None
            if page is None:
                raise web.HTTPNotFound(text="conversation was not found")
            return web.json_response(page)
        require_web_csrf(request)
        message_received_at = time.time()
        if request.content_length is None or request.content_length > 16 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=16 * 1024, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        try:
            request_id = uuid.UUID(str(data.get("client_request_id", "")))
            content = str(data.get("content", ""))
            try:
                await store.verify_agent_execution_schema()
            except (LookupError, RuntimeError):
                raise web.HTTPServiceUnavailable(
                    text="Agent-run storage is not ready; review and apply migration 0003 before requesting execution."
                ) from None
            current_policy = app[_WEB_EXECUTION_POLICY_KEY]
            if current_policy == "vm-autonomous-v1":
                scope = "vm-autonomous-v1"
                admission = await store.admit_message_as_run(
                    conversation_id, request_id, content, policy_approved=True, permission_scope=scope,
                )
                message = admission["message"]
                if admission["run"].get("state") == "queued":
                    run_id = str(admission["run"]["id"])
                    host_state = cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY])
                    host_state.record_web_run_timing(run_id, "message_received", occurred_at=message_received_at)
                    host_state.record_web_run_timing(run_id, "message_persisted")
                    host_state.record_web_run_timing(run_id, "run_queued")
                    await wake_authorized_queue(run_id)
                return web.json_response({
                    "message": message, "run": admission["run"], "execution": "queued",
                    "first_user_message": admission.get("first_user_message", False),
                    "title_generation_scheduled": schedule_title_if_first(conversation_id, content, admission),
                }, status=202)
            admission = await store.admit_message_for_approval(conversation_id, request_id, content)
            message = admission["message"]
            if admission["run"].get("state") == "awaiting_approval" and _WEB_HOST_STATE_KEY in app:
                host_state = cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY])
                run_id = str(admission["run"]["id"])
                host_state.record_web_run_timing(run_id, "message_received", occurred_at=message_received_at)
                host_state.record_web_run_timing(run_id, "message_persisted")
            title_scheduled = schedule_title_if_first(conversation_id, content, admission)
            return web.json_response({
                "message": message, "run": admission["run"], "execution": "awaiting_approval",
                "first_user_message": admission.get("first_user_message", False),
                "title_generation_scheduled": title_scheduled,
            }, status=202)
        except ValueError:
            raise web.HTTPBadRequest(text="message or idempotency key is invalid") from None
        except LookupError:
            raise web.HTTPNotFound(text="conversation was not found") from None
    async def web_console_run_events(request: web.Request) -> web.StreamResponse:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        try:
            run_id = uuid.UUID(request.match_info["run_id"])
            last_event_id = request.headers.get("Last-Event-ID")
            after = int(last_event_id if last_event_id is not None else request.query.get("after", "0"))
            if not 0 <= after <= 1_000_000:
                raise ValueError
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="run identity or event cursor is invalid") from None
        run = await store.get_agent_run(run_id)
        if run is None:
            raise web.HTTPNotFound(text="agent run was not found")
        response = web.StreamResponse(headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-store, no-transform",
            "X-Accel-Buffering": "no",
        })
        await response.prepare(request)
        await response.write(("event: snapshot\ndata: " + json.dumps({
            "run_id": str(run_id), "state": run["state"], "phase": run["phase"],
            "execution_id": run["execution_id"], "updated_at": run["updated_at"],
        }, separators=(",", ":")) + "\n\n").encode())
        deadline = asyncio.get_running_loop().time() + 900
        last_heartbeat = asyncio.get_running_loop().time()
        last_worker_status_at = 0.0
        last_worker_status: tuple[object, ...] | None = None
        replay_complete = False
        replayed_count = 0
        diagnostic_count = 0
        run_key = hashlib.sha256(run_id.bytes).hexdigest()[:12]
        try:
            while asyncio.get_running_loop().time() < deadline:
                events = await store.agent_events(run_id, after=after, limit=100)
                for event in events:
                    sequence = int(event["sequence"])
                    stored_type = str(event["event_type"])
                    event_type = {
                        "assistant_text": "assistant_delta", "tool_call": "tool",
                        "tool_error": "error", "run_progress": "progress", "run_state": "state",
                    }.get(stored_type, "event")
                    metadata_raw = event["safe_metadata"]
                    metadata: dict[str, Any] = cast(dict[str, Any], metadata_raw) if isinstance(metadata_raw, dict) else {}
                    sse_sent_at_ms = time.time_ns() // 1_000_000
                    payload = {
                        "sequence": sequence,
                        "type": event_type,
                        "summary": event["safe_summary"],
                        "text": event["safe_summary"] if event_type == "assistant_delta" else None,
                        "tool_name": event["tool_name"],
                        "status": metadata.get("status"),
                        "error_category": metadata.get("error_category"),
                        "metadata": metadata,
                        "created_at": event["created_at"],
                        "sse_sent_at_ms": sse_sent_at_ms,
                    }
                    await response.write((f"id: {sequence}\nevent: agent\ndata: "
                        + json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n\n").encode())
                    if diagnostic_count < 100:
                        LOGGER.info(
                            "Agent SSE event delivered (run_key=%s sequence=%d event_type=%s persisted_at=%s sent_at_ms=%d)",
                            run_key, sequence, event_type, event["created_at"], sse_sent_at_ms,
                        )
                        diagnostic_count += 1
                    after = sequence
                    if not replay_complete:
                        replayed_count += 1
                if not replay_complete and len(events) < 100:
                    replay_complete = True
                    replay_payload = {
                        "last_sequence": after,
                        "replayed_count": replayed_count,
                        "reconnect": last_event_id is not None,
                        "sent_at_ms": time.time_ns() // 1_000_000,
                    }
                    await response.write(("event: replay_complete\ndata: "
                        + json.dumps(replay_payload, separators=(",", ":")) + "\n\n").encode())
                    LOGGER.info(
                        "Agent SSE replay delivered (run_key=%s last_sequence=%d replayed_count=%d reconnect=%s)",
                        run_key, after, replayed_count, last_event_id is not None,
                    )
                current = await store.get_agent_run(run_id)
                if current is None or current["state"] in {"cancelled", "completed", "incomplete", "failed", "uncertain"}:
                    await response.write(b"event: terminal\ndata: {}\n\n")
                    break
                now = asyncio.get_running_loop().time()
                if current["state"] == "queued" and now - last_worker_status_at >= 2:
                    lifecycle = worker_supervisor_status()
                    state = lifecycle.get("state", "unavailable")
                    retry_in = lifecycle.get("retry_in_seconds", 0)
                    failure_labels = {
                        "launcher_process": "launcher process", "softnet_policy": "Softnet verification",
                        "dns_readiness": "DNS readiness", "vm_start": "VM startup",
                        "guest_readiness": "guest readiness", "worker_exited": "worker process exit",
                    }
                    failure_stage = failure_labels.get(str(lifecycle.get("failure_category")), "protected startup")
                    active_web_runs = await store.unresolved_agent_runs()
                    other_runs = [item for item in active_web_runs if str(item.get("id")) != str(run_id)]
                    slot_holding_states = {"dispatching", "running", "working", "cancelling"}
                    attention_states = {"interrupted", "uncertain"}
                    another_web_run_active = any(item.get("state") in slot_holding_states for item in other_runs)
                    another_web_run_needs_attention = any(item.get("state") in attention_states for item in other_runs)
                    telegram_tasks_active = bool(cast(TaskStore, app[_TASK_STORE_KEY]).active_tasks())
                    detail_by_state = {
                        "starting": "Worker starting through the protected launcher.",
                        "checking_readiness": "Checking protected worker readiness.",
                        "ready": "Worker is ready; waiting for the controller to claim this request.",
                        "failed": f"Protected worker startup failed during {failure_stage}; recovery retry in {retry_in} seconds.",
                        "maintenance": "Worker is in owner-requested maintenance.",
                        "stopped": "Worker is offline; waiting for protected startup.",
                        "unavailable": "Worker lifecycle status is unavailable; the request remains queued.",
                    }
                    created_at = current.get("created_at")
                    try:
                        queued_seconds = max(0, int((datetime.now(UTC) - datetime.fromisoformat(str(created_at))).total_seconds()))
                    except (TypeError, ValueError):
                        queued_seconds = None
                    if another_web_run_needs_attention:
                        state = "attention_required"
                        detail = "Another run needs owner reconciliation; queued work will not be dispatched until it is resolved."
                    elif another_web_run_active or telegram_tasks_active:
                        state = "waiting_for_task"
                        detail = "Waiting for another task or run to finish; one global execution slot is active."
                    else:
                        detail = detail_by_state.get(str(state), "Worker state is unavailable; the request remains queued.")
                    if queued_seconds is not None and queued_seconds >= 30 and state not in {"starting", "checking_readiness"}:
                        detail = f"Still queued for over 30 seconds. {detail}"
                    signature = (state, retry_in, queued_seconds is not None and queued_seconds >= 30)
                    if signature != last_worker_status:
                        await response.write(("event: worker_status\ndata: " + json.dumps({
                        "state": state, "detail": detail, "queued_seconds": queued_seconds,
                        }, separators=(",", ":")) + "\n\n").encode())
                        last_worker_status = signature
                    last_worker_status_at = now
                if now - last_heartbeat >= 15:
                    await response.write(b": keepalive\n\n")
                    last_heartbeat = now
                await asyncio.sleep(0.5)
        except (ConnectionError, asyncio.CancelledError):
            pass
        return response

    async def web_console_cancel_run(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        require_web_csrf(request)
        try:
            run_id = uuid.UUID(request.match_info["run_id"])
            run = await store.request_agent_cancellation(run_id)
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="run identity is invalid") from None
        except LookupError:
            raise web.HTTPNotFound(text="agent run was not found") from None
        return web.json_response({"run": run})

    async def web_console_retry_run(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Connect the reviewed Supabase runtime role first")
        require_web_csrf(request)
        if not request.get(_WEB_PERSISTENT_SESSION, False):
            raise web.HTTPForbidden(text="Password-authenticated owner session required to retry a run")
        try:
            failed_run_id = uuid.UUID(request.match_info["run_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="run identity is invalid") from None
        if request.content_length is None or request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length or 0)
        try:
            data = await request.json()
            request_id = uuid.UUID(str(data.get("client_request_id", ""))) if isinstance(data, dict) else None
        except (ValueError, TypeError):
            request_id = None
        if request_id is None:
            raise web.HTTPBadRequest(text="retry request identity is invalid") from None
        failed_run = await store.get_agent_run(failed_run_id)
        if failed_run is None:
            raise web.HTTPNotFound(text="failed run was not found")
        if failed_run.get("state") != "failed" or failed_run.get("permission_scope") not in {
            "workspace-v1", "workspace-v1-once", "vm-autonomous-v1",
        }:
            raise web.HTTPConflict(text="only a failed workspace run can be retried")
        objective = failed_run.get("objective")
        try:
            conversation_id = uuid.UUID(str(failed_run["conversation_id"]))
        except (KeyError, ValueError, TypeError):
            raise web.HTTPConflict(text="failed run has invalid conversation metadata") from None
        if not isinstance(objective, str) or not objective.strip():
            raise web.HTTPConflict(text="failed run has no valid request to retry")
        try:
            admission = await store.admit_message_for_approval(
                conversation_id, request_id, objective,
            )
        except LookupError:
            raise web.HTTPNotFound(text="conversation was not found") from None
        except ValueError:
            raise web.HTTPBadRequest(text="retry request is invalid") from None
        run = admission["run"]
        if run.get("permission_scope") != "workspace-v1-once":
            raise web.HTTPConflict(text="retry did not create a one-run approval")
        state = str(run.get("state", "unknown"))
        return web.json_response({
            "message": admission["message"], "run": run,
            "execution": "awaiting_approval" if state == "awaiting_approval" else state,
            "retry_of_run_id": str(failed_run_id),
        }, status=202)

    async def web_console_approve_run(request: web.Request) -> web.Response:
        approval_started = asyncio.get_running_loop().time()
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None or _WEB_HOST_STATE_KEY not in app:
            raise web.HTTPServiceUnavailable(text="Web approval storage is unavailable")
        csrf_ms = require_web_csrf(request)
        approval_received_at = time.time()
        if not request.get(_WEB_PERSISTENT_SESSION, False):
            raise web.HTTPForbidden(text="Password-authenticated owner session required for approval")
        try:
            run_id = uuid.UUID(request.match_info["run_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="run identity is invalid") from None
        try:
            operation_started = asyncio.get_running_loop().time()
            supabase_read_metrics: dict[str, int] = {}
            run = await store.prepare_one_shot_approval(run_id, timing_metrics=supabase_read_metrics)
            supabase_read_ms = int((asyncio.get_running_loop().time() - operation_started) * 1000)
        except (ValueError, RuntimeError):
            raise web.HTTPConflict(text="conversation continuation could not be safely prepared") from None
        if (run is None or run.get("state") != "awaiting_approval"
                or run.get("permission_scope") != "workspace-v1-once"):
            raise web.HTTPConflict(text="run is not awaiting an exact one-run approval")
        host_state = cast(WebHostStateStore, app[_WEB_HOST_STATE_KEY])
        host_state.record_web_run_timing(str(run_id), "approval_received", occurred_at=approval_received_at)
        host_state.record_web_run_duration(str(run_id), "approval_owner_session_validation", request.get(_WEB_SESSION_VALIDATION_MS, 0))
        host_state.record_web_run_duration(str(run_id), "approval_csrf_validation", csrf_ms)
        host_state.record_web_run_duration(str(run_id), "approval_supabase_read", supabase_read_ms)
        _record_approval_database_metrics(host_state, run_id, "read", supabase_read_metrics)
        owner_id = app[_WEB_AUTHORIZATION_OWNER_KEY]
        operation_started = asyncio.get_running_loop().time()
        if owner_id <= 0 or not app[_WEB_HOST_STATE_KEY].authorize_web_run(run, owner_id, ttl_seconds=86_400):
            raise web.HTTPConflict(text="exact one-run authorization could not be recorded")
        host_state.record_web_run_duration(
            str(run_id), "approval_host_grant_persist",
            int((asyncio.get_running_loop().time() - operation_started) * 1000),
        )
        try:
            operation_started = asyncio.get_running_loop().time()
            supabase_queue_metrics: dict[str, int] = {}
            queued = await store.transition_agent_run(
                run_id, "queued", phase="queued", timing_metrics=supabase_queue_metrics,
            )
            supabase_queue_update_ms = int((asyncio.get_running_loop().time() - operation_started) * 1000)
        except Exception:
            app[_WEB_HOST_STATE_KEY].revoke_web_run_authorization(str(run_id))
            raise
        host_state.record_web_run_duration(str(run_id), "approval_supabase_queue_update", supabase_queue_update_ms)
        _record_approval_database_metrics(host_state, run_id, "queue", supabase_queue_metrics)
        host_state.record_web_run_timing(str(run_id), "approval_persisted")
        host_state.record_web_run_timing(str(run_id), "run_queued")
        await wake_authorized_queue(str(run_id))
        response_started = asyncio.get_running_loop().time()
        response = web.json_response({"run": queued, "authorization": "one_run"})
        host_state.record_web_run_duration(
            str(run_id), "approval_response_generation",
            int((asyncio.get_running_loop().time() - response_started) * 1000),
        )
        host_state.record_web_run_duration(
            str(run_id), "approval_total",
            request.get(_WEB_SESSION_VALIDATION_MS, 0)
            + int((asyncio.get_running_loop().time() - approval_started) * 1000),
        )
        return response

    async def web_console_reject_run(request: web.Request) -> web.Response:
        store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
        if store is None:
            raise web.HTTPServiceUnavailable(text="Web approval storage is unavailable")
        require_web_csrf(request)
        if not request.get(_WEB_PERSISTENT_SESSION, False):
            raise web.HTTPForbidden(text="Password-authenticated owner session required for approval")
        try:
            run_id = uuid.UUID(request.match_info["run_id"])
            run = await store.get_agent_run(run_id)
        except ValueError:
            raise web.HTTPBadRequest(text="run identity is invalid") from None
        if (run is None or run.get("state") != "awaiting_approval"
                or run.get("permission_scope") != "workspace-v1-once"):
            raise web.HTTPConflict(text="run is not awaiting approval")
        if _WEB_HOST_STATE_KEY in app:
            app[_WEB_HOST_STATE_KEY].revoke_web_run_authorization(str(run_id))
        rejected = await store.finish_agent_run(run_id, "cancelled")
        return web.json_response({"run": rejected, "authorization": "rejected"})

    async def web_console_connect(request: web.Request) -> web.Response:
        require_web_csrf(request)
        if request.content_length is None or request.content_length > 8192:
            raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        dsn = data.get("dsn", "")
        if not isinstance(dsn, str):
            raise web.HTTPBadRequest(text="database connection string is required")
        config = cast(WebConsoleConfig | None, app[_WEB_CONFIG_KEY])
        owner = cast(uuid.UUID | None, app[_WEB_OWNER_KEY])
        if config is None or owner is None:
            raise web.HTTPServiceUnavailable(text="Owner-only web console configuration or Telegram owner is unavailable")
        candidate = SupabaseWebStore(dsn, owner, ssl_context=config.create_ssl_context())
        try:
            await candidate.connect()
            await candidate.verify_schema()
            await candidate.create_project(
                "Toothless Blog",
                "Experimental project context for the independent Toothless blog. Phase 08.0 provisioning code exists locally; no repository, Vercel project, or deployment has been created.",
            )
            config.set_dsn(dsn)
        except Exception:
            await candidate.close()
            raise web.HTTPServiceUnavailable(text="Supabase connection or reviewed schema verification failed") from None
        runtime = app[_WEB_RUNTIME_KEY]
        previous = cast(SupabaseWebStore | None, runtime.store)
        runtime.store = candidate
        runtime.state = "connected"
        if previous is not None:
            await previous.close()
        return web.json_response({"database": "connected", "secret_storage": "owner-only web-console.env"})

    async def web_console_migrate_keychain(request: web.Request) -> web.Response:
        require_web_csrf(request)
        vault = cast(CredentialVault | None, app[_WEB_VAULT_KEY])
        config = cast(WebConsoleConfig | None, app[_WEB_CONFIG_KEY])
        owner = cast(uuid.UUID | None, app[_WEB_OWNER_KEY])
        if vault is None or config is None or owner is None:
            raise web.HTTPServiceUnavailable(text="Keychain migration is unavailable")
        if config.path.exists():
            raise web.HTTPConflict(text="Existing web-console.env was preserved; remove or back it up before migration")
        dsn = vault.get("runtime_dsn")
        if not dsn:
            raise web.HTTPNotFound(text="No legacy Supabase credential was found in Keychain")
        candidate = SupabaseWebStore(dsn, owner, ssl_context=config.create_ssl_context())
        try:
            await candidate.connect()
            await candidate.verify_schema()
            config.migrate_keychain_dsn(dsn)
        except Exception:
            await candidate.close()
            raise web.HTTPServiceUnavailable(text="Legacy connection could not be verified; no configuration was changed") from None
        runtime = app[_WEB_RUNTIME_KEY]
        previous = cast(SupabaseWebStore | None, runtime.store)
        runtime.store = candidate
        runtime.state = "connected"
        if previous is not None:
            await previous.close()
        return web.json_response({"database": "connected", "secret_storage": "owner-only web-console.env"})

    async def web_console_logout(request: web.Request) -> web.Response:
        require_web_csrf(request)
        cookie = request.cookies.get("toothless_web", "")
        session_hash = _hash(cookie) if cookie else ""
        if request.get(_WEB_PERSISTENT_SESSION, False):
            store = cast(SupabaseWebStore | None, app[_WEB_RUNTIME_KEY].store)
            if store is not None:
                await store.revoke_web_session(session_hash)
        else:
            app[_SESSION_KEY].pop(session_hash, None)
            app[_APP_CSRF_KEY].pop(session_hash, None)
        response = web.json_response({"ok": True})
        response.del_cookie("toothless_web", path=base_path + "/" if request.headers.get("Origin") == remote_origin else "/")
        response.del_cookie("toothless_web_csrf", path=base_path + "/" if request.headers.get("Origin") == remote_origin else "/")
        return response

    async def blog_setup_page(_request: web.Request) -> web.Response:
        return web.Response(
            text=_BLOG_SETUP_HTML.replace("__BASE_PATH__", base_path), content_type="text/html",
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    async def blog_setup_authorize(request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin != remote_origin:
            raise web.HTTPForbidden(text="private same-origin setup required")
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        code = data.get("code", "")
        if not isinstance(code, str) or remote_store is None or not remote_store.consume("blog_setup", code):
            raise web.HTTPUnauthorized(text="one-time setup code is invalid or expired")
        session_token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        session_hash = _hash(session_token)
        generation = remote_store.epoch()
        app[_SESSION_KEY][session_hash] = (time.time() + 600, generation)
        app[_BLOG_CSRF_KEY][session_hash] = csrf
        response = web.json_response({"ok": True})
        response.set_cookie("toothless_blog_setup", session_token, httponly=True, secure=True,
                            samesite="Strict", path=base_path + "/", max_age=600)
        response.set_cookie("toothless_blog_csrf", csrf, httponly=False, secure=True,
                            samesite="Strict", path=base_path + "/", max_age=600)
        return response

    def require_blog_csrf(request: web.Request, *, require_origin: bool = True) -> None:
        origin = request.headers.get("Origin")
        cookie = request.cookies.get("toothless_blog_setup", "")
        csrf_cookie = request.cookies.get("toothless_blog_csrf", "")
        csrf_header = request.headers.get("X-Toothless-CSRF", "")
        session_hash = _hash(cookie) if cookie else ""
        session = app[_SESSION_KEY].get(session_hash)
        generation = remote_store.epoch() if remote_store is not None else 0
        if (
            (require_origin and origin != remote_origin) or not session or session[0] <= time.time()
            or session[1] != generation or not csrf_cookie
            or (require_origin and not hmac.compare_digest(csrf_cookie, csrf_header))
            or not hmac.compare_digest(app[_BLOG_CSRF_KEY].get(session_hash, ""), csrf_cookie)
        ):
            raise web.HTTPForbidden(text="setup session expired or request origin is invalid")

    async def blog_setup_status(request: web.Request) -> web.Response:
        require_blog_csrf(request, require_origin=False)
        store = cast(BlogSetupStore | None, app[_BLOG_STORE_KEY])
        if store is None:
            raise web.HTTPServiceUnavailable(text="blog setup is unavailable")
        snapshot = store.snapshot()
        return web.json_response({
            "github_setup": snapshot.github_setup, "github_publish": snapshot.github_publish,
            "vercel": snapshot.vercel, "repository_id": snapshot.repository_id,
            "baseline_sha": snapshot.baseline_sha, "project_id": snapshot.project_id,
            "project_url": snapshot.project_url, "state": snapshot.state,
            "last_error": snapshot.last_error,
        })

    async def blog_setup_credential(request: web.Request) -> web.Response:
        require_blog_csrf(request)
        if request.content_length is None or request.content_length > 8 * 1024:
            raise web.HTTPRequestEntityTooLarge(max_size=8 * 1024, actual_size=request.content_length or 0)
        raw_data: object = await request.json()
        data = cast(dict[str, object], raw_data) if isinstance(raw_data, dict) else {}
        name = data.get("credential", "")
        secret = data.get("secret", "")
        if not isinstance(name, str) or name not in {"github_setup", "github_publish", "vercel"}:
            raise web.HTTPBadRequest(text="unsupported credential type")
        if not isinstance(secret, str) or not 20 <= len(secret) <= MAX_SECRET_CHARS or any(ch.isspace() for ch in secret):
            raise web.HTTPBadRequest(text="credential format or size is invalid")
        vault = cast(CredentialVault | None, app[_BLOG_VAULT_KEY])
        store = cast(BlogSetupStore | None, app[_BLOG_STORE_KEY])
        if vault is None or store is None:
            raise web.HTTPServiceUnavailable(text="secure credential storage is unavailable")
        provider = blog_provider or BlogProviderClient()
        try:
            if name.startswith("github_"):
                await provider.validate_github(secret)
            else:
                await provider.validate_vercel(secret)
            vault.set(name, secret)
        except ProviderError as exc:
            raise web.HTTPUnauthorized(text=str(exc)) from None
        except (OSError, RuntimeError, ValueError):
            raise web.HTTPServiceUnavailable(text="macOS Keychain could not store the credential") from None
        finally:
            await provider.close()
        store.update(state="credentials_connected", last_error=None, **{name: True})
        store.audit("credential_connected", f"{name} validated and stored in login Keychain")
        return web.json_response({"ok": True, "credential": name, "stored": "macOS login Keychain"})

    async def blog_setup_forget_credential(request: web.Request) -> web.Response:
        require_blog_csrf(request)
        name = request.match_info["name"]
        if name not in {"github_setup", "github_publish", "vercel"}:
            raise web.HTTPBadRequest(text="unsupported credential type")
        vault = cast(CredentialVault | None, app[_BLOG_VAULT_KEY])
        store = cast(BlogSetupStore | None, app[_BLOG_STORE_KEY])
        if vault is None or store is None:
            raise web.HTTPServiceUnavailable(text="secure credential storage is unavailable")
        vault.delete(name)
        store.update(**{name: False}, state="credentials_changed")
        store.audit("credential_removed", f"{name} removed from local login Keychain; revoke it at its provider too")
        return web.json_response({"ok": True, "provider_revocation_required": True})

    async def logout(request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin not in {remote_origin, f"http://{request.headers.get('Host', '')}", "http://localhost:8768", "http://127.0.0.1:8768"}:
            raise web.HTTPForbidden(text="same-origin logout required")
        cookie = request.cookies.get("toothless_memory", "")
        if cookie:
            app[_SESSION_KEY].pop(_hash(cookie), None)
        response = web.json_response({"ok": True})
        is_remote = origin == remote_origin
        response.del_cookie("toothless_memory", path=base_path + "/" if is_remote else "/", secure=is_remote, httponly=True, samesite="Strict")
        return response

    prefixes = ("", base_path) if remote_store is not None else ("",)
    for prefix in prefixes:
        app.router.add_get(prefix + "/", index)
        app.router.add_get(prefix + "/app/", web_console_page)
        app.router.add_get(prefix + "/app", web_console_page)
        app.router.add_get(prefix + "/app/login", web_console_page)
        app.router.add_get(prefix + "/app/status", status_page)
        app.router.add_get(prefix + "/app/chat/{conversation_id:[0-9a-fA-F-]{36}}", web_console_chat_page)
        app.router.add_get(prefix + "/app/setup", web_console_setup_page)
        app.router.add_post(prefix + "/app/authorize", web_console_authorize)
        app.router.add_get(prefix + "/app/api/status", web_console_status)
        app.router.add_get(prefix + "/app/api/system-status", system_status)
        app.router.add_get(prefix + "/app/api/system-status/history", system_status_history)
        app.router.add_get(prefix + "/app/api/system-status/performance", system_status_performance)
        app.router.add_get(prefix + "/app/api/system-status/titles", system_status_titles)
        app.router.add_get(prefix + "/app/api/system-status/events", system_status_events)
        app.router.add_post(prefix + "/app/api/autonomous-policy", web_console_autonomous_policy)
        app.router.add_post(prefix + "/app/api/connect", web_console_connect)
        app.router.add_post(prefix + "/app/api/migrate-keychain", web_console_migrate_keychain)
        app.router.add_get(prefix + "/app/api/auth/session", web_auth_session)
        app.router.add_post(prefix + "/app/api/auth/login", web_auth_login)
        app.router.add_post(prefix + "/app/api/auth/bootstrap", web_auth_bootstrap)
        app.router.add_post(prefix + "/app/api/auth/logout", web_auth_logout)
        app.router.add_post(prefix + "/app/api/auth/logout-all", web_auth_logout_all)
        app.router.add_post(prefix + "/app/api/auth/password", web_auth_password_change)
        app.router.add_post(prefix + "/app/api/logout", web_console_logout)
        app.router.add_route("GET", prefix + "/app/api/projects", web_console_projects)
        app.router.add_route("POST", prefix + "/app/api/projects", web_console_projects)
        app.router.add_route("GET", prefix + "/app/api/conversations", web_console_conversations)
        app.router.add_route("POST", prefix + "/app/api/conversations", web_console_conversations)
        app.router.add_get(prefix + "/app/api/conversations/{conversation_id}", web_console_conversation)
        app.router.add_route("PATCH", prefix + "/app/api/conversations/{conversation_id}", web_console_conversation)
        app.router.add_route("DELETE", prefix + "/app/api/conversations/{conversation_id}", web_console_conversation)
        app.router.add_get(prefix + "/app/api/conversations/{conversation_id}/messages", web_console_messages)
        app.router.add_post(prefix + "/app/api/conversations/{conversation_id}/messages", web_console_messages)
        app.router.add_get(prefix + "/app/api/runs/{run_id:[0-9a-fA-F-]{36}}/events", web_console_run_events)
        app.router.add_post(prefix + "/app/api/runs/{run_id:[0-9a-fA-F-]{36}}/cancel", web_console_cancel_run)
        app.router.add_post(prefix + "/app/api/runs/{run_id:[0-9a-fA-F-]{36}}/retry", web_console_retry_run)
        app.router.add_post(prefix + "/app/api/runs/{run_id:[0-9a-fA-F-]{36}}/approve", web_console_approve_run)
        app.router.add_post(prefix + "/app/api/runs/{run_id:[0-9a-fA-F-]{36}}/reject", web_console_reject_run)
        if prefix:
            # Serve path mounts may normalize the mount root without its trailing slash.
            app.router.add_get(prefix, index)
        app.router.add_get(prefix + "/assets/{name}", static_asset)
        app.router.add_post(prefix + "/authorize", authorize)
        app.router.add_get(prefix + "/blog-setup/", blog_setup_page)
        app.router.add_get(prefix + "/blog-setup", blog_setup_page)
        app.router.add_post(prefix + "/blog-setup/authorize", blog_setup_authorize)
        app.router.add_get(prefix + "/blog-setup/api/status", blog_setup_status)
        app.router.add_post(prefix + "/blog-setup/api/credentials", blog_setup_credential)
        app.router.add_delete(prefix + "/blog-setup/api/credentials/{name}", blog_setup_forget_credential)
        app.router.add_post(prefix + "/logout", logout)
        app.router.add_get(prefix + "/api/projects", projects)
        app.router.add_get(prefix + "/api/graph", graph)
        app.router.add_get(prefix + "/api/expand", expand)
        app.router.add_get(prefix + "/api/node", node)
    return app


def _bounded_int(value: str, minimum: int, maximum: int, default: int) -> int:
    try:
        parsed = int(value)
    except ValueError:
        return default
    return min(maximum, max(minimum, parsed))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _local_path(path: str, prefix: str) -> str | None:
    if not prefix:
        return path
    if path == "/":
        # Tailscale Serve strips the mount prefix before proxying to the local app.
        return "/"
    if path == prefix:
        return "/"
    if path.startswith(prefix + "/"):
        return path[len(prefix):]
    if path in {"/authorize", "/logout"}:
        return path
    return path if path.startswith(("/api/", "/assets/", "/blog-setup", "/app")) else None


_BLOG_SETUP_HTML = """<!doctype html>
<html lang="en" data-carbon-theme="g100"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark"><meta name="referrer" content="no-referrer"><link rel="stylesheet" href="__BASE_PATH__/assets/carbon.css"><link rel="stylesheet" href="__BASE_PATH__/assets/blog_setup.css"><title>Toothless · Blog setup</title></head>
<body><header class="cds--header"><a class="cds--header__name" href="__BASE_PATH__/app/" aria-label="Toothless"><span class="cds--brand-mark" aria-hidden="true">T</span><span>Toothless <span class="cds--header__name--prefix">/ Blog setup</span></span></a><div class="cds--header-actions"><span class="cds--status-tag"><span aria-hidden="true"></span>Owner authorized</span></div></header>
<main class="cds--page blog-layout"><div class="blog-intro"><p class="cds--eyebrow">EXPERIMENTAL PUBLISHING SETUP</p><h1>Connect publishing services.</h1><p>Credentials are validated and stored in this Mac’s login Keychain. They are never sent to Telegram, OpenCode, or Ubuntu.</p><div class="blog-security"><strong>Fixed destination only</strong><span>Toothless enforces the reviewed repository and project allowlist.</span></div></div>
<section id="login" class="cds--panel blog-panel"><p class="cds--eyebrow">OWNER VERIFICATION</p><h2>Open setup</h2><label class="cds--label" for="code">One-time code from your private Toothless chat</label><input class="cds--text-input" id="code" type="password" autocomplete="one-time-code" maxlength="128"><button id="sign-in" class="cds--button cds--button--primary">Continue</button></section>
<section id="enroll" class="cds--panel blog-panel"><p class="cds--eyebrow">CREDENTIALS</p><h2>Connect services</h2><p>GitHub setup credential: create the target repository only. Use GitHub fine-grained access, account <b>logolica99</b>, with Repository creation: write. Source copy uses a separate token restricted to <b>logolica99/tech-pulse-toothless</b> with Contents: read/write. Do not grant access to the original repository for publishing.</p>
<p><a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noreferrer">GitHub fine-grained token settings</a></p>
<p>Vercel credential is validated against the personal account <b>logolica99</b>; use the shortest practical expiration. The app enforces the exact project allowlist.</p>
<p><a href="https://vercel.com/account/tokens" target="_blank" rel="noreferrer">Vercel token settings</a></p>
<p>If Vercel reports that GitHub access is missing, connect or authorize the GitHub account in Vercel and grant access to only <b>tech-pulse-toothless</b> where repository selection is available. See the <a href="https://vercel.com/docs/git/vercel-for-github" target="_blank" rel="noreferrer">official Vercel GitHub integration guide</a>. Toothless will not switch repositories or deployment methods.</p>
<label class="cds--label" for="kind">Credential type</label><select class="cds--select" id="kind"><option value="github_setup">GitHub · create experimental repository</option><option value="github_publish">GitHub · publish to target repository only</option><option value="vercel">Vercel · experimental project</option></select>
<label class="cds--label blog-secret-label" for="secret">Credential</label><input class="cds--text-input" id="secret" type="password" autocomplete="new-password" maxlength="4096"><div class="blog-actions"><button id="save" class="cds--button cds--button--primary">Validate and store</button><button id="remove" class="cds--button cds--button--secondary">Remove local credential</button></div><p id="status" class="cds--status-line" role="status"></p><pre id="connections"></pre>
<p class="blog-footnote">Rotation: enroll a replacement credential. Removal clears only the local Keychain item; revoke the old credential at its provider separately.</p></section></main>
<script src="__BASE_PATH__/assets/toothless-pet.js" defer></script><script src="__BASE_PATH__/assets/blog_setup.js" defer></script></body></html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the private local Toothless Memory Explorer")
    parser.add_argument("--port", type=int, default=8768)
    parser.add_argument("--managed", action="store_true", help="run without printing a bearer token; Telegram one-use codes only")
    parser.add_argument("--web-runtime", action="store_true", help="load channel-independent owner and data paths")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("port must be between 1024 and 65535")
    if args.web_runtime and not args.managed:
        parser.error("--web-runtime requires --managed")
    web_lock_fd = acquire_web_lock() if args.managed else None
    runtime_config = WebRuntimeConfig.load() if args.web_runtime else None
    task_path = runtime_config.task_db if runtime_config is not None else _task_store_path()
    memory = MemoryStore(task_path.parent / "memory.sqlite3", read_only=True)
    tasks = TaskStore(task_path, read_only=True)
    token = secrets.token_urlsafe(32)
    remote_store = RemoteSessionStore(task_path.parent / "remote-sessions.sqlite3") if args.managed else None
    blog_store = BlogSetupStore(task_path.parent / "blog-setup.sqlite3") if args.managed else None
    blog_vault = MacOSKeychainVault() if args.managed and Path("/System/Library/Frameworks/Security.framework/Security").exists() else None
    web_config = WebConsoleConfig()
    web_store_state = "not_managed"
    web_vault = None
    web_owner = None
    web_store = None
    web_host_state = None
    owner_id_raw = _web_console_owner_raw(runtime_config)
    authorization_owner_id = int(owner_id_raw) if owner_id_raw.isdigit() else None
    if args.managed:
        state_db = runtime_config.host_state_db if runtime_config is not None else Path(os.environ.get(
            "TOOTHLESS_TELEGRAM_DB", "~/.local/share/toothless/telegram/updates.sqlite3",
        )).expanduser()
        web_host_state = WebHostStateStore.open(state_db)
    if args.managed:
        web_vault, web_owner, web_store, web_store_state = _load_web_console_runtime(
            web_config, owner_id_raw,
        )
    app = create_app(
        token, memory, tasks, remote_store=remote_store, blog_store=blog_store,
        remote_origin=runtime_config.remote_origin if runtime_config is not None else REMOTE_ORIGIN,
        blog_vault=blog_vault, web_store=web_store, web_vault=web_vault, web_owner=web_owner,
        web_config=web_config if args.managed else None, web_store_state=web_store_state,
        web_execution_policy=(None if runtime_config is not None else
                              web_config.get_execution_policy() if args.managed else None),
        web_host_state=web_host_state, authorization_owner_id=authorization_owner_id,
    )

    async def announce_ready(_app: web.Application) -> None:
        print("Memory Explorer ready on 127.0.0.1:%d" % args.port)
        if not args.managed:
            print("Temporary access token (enter in the sign-in panel; not saved to disk): %s" % token)

    app.on_startup.append(announce_ready)
    if web_store is not None:
        _install_web_store_lifecycle(app, web_store)
    if remote_store is not None:
        async def close_remote_store(_app: web.Application) -> None:
            remote_store.close()

        app.on_cleanup.append(close_remote_store)
    if blog_store is not None:
        async def close_blog_store(_app: web.Application) -> None:
            blog_store.close()

        app.on_cleanup.append(close_blog_store)
    if web_host_state is not None:
        async def close_web_host_state(_app: web.Application) -> None:
            web_host_state.close()

        app.on_cleanup.append(close_web_host_state)
    try:
        web.run_app(app, host="127.0.0.1", port=args.port, print=None)
    finally:
        if web_lock_fd is not None:
            os.close(web_lock_fd)


if __name__ == "__main__":
    main()
