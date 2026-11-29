from __future__ import annotations

import base64
import json
import re
import ssl
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from nanobot.personal_agent.supabase_store import (
    _REQUIRED_WEB_TABLES,
    SupabaseWebStore,
    _redact_sensitive_text,
)


class _Transaction:
    def __init__(self) -> None:
        self.started = False
        self.committed = False
        self.rolled_back = False

    async def start(self) -> None:
        self.started = True

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _Connection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.tx = _Transaction()
        self.schema_objects = [
            {"table_name": name, "table_type": "BASE TABLE"}
            for name in sorted(_REQUIRED_WEB_TABLES)
        ]

    def transaction(self) -> _Transaction:
        return self.tx

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        return "INSERT 0 1"

    async def fetchval(self, sql: str, *args: Any) -> int:
        self.calls.append((sql, args))
        if "information_schema.tables" in sql:
            return self.schema_table_count
        return 1

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, args))
        if "information_schema.tables" in sql:
            assert args == ("toothless_private",)
            return list(self.schema_objects)
        return []


class _Pool:
    def __init__(self) -> None:
        self.connection = _Connection()
        self.released = 0
        self.closed = False

    async def acquire(self) -> _Connection:
        return self.connection

    async def release(self, _connection: _Connection) -> None:
        self.released += 1

    async def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_owner_connection_collects_safe_operation_timings() -> None:
    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(),
    )
    pool = _Pool()
    store._pool = pool
    metrics: dict[str, int] = {}

    async with store._owner_connection(metrics) as connection:
        await connection.fetch("SELECT 1")

    assert set(metrics) == {
        "connection_acquire_ms", "transaction_begin_ms", "owner_session_setup_ms",
        "sql_round_trip_wall_ms", "sql_call_count", "transaction_commit_ms",
    }
    assert all(value >= 0 for value in metrics.values())
    assert pool.connection.tx.committed is True
    assert pool.released == 1


class _ApprovalConnection:
    def __init__(self, run: dict[str, Any], previous_session: str | None) -> None:
        self.run = run
        self.previous_session = previous_session
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((sql, args))
        if sql.startswith("SELECT id,conversation_id"):
            return dict(self.run)
        if sql.startswith("UPDATE toothless_private.agent_runs SET session_id"):
            self.run["session_id"] = args[2]
            return dict(self.run)
        raise AssertionError("unexpected approval query")

    async def fetchval(self, sql: str, *args: Any) -> str | None:
        self.calls.append((sql, args))
        assert "state='completed' AND session_id IS NOT NULL" in sql
        return self.previous_session


class _OwnerContext:
    def __init__(self, connection: _ApprovalConnection) -> None:
        self.connection = connection

    async def __aenter__(self) -> _ApprovalConnection:
        return self.connection

    async def __aexit__(self, *_args: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_worker_ack_projects_running_in_one_owner_transaction() -> None:
    run_id = uuid.uuid4()
    execution_id = f"opencode-{run_id.hex}"
    record = {"id": run_id, "state": "dispatching", "execution_id": execution_id}

    class Connection:
        calls: list[str] = []

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any]:
            self.calls.append(sql)
            if "SELECT state,execution_id" in sql:
                return dict(record)
            if "UPDATE toothless_private.agent_runs SET state='running'" in sql:
                record.update(state="running", phase="running")
                return dict(record)
            raise AssertionError("unexpected acknowledgement query")

        async def fetchval(self, sql: str, *_args: Any) -> int:
            self.calls.append(sql)
            assert "max(sequence)" in sql
            return 1

        async def execute(self, sql: str, *_args: Any) -> str:
            self.calls.append(sql)
            return "UPDATE 1"

    connection = Connection()
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co/postgres", uuid.uuid4())
    store._owner_connection = lambda: _OwnerContext(connection)  # type: ignore[method-assign]
    events: list[tuple[Any, ...]] = []

    async def insert_event(*args: Any, **_kwargs: Any) -> None:
        events.append(args)

    store._insert_agent_event = insert_event  # type: ignore[method-assign]

    result = await store.acknowledge_agent_run(run_id, execution_id)

    assert result["state"] == "running"
    assert sum("SELECT state,execution_id" in query for query in connection.calls) == 1
    assert any("UPDATE toothless_private.messages SET status='running'" in query for query in connection.calls)
    assert len(events) == 1 and events[0][4] == "Run state changed to running."


@pytest.mark.asyncio
async def test_worker_ack_does_not_overwrite_concurrent_cancellation() -> None:
    run_id = uuid.uuid4()
    execution_id = f"opencode-{run_id.hex}"
    record = {"id": run_id, "state": "cancelling", "execution_id": execution_id}

    class Connection:
        calls: list[str] = []

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any]:
            self.calls.append(sql)
            if "SELECT state,execution_id" in sql or "SELECT id,conversation_id" in sql:
                return dict(record)
            raise AssertionError("cancelling acknowledgement must not update the run")

    connection = Connection()
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co/postgres", uuid.uuid4())
    store._owner_connection = lambda: _OwnerContext(connection)  # type: ignore[method-assign]
    result = await store.acknowledge_agent_run(run_id, execution_id)
    assert result["state"] == "cancelling"
    assert len(connection.calls) == 2


@pytest.mark.asyncio
async def test_worker_ack_rejects_execution_identity_mismatch() -> None:
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co/postgres", uuid.uuid4())
    with pytest.raises(ValueError, match="execution identity"):
        await store.acknowledge_agent_run(uuid.uuid4(), "wrong-execution")


@pytest.mark.asyncio
async def test_web_run_history_uses_owner_scoped_keyset_cursor() -> None:
    owner_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    records = [
        {"id": uuid.uuid4(), "conversation_id": conversation_id, "updated_at": datetime.now(UTC),
         "started_at": None, "finished_at": None, "objective": "run", "state": "completed"}
        for _ in range(2)
    ]

    class Connection:
        calls: list[tuple[str, tuple[Any, ...]]] = []

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.calls.append((sql, args))
            return records

    class Context:
        def __init__(self, connection: Connection) -> None:
            self.connection = connection

        async def __aenter__(self) -> Connection:
            return self.connection

        async def __aexit__(self, *_args: Any) -> None:
            return None

    connection = Connection()
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner_id)
    store._owner_connection = lambda: Context(connection)  # type: ignore[method-assign]
    first = await store.agent_run_history(limit=1, since=datetime.now(UTC))
    assert len(first["runs"]) == 1 and first["next_cursor"]
    cursor_query, cursor_args = connection.calls[-1]
    assert "WHERE owner_id=$1 AND updated_at >= $2" in cursor_query
    assert cursor_args[0] == owner_id
    second = await store.agent_run_history(limit=1, cursor=first["next_cursor"], since=datetime.now(UTC))
    assert len(second["runs"]) == 1
    cursor_query, cursor_args = connection.calls[-1]
    assert "(updated_at<$3 OR (updated_at=$3 AND id<$4))" in cursor_query
    assert cursor_args[0] == owner_id


@pytest.mark.asyncio
async def test_one_shot_approval_binds_latest_completed_session_in_same_conversation() -> None:
    conversation_id = uuid.uuid4()
    run = {
        "id": uuid.uuid4(), "conversation_id": conversation_id, "project_id": None,
        "execution_id": None, "objective": "Continue the program", "state": "awaiting_approval",
        "phase": "awaiting_approval", "permission_scope": "workspace-v1-once", "error_category": None,
        "started_at": None, "updated_at": datetime.now(UTC), "finished_at": None, "session_id": None,
        "client_request_id": str(uuid.uuid4()),
    }
    connection = _ApprovalConnection(run, "session_from_prior_turn")
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4())
    store._owner_connection = lambda: _OwnerContext(connection)  # type: ignore[method-assign]

    prepared = await store.prepare_one_shot_approval(run["id"])

    assert prepared is not None
    assert prepared["session_id"] == "session_from_prior_turn"
    assert prepared["client_request_id"] == run["client_request_id"]
    assert connection.run["session_id"] == "session_from_prior_turn"
    assert connection.calls[1][1][1] == str(conversation_id)
    assert connection.calls[1][1][2] == run["id"]


@pytest.mark.asyncio
async def test_one_shot_approval_without_completed_session_stays_new_session() -> None:
    run = {
        "id": uuid.uuid4(), "conversation_id": uuid.uuid4(), "project_id": None,
        "execution_id": None, "objective": "First run", "state": "awaiting_approval",
        "phase": "awaiting_approval", "permission_scope": "workspace-v1-once", "error_category": None,
        "started_at": None, "updated_at": datetime.now(UTC), "finished_at": None, "session_id": None,
        "client_request_id": str(uuid.uuid4()),
    }
    connection = _ApprovalConnection(run, None)
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4())
    store._owner_connection = lambda: _OwnerContext(connection)  # type: ignore[method-assign]

    prepared = await store.prepare_one_shot_approval(run["id"])

    assert prepared is not None and prepared["session_id"] is None
    assert len(connection.calls) == 2


@pytest.mark.asyncio
async def test_pool_is_bounded_tls_verified_and_every_query_sets_owner_scope() -> None:
    pool = _Pool()
    options: dict[str, Any] = {}

    async def factory(**kwargs: Any) -> _Pool:
        options.update(kwargs)
        return pool

    owner = uuid.uuid4()
    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres",
        owner,
        pool_factory=factory,
    )
    await store.connect()
    assert options["min_size"] == 1 and options["max_size"] == 3
    assert options["command_timeout"] == 8 and options["timeout"] == 8
    context = options["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    await store.list_conversations(10_000)
    owner_scopes = [args[0] for sql, args in pool.connection.calls if "set_config('app.owner_id'" in sql]
    assert owner_scopes == [str(owner), str(owner)]
    assert pool.connection.tx.committed
    assert pool.released == 2
    await store.close()
    assert pool.closed


def test_conversation_cursor_is_bounded_and_round_trips_stable_keyset() -> None:
    stamp = datetime(2026, 11, 22, 12, 34, tzinfo=UTC)
    identifier = uuid.uuid4()
    encoded = SupabaseWebStore._encode_cursor(stamp, identifier)
    assert SupabaseWebStore._decode_cursor(encoded) == (stamp, identifier)
    with pytest.raises(ValueError, match="cursor is invalid"):
        SupabaseWebStore._decode_cursor("not-a-valid-cursor")
    oversized = base64.urlsafe_b64encode(json.dumps([stamp.isoformat(), str(identifier)] * 1000).encode()).decode()
    with pytest.raises(ValueError, match="cursor is invalid"):
        SupabaseWebStore._decode_cursor(oversized)


@pytest.mark.asyncio
async def test_conversation_listing_uses_owner_scoped_keyset_and_returns_next_cursor() -> None:
    pool = _Pool()
    stamp = datetime(2026, 11, 22, 12, 34, tzinfo=UTC)
    identifiers = [uuid.uuid4(), uuid.uuid4()]
    pool.connection.fetch = _fetch_with_rows(
        pool.connection, [
            {"id": identifiers[0], "project_id": None, "title": "Second", "created_at": stamp, "updated_at": stamp},
            {"id": identifiers[1], "project_id": None, "title": "First", "created_at": stamp, "updated_at": stamp},
        ],
    )

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    owner = uuid.uuid4()
    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner, pool_factory=factory)
    await store.connect()
    result = await store.list_conversations(limit=1)
    assert [item["id"] for item in result["conversations"]] == [str(identifiers[0])]
    assert SupabaseWebStore._decode_cursor(result["next_cursor"]) == (stamp, identifiers[0])
    await store.list_conversations(limit=1, cursor=result["next_cursor"])
    list_calls = [(sql, args) for sql, args in pool.connection.calls if "FROM toothless_private.conversations" in sql]
    assert "owner_id=$1" in list_calls[0][0]
    assert "(updated_at,id)<($2,$3)" in list_calls[1][0]
    assert list_calls[1][1] == (owner, stamp, identifiers[0], 2)
    await store.close()


@pytest.mark.asyncio
async def test_messages_include_owner_scoped_run_failure_category() -> None:
    pool = _Pool()
    conversation_id = uuid.uuid4()
    message_id = uuid.uuid4()
    run_id = uuid.uuid4()
    stamp = datetime(2026, 11, 24, 12, 34, tzinfo=UTC)
    pool.connection.fetch = _fetch_with_rows(pool.connection, [{
        "id": message_id, "client_request_id": uuid.uuid4(), "role": "user", "content": "Do the work", "content_type": "text",
        "created_at": stamp, "associated_run_id": run_id, "status": "failed",
        "error_category": "model_policy_mismatch", "permission_scope": "workspace-v1-once",
    }])

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    page = await store.messages(conversation_id)
    assert page is not None
    assert page["messages"][0]["error_category"] == "model_policy_mismatch"
    assert page["messages"][0]["permission_scope"] == "workspace-v1-once"
    assert page["messages"][0]["client_request_id"] is not None
    query = next(sql for sql, _args in pool.connection.calls if "FROM toothless_private.messages m" in sql)
    assert "m.client_request_id" in query
    assert "LEFT JOIN toothless_private.agent_runs r" in query
    assert "r.owner_id=m.owner_id AND r.id=m.associated_run_id" in query
    await store.close()


@pytest.mark.asyncio
async def test_create_conversation_accepts_stable_id_for_safe_retry() -> None:
    pool = _Pool()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    identifier = uuid.uuid4()
    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory
    )
    await store.connect()
    assert await store.create_conversation("First message", conversation_id=identifier) == identifier
    assert await store.create_conversation("First message", conversation_id=identifier) == identifier
    inserts = [sql for sql, _args in pool.connection.calls if "INSERT INTO toothless_private.conversations" in sql]
    assert len(inserts) == 2
    assert all("ON CONFLICT (id) DO NOTHING" in sql for sql in inserts)
    await store.close()


@pytest.mark.asyncio
async def test_rename_is_owner_scoped_normalized_and_uses_optimistic_version() -> None:
    pool = _Pool()
    owner_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    expected = datetime(2026, 11, 22, 12, 34, tzinfo=UTC)
    updated = {"id": conversation_id, "project_id": None, "title": "A renamed chat", "created_at": expected, "updated_at": datetime.now(UTC)}

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        pool.connection.calls.append((sql, args))
        return updated

    pool.connection.fetchrow = fetchrow

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner_id, pool_factory=factory)
    await store.connect()
    record = await store.rename_conversation(conversation_id, "  A   renamed\nchat ", expected)
    sql, args = next((sql, args) for sql, args in pool.connection.calls if sql.startswith("UPDATE toothless_private.conversations SET title"))
    assert record["title"] == "A renamed chat"
    assert "owner_id=$1 AND id=$2 AND updated_at=$3" in sql
    assert args == (owner_id, conversation_id, expected, "A renamed chat")
    await store.close()


@pytest.mark.asyncio
async def test_rename_reports_stale_version_without_overwriting_newer_title() -> None:
    pool = _Pool()
    conversation_id = uuid.uuid4()
    pool.connection.fetchrow = _fetch_with_rows(pool.connection, [])

    async def fetchval(sql: str, *args: Any) -> int:
        pool.connection.calls.append((sql, args))
        return 1

    pool.connection.fetchval = fetchval

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory)
    await store.connect()
    with pytest.raises(RuntimeError, match="changed elsewhere"):
        await store.rename_conversation(conversation_id, "Stale title", datetime.now(UTC))
    update = next(sql for sql, _ in pool.connection.calls if sql.startswith("UPDATE toothless_private.conversations SET title"))
    assert "updated_at=$3" in update
    await store.close()


@pytest.mark.asyncio
async def test_delete_refuses_unresolved_run_and_only_expires_approvals() -> None:
    pool = _Pool()
    conversation_id = uuid.uuid4()

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        pool.connection.calls.append((sql, args))
        return {"id": conversation_id} if "FOR UPDATE" in sql else None

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        pool.connection.calls.append((sql, args))
        return [{"id": uuid.uuid4(), "state": "uncertain"}] if "agent_runs" in sql else []

    pool.connection.fetchrow = fetchrow
    pool.connection.fetch = fetch

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory)
    await store.connect()
    with pytest.raises(RuntimeError, match="active or unresolved run"):
        await store.delete_conversation(conversation_id)
    assert pool.connection.tx.committed
    assert any("UPDATE toothless_private.approval_requests SET status='expired'" in sql for sql, _ in pool.connection.calls)
    assert not any("DELETE FROM toothless_private.messages" in sql for sql, _ in pool.connection.calls)
    await store.close()


@pytest.mark.asyncio
async def test_delete_cleans_owner_conversation_records_in_foreign_key_order() -> None:
    pool = _Pool()
    conversation_id = uuid.uuid4()
    run_id = uuid.uuid4()

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        pool.connection.calls.append((sql, args))
        return {"id": conversation_id} if "FOR UPDATE" in sql else None

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        pool.connection.calls.append((sql, args))
        return [{"id": run_id, "state": "completed"}] if "agent_runs" in sql else []

    async def fetchval(sql: str, *args: Any) -> int:
        pool.connection.calls.append((sql, args))
        return 0 if "approval_requests" in sql else 1

    pool.connection.fetchrow = fetchrow
    pool.connection.fetch = fetch
    pool.connection.fetchval = fetchval

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory)
    await store.connect()
    assert await store.delete_conversation(conversation_id)
    deletions = [sql for sql, _ in pool.connection.calls if sql.startswith("DELETE FROM toothless_private.")]
    assert deletions == [
        "DELETE FROM toothless_private.agent_events WHERE owner_id=$1 AND run_id=ANY($2::uuid[])",
        "DELETE FROM toothless_private.approval_requests WHERE owner_id=$1 AND run_id=ANY($2::uuid[])",
        "DELETE FROM toothless_private.messages WHERE owner_id=$1 AND conversation_id=$2",
        "DELETE FROM toothless_private.agent_runs WHERE owner_id=$1 AND id=ANY($2::uuid[])",
        "DELETE FROM toothless_private.conversations WHERE owner_id=$1 AND id=$2",
    ]
    assert pool.connection.tx.committed
    await store.close()


@pytest.mark.asyncio
async def test_message_retry_reuses_row_and_updates_default_title_deterministically() -> None:
    pool = _Pool()
    owner_id = uuid.uuid4()
    conversation_id = uuid.uuid4()
    request_id = uuid.uuid4()
    inserted: dict[str, Any] | None = None

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        nonlocal inserted
        pool.connection.calls.append((sql, args))
        if sql.startswith("SELECT id,conversation_id,role,content,created_at,status"):
            return inserted
        if sql.startswith("INSERT INTO toothless_private.messages") and "RETURNING" in sql:
            inserted = {
                "id": uuid.uuid4(), "conversation_id": conversation_id, "role": "user",
                "content": args[3], "created_at": datetime.now(UTC), "status": "stored_no_execution",
            }
            return inserted
        return None

    pool.connection.fetchrow = fetchrow

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore("postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner_id, pool_factory=factory)
    await store.connect()
    first = await store.append_message(conversation_id, request_id, "A deterministic first note")
    retry = await store.append_message(conversation_id, request_id, "A deterministic first note")
    assert retry["id"] == first["id"]
    inserts = [(sql, args) for sql, args in pool.connection.calls if sql.startswith("INSERT INTO toothless_private.messages")]
    assert len(inserts) == 2
    assert sum("SELECT $1,$2,c.id,'user'" in sql for sql, _ in inserts) == 1
    assert sum("VALUES($1,$2,$3,'system-visible-event'" in sql for sql, _ in inserts) == 1
    title_update = next((sql, args) for sql, args in pool.connection.calls if "title=CASE WHEN c.title='New conversation'" in sql)
    assert title_update[1][2] == "A deterministic first note"
    assert title_update[1][0:2] == (conversation_id, owner_id)
    await store.close()


def _fetch_with_rows(connection: _Connection, rows: list[dict[str, Any]]):
    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        connection.calls.append((sql, args))
        return rows
    return fetch


@pytest.mark.asyncio
async def test_event_metadata_is_whitelisted_before_storage() -> None:
    pool = _Pool()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres",
        uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    with pytest.raises(ValueError, match="unsupported fields"):
        await store.append_event(
            uuid.uuid4(), 1, "tool_started", "Inspecting source", safe_metadata={"prompt": "private"},
        )
    with pytest.raises(ValueError, match="not safe"):
        await store.append_event(
            uuid.uuid4(), 1, "assistant_text", "Bad event timestamp.",
            safe_metadata={"guest_emitted_at_ms": "1795485200123"},
        )
    with pytest.raises(ValueError, match="not safe"):
        await store.append_event(
            uuid.uuid4(), 1, "assistant_text", "Bad event timestamp.",
            safe_metadata={"host_received_at_ms": 10**15 + 1},
        )
    await store.append_event(
        uuid.uuid4(), 1, "tool_started", "Inspecting source", tool_name="read_file",
        safe_metadata={"step": 1, "status": "started"},
    )
    await store.append_event(
        uuid.uuid4(), 1, "assistant_text", "Working through the request.",
        safe_metadata={
            "guest_emitted_at_ms": 1_795_485_200_123,
            "host_received_at_ms": 1_795_485_200_124,
        },
    )
    assert pool.connection.tx.committed
    await store.close()


@pytest.mark.asyncio
async def test_uncertain_run_can_only_be_explicitly_resolved_as_incomplete() -> None:
    run_id, conversation_id = uuid.uuid4(), uuid.uuid4()

    class _ResolveConnection(_Connection):
        def __init__(self) -> None:
            super().__init__()
            self.state = "uncertain"

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any] | None:
            self.calls.append((sql, _args))
            return {"id": run_id, "conversation_id": conversation_id, "state": self.state}

        async def fetchval(self, sql: str, *_args: Any) -> int:
            self.calls.append((sql, _args))
            if sql == "SELECT 1":
                return 1
            return 5

        async def execute(self, sql: str, *args: Any) -> str:
            self.calls.append((sql, args))
            if "UPDATE toothless_private.agent_runs SET state='incomplete'" in sql:
                self.state = "incomplete"
            return "UPDATE 1"

    pool = _Pool()
    pool.connection = _ResolveConnection()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres",
        uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    resolved = await store.resolve_uncertain_agent_run_as_incomplete(run_id)
    duplicate = await store.resolve_uncertain_agent_run_as_incomplete(run_id)
    assert resolved == {"state": "incomplete", "duplicate": False}
    assert duplicate == {"state": "incomplete", "duplicate": True}
    assert sum("UPDATE toothless_private.agent_runs SET state='incomplete'" in sql for sql, _ in pool.connection.calls) == 1
    assert any(
        any("Owner resolved the uncertain run as incomplete" in arg for arg in args if isinstance(arg, str))
        for sql, args in pool.connection.calls
        if sql.startswith("INSERT INTO toothless_private.agent_events")
    )
    await store.close()


@pytest.mark.asyncio
async def test_uncertain_run_resolution_rejects_non_uncertain_state() -> None:
    run_id, conversation_id = uuid.uuid4(), uuid.uuid4()

    class _ResolveConnection(_Connection):
        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any] | None:
            self.calls.append((sql, _args))
            return {"id": run_id, "conversation_id": conversation_id, "state": "running"}

    pool = _Pool()
    pool.connection = _ResolveConnection()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres",
        uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    with pytest.raises(ValueError, match="only an uncertain"):
        await store.resolve_uncertain_agent_run_as_incomplete(run_id)
    assert not any("UPDATE toothless_private.agent_runs SET state='incomplete'" in sql for sql, _ in pool.connection.calls)
    await store.close()


@pytest.mark.asyncio
async def test_uncertain_run_reconciliation_is_execution_bound_and_idempotent() -> None:
    run_id, conversation_id = uuid.uuid4(), uuid.uuid4()
    execution_id = f"opencode-{run_id.hex}"

    class _ReconcileConnection(_Connection):
        def __init__(self) -> None:
            super().__init__()
            self.run_state = "uncertain"
            self.updates = 0

        async def fetchrow(self, sql: str, *_args: Any) -> dict[str, Any] | None:
            self.calls.append((sql, _args))
            return {
                "id": run_id, "conversation_id": conversation_id, "state": self.run_state,
                "execution_id": execution_id,
            }

        async def fetchval(self, sql: str, *_args: Any) -> int:
            self.calls.append((sql, _args))
            return 4

        async def execute(self, sql: str, *args: Any) -> str:
            self.calls.append((sql, args))
            if "UPDATE toothless_private.agent_runs SET state=$3" in sql:
                self.run_state = args[2]
                self.updates += 1
            return "UPDATE 1"

    pool = _Pool()
    connection = _ReconcileConnection()
    pool.connection = connection

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    with pytest.raises(ValueError, match="does not match"):
        await store.reconcile_uncertain_agent_run(
            run_id, "opencode-" + "f" * 32, "incomplete", result="partial text",
            error_category="worker_interrupted",
        )
    result = await store.reconcile_uncertain_agent_run(
        run_id, execution_id, "incomplete", result="Preserved partial output.",
        error_category="worker_interrupted",
    )
    duplicate = await store.reconcile_uncertain_agent_run(
        run_id, execution_id, "incomplete", result="Preserved partial output.",
        error_category="worker_interrupted",
    )
    assert result == {"state": "incomplete", "duplicate": False}
    assert duplicate == {"state": "incomplete", "duplicate": True}
    assert connection.updates == 1
    inserted = [args for sql, args in connection.calls if sql.startswith("INSERT INTO toothless_private.messages")]
    assert len(inserted) == 1 and inserted[0][3] == "Preserved partial output."
    await store.close()


@pytest.mark.asyncio
async def test_agent_run_admission_is_owner_scoped_idempotent_and_policy_gated() -> None:
    pool = _Pool()
    owner_id, conversation_id, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    message: dict[str, Any] | None = None
    run: dict[str, Any] | None = None

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        nonlocal message, run
        pool.connection.calls.append((sql, args))
        now = datetime.now(UTC)
        if "FROM toothless_private.messages m" in sql:
            return message
        if sql.startswith("SELECT c.id,c.project_id"):
            return {"id": conversation_id, "project_id": None}
        if sql.startswith("INSERT INTO toothless_private.agent_runs"):
            run = {
                "id": args[0], "conversation_id": args[2], "project_id": args[3], "execution_id": None,
                "objective": args[4], "state": "queued", "phase": "queued", "permission_scope": "vm-autonomous-v1",
                "error_category": None, "started_at": None, "updated_at": now, "finished_at": None, "session_id": None,
            }
            return run
        if sql.startswith("SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope"):
            return run
        if sql.startswith("INSERT INTO toothless_private.messages"):
            message = {
                "id": uuid.uuid4(), "conversation_id": args[2], "role": "user", "content": args[3],
                "created_at": now, "status": "queued", "associated_run_id": args[5],
            }
            return message
        return None

    pool.connection.fetchrow = fetchrow

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner_id, pool_factory=factory,
    )
    await store.connect()
    with pytest.raises(PermissionError, match="not approved"):
        await store.admit_message_as_run(conversation_id, request_id, "Do a bounded task")
    first = await store.admit_message_as_run(
        conversation_id, request_id, "Do a bounded task", policy_approved=True,
        permission_scope="vm-autonomous-v1",
    )
    assert first["created"] is True
    assert first["message"]["associated_run_id"] == first["run"]["id"]
    assert first["run"]["state"] == "queued"
    assert first["run"]["permission_scope"] == "vm-autonomous-v1"
    retry = await store.admit_message_as_run(
        conversation_id, request_id, "Do a bounded task", policy_approved=True,
        permission_scope="vm-autonomous-v1",
    )
    assert retry["created"] is False
    assert retry["run"]["id"] == first["run"]["id"]
    assert sum("INSERT INTO toothless_private.agent_runs" in sql for sql, _ in pool.connection.calls) == 1
    assert sum("INSERT INTO toothless_private.messages" in sql for sql, _ in pool.connection.calls) == 1
    assert any("owner_id=$1 AND c.id=$2" in sql for sql, _ in pool.connection.calls)
    assert pool.connection.tx.committed
    await store.close()


@pytest.mark.asyncio
async def test_one_shot_admission_creates_unapproved_run_and_is_idempotent() -> None:
    pool = _Pool()
    owner_id, conversation_id, request_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    message: dict[str, Any] | None = None
    run: dict[str, Any] | None = None

    async def fetchrow(sql: str, *args: Any) -> dict[str, Any] | None:
        nonlocal message, run
        pool.connection.calls.append((sql, args))
        now = datetime.now(UTC)
        if "FROM toothless_private.messages m" in sql:
            return message
        if sql.startswith("SELECT c.id,c.project_id"):
            return {"id": conversation_id, "project_id": None}
        if sql.startswith("INSERT INTO toothless_private.agent_runs"):
            run = {
                "id": args[0], "conversation_id": args[2], "project_id": args[3], "execution_id": None,
                "objective": args[4], "state": "awaiting_approval", "phase": "awaiting_approval",
                "permission_scope": "workspace-v1-once", "error_category": None, "started_at": None,
                "updated_at": now, "finished_at": None, "session_id": None,
            }
            return run
        if sql.startswith("SELECT id,conversation_id,project_id,execution_id,objective,state,phase,permission_scope"):
            return run
        if sql.startswith("INSERT INTO toothless_private.messages"):
            message = {
                "id": uuid.uuid4(), "conversation_id": args[2], "role": "user", "content": args[3],
                "created_at": now, "status": "awaiting_approval", "associated_run_id": args[5],
            }
            return message
        return None

    pool.connection.fetchrow = fetchrow

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", owner_id, pool_factory=factory,
    )
    await store.connect()
    first = await store.admit_message_for_approval(conversation_id, request_id, "Create one local CSV")
    retry = await store.admit_message_for_approval(conversation_id, request_id, "Create one local CSV")
    assert first["created"] is True
    assert first["run"]["state"] == "awaiting_approval"
    assert first["run"]["permission_scope"] == "workspace-v1-once"
    assert first["message"]["status"] == "awaiting_approval"
    assert retry["created"] is False
    assert retry["run"]["id"] == first["run"]["id"]
    assert sum("INSERT INTO toothless_private.agent_runs" in sql for sql, _ in pool.connection.calls) == 1
    assert sum("INSERT INTO toothless_private.messages" in sql for sql, _ in pool.connection.calls) == 1
    await store.close()


@pytest.mark.asyncio
async def test_one_shot_queue_candidates_are_bounded_fifo_and_scope_limited() -> None:
    pool = _Pool()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres", uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    assert await store.queued_one_shot_runs(limit=1000) == []
    query, args = next((sql, args) for sql, args in pool.connection.calls if "state='queued'" in sql)
    assert "permission_scope='workspace-v1-once'" in query
    assert "ORDER BY r.updated_at,r.id LIMIT $2" in query
    assert args[1] == 20
    await store.close()


def test_assistant_result_redaction_removes_common_secret_forms() -> None:
    redacted = _redact_sensitive_text(
        "api_key=private Bearer opaque postgres://owner:password@db.example/postgres ghp_12345678901234567890"
    )
    assert "private" not in redacted
    assert "opaque" not in redacted
    assert "password@" not in redacted
    assert "ghp_12345678901234567890" not in redacted


@pytest.mark.asyncio
async def test_schema_verification_accepts_exact_required_tables_and_reports_mismatch() -> None:
    pool = _Pool()

    async def factory(**_kwargs: Any) -> _Pool:
        return pool

    store = SupabaseWebStore(
        "postgresql://toothless:secret@db.abc123.supabase.co:5432/postgres",
        uuid.uuid4(), pool_factory=factory,
    )
    await store.connect()
    await store.verify_schema()
    migration_one_tables = {
        "projects", "conversations", "messages", "agent_runs", "agent_events",
        "approval_requests", "project_context",
    }
    pool.connection.schema_objects = [
        {"table_name": name, "table_type": "BASE TABLE"} for name in sorted(migration_one_tables)
    ]
    with pytest.raises(LookupError, match="missing required tables: web_admin, web_auth_events, web_login_limits, web_sessions"):
        await store.verify_schema()
    pool.connection.schema_objects = [
        obj for obj in pool.connection.schema_objects if obj["table_name"] != "projects"
    ]
    with pytest.raises(LookupError, match=r"missing required tables: projects, web_admin"):
        await store.verify_schema()
    pool.connection.schema_objects.append({"table_name": "unreviewed_table", "table_type": "BASE TABLE"})
    with pytest.raises(LookupError, match=r"unexpected schema objects: unreviewed_table \(BASE TABLE\)"):
        await store.verify_schema()
    pool.connection.schema_objects = [
        {"table_name": name, "table_type": "BASE TABLE"} for name in sorted(_REQUIRED_WEB_TABLES)
    ] + [{"table_name": "web_admin", "table_type": "VIEW"}]
    with pytest.raises(LookupError, match=r"missing required tables: web_admin.*web_admin \(VIEW\)"):
        await store.verify_schema()
    await store.close()


def test_both_reviewed_migrations_define_the_explicit_required_table_set() -> None:
    root = Path(__file__).resolve().parents[2]
    first = (root / "ops/supabase/migrations/0001_toothless_web.sql").read_text(encoding="utf-8")
    second = (root / "ops/supabase/migrations/0002_toothless_web_auth.sql").read_text(encoding="utf-8")
    create_table = re.compile(r"CREATE TABLE IF NOT EXISTS toothless_private\.([a-z_]+)", re.IGNORECASE)
    first_tables = set(create_table.findall(first))
    second_tables = set(create_table.findall(second))
    assert first_tables == {
        "projects", "conversations", "messages", "agent_runs", "agent_events",
        "approval_requests", "project_context",
    }
    assert second_tables == {"web_admin", "web_sessions", "web_login_limits", "web_auth_events"}
    assert first_tables | second_tables == _REQUIRED_WEB_TABLES
