from __future__ import annotations

import sqlite3
import uuid

import pytest

from nanobot.personal_agent.web_host_state import WebHostStateStore


def _run() -> dict[str, str]:
    return {
        "id": str(uuid.uuid4()),
        "conversation_id": str(uuid.uuid4()),
        "client_request_id": str(uuid.uuid4()),
        "objective": "Write a local report",
        "permission_scope": "workspace-v1-once",
        "state": "awaiting_approval",
    }


def test_one_shot_authorization_is_persistent_exact_and_consumed_once(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    run = _run()

    assert store.authorize_web_run(run, 42)
    store.close()

    reopened_db = sqlite3.connect(path, isolation_level=None)
    reopened_db.row_factory = sqlite3.Row
    reopened = WebHostStateStore(reopened_db)
    assert reopened.has_web_run_authorization(run, 42)
    assert not reopened.has_web_run_authorization(run, 43)
    assert not reopened.has_web_run_authorization({**run, "objective": "different"}, 42)
    assert reopened.consume_web_run_authorization(run, 42)
    assert not reopened.consume_web_run_authorization(run, 42)
    assert not reopened.has_web_run_authorization(run, 42)
    replacement = _run()
    assert reopened.authorize_web_run(replacement, 42)
    reopened.revoke_web_run_authorization(replacement["id"])
    assert not reopened.has_web_run_authorization(replacement, 42)
    reopened.close()


def test_one_shot_authorization_rejects_non_pending_or_unbounded_scope(tmp_path) -> None:
    db = sqlite3.connect(tmp_path / "updates.sqlite3", isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    run = _run()

    assert not store.authorize_web_run({**run, "state": "queued"}, 42)
    assert not store.authorize_web_run({**run, "permission_scope": "workspace-v1"}, 42)
    assert not store.authorize_web_run(run, 42, ttl_seconds=86_401)
    assert not store.authorize_web_run(run, 42, ttl_seconds=29)
    store.close()


def test_one_shot_grant_is_bound_to_open_code_session_and_upgrades_old_table(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE web_run_authorizations ("
        "run_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, conversation_id TEXT NOT NULL, "
        "request_id TEXT NOT NULL, objective_sha256 TEXT NOT NULL, workspace_reference TEXT NOT NULL, "
        "profile TEXT NOT NULL, timeout_seconds INTEGER NOT NULL, max_steps INTEGER NOT NULL, "
        "approved_at REAL NOT NULL, expires_at REAL NOT NULL, consumed_at REAL)"
    )
    store = WebHostStateStore(db)
    columns = {row[1] for row in db.execute("PRAGMA table_info(web_run_authorizations)")}
    assert "session_id" in columns

    run = {**_run(), "session_id": "opencode_session_previous"}
    assert store.authorize_web_run(run, 42)
    assert store.has_web_run_authorization(run, 42)
    assert not store.has_web_run_authorization({**run, "session_id": "different_session"}, 42)
    assert not store.consume_web_run_authorization({**run, "session_id": None}, 42)
    assert store.consume_web_run_authorization(run, 42)
    store.close()


def test_title_generation_is_claimed_once_across_retries_and_restart(tmp_path) -> None:
    db = sqlite3.connect(tmp_path / "updates.sqlite3", isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    conversation_id = str(uuid.uuid4())

    assert store.claim_title_attempt(conversation_id, "provider/model") == 1
    assert store.claim_title_attempt(conversation_id, "provider/model") is None
    store.finish_title_attempt(conversation_id, succeeded=False, input_tokens=4, output_tokens=0)
    assert store.claim_title_attempt(conversation_id, "provider/model") is None
    store.close()

    reopened_db = sqlite3.connect(tmp_path / "updates.sqlite3", isolation_level=None)
    reopened_db.row_factory = sqlite3.Row
    reopened = WebHostStateStore(reopened_db)
    assert reopened.claim_title_attempt(conversation_id, "provider/model") is None
    reopened.close()


def test_title_usage_metadata_is_persisted_without_inventing_provider_count(tmp_path) -> None:
    store = WebHostStateStore.open(tmp_path / "state.sqlite3")
    conversation_id = str(uuid.uuid4())
    assert store.claim_title_attempt(conversation_id, "opencode-go/glm-5.3-flash", "Garden planning") == 1
    store.finish_title_attempt(
        conversation_id, succeeded=True, input_tokens=42, reasoning_tokens=12,
        output_tokens=8, opencode_step_count=1, provider_response_count=None,
        finish_reason="stop", usage_status="observed", latency_ms=850,
    )
    row = store._db.execute(
        "SELECT state,input_tokens,reasoning_tokens,output_tokens,opencode_step_count,"
        "provider_response_count,finish_reason,usage_status,latency_ms "
        "FROM web_conversation_titles WHERE conversation_id=?", (conversation_id,),
    ).fetchone()
    assert tuple(row) == ("completed", 42, 12, 8, 1, None, "stop", "observed", 850)


def test_runtime_heartbeats_and_system_events_are_durable_and_sanitized(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    store = WebHostStateStore.open(path)
    store.record_service_heartbeat("core", 123, now=100.0, metadata={"version": "1.2.3", "secret": "hidden"})
    store.record_service_heartbeat("core", 123, now=105.0)
    store.record_system_event(
        "core:connected:1", "core", "database_connected", "Core database connected",
        occurred_at=102.0, metadata={"run_id": str(uuid.uuid4()), "private_prompt": "hidden"},
    )
    assert store.runtime_service_heartbeats() == [{
        "service": "core", "pid": 123, "started_at": 100.0, "heartbeat_at": 105.0,
        "metadata": {},
    }]
    events = store.runtime_system_events()
    assert len(events) == 1
    assert events[0]["summary"] == "Core database connected"
    assert "private_prompt" not in events[0]["metadata"]
    assert not store.record_system_event(
        "core:connected:1", "core", "database_connected", "duplicate", occurred_at=103.0,
    )
    store.close()
    reopened = WebHostStateStore.open(path)
    assert reopened.runtime_system_events()[0]["event_key"] == "core:connected:1"
    assert reopened.runtime_service_heartbeats()[0]["started_at"] == 100.0
    reopened.close()


def test_worker_lifecycle_events_keep_bounded_safe_diagnostics(tmp_path) -> None:
    store = WebHostStateStore.open(tmp_path / "state.sqlite3")
    now = 1_800_000_000.0
    assert store.record_system_event(
        "supervisor:lifecycle:first", "supervisor", "worker_lifecycle", "Worker failed: DNS readiness, VM stopped",
        occurred_at=now,
        metadata={
            "event": "retry_scheduled", "state": "failed", "reason": "protected_start_failed", "vm": "stopped",
            "worker_ready": False, "softnet_status": "verified", "dns_relay_status": "unavailable",
            "attempt_started_at": now - 3, "attempt_duration_ms": 3000, "retry_count": 4,
            "next_retry_at": now + 16, "exit_code": 1, "failure_category": "dns_readiness",
            "failed_stage": "dns", "backoff_seconds": 16, "password": "must-not-persist",
        },
    )
    event = store.runtime_system_events()[0]
    assert event["metadata"] == {
        "event": "retry_scheduled", "state": "failed", "reason": "protected_start_failed", "vm": "stopped",
        "worker_ready": False, "softnet_status": "verified", "dns_relay_status": "unavailable",
        "attempt_started_at": now - 3, "attempt_duration_ms": 3000, "retry_count": 4,
        "next_retry_at": now + 16, "exit_code": 1, "failure_category": "dns_readiness",
        "failed_stage": "dns", "backoff_seconds": 16,
    }

    for index in range(1001):
        store.record_system_event(
            f"supervisor:lifecycle:{index}", "supervisor", "worker_lifecycle", "Worker state changed",
            occurred_at=now + index + 1,
        )
    lifecycle_count = store._db.execute(
        "SELECT COUNT(*) FROM runtime_system_events WHERE category='worker_lifecycle'"
    ).fetchone()[0]
    assert lifecycle_count == 1000
    store.close()


def test_run_operation_durations_are_bounded_and_persisted(tmp_path) -> None:
    store = WebHostStateStore.open(tmp_path / "state.sqlite3")
    run_id = str(uuid.uuid4())
    store.record_web_run_duration(run_id, "approval_total", 487)
    store.record_web_run_duration(run_id, "approval_total", 999)
    assert store.web_run_durations(run_id) == {"approval_total": 487}
    with pytest.raises(ValueError):
        store.record_web_run_duration(run_id, "unknown", 1)
    with pytest.raises(ValueError):
        store.record_web_run_duration(run_id, "approval_total", 3_600_001)
    store.close()


def test_title_attempt_history_excludes_first_message(tmp_path) -> None:
    store = WebHostStateStore.open(tmp_path / "state.sqlite3")
    conversation_id = str(uuid.uuid4())
    assert store.claim_title_attempt(conversation_id, "opencode-go/glm-5.3-flash", "private first message") == 1
    store.finish_title_attempt(
        conversation_id, succeeded=False, input_tokens=13, reasoning_tokens=12,
        output_tokens=0, finish_reason="length", usage_status="observed", latency_ms=1100,
    )
    row = store.title_attempt_history()[0]
    assert row["conversation_id"] == conversation_id
    assert row["finish_reason"] == "length"
    assert "first_message" not in row
    store.close()


def test_title_job_is_claimed_once_and_persists_only_the_first_message(tmp_path) -> None:
    conversation_id = "1875657b-5a02-4a48-9b1e-3400da55bf82"
    store = WebHostStateStore.open(tmp_path / "updates.sqlite3")
    assert store.claim_title_attempt(conversation_id, "opencode-go/glm-5.3-flash", "first message") == 1
    job = store.claim_next_title_job()
    assert job == {
        "conversation_id": conversation_id,
        "model": "opencode-go/glm-5.3-flash",
        "first_message": "first message",
    }
    assert store.claim_next_title_job() is None
    store.close()


def test_web_queue_is_fifo_within_conversation_and_round_robin_across_restart(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    conversations = [str(uuid.uuid4()) for _ in range(3)]
    ids = [str(uuid.uuid4()) for _ in range(5)]
    pending = [
        {"id": ids[0], "conversation_id": conversations[0]},
        {"id": ids[1], "conversation_id": conversations[0]},
        {"id": ids[2], "conversation_id": conversations[1]},
        {"id": ids[3], "conversation_id": conversations[1]},
        {"id": ids[4], "conversation_id": conversations[2]},
    ]

    selected = store.choose_fair_web_run(pending, 42)
    assert selected is pending[0]
    pending.remove(selected)
    store.record_web_run_dispatch(42, conversations[0])
    selected = store.choose_fair_web_run(pending, 42)
    assert selected is pending[1]
    pending.remove(selected)
    store.record_web_run_dispatch(42, conversations[1])
    selected = store.choose_fair_web_run(pending, 42)
    assert selected is pending[2]
    pending.remove(selected)
    store.record_web_run_dispatch(42, conversations[2])
    store.close()

    reopened_db = sqlite3.connect(path, isolation_level=None)
    reopened_db.row_factory = sqlite3.Row
    reopened = WebHostStateStore(reopened_db)
    selected = reopened.choose_fair_web_run(pending, 42)
    assert selected is pending[0]
    pending.remove(selected)
    reopened.record_web_run_dispatch(42, conversations[0])
    selected = reopened.choose_fair_web_run(pending, 42)
    assert selected is pending[0]
    reopened.close()


def test_web_run_latency_markers_are_bounded_persistent_and_idempotent(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    run_id = str(uuid.uuid4())

    store.record_web_run_timing(run_id, "approval_received", occurred_at=100.0)
    store.record_web_run_timing(run_id, "approval_received", occurred_at=101.0)
    store.record_web_run_timing(run_id, "run_claimed", occurred_at=102.0)

    assert store.web_run_timings(run_id) == {"approval_received": 100.0, "run_claimed": 102.0}
    with pytest.raises(ValueError, match="stage"):
        store.record_web_run_timing(run_id, "private_prompt")
    store.close()

    reopened = sqlite3.connect(path, isolation_level=None)
    reopened.row_factory = sqlite3.Row
    assert WebHostStateStore(reopened).web_run_timings(run_id) == {
        "approval_received": 100.0, "run_claimed": 102.0,
    }
    reopened.close()


def test_run_reconciliation_uses_durable_bounded_backoff(tmp_path) -> None:
    path = tmp_path / "updates.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.row_factory = sqlite3.Row
    store = WebHostStateStore(db)
    run_id = str(uuid.uuid4())

    assert store.begin_run_reconciliation(run_id, now=100) == 1
    assert not store.run_reconciliation_due(run_id, now=101)
    assert store.defer_run_reconciliation(run_id, "worker_unavailable", now=100) == 102
    assert store.run_reconciliation_due(run_id, now=102)
    store.close()

    reopened_db = sqlite3.connect(path, isolation_level=None)
    reopened_db.row_factory = sqlite3.Row
    reopened = WebHostStateStore(reopened_db)
    assert reopened.begin_run_reconciliation(run_id, now=102) == 2
    assert reopened.defer_run_reconciliation(run_id, "worker_unavailable", now=102) == 107
    for attempt, now in enumerate((107, 122, 152), start=3):
        assert reopened.begin_run_reconciliation(run_id, now=now) == attempt
        assert reopened.defer_run_reconciliation(run_id, "worker_unavailable", now=now) is not None
    assert reopened.begin_run_reconciliation(run_id, now=212) == 6
    assert reopened.defer_run_reconciliation(run_id, "worker_unavailable", now=212) is None
    assert reopened.run_reconciliation_exhausted(run_id)
    assert not reopened.run_reconciliation_due(run_id, now=1000)
    reopened.clear_run_reconciliation(run_id)
    assert reopened.run_reconciliation_due(run_id, now=1000)
    reopened.close()
