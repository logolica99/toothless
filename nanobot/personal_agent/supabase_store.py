"""Host-mediated persistence for the private Toothless web application.

The Ubuntu worker never receives this connection. The runtime DSN belongs in the
owner-only host configuration; database access is restricted to the private schema/RLS role.
"""

from __future__ import annotations

import base64
import json
import re
import ssl
import time
import uuid
from datetime import date, datetime
from typing import Any, Awaitable, Callable, cast
from urllib.parse import parse_qs, urlsplit

from nanobot.personal_agent.conversation_title import fallback_conversation_title

MAX_PAGE = 100
_REQUIRED_WEB_TABLES = frozenset({
    "projects", "conversations", "messages", "agent_runs", "agent_events", "approval_requests",
    "project_context", "web_admin", "web_sessions", "web_login_limits", "web_auth_events",
})
_SAFE_HOST = re.compile(r"^(?:db\.[a-z0-9-]+\.supabase\.co|[a-z0-9.-]+\.pooler\.supabase\.com)$")
_RUN_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"dispatching", "cancelled", "failed"},
    "dispatching": {"running", "cancelling", "interrupted", "uncertain", "incomplete", "failed", "cancelled"},
    "running": {"awaiting_approval", "awaiting_input", "cancelling", "completed", "incomplete", "failed", "interrupted", "uncertain"},
    "working": {"awaiting_approval", "awaiting_input", "cancelling", "completed", "incomplete", "failed", "interrupted", "uncertain"},
    "awaiting_approval": {"queued", "cancelled", "failed"},
    "awaiting_input": {"queued", "cancelled", "failed"},
    "cancelling": {"cancelled", "completed", "incomplete", "uncertain", "failed"},
    "interrupted": {"running", "completed", "incomplete", "cancelled", "uncertain", "failed"},
    "uncertain": set(),
    "paused": {"queued", "cancelled"},
    "completed": set(),
    "incomplete": set(),
    "failed": set(),
    "cancelled": set(),
}


def owner_uuid(telegram_owner_id: int) -> uuid.UUID:
    if telegram_owner_id <= 0:
        raise ValueError("a configured Telegram owner is required")
    return uuid.uuid5(uuid.NAMESPACE_URL, f"toothless-owner:{telegram_owner_id}")


def json_record(record: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in dict(record).items():
        result[key] = str(value) if isinstance(value, uuid.UUID) else value.isoformat() if isinstance(value, (datetime, date)) else value
    return result


def _redact_sensitive_text(text: str) -> str:
    text = re.sub(
        r"(?i)(password|secret|api[_-]?key|access[_-]?token|client[_-]?secret)(\s*[:=]\s*)\S+",
        r"\1\2[redacted]", text,
    )
    text = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", text)
    text = re.sub(r"(?i)(postgres(?:ql)?://[^:/\s]+:)[^@/\s]+@", r"\1[redacted]@", text)
    return re.sub(r"\b(?:sk|ghp|github_pat)_[A-Za-z0-9_-]{16,}\b", "[redacted-token]", text)


def validate_supabase_dsn(dsn: str) -> None:
    """Reject non-Supabase destinations and unverified TLS configuration."""
    if not 20 <= len(dsn) <= 4096:
        raise ValueError("connection string is missing or too large")
    parsed = urlsplit(dsn)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.username or not parsed.password:
        raise ValueError("enter a PostgreSQL connection string with a username and password")
    host = (parsed.hostname or "").lower()
    if not _SAFE_HOST.fullmatch(host):
        raise ValueError("connection host must be a Supabase database or pooler endpoint")
    if parsed.path not in {"/postgres", "/toothless"}:
        raise ValueError("database name must be postgres or toothless")
    query = parse_qs(parsed.query)
    if any(key.casefold() in {"sslmode", "sslrootcert", "sslcert", "sslkey"} for key in query):
        raise ValueError("remove TLS query overrides; Toothless enforces certificate and hostname verification")


class _TimedConnection:
    """Measure client-observed PostgreSQL call wall time without recording SQL or values."""

    def __init__(self, connection: Any, metrics: dict[str, int]) -> None:
        self._connection = connection
        self._metrics = metrics

    def __getattr__(self, name: str) -> Any:
        method = getattr(self._connection, name)
        if name not in {"execute", "fetch", "fetchrow", "fetchval"}:
            return method

        async def timed_call(*args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            try:
                return await method(*args, **kwargs)
            finally:
                self._metrics["sql_round_trip_wall_ms"] = self._metrics.get("sql_round_trip_wall_ms", 0) + max(
                    0, int((time.perf_counter() - started) * 1000),
                )
                self._metrics["sql_call_count"] = self._metrics.get("sql_call_count", 0) + 1

        return timed_call


class SupabaseWebStore:
    """Small asyncpg repository; every operation runs under the owner RLS setting."""

    def __init__(
        self, dsn: str, owner_id: uuid.UUID, *, pool_factory: Any = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        validate_supabase_dsn(dsn)
        self._dsn = dsn
        self.owner_id = owner_id
        self._pool_factory: Callable[..., Awaitable[Any]] | None = cast(Callable[..., Awaitable[Any]] | None, pool_factory)
        self._ssl_context = ssl_context
        self._pool: Any = None

    async def connect(self) -> None:
        if self._pool is not None:
            return
        factory = self._pool_factory
        if factory is None:
            try:
                import asyncpg  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError("The PostgreSQL driver is not installed on this controller") from exc
            factory = cast(Callable[..., Awaitable[Any]], asyncpg.create_pool)
        context = self._ssl_context or ssl.create_default_context()
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Supabase TLS must verify the certificate and hostname")
        self._pool = await factory(
            dsn=self._dsn, ssl=context, min_size=1, max_size=3,
            command_timeout=8, timeout=8,
        )
        await self.health()

    async def close(self) -> None:
        pool, self._pool = self._pool, None
        if pool is not None:
            await pool.close()

    async def health(self) -> bool:
        async with self._owner_connection() as connection:
            await connection.fetchval("SELECT 1")
        return True

    async def verify_schema(self) -> None:
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema=$1 ORDER BY table_name",
                "toothless_private",
            )
            objects = {str(row["table_name"]): str(row["table_type"]) for row in rows}
            actual_tables = {name for name, kind in objects.items() if kind == "BASE TABLE"}
            missing = sorted(_REQUIRED_WEB_TABLES - actual_tables)
            unexpected = sorted(
                f"{name} ({kind})" for name, kind in objects.items()
                if name not in _REQUIRED_WEB_TABLES or kind != "BASE TABLE"
            )
            if missing or unexpected:
                details: list[str] = []
                if missing:
                    details.append("missing required tables: " + ", ".join(missing))
                if unexpected:
                    details.append("unexpected schema objects: " + ", ".join(unexpected))
                raise LookupError("Supabase schema mismatch; " + "; ".join(details))

    async def verify_agent_execution_schema(self) -> None:
        """Require the reviewed Phase 09.1 run projection before any dispatch is admitted."""
        async with self._owner_connection() as connection:
            columns = await connection.fetch(
                "SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2",
                "toothless_private", "agent_runs",
            )
            column_names = {str(row["column_name"]) for row in columns}
            if "session_id" not in column_names:
                raise LookupError("Apply Supabase migration 0003_agent_execution_projection.sql before enabling agent runs")
            constraints = await connection.fetch(
                "SELECT pg_get_constraintdef(oid) AS definition FROM pg_constraint "
                "WHERE conrelid='toothless_private.agent_runs'::regclass AND contype='c'",
            )
            definitions = " ".join(str(row["definition"]) for row in constraints)
            required_states = {
                "queued", "dispatching", "running", "working", "awaiting_approval", "awaiting_input",
                "paused", "cancelling", "cancelled", "completed", "incomplete", "failed", "interrupted", "uncertain",
            }
            if not all(f"'{state}'" in definitions for state in required_states):
                raise LookupError("Agent-run state constraint is incomplete; review and apply migration 0003")

    class _OwnerConnection:
        def __init__(self, store: "SupabaseWebStore", timing_metrics: dict[str, int] | None = None) -> None:
            self.store = store
            self.timing_metrics = timing_metrics
            self.connection: Any = None

        def _record_elapsed(self, name: str, started: float) -> None:
            if self.timing_metrics is not None:
                elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
                self.timing_metrics[name] = self.timing_metrics.get(name, 0) + elapsed_ms

        async def __aenter__(self) -> Any:
            if self.store._pool is None:
                raise RuntimeError("Supabase is not connected")
            started = time.perf_counter()
            self.connection = await self.store._pool.acquire()
            self._record_elapsed("connection_acquire_ms", started)
            try:
                started = time.perf_counter()
                self.transaction = self.connection.transaction()
                await self.transaction.start()
                self._record_elapsed("transaction_begin_ms", started)
                started = time.perf_counter()
                await self.connection.execute("SELECT set_config('app.owner_id', $1, true)", str(self.store.owner_id))
                self._record_elapsed("owner_session_setup_ms", started)
            except Exception:
                try:
                    await self.transaction.rollback()
                finally:
                    await self.store._pool.release(self.connection)
                raise
            if self.timing_metrics is None:
                return self.connection
            return _TimedConnection(self.connection, self.timing_metrics)

        async def __aexit__(self, _kind: Any, _value: Any, _traceback: Any) -> None:
            try:
                if _kind is None:
                    started = time.perf_counter()
                    await self.transaction.commit()
                    self._record_elapsed("transaction_commit_ms", started)
                else:
                    await self.transaction.rollback()
            finally:
                await self.store._pool.release(self.connection)

    def _owner_connection(
        self, timing_metrics: dict[str, int] | None = None,
    ) -> "SupabaseWebStore._OwnerConnection":
        return self._OwnerConnection(self, timing_metrics)

    @staticmethod
    def _encode_cursor(created_at: datetime, record_id: uuid.UUID) -> str:
        value = json.dumps([created_at.isoformat(), str(record_id)], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str | None) -> tuple[datetime, uuid.UUID] | None:
        if not cursor:
            return None
        if len(cursor) > 512:
            raise ValueError("pagination cursor is invalid")
        try:
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            created_at, record_id = json.loads(raw)
            timestamp = datetime.fromisoformat(created_at)
            if timestamp.tzinfo is None:
                raise ValueError
            return timestamp, uuid.UUID(record_id)
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            raise ValueError("pagination cursor is invalid") from None

    async def list_conversations(self, limit: int = 50, cursor: str | None = None) -> dict[str, Any]:
        limit = max(1, min(MAX_PAGE, int(limit)))
        page = self._decode_cursor(cursor)
        async with self._owner_connection() as connection:
            if page:
                rows = await connection.fetch(
                    "SELECT id, project_id, title, created_at, updated_at FROM toothless_private.conversations "
                    "WHERE owner_id=$1 AND archived_at IS NULL AND (updated_at,id)<($2,$3) "
                    "ORDER BY updated_at DESC,id DESC LIMIT $4", self.owner_id, page[0], page[1], limit + 1,
                )
            else:
                rows = await connection.fetch(
                    "SELECT id, project_id, title, created_at, updated_at FROM toothless_private.conversations "
                    "WHERE owner_id=$1 AND archived_at IS NULL ORDER BY updated_at DESC,id DESC LIMIT $2",
                    self.owner_id, limit + 1,
                )
            more = len(rows) > limit
            rows = rows[:limit]
            next_cursor = self._encode_cursor(rows[-1]["updated_at"], rows[-1]["id"]) if more and rows else None
            return {"conversations": [json_record(row) for row in rows], "next_cursor": next_cursor}

    async def list_projects(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(MAX_PAGE, int(limit)))
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT id,name,description,workspace_ref,created_at,updated_at "
                "FROM toothless_private.projects WHERE owner_id=$1 ORDER BY updated_at DESC LIMIT $2",
                self.owner_id, limit,
            )
            return [json_record(row) for row in rows]

    async def messages(self, conversation_id: uuid.UUID, before: str | None = None) -> dict[str, Any] | None:
        cursor = self._decode_cursor(before)
        async with self._owner_connection() as connection:
            exists = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.conversations WHERE owner_id=$1 AND id=$2 AND archived_at IS NULL)",
                self.owner_id, conversation_id,
            )
            if not exists:
                return None
            if cursor:
                rows = await connection.fetch(
                    "SELECT m.id,m.client_request_id,m.role,m.content,m.content_type,m.created_at,m.associated_run_id,m.status,r.error_category,r.permission_scope "
                    "FROM toothless_private.messages m LEFT JOIN toothless_private.agent_runs r "
                    "ON r.owner_id=m.owner_id AND r.id=m.associated_run_id "
                    "WHERE m.owner_id=$1 AND m.conversation_id=$2 AND (m.created_at,m.id)<($3,$4) "
                    "ORDER BY m.created_at DESC,m.id DESC LIMIT 51", self.owner_id, conversation_id, cursor[0], cursor[1],
                )
            else:
                rows = await connection.fetch(
                    "SELECT m.id,m.client_request_id,m.role,m.content,m.content_type,m.created_at,m.associated_run_id,m.status,r.error_category,r.permission_scope "
                    "FROM toothless_private.messages m LEFT JOIN toothless_private.agent_runs r "
                    "ON r.owner_id=m.owner_id AND r.id=m.associated_run_id "
                    "WHERE m.owner_id=$1 AND m.conversation_id=$2 "
                    "ORDER BY m.created_at DESC,m.id DESC LIMIT 51", self.owner_id, conversation_id,
                )
            more = len(rows) > 50
            rows = rows[:50]
            next_cursor = self._encode_cursor(rows[-1]["created_at"], rows[-1]["id"]) if more and rows else None
            return {"messages": [json_record(row) for row in reversed(rows)], "next_cursor": next_cursor}

    async def get_conversation(self, conversation_id: uuid.UUID) -> dict[str, Any] | None:
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "SELECT id,project_id,title,created_at,updated_at FROM toothless_private.conversations "
                "WHERE owner_id=$1 AND id=$2 AND archived_at IS NULL", self.owner_id, conversation_id,
            )
            return json_record(row) if row else None

    async def update_generated_conversation_title(
        self, conversation_id: uuid.UUID, title: str, *, expected_title: str, expected_updated_at: datetime,
    ) -> bool:
        """Set a generated title only while the deterministic title/version is unchanged."""
        title = " ".join(title.split())
        if not 2 <= len(title) <= 80 or not 1 <= len(expected_title) <= 200:
            raise ValueError("generated conversation title is outside supported bounds")
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "UPDATE toothless_private.conversations SET title=$5,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND title=$3 AND updated_at=$4 AND archived_at IS NULL RETURNING id",
                self.owner_id, conversation_id, expected_title, expected_updated_at, title,
            )
            return row is not None

    async def rename_conversation(
        self, conversation_id: uuid.UUID, title: str, expected_updated_at: datetime,
    ) -> dict[str, Any]:
        title = " ".join(title.split())
        if not 1 <= len(title) <= 200:
            raise ValueError("conversation title must contain 1–200 characters")
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "UPDATE toothless_private.conversations SET title=$4,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND updated_at=$3 AND archived_at IS NULL "
                "RETURNING id,project_id,title,created_at,updated_at",
                self.owner_id, conversation_id, expected_updated_at, title,
            )
            if row:
                return json_record(row)
            exists = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.conversations WHERE owner_id=$1 AND id=$2 AND archived_at IS NULL)",
                self.owner_id, conversation_id,
            )
            if not exists:
                raise LookupError("conversation was not found")
            raise RuntimeError("conversation was changed elsewhere; reload before renaming")

    async def delete_conversation(self, conversation_id: uuid.UUID) -> bool:
        """Hard-delete owner conversation data atomically; never deletes external files."""
        blocked_reason: str | None = None
        async with self._owner_connection() as connection:
            conversation = await connection.fetchrow(
                "SELECT id FROM toothless_private.conversations WHERE owner_id=$1 AND id=$2 AND archived_at IS NULL FOR UPDATE",
                self.owner_id, conversation_id,
            )
            if not conversation:
                return False
            runs = await connection.fetch(
                "SELECT id,state FROM toothless_private.agent_runs WHERE owner_id=$1 AND conversation_id=$2 FOR UPDATE",
                self.owner_id, conversation_id,
            )
            active = {"queued", "working", "awaiting_approval", "awaiting_input", "paused", "cancelling", "interrupted", "uncertain"}
            run_ids = [run["id"] for run in runs]
            if run_ids:
                await connection.execute(
                    "UPDATE toothless_private.approval_requests SET status='expired' "
                    "WHERE owner_id=$1 AND run_id=ANY($2::uuid[]) AND status='pending'",
                    self.owner_id, run_ids,
                )
            if any(str(run["state"]) in active for run in runs):
                blocked_reason = "conversation has an active or unresolved run; cancel and reconcile it before deleting"
            if run_ids and blocked_reason is None:
                await connection.execute(
                    "DELETE FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=ANY($2::uuid[])",
                    self.owner_id, run_ids,
                )
                await connection.execute(
                    "DELETE FROM toothless_private.approval_requests WHERE owner_id=$1 AND run_id=ANY($2::uuid[])",
                    self.owner_id, run_ids,
                )
            if blocked_reason is None:
                await connection.execute(
                    "DELETE FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2", self.owner_id, conversation_id,
                )
                if run_ids:
                    await connection.execute(
                        "DELETE FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=ANY($2::uuid[])", self.owner_id, run_ids,
                    )
                await connection.execute(
                    "DELETE FROM toothless_private.conversations WHERE owner_id=$1 AND id=$2", self.owner_id, conversation_id,
                )
        if blocked_reason:
            raise RuntimeError(blocked_reason)
        return True

    async def create_conversation(
        self, title: str, project_id: uuid.UUID | None = None, conversation_id: uuid.UUID | None = None
    ) -> uuid.UUID:
        title = title.strip()[:200]
        if not title:
            raise ValueError("conversation title is required")
        conversation_id = conversation_id or uuid.uuid4()
        async with self._owner_connection() as connection:
            if project_id is None:
                await connection.execute(
                    "INSERT INTO toothless_private.conversations(id,owner_id,project_id,title) VALUES($1,$2,NULL,$3) "
                    "ON CONFLICT (id) DO NOTHING",
                    conversation_id, self.owner_id, title,
                )
            else:
                result = await connection.execute(
                    "INSERT INTO toothless_private.conversations(id,owner_id,project_id,title) "
                    "SELECT $1,$2,p.id,$4 FROM toothless_private.projects p WHERE p.id=$3 AND p.owner_id=$2 "
                    "ON CONFLICT (id) DO NOTHING",
                    conversation_id, self.owner_id, project_id, title,
                )
                if result.endswith(" 0"):
                    existing = await connection.fetchval(
                        "SELECT 1 FROM toothless_private.conversations WHERE id=$1 AND owner_id=$2",
                        conversation_id, self.owner_id,
                    )
                    if not existing:
                        raise LookupError("project was not found")
            existing = await connection.fetchval(
                "SELECT 1 FROM toothless_private.conversations WHERE id=$1 AND owner_id=$2",
                conversation_id, self.owner_id,
            )
            if not existing:
                raise LookupError("conversation could not be created")
        return conversation_id

    async def create_project(self, name: str, description: str = "") -> uuid.UUID:
        name = name.strip()
        if not 1 <= len(name) <= 120 or len(description) > 4000:
            raise ValueError("project name or description is outside supported bounds")
        project_id = uuid.uuid4()
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "INSERT INTO toothless_private.projects(id,owner_id,name,description) VALUES($1,$2,$3,$4) "
                "ON CONFLICT(owner_id,name) DO UPDATE SET name=EXCLUDED.name RETURNING id",
                project_id, self.owner_id, name, description,
            )
            return row["id"]

    async def append_message(
        self, conversation_id: uuid.UUID, client_request_id: uuid.UUID, content: str,
    ) -> dict[str, Any]:
        if not content.strip() or len(content) > 8000:
            raise ValueError("message is empty or exceeds 8,000 characters")
        message_id = uuid.uuid4()
        async with self._owner_connection() as connection:
            existing = await connection.fetchrow(
                "SELECT id,conversation_id,role,content,created_at,status FROM toothless_private.messages "
                "WHERE owner_id=$1 AND client_request_id=$2", self.owner_id, client_request_id,
            )
            if existing:
                if existing["conversation_id"] != conversation_id or existing["content"] != content:
                    raise ValueError("idempotency key was already used for a different message")
                return json_record(existing)
            row = await connection.fetchrow(
                "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,status) "
                "SELECT $1,$2,c.id,'user',$4,$5,'stored_no_execution' FROM toothless_private.conversations c "
                "WHERE c.id=$3 AND c.owner_id=$2 AND c.archived_at IS NULL "
                "ON CONFLICT(owner_id,client_request_id) DO NOTHING RETURNING id,role,content,created_at,status",
                message_id, self.owner_id, conversation_id, content, client_request_id,
            )
            if row is None:
                existing = await connection.fetchrow(
                    "SELECT id,conversation_id,role,content,created_at,status FROM toothless_private.messages "
                    "WHERE owner_id=$1 AND client_request_id=$2", self.owner_id, client_request_id,
                )
                if existing and existing["conversation_id"] == conversation_id and existing["content"] == content:
                    return json_record(existing)
                if existing:
                    raise ValueError("idempotency key was already used for a different message")
                raise LookupError("conversation was not found")
            await connection.execute(
                "UPDATE toothless_private.conversations AS c SET updated_at=now(), "
                "title=CASE WHEN c.title='New conversation' OR c.title=(SELECT p.name || ' conversation' "
                "FROM toothless_private.projects p WHERE p.owner_id=$2 AND p.id=c.project_id) THEN $3 ELSE c.title END "
                "WHERE c.id=$1 AND c.owner_id=$2",
                conversation_id, self.owner_id, " ".join(content.split())[:77].rstrip() + ("…" if len(" ".join(content.split())) > 77 else ""),
            )
            await connection.execute(
                "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,status) "
                "VALUES($1,$2,$3,'system-visible-event',$4,$5,'notice')",
                uuid.uuid4(), self.owner_id, conversation_id,
                "Message saved. Agent execution is not enabled; no work was started.", uuid.uuid4(),
            )
            return json_record(row)

    async def admit_message_as_run(
        self, conversation_id: uuid.UUID, client_request_id: uuid.UUID, objective: str, *,
        policy_approved: bool = False, permission_scope: str = "vm-autonomous-v1",
    ) -> dict[str, Any]:
        """Atomically persist an idempotent user message and its durable queued run."""
        if policy_approved is not True or permission_scope != "vm-autonomous-v1":
            raise PermissionError("web agent execution policy is not approved")
        objective = objective.strip()
        if not objective or len(objective) > 8_000:
            raise ValueError("message is empty or exceeds 8,000 characters")
        run_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"toothless-web-run:{self.owner_id}:{conversation_id}:{client_request_id}",
        )
        async with self._owner_connection() as connection:
            existing = await connection.fetchrow(
                "SELECT m.id,m.conversation_id,m.role,m.content,m.created_at,m.status,m.associated_run_id "
                "FROM toothless_private.messages m WHERE m.owner_id=$1 AND m.client_request_id=$2 FOR UPDATE",
                self.owner_id, client_request_id,
            )
            if existing:
                if existing["conversation_id"] != conversation_id or existing["content"] != objective:
                    raise ValueError("idempotency key was already used for a different message")
                run = await connection.fetchrow(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND id=$2", self.owner_id, run_id,
                )
                if run is None or run["permission_scope"] != permission_scope:
                    raise RuntimeError("persisted message has no matching run; reconciliation is required")
                first_message = bool(await connection.fetchval(
                    "SELECT count(*)=1 FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2 AND role='user'",
                    self.owner_id, conversation_id,
                ))
                return {"message": json_record(existing), "run": json_record(run), "created": False,
                        "first_user_message": first_message}
            conversation = await connection.fetchrow(
                "SELECT c.id,c.project_id FROM toothless_private.conversations c "
                "WHERE c.owner_id=$1 AND c.id=$2 AND c.archived_at IS NULL FOR UPDATE",
                self.owner_id, conversation_id,
            )
            if conversation is None:
                raise LookupError("conversation was not found")
            first_user_message = not bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2 AND role='user')",
                self.owner_id, conversation_id,
            ))
            run = await connection.fetchrow(
                "INSERT INTO toothless_private.agent_runs(id,owner_id,conversation_id,project_id,objective,state,phase,permission_scope) "
                "VALUES($1,$2,$3,$4,$5,'queued','queued',$6) "
                "ON CONFLICT(id) DO NOTHING RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,"
                "permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                run_id, self.owner_id, conversation_id, conversation["project_id"], objective, permission_scope,
            )
            if run is None:
                run = await connection.fetchrow(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND id=$2 FOR UPDATE", self.owner_id, run_id,
                )
                if run is None or run["permission_scope"] != permission_scope:
                    raise RuntimeError("run admission conflict requires reconciliation")
            message = await connection.fetchrow(
                "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,associated_run_id,status) "
                "VALUES($1,$2,$3,'user',$4,$5,$6,'queued') "
                "ON CONFLICT(owner_id,client_request_id) DO NOTHING "
                "RETURNING id,conversation_id,role,content,created_at,status,associated_run_id",
                uuid.uuid4(), self.owner_id, conversation_id, objective, client_request_id, run_id,
            )
            if message is None:
                raise RuntimeError("message admission conflict requires reconciliation")
            await connection.execute(
                "UPDATE toothless_private.conversations AS c SET updated_at=now(),title=CASE WHEN $4 AND "
                "(c.title='New conversation' OR c.title=(SELECT p.name || ' conversation' FROM toothless_private.projects p "
                "WHERE p.owner_id=$1 AND p.id=c.project_id)) THEN $3 ELSE c.title END WHERE c.owner_id=$1 AND c.id=$2",
                self.owner_id, conversation_id, fallback_conversation_title(objective), first_user_message,
            )
            await self._insert_agent_event(
                connection, run_id, 1, "run_state",
                "Run queued for the VM-autonomous profile.",
                None, {"status": "queued"},
            )
            return {"message": json_record(message), "run": json_record(run), "created": True,
                    "first_user_message": first_user_message}

    async def admit_message_for_approval(
        self, conversation_id: uuid.UUID, client_request_id: uuid.UUID, objective: str,
    ) -> dict[str, Any]:
        """Persist an owner message as a run proposal without authorizing execution."""
        objective = objective.strip()
        if not objective or len(objective) > 8_000:
            raise ValueError("message is empty or exceeds 8,000 characters")
        run_id = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"toothless-web-run:{self.owner_id}:{conversation_id}:{client_request_id}",
        )
        async with self._owner_connection() as connection:
            existing = await connection.fetchrow(
                "SELECT m.id,m.conversation_id,m.role,m.content,m.created_at,m.status,m.associated_run_id "
                "FROM toothless_private.messages m WHERE m.owner_id=$1 AND m.client_request_id=$2 FOR UPDATE",
                self.owner_id, client_request_id,
            )
            if existing:
                if existing["conversation_id"] != conversation_id or existing["content"] != objective:
                    raise ValueError("idempotency key was already used for a different message")
                run = await connection.fetchrow(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND id=$2", self.owner_id, run_id,
                )
                if run is None:
                    raise RuntimeError("persisted message has no matching run; reconciliation is required")
                first_message = bool(await connection.fetchval(
                    "SELECT count(*)=1 FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2 AND role='user'",
                    self.owner_id, conversation_id,
                ))
                return {"message": json_record(existing), "run": json_record(run), "created": False,
                        "first_user_message": first_message}
            conversation = await connection.fetchrow(
                "SELECT c.id,c.project_id FROM toothless_private.conversations c "
                "WHERE c.owner_id=$1 AND c.id=$2 AND c.archived_at IS NULL FOR UPDATE",
                self.owner_id, conversation_id,
            )
            if conversation is None:
                raise LookupError("conversation was not found")
            first_user_message = not bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2 AND role='user')",
                self.owner_id, conversation_id,
            ))
            run = await connection.fetchrow(
                "INSERT INTO toothless_private.agent_runs(id,owner_id,conversation_id,project_id,objective,state,phase,permission_scope) "
                "VALUES($1,$2,$3,$4,$5,'awaiting_approval','awaiting_approval','workspace-v1-once') "
                "ON CONFLICT(id) DO NOTHING RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,"
                "permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                run_id, self.owner_id, conversation_id, conversation["project_id"], objective,
            )
            if run is None:
                run = await connection.fetchrow(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND id=$2 FOR UPDATE", self.owner_id, run_id,
                )
                if run is None or run["permission_scope"] != "workspace-v1-once":
                    raise RuntimeError("run admission conflict requires reconciliation")
            message = await connection.fetchrow(
                "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,associated_run_id,status) "
                "VALUES($1,$2,$3,'user',$4,$5,$6,'awaiting_approval') "
                "ON CONFLICT(owner_id,client_request_id) DO NOTHING "
                "RETURNING id,conversation_id,role,content,created_at,status,associated_run_id",
                uuid.uuid4(), self.owner_id, conversation_id, objective, client_request_id, run_id,
            )
            if message is None:
                raise RuntimeError("message admission conflict requires reconciliation")
            await connection.execute(
                "UPDATE toothless_private.conversations AS c SET updated_at=now(),title=CASE WHEN $4 AND "
                "(c.title='New conversation' OR c.title=(SELECT p.name || ' conversation' FROM toothless_private.projects p "
                "WHERE p.owner_id=$1 AND p.id=c.project_id)) THEN $3 ELSE c.title END WHERE c.owner_id=$1 AND c.id=$2",
                self.owner_id, conversation_id, fallback_conversation_title(objective), first_user_message,
            )
            await self._insert_agent_event(
                connection, run_id, 1, "run_state",
                "Run awaits a separate owner approval; no work was dispatched.",
                None, {"status": "awaiting_approval"},
            )
            return {"message": json_record(message), "run": json_record(run), "created": True,
                    "first_user_message": first_user_message}

    async def pending_agent_run_approvals(self, limit: int = 5) -> list[dict[str, Any]]:
        """Return bounded, owner-scoped proposals for explicit trusted-controller review."""
        limit = max(1, min(10, int(limit)))
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT r.id,r.conversation_id,r.project_id,r.execution_id,r.objective,r.state,r.phase,"
                "r.permission_scope,r.error_category,r.started_at,r.updated_at,r.finished_at,r.session_id,"
                "m.client_request_id FROM toothless_private.agent_runs r "
                "JOIN toothless_private.messages m ON m.owner_id=r.owner_id AND m.associated_run_id=r.id AND m.role='user' "
                "WHERE r.owner_id=$1 AND r.state='awaiting_approval' AND r.permission_scope='workspace-v1-once' "
                "ORDER BY r.updated_at,r.id LIMIT $2", self.owner_id, limit,
            )
            return [json_record(row) for row in rows]

    async def queued_one_shot_runs(self, limit: int = 10) -> list[dict[str, Any]]:
        """Return bounded one-shot candidates; host authorization is checked separately."""
        limit = max(1, min(20, int(limit)))
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT r.id,r.conversation_id,r.project_id,r.execution_id,r.objective,r.state,r.phase,"
                "r.permission_scope,r.error_category,r.started_at,r.updated_at,r.finished_at,r.session_id,"
                "m.client_request_id FROM toothless_private.agent_runs r "
                "JOIN toothless_private.messages m ON m.owner_id=r.owner_id AND m.associated_run_id=r.id AND m.role='user' "
                "WHERE r.owner_id=$1 AND r.state='queued' AND r.permission_scope='workspace-v1-once' "
                "ORDER BY r.updated_at,r.id LIMIT $2", self.owner_id, limit,
            )
            return [json_record(row) for row in rows]

    async def claim_authorized_agent_run(self, run_id: uuid.UUID) -> dict[str, Any] | None:
        """Claim one exact approved run, while preserving global unresolved-run exclusion."""
        async with self._owner_connection() as connection:
            await connection.execute("SELECT pg_advisory_xact_lock(hashtext('toothless-web-agent-dispatcher'))")
            unresolved = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.agent_runs WHERE owner_id=$1 "
                "AND state IN ('dispatching','running','working','cancelling','interrupted','uncertain'))",
                self.owner_id,
            )
            if unresolved:
                return None
            claimed = await connection.fetchrow(
                "UPDATE toothless_private.agent_runs SET state='dispatching',phase='dispatching',execution_id=$3,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND state='queued' AND permission_scope='workspace-v1-once' "
                "RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                "error_category,started_at,updated_at,finished_at,session_id",
                self.owner_id, run_id, f"opencode-{run_id.hex}",
            )
            if claimed is not None:
                request_id = await connection.fetchval(
                    "SELECT client_request_id FROM toothless_private.messages "
                    "WHERE owner_id=$1 AND associated_run_id=$2 AND role='user' LIMIT 1",
                    self.owner_id, run_id,
                )
                sequence = int(await connection.fetchval(
                    "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                    self.owner_id, run_id,
                ))
                await self._insert_agent_event(
                    connection, run_id, sequence, "run_state", "Owner-approved one-shot run claimed by the host controller.",
                    None, {"status": "dispatching"},
                )
                result = json_record(claimed)
                result["client_request_id"] = str(request_id) if request_id is not None else None
                return result
            return None

    async def get_agent_run(self, run_id: uuid.UUID) -> dict[str, Any] | None:
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "SELECT r.id,r.conversation_id,r.project_id,r.execution_id,r.objective,r.state,r.phase,r.permission_scope,"
                "r.error_category,r.started_at,r.updated_at,r.finished_at,r.session_id,m.client_request_id "
                "FROM toothless_private.agent_runs r LEFT JOIN toothless_private.messages m "
                "ON m.owner_id=r.owner_id AND m.associated_run_id=r.id AND m.role='user' "
                "WHERE r.owner_id=$1 AND r.id=$2", self.owner_id, run_id,
            )
            return json_record(row) if row else None

    async def prepare_one_shot_approval(
        self, run_id: uuid.UUID, *, timing_metrics: dict[str, int] | None = None,
    ) -> dict[str, Any] | None:
        """Bind a pending follow-up to the latest completed session in its conversation."""
        owner_connection = self._owner_connection(timing_metrics) if timing_metrics is not None else self._owner_connection()
        async with owner_connection as connection:
            run = await connection.fetchrow(
                "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                "error_category,started_at,updated_at,finished_at,session_id,(SELECT m.client_request_id "
                "FROM toothless_private.messages m WHERE m.owner_id=r.owner_id AND m.associated_run_id=r.id "
                "AND m.role='user' LIMIT 1) AS client_request_id "
                "FROM toothless_private.agent_runs r WHERE r.owner_id=$1 AND r.id=$2 FOR UPDATE", self.owner_id, run_id,
            )
            if run is None:
                return None
            result = json_record(run)
            if (result.get("state") != "awaiting_approval"
                    or result.get("permission_scope") != "workspace-v1-once"
                    or result.get("session_id") is not None):
                return result
            previous_session = await connection.fetchval(
                "SELECT session_id FROM toothless_private.agent_runs WHERE owner_id=$1 AND conversation_id=$2 "
                "AND id<>$3 AND state='completed' AND session_id IS NOT NULL "
                "ORDER BY finished_at DESC NULLS LAST,updated_at DESC,id DESC LIMIT 1",
                self.owner_id, result["conversation_id"], run_id,
            )
            if previous_session is None:
                return result
            if (not isinstance(previous_session, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", previous_session)):
                raise ValueError("the previous conversation session identity is invalid")
            updated = await connection.fetchrow(
                "UPDATE toothless_private.agent_runs SET session_id=$3,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND state='awaiting_approval' AND permission_scope='workspace-v1-once' "
                "AND session_id IS NULL RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,"
                "permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                self.owner_id, run_id, previous_session,
            )
            if updated is None:
                raise RuntimeError("pending run changed while binding its prior conversation session")
            prepared = json_record(updated)
            prepared["client_request_id"] = result.get("client_request_id")
            return prepared

    async def unresolved_agent_runs(self) -> list[dict[str, Any]]:
        """Return durable non-queued work for host-ledger reconciliation, never replay."""
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND state IN ('dispatching','running','working','cancelling','interrupted','uncertain') "
                "ORDER BY updated_at,id LIMIT 50", self.owner_id,
            )
            return [json_record(row) for row in rows]

    async def agent_run_history(
        self, *, cursor: str | None = None, limit: int = 25, since: datetime | None = None,
    ) -> dict[str, Any]:
        """Return owner-scoped web execution history using a stable keyset cursor."""
        limit = max(1, min(100, int(limit)))
        before_updated_at: datetime | None = None
        before_id: uuid.UUID | None = None
        if cursor is not None:
            if not isinstance(cursor, str) or len(cursor) > 512:
                raise ValueError("run-history cursor is invalid")
            try:
                raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
                decoded = json.loads(raw)
                if not isinstance(decoded, dict):
                    raise ValueError
                before_updated_at = datetime.fromisoformat(decoded["updated_at"])
                before_id = uuid.UUID(decoded["id"])
            except (ValueError, KeyError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("run-history cursor is invalid") from None
        async with self._owner_connection() as connection:
            if before_updated_at is None or before_id is None:
                if since is not None:
                    rows = await connection.fetch(
                        "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                        "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                        "WHERE owner_id=$1 AND updated_at >= $2 ORDER BY updated_at DESC,id DESC LIMIT $3",
                        self.owner_id, since, limit + 1,
                    )
                else:
                    rows = await connection.fetch(
                        "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                        "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                        "WHERE owner_id=$1 ORDER BY updated_at DESC,id DESC LIMIT $2", self.owner_id, limit + 1,
                    )
            elif since is not None:
                rows = await connection.fetch(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND updated_at >= $2 AND (updated_at<$3 OR (updated_at=$3 AND id<$4)) "
                    "ORDER BY updated_at DESC,id DESC LIMIT $5", self.owner_id, since, before_updated_at, before_id, limit + 1,
                )
            else:
                rows = await connection.fetch(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND (updated_at<$2 OR (updated_at=$2 AND id<$3)) "
                    "ORDER BY updated_at DESC,id DESC LIMIT $4", self.owner_id, before_updated_at, before_id, limit + 1,
                )
        has_more = len(rows) > limit
        page = [json_record(row) for row in rows[:limit]]
        next_cursor = None
        if has_more and page:
            last = page[-1]
            next_cursor = base64.urlsafe_b64encode(json.dumps({
                "updated_at": str(last["updated_at"]), "id": str(last["id"]),
            }, separators=(",", ":")).encode()).decode().rstrip("=")
        return {"runs": page, "next_cursor": next_cursor}

    async def queued_agent_runs(self, *, permission_scope: str, limit: int = 50) -> list[dict[str, Any]]:
        """Return bounded FIFO candidates for the host-owned fair scheduler."""
        if permission_scope != "vm-autonomous-v1":
            raise ValueError("fair queue candidates require vm-autonomous-v1")
        limit = max(1, min(100, int(limit)))
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT r.id,r.conversation_id,r.project_id,r.execution_id,r.objective,r.state,r.phase,"
                "r.permission_scope,r.error_category,r.started_at,r.updated_at,r.finished_at,r.session_id,"
                "m.client_request_id FROM toothless_private.agent_runs r "
                "JOIN toothless_private.messages m ON m.owner_id=r.owner_id AND m.associated_run_id=r.id AND m.role='user' "
                "WHERE r.owner_id=$1 AND r.state='queued' AND r.permission_scope=$2 "
                "ORDER BY r.updated_at,r.id LIMIT $3", self.owner_id, permission_scope, limit,
            )
            return [json_record(row) for row in rows]

    async def has_queued_agent_runs(self, *, permission_scope: str) -> bool:
        """Read only whether the configured automatic scope has durable queued work."""
        if permission_scope != "vm-autonomous-v1":
            raise ValueError("automatic queue scope must be vm-autonomous-v1")
        async with self._owner_connection() as connection:
            return bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND state='queued' AND permission_scope=$2)",
                self.owner_id, permission_scope,
            ))

    async def claim_fair_agent_run(
        self, run_id: uuid.UUID, *, permission_scope: str = "vm-autonomous-v1",
    ) -> dict[str, Any] | None:
        """Claim one exact standing-policy candidate under the global queue lock."""
        if permission_scope != "vm-autonomous-v1":
            raise ValueError("automatic dispatcher scope is not authorized")
        async with self._owner_connection() as connection:
            await connection.execute("SELECT pg_advisory_xact_lock(hashtext('toothless-web-agent-dispatcher'))")
            unresolved = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.agent_runs WHERE owner_id=$1 "
                "AND state IN ('dispatching','running','working','cancelling','interrupted','uncertain'))",
                self.owner_id,
            )
            if unresolved:
                return None
            claimed = await connection.fetchrow(
                "UPDATE toothless_private.agent_runs SET state='dispatching',phase='dispatching',"
                "execution_id=$3,updated_at=now() WHERE owner_id=$1 AND id=$2 AND state='queued' "
                "AND permission_scope=$4 RETURNING id,conversation_id,project_id,execution_id,"
                "objective,state,phase,permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                self.owner_id, run_id, f"opencode-{run_id.hex}", permission_scope,
            )
            if claimed is None:
                return None
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                self.owner_id, run_id,
            ))
            await self._insert_agent_event(
                connection, run_id, sequence, "run_state",
                "VM-autonomous run claimed by the host controller.",
                None, {"status": "dispatching"},
            )
            request_id = await connection.fetchval(
                "SELECT client_request_id FROM toothless_private.messages "
                "WHERE owner_id=$1 AND associated_run_id=$2 AND role='user' LIMIT 1", self.owner_id, run_id,
            )
            result = json_record(claimed)
            result["client_request_id"] = str(request_id) if request_id is not None else None
            return result

    async def request_agent_cancellation(self, run_id: uuid.UUID) -> dict[str, Any]:
        """Persist cancellation intent; the host dispatcher must confirm worker termination."""
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "SELECT state FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=$2 FOR UPDATE",
                self.owner_id, run_id,
            )
            if row is None:
                raise LookupError("agent run was not found")
            current = str(row["state"])
            target = "cancelled" if current in {"queued", "awaiting_approval", "awaiting_input", "paused"} else "cancelling" if current in {"dispatching", "running", "working"} else current
            if target != current and target not in _RUN_TRANSITIONS.get(current, set()):
                raise ValueError("agent run cannot be cancelled from its current state")
            updated = await connection.fetchrow(
                "UPDATE toothless_private.agent_runs SET state=$3,phase=CASE WHEN $3='cancelled' THEN 'cancelled' ELSE 'cancelling' END, "
                "finished_at=CASE WHEN $3='cancelled' THEN now() ELSE finished_at END,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,"
                "permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                self.owner_id, run_id, target,
            )
            if target != current:
                sequence = int(await connection.fetchval(
                    "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                    self.owner_id, run_id,
                ))
                await self._insert_agent_event(
                    connection, run_id, sequence, "run_state", f"Run state changed to {target}.",
                    None, {"status": target},
                )
            return json_record(updated)

    async def transition_agent_run(
        self, run_id: uuid.UUID, target: str, *, phase: str | None = None,
        execution_id: str | None = None, session_id: str | None = None,
        error_category: str | None = None, timing_metrics: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        if target not in _RUN_TRANSITIONS or phase is not None and not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", phase):
            raise ValueError("run state or phase is invalid")
        if execution_id is not None and not re.fullmatch(r"opencode-[0-9a-f]{32}", execution_id):
            raise ValueError("execution identity is invalid")
        if session_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ValueError("OpenCode session identity is invalid")
        if error_category is not None and not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", error_category):
            raise ValueError("error category is invalid")
        owner_connection = self._owner_connection(timing_metrics) if timing_metrics is not None else self._owner_connection()
        async with owner_connection as connection:
            row = await connection.fetchrow(
                "SELECT state FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=$2 FOR UPDATE",
                self.owner_id, run_id,
            )
            if row is None:
                raise LookupError("agent run was not found")
            current = str(row["state"])
            if target == current:
                same = await connection.fetchrow(
                    "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                    "WHERE owner_id=$1 AND id=$2", self.owner_id, run_id,
                )
                return json_record(same)
            if target not in _RUN_TRANSITIONS.get(current, set()):
                raise ValueError("agent run transition is not allowed")
            terminal = target in {"completed", "incomplete", "failed", "cancelled", "uncertain"}
            updated = await connection.fetchrow(
                "UPDATE toothless_private.agent_runs SET state=$3,phase=COALESCE($4,phase), "
                "execution_id=COALESCE($5,execution_id),session_id=COALESCE($6,session_id), "
                "error_category=$7,started_at=CASE WHEN $3 IN ('running','working') THEN COALESCE(started_at,now()) ELSE started_at END, "
                "finished_at=CASE WHEN $8 THEN now() ELSE NULL END,updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,"
                "permission_scope,error_category,started_at,updated_at,finished_at,session_id",
                self.owner_id, run_id, target, phase, execution_id, session_id, error_category, terminal,
            )
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                self.owner_id, run_id,
            ))
            await connection.execute(
                "UPDATE toothless_private.messages SET status=$3 WHERE owner_id=$1 AND associated_run_id=$2 AND role='user'",
                self.owner_id, run_id, target,
            )
            await self._insert_agent_event(
                connection, run_id, sequence, "run_state", f"Run state changed to {target}.",
                None, {"status": target, **({"error_category": error_category} if error_category else {})},
            )
            return json_record(updated)

    async def acknowledge_agent_run(self, run_id: uuid.UUID, execution_id: str) -> dict[str, Any]:
        """Publish running only after the worker accepted the exact execution, in one DB transaction."""
        if not re.fullmatch(r"opencode-[0-9a-f]{32}", execution_id):
            raise ValueError("execution identity is invalid")
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "SELECT state,execution_id FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=$2 FOR UPDATE",
                self.owner_id, run_id,
            )
            if row is None:
                raise LookupError("agent run was not found")
            current = str(row["state"])
            stored_execution = row["execution_id"]
            if stored_execution is not None and str(stored_execution) != execution_id:
                raise ValueError("worker acknowledgement does not match the claimed execution")
            if current == "dispatching":
                updated = await connection.fetchrow(
                    "UPDATE toothless_private.agent_runs SET state='running',phase='running',execution_id=$3,"
                    "started_at=COALESCE(started_at,now()),updated_at=now() WHERE owner_id=$1 AND id=$2 "
                    "RETURNING id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                    "error_category,started_at,updated_at,finished_at,session_id",
                    self.owner_id, run_id, execution_id,
                )
                sequence = int(await connection.fetchval(
                    "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                    self.owner_id, run_id,
                ))
                await connection.execute(
                    "UPDATE toothless_private.messages SET status='running' "
                    "WHERE owner_id=$1 AND associated_run_id=$2 AND role='user'",
                    self.owner_id, run_id,
                )
                await self._insert_agent_event(
                    connection, run_id, sequence, "run_state", "Run state changed to running.",
                    None, {"status": "running"},
                )
                return json_record(updated)
            record = await connection.fetchrow(
                "SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope,"
                "error_category,started_at,updated_at,finished_at,session_id FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND id=$2",
                self.owner_id, run_id,
            )
            return json_record(record)

    async def agent_events(self, run_id: uuid.UUID, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        if not 0 <= after <= 1_000_000 or not 1 <= limit <= 200:
            raise ValueError("event cursor is outside supported bounds")
        async with self._owner_connection() as connection:
            rows = await connection.fetch(
                "SELECT e.sequence,e.event_type,e.safe_summary,e.tool_name,e.safe_metadata,e.created_at "
                "FROM toothless_private.agent_events e JOIN toothless_private.agent_runs r ON r.id=e.run_id "
                "WHERE e.owner_id=$1 AND e.run_id=$2 AND r.owner_id=$1 AND e.sequence>$3 "
                "ORDER BY e.sequence LIMIT $4", self.owner_id, run_id, after, limit,
            )
            return [json_record(row) for row in rows]

    async def finish_agent_run(
        self, run_id: uuid.UUID, state: str, *, result: str | None = None,
        session_id: str | None = None, error_category: str | None = None,
    ) -> dict[str, Any]:
        if state not in {"completed", "incomplete", "failed", "cancelled", "uncertain"}:
            raise ValueError("run terminal state is invalid")
        if result is not None and len(result) > 48_000:
            raise ValueError("assistant result exceeds the storage limit")
        if result is not None:
            result = _redact_sensitive_text(result)
        if session_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ValueError("OpenCode session identity is invalid")
        if error_category is not None and not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", error_category):
            raise ValueError("error category is invalid")
        async with self._owner_connection() as connection:
            run = await connection.fetchrow(
                "SELECT id,conversation_id,state FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND id=$2 FOR UPDATE", self.owner_id, run_id,
            )
            if run is None:
                raise LookupError("agent run was not found")
            current = str(run["state"])
            if current in {"completed", "incomplete", "failed", "cancelled", "uncertain"}:
                return {"state": current, "duplicate": True}
            if state not in _RUN_TRANSITIONS.get(current, set()):
                raise ValueError("agent run cannot enter the requested terminal state")
            await connection.execute(
                "UPDATE toothless_private.agent_runs SET state=$3,phase=$3,session_id=COALESCE($4,session_id), "
                "error_category=$5,finished_at=now(),updated_at=now() WHERE owner_id=$1 AND id=$2",
                self.owner_id, run_id, state, session_id, error_category,
            )
            await connection.execute(
                "UPDATE toothless_private.messages SET status=$3 WHERE owner_id=$1 AND associated_run_id=$2 AND role='user'",
                self.owner_id, run_id, state,
            )
            if result is not None and result.strip():
                assistant_request_id = uuid.uuid5(run_id, "assistant-result")
                await connection.execute(
                    "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,associated_run_id,status) "
                    "VALUES($1,$2,$3,'assistant',$4,$5,$6,$7) ON CONFLICT(owner_id,client_request_id) DO NOTHING",
                    uuid.uuid5(run_id, "assistant-message"), self.owner_id, run["conversation_id"],
                    result, assistant_request_id, run_id, state,
                )
            await connection.execute(
                "UPDATE toothless_private.conversations SET updated_at=now() WHERE owner_id=$1 AND id=$2",
                self.owner_id, run["conversation_id"],
            )
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                self.owner_id, run_id,
            ))
            await self._insert_agent_event(
                connection, run_id, sequence, "run_state", f"Run finished with state {state}.",
                None, {"status": state, **({"error_category": error_category} if error_category else {})},
            )
            return {"state": state, "duplicate": False}

    async def resolve_uncertain_agent_run_as_incomplete(self, run_id: uuid.UUID) -> dict[str, Any]:
        """Explicitly abandon one uncertain run without claiming success or retrying it."""
        async with self._owner_connection() as connection:
            run = await connection.fetchrow(
                "SELECT id,conversation_id,state FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND id=$2 FOR UPDATE", self.owner_id, run_id,
            )
            if run is None:
                raise LookupError("agent run was not found")
            current = str(run["state"])
            if current == "incomplete":
                return {"state": current, "duplicate": True}
            if current != "uncertain":
                raise ValueError("only an uncertain agent run can be explicitly abandoned")
            await connection.execute(
                "UPDATE toothless_private.agent_runs SET state='incomplete',phase='incomplete', "
                "error_category='owner_abandoned_uncertain',finished_at=COALESCE(finished_at,now()),updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND state='uncertain'", self.owner_id, run_id,
            )
            await connection.execute(
                "UPDATE toothless_private.messages SET status='incomplete' "
                "WHERE owner_id=$1 AND associated_run_id=$2 AND role='user'", self.owner_id, run_id,
            )
            await connection.execute(
                "UPDATE toothless_private.conversations SET updated_at=now() WHERE owner_id=$1 AND id=$2",
                self.owner_id, run["conversation_id"],
            )
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                self.owner_id, run_id,
            ))
            await self._insert_agent_event(
                connection, run_id, sequence, "run_state",
                "Owner resolved the uncertain run as incomplete; it was not retried.", None,
                {"status": "incomplete", "error_category": "owner_abandoned_uncertain"},
            )
            return {"state": "incomplete", "duplicate": False}

    async def reconcile_uncertain_agent_run(
        self, run_id: uuid.UUID, execution_id: str, state: str, *, result: str | None = None,
        session_id: str | None = None, error_category: str | None = None,
    ) -> dict[str, Any]:
        """Resolve one uncertain run from its existing, authoritatively polled worker ID."""
        if not re.fullmatch(r"opencode-[0-9a-f]{32}", execution_id):
            raise ValueError("worker execution identity is invalid")
        if state not in {"completed", "incomplete", "failed", "cancelled"}:
            raise ValueError("reconciled run state is invalid")
        if (result is not None and (len(result) > 48_000 or not result.strip())
                or state == "completed" and result is None):
            raise ValueError("reconciled result is invalid")
        if result is not None:
            result = _redact_sensitive_text(result)
        if session_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
            raise ValueError("OpenCode session identity is invalid")
        if error_category is not None and not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", error_category):
            raise ValueError("error category is invalid")
        async with self._owner_connection() as connection:
            run = await connection.fetchrow(
                "SELECT id,conversation_id,state,execution_id FROM toothless_private.agent_runs "
                "WHERE owner_id=$1 AND id=$2 FOR UPDATE", self.owner_id, run_id,
            )
            if run is None:
                raise LookupError("agent run was not found")
            current = str(run["state"])
            if str(run["execution_id"] or "") != execution_id:
                raise ValueError("reconciliation execution does not match the claimed run")
            if current == state:
                return {"state": state, "duplicate": True}
            if current != "uncertain":
                raise ValueError("only an uncertain agent run can be reconciled")
            await connection.execute(
                "UPDATE toothless_private.agent_runs SET state=$3,phase=$3,session_id=COALESCE($4,session_id),"
                "error_category=$5,finished_at=COALESCE(finished_at,now()),updated_at=now() "
                "WHERE owner_id=$1 AND id=$2 AND state='uncertain'",
                self.owner_id, run_id, state, session_id, error_category,
            )
            await connection.execute(
                "UPDATE toothless_private.messages SET status=$3 WHERE owner_id=$1 "
                "AND associated_run_id=$2 AND role='user'", self.owner_id, run_id, state,
            )
            if result is not None:
                await connection.execute(
                    "INSERT INTO toothless_private.messages(id,owner_id,conversation_id,role,content,client_request_id,associated_run_id,status) "
                    "VALUES($1,$2,$3,'assistant',$4,$5,$6,$7) ON CONFLICT(owner_id,client_request_id) DO NOTHING",
                    uuid.uuid5(run_id, "assistant-message"), self.owner_id, run["conversation_id"], result,
                    uuid.uuid5(run_id, "assistant-result"), run_id, state,
                )
            await connection.execute(
                "UPDATE toothless_private.conversations SET updated_at=now() WHERE owner_id=$1 AND id=$2",
                self.owner_id, run["conversation_id"],
            )
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events "
                "WHERE owner_id=$1 AND run_id=$2", self.owner_id, run_id,
            ))
            summary = (
                "Existing worker execution reconciled to its verified terminal result."
                if state == "completed"
                else "Existing worker execution was interrupted; recoverable partial output was preserved."
                if result is not None
                else "Existing worker execution ended without a verified final result."
            )
            await self._insert_agent_event(
                connection, run_id, sequence, "run_state", summary, None,
                {"status": state, **({"error_category": error_category} if error_category else {})},
            )
            return {"state": state, "duplicate": False}

    async def append_next_agent_event(
        self, run_id: uuid.UUID, event_type: str, summary: str, *, tool_name: str | None = None,
        safe_metadata: dict[str, Any] | None = None,
    ) -> int:
        async with self._owner_connection() as connection:
            await connection.fetchrow(
                "SELECT id FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=$2 FOR UPDATE",
                self.owner_id, run_id,
            )
            sequence = int(await connection.fetchval(
                "SELECT COALESCE(max(sequence),0)+1 FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=$2",
                self.owner_id, run_id,
            ))
            await self._insert_agent_event(connection, run_id, sequence, event_type, summary, tool_name, safe_metadata)
            return sequence

    async def append_event(
        self, run_id: uuid.UUID, sequence: int, event_type: str, summary: str,
        *, tool_name: str | None = None, safe_metadata: dict[str, Any] | None = None,
    ) -> None:
        if (not 0 < sequence <= 1_000_000 or len(summary) > 2000
                or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", event_type)
                or tool_name is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", tool_name)):
            raise ValueError("event is outside supported bounds")
        async with self._owner_connection() as connection:
            await self._insert_agent_event(connection, run_id, sequence, event_type, summary, tool_name, safe_metadata)

    async def _insert_agent_event(
        self, connection: Any, run_id: uuid.UUID, sequence: int, event_type: str, summary: str,
        tool_name: str | None, safe_metadata: dict[str, Any] | None,
    ) -> None:
        if (not 0 < sequence <= 1_000_000 or len(summary) > 2000
                or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", event_type)
                or tool_name is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", tool_name)):
            raise ValueError("event is outside supported bounds")
        summary = re.sub(
            r"(?i)(password|secret|api[_-]?key|access[_-]?token)(\s*[:=]\s*)\S+",
            r"\1\2[redacted]", summary,
        )
        summary = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", summary)
        allowed_metadata = {
            "step", "duration_ms", "retry_count", "status", "error_category", "session_id",
            "guest_emitted_at_ms", "host_received_at_ms",
        }
        if set(safe_metadata or {}) - allowed_metadata:
            raise ValueError("event metadata contains unsupported fields")
        metadata = safe_metadata or {}
        timestamp_fields = {"guest_emitted_at_ms", "host_received_at_ms"}
        if any(
            not (
                (key in timestamp_fields and type(value) is int and 0 < value <= 10**15)
                or (
                    key not in timestamp_fields
                    and (
                        type(value) is int and 0 <= value <= 1_000_000
                        or isinstance(value, str) and len(value) <= 80
                        and re.fullmatch(r"[A-Za-z0-9_.:-]*", value)
                    )
                )
            )
            for key, value in metadata.items()
        ):
            raise ValueError("event metadata is not safe")
        await connection.execute(
            "INSERT INTO toothless_private.agent_events(id,owner_id,run_id,sequence,event_type,safe_summary,tool_name,safe_metadata) "
            "VALUES($1,$2,$3,$4,$5,$6,$7,$8::jsonb) ON CONFLICT(run_id,sequence) DO NOTHING",
            uuid.uuid4(), self.owner_id, run_id, sequence, event_type, summary, tool_name, json.dumps(metadata),
        )

    async def has_admin(self) -> bool:
        async with self._owner_connection() as connection:
            return bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.web_admin WHERE owner_id=$1)", self.owner_id,
            ))

    async def bootstrap_admin(self, username: str, username_normalized: str, password_hash: str) -> bool:
        async with self._owner_connection() as connection:
            await connection.execute("SELECT pg_advisory_xact_lock(hashtext('toothless-web-single-owner'))")
            exists = await connection.fetchval("SELECT EXISTS(SELECT 1 FROM toothless_private.web_admin)")
            if exists:
                return False
            await connection.execute(
                "INSERT INTO toothless_private.web_admin(singleton,owner_id,username,username_normalized,password_hash) "
                "VALUES(true,$1,$2,$3,$4)", self.owner_id, username, username_normalized, password_hash,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type) VALUES($1,$2,'bootstrap')",
                uuid.uuid4(), self.owner_id,
            )
            return True

    async def admin_password_hash(self, username_normalized: str) -> str | None:
        async with self._owner_connection() as connection:
            return await connection.fetchval(
                "SELECT password_hash FROM toothless_private.web_admin "
                "WHERE owner_id=$1 AND username_normalized=$2", self.owner_id, username_normalized,
            )

    async def admin_credentials(self) -> tuple[str, str] | None:
        async with self._owner_connection() as connection:
            row = await connection.fetchrow(
                "SELECT username_normalized,password_hash FROM toothless_private.web_admin WHERE owner_id=$1",
                self.owner_id,
            )
            return (row["username_normalized"], row["password_hash"]) if row else None

    async def login_is_limited(self, username_key: str) -> bool:
        async with self._owner_connection() as connection:
            return bool(await connection.fetchval(
                "SELECT blocked_until > now() FROM toothless_private.web_login_limits WHERE username_key=$1",
                username_key,
            ))

    async def record_login_failure(self, username_key: str) -> None:
        async with self._owner_connection() as connection:
            await connection.execute(
                "DELETE FROM toothless_private.web_login_limits WHERE window_started_at < now()-interval '1 day'"
            )
            await connection.execute(
                "DELETE FROM toothless_private.web_auth_events WHERE created_at < now()-interval '90 days'"
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_login_limits(username_key,window_started_at,failures,blocked_until) "
                "VALUES($1,now(),1,NULL) ON CONFLICT(username_key) DO UPDATE SET "
                "window_started_at=CASE WHEN toothless_private.web_login_limits.window_started_at < now()-interval '15 minutes' THEN now() ELSE toothless_private.web_login_limits.window_started_at END, "
                "failures=CASE WHEN toothless_private.web_login_limits.window_started_at < now()-interval '15 minutes' THEN 1 ELSE least(toothless_private.web_login_limits.failures+1,100) END, "
                "blocked_until=CASE WHEN (CASE WHEN toothless_private.web_login_limits.window_started_at < now()-interval '15 minutes' THEN 1 ELSE toothless_private.web_login_limits.failures+1 END)>=5 THEN now()+interval '15 minutes' ELSE NULL END",
                username_key,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type,username_key) "
                "VALUES($1,$2,'login_failed',$3)", uuid.uuid4(), self.owner_id, username_key,
            )

    async def clear_login_failures(self, username_key: str) -> None:
        async with self._owner_connection() as connection:
            await connection.execute("DELETE FROM toothless_private.web_login_limits WHERE username_key=$1", username_key)

    async def record_login_success(self, username_key: str) -> None:
        async with self._owner_connection() as connection:
            await connection.execute("DELETE FROM toothless_private.web_login_limits WHERE username_key=$1", username_key)
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type,username_key) "
                "VALUES($1,$2,'login_succeeded',$3)", uuid.uuid4(), self.owner_id, username_key,
            )

    async def create_web_session(self, token_hash: str, csrf_hash: str, expires_at: datetime) -> None:
        async with self._owner_connection() as connection:
            await connection.execute(
                "DELETE FROM toothless_private.web_sessions WHERE owner_id=$1 "
                "AND (expires_at < now()-interval '30 days' OR revoked_at < now()-interval '30 days')",
                self.owner_id,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_sessions(token_hash,owner_id,csrf_hash,expires_at) VALUES($1,$2,$3,$4)",
                token_hash, self.owner_id, csrf_hash, expires_at,
            )

    async def valid_web_session(self, token_hash: str, csrf_hash: str) -> bool:
        async with self._owner_connection() as connection:
            return bool(await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM toothless_private.web_sessions WHERE token_hash=$1 AND owner_id=$2 "
                "AND csrf_hash=$3 AND revoked_at IS NULL AND expires_at>now())",
                token_hash, self.owner_id, csrf_hash,
            ))

    async def revoke_web_session(self, token_hash: str) -> None:
        async with self._owner_connection() as connection:
            await connection.execute(
                "UPDATE toothless_private.web_sessions SET revoked_at=now() WHERE token_hash=$1 AND owner_id=$2 AND revoked_at IS NULL",
                token_hash, self.owner_id,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type) VALUES($1,$2,'logout')",
                uuid.uuid4(), self.owner_id,
            )

    async def revoke_all_web_sessions(self) -> None:
        async with self._owner_connection() as connection:
            await connection.execute(
                "UPDATE toothless_private.web_sessions SET revoked_at=now() WHERE owner_id=$1 AND revoked_at IS NULL",
                self.owner_id,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type) VALUES($1,$2,'logout_all')",
                uuid.uuid4(), self.owner_id,
            )

    async def change_admin_password(self, password_hash: str) -> None:
        async with self._owner_connection() as connection:
            await connection.execute(
                "UPDATE toothless_private.web_admin SET password_hash=$2,updated_at=now() WHERE owner_id=$1",
                self.owner_id, password_hash,
            )
            await connection.execute(
                "UPDATE toothless_private.web_sessions SET revoked_at=now() WHERE owner_id=$1 AND revoked_at IS NULL",
                self.owner_id,
            )
            await connection.execute(
                "INSERT INTO toothless_private.web_auth_events(id,owner_id,event_type) VALUES($1,$2,'password_changed')",
                uuid.uuid4(), self.owner_id,
            )
