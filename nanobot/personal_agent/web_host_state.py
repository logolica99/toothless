"""Host-local one-shot web approvals and bounded conversation-title state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

_WEB_RUN_TIMING_STAGES = frozenset({
    "message_received", "message_persisted", "approval_received", "approval_persisted",
    "run_queued", "dispatcher_notified", "dispatcher_wake_received", "worker_start_requested", "worker_ready", "run_claimed",
    "worker_connection_established", "worker_request_sent", "worker_acknowledged", "opencode_started",
    "opencode_first_event", "assistant_first_output", "execution_completed", "execution_outcome_unknown",
    "running_state_published", "run_outcome_persisted", "final_result_persisted",
})
_WEB_RUN_DURATION_STAGES = frozenset({
    "approval_owner_session_validation", "approval_csrf_validation", "approval_supabase_read",
    "approval_host_grant_persist", "approval_supabase_queue_update", "approval_dispatcher_notification",
    "approval_worker_start_request", "approval_response_generation", "approval_total",
    "running_state_projection",
    "core_dispatch_tick_to_claim", "dispatcher_wake_to_claim", "dispatch_queue_lookup", "dispatch_authorization_check",
    "dispatch_readiness_check", "dispatch_readiness_cache_hit", "dispatch_durable_claim",
    "approval_supabase_read_connection_acquire", "approval_supabase_read_transaction_begin",
    "approval_supabase_read_owner_session_setup", "approval_supabase_read_sql_round_trip_wall",
    "approval_supabase_read_transaction_commit", "approval_supabase_queue_connection_acquire",
    "approval_supabase_queue_transaction_begin", "approval_supabase_queue_owner_session_setup",
    "approval_supabase_queue_sql_round_trip_wall", "approval_supabase_queue_transaction_commit",
})
_RECONCILIATION_RETRY_SECONDS = (2, 5, 15, 30, 60, 60)
_RECONCILIATION_ATTEMPT_LEASE_SECONDS = 30


def ensure_web_host_tables(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_run_authorizations ("
        "run_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, conversation_id TEXT NOT NULL, "
        "request_id TEXT NOT NULL, objective_sha256 TEXT NOT NULL, workspace_reference TEXT NOT NULL, "
        "profile TEXT NOT NULL, timeout_seconds INTEGER NOT NULL, max_steps INTEGER NOT NULL, session_id TEXT, "
        "approved_at REAL NOT NULL, expires_at REAL NOT NULL, consumed_at REAL)"
    )
    authorization_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(web_run_authorizations)")}
    if "session_id" not in authorization_columns:
        db.execute("ALTER TABLE web_run_authorizations ADD COLUMN session_id TEXT")
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_conversation_titles ("
        "conversation_id TEXT PRIMARY KEY, state TEXT NOT NULL CHECK(state IN ('pending','failed','completed')), "
        "attempts INTEGER NOT NULL CHECK(attempts BETWEEN 1 AND 2), model TEXT NOT NULL, "
        "input_tokens INTEGER, output_tokens INTEGER, updated_at REAL NOT NULL)"
    )
    title_columns = {str(row[1]) for row in db.execute("PRAGMA table_info(web_conversation_titles)")}
    if "first_message" not in title_columns:
        db.execute("ALTER TABLE web_conversation_titles ADD COLUMN first_message TEXT")
    if "claimed_at" not in title_columns:
        db.execute("ALTER TABLE web_conversation_titles ADD COLUMN claimed_at REAL")
    for name, declaration in (
        ("reasoning_tokens", "INTEGER"), ("opencode_step_count", "INTEGER"),
        ("provider_response_count", "INTEGER"),
        ("finish_reason", "TEXT"), ("usage_status", "TEXT NOT NULL DEFAULT 'not_captured'"),
        ("latency_ms", "INTEGER"),
    ):
        if name not in title_columns:
            db.execute(f"ALTER TABLE web_conversation_titles ADD COLUMN {name} {declaration}")
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_dispatch_fairness ("
        "owner_id INTEGER PRIMARY KEY, last_conversation_id TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_run_timings ("
        "run_id TEXT NOT NULL, stage TEXT NOT NULL, occurred_at REAL NOT NULL, "
        "PRIMARY KEY(run_id,stage))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_run_durations ("
        "run_id TEXT NOT NULL, stage TEXT NOT NULL, duration_ms INTEGER NOT NULL, recorded_at REAL NOT NULL, "
        "PRIMARY KEY(run_id,stage))"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS runtime_service_heartbeats ("
        "service TEXT PRIMARY KEY, pid INTEGER NOT NULL, started_at REAL NOT NULL, "
        "heartbeat_at REAL NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}')"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS runtime_system_events ("
        "event_id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL UNIQUE, "
        "occurred_at REAL NOT NULL, service TEXT NOT NULL, category TEXT NOT NULL, "
        "summary TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}')"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS runtime_system_events_time_idx "
        "ON runtime_system_events(occurred_at DESC,event_id DESC)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS web_run_reconciliation ("
        "run_id TEXT PRIMARY KEY, attempts INTEGER NOT NULL CHECK(attempts BETWEEN 1 AND 6), "
        "next_attempt_at REAL, last_attempt_at REAL NOT NULL, failure_category TEXT, "
        "exhausted INTEGER NOT NULL DEFAULT 0 CHECK(exhausted IN (0,1)))"
    )


class WebHostStateStore:
    """Small host-authoritative SQLite store shared by the web child and controller."""

    def __init__(self, db: sqlite3.Connection, *, owns_connection: bool = False) -> None:
        self._db = db
        self._owns_connection = owns_connection
        ensure_web_host_tables(db)

    @classmethod
    def open(cls, path: Path) -> WebHostStateStore:
        parent = path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if parent.is_symlink() or path.is_symlink():
            raise PermissionError("web host-state database path must not contain symlinks")
        info = parent.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise PermissionError("web host-state database directory must be owner-only")
        db = sqlite3.connect(path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        os.chmod(path, 0o600)
        db.execute("PRAGMA journal_mode=WAL")
        return cls(db, owns_connection=True)

    def authorize_web_run(self, run: dict[str, Any], owner_id: int, *, ttl_seconds: int = 300) -> bool:
        run_id = str(run.get("id", ""))
        conversation_id = str(run.get("conversation_id", ""))
        request_id = str(run.get("client_request_id", ""))
        objective = run.get("objective")
        session_id = run.get("session_id")
        if (owner_id <= 0 or not re.fullmatch(r"[0-9a-f-]{36}", run_id)
                or not re.fullmatch(r"[0-9a-f-]{36}", conversation_id)
                or not re.fullmatch(r"[0-9a-f-]{36}", request_id)
                or not isinstance(objective, str) or not objective.strip() or len(objective) > 8_000
                or (session_id is not None and (not isinstance(session_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)))
                or run.get("state") != "awaiting_approval"
                or run.get("permission_scope") != "workspace-v1-once"
                or not 30 <= ttl_seconds <= 86_400):
            return False
        now = time.time()
        values = (
            owner_id, conversation_id, request_id, hashlib.sha256(objective.encode("utf-8")).hexdigest(),
            "opencode-task-workspace", "workspace", 120, 12, session_id,
        )
        self._db.execute("BEGIN IMMEDIATE")
        try:
            existing = self._db.execute(
                "SELECT owner_id,conversation_id,request_id,objective_sha256,workspace_reference,profile,"
                "timeout_seconds,max_steps,session_id,expires_at,consumed_at FROM web_run_authorizations WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if existing is not None:
                actual = tuple(existing[key] for key in (
                    "owner_id", "conversation_id", "request_id", "objective_sha256", "workspace_reference",
                    "profile", "timeout_seconds", "max_steps", "session_id",
                ))
                valid = actual == values and existing["expires_at"] > now and existing["consumed_at"] is None
                self._db.commit()
                return bool(valid)
            self._db.execute(
                "INSERT INTO web_run_authorizations(run_id,owner_id,conversation_id,request_id,objective_sha256,"
                "workspace_reference,profile,timeout_seconds,max_steps,session_id,approved_at,expires_at) "
                "VALUES(?,?,?,?,?,'opencode-task-workspace','workspace',120,12,?,?,?)",
                (run_id, *values[:4], session_id, now, now + ttl_seconds),
            )
            self._db.commit()
            return True
        except Exception:
            self._db.rollback()
            raise

    def has_web_run_authorization(self, run: dict[str, Any], owner_id: int) -> bool:
        return self._matches(run, owner_id, consume=False)

    def consume_web_run_authorization(self, run: dict[str, Any], owner_id: int) -> bool:
        return self._matches(run, owner_id, consume=True)

    def revoke_web_run_authorization(self, run_id: str) -> None:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            return
        self._db.execute(
            "UPDATE web_run_authorizations SET consumed_at=? WHERE run_id=? AND consumed_at IS NULL",
            (time.time(), run_id),
        )

    def choose_fair_web_run(self, candidates: list[dict[str, Any]], owner_id: int) -> dict[str, Any] | None:
        """Choose FIFO within a conversation and round-robin between queued conversations."""
        if owner_id <= 0:
            return None
        oldest_by_conversation: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            conversation_id = str(candidate.get("conversation_id", ""))
            run_id = str(candidate.get("id", ""))
            if (not re.fullmatch(r"[0-9a-f-]{36}", conversation_id)
                    or not re.fullmatch(r"[0-9a-f-]{36}", run_id)):
                continue
            oldest_by_conversation.setdefault(conversation_id, candidate)
        if not oldest_by_conversation:
            return None
        conversations = list(oldest_by_conversation)
        row = self._db.execute(
            "SELECT last_conversation_id FROM web_dispatch_fairness WHERE owner_id=?", (owner_id,),
        ).fetchone()
        previous = str(row["last_conversation_id"]) if row is not None else None
        if previous in conversations:
            next_index = (conversations.index(previous) + 1) % len(conversations)
            selected = conversations[next_index]
        else:
            selected = conversations[0]
        return oldest_by_conversation[selected]

    def record_web_run_dispatch(self, owner_id: int, conversation_id: str) -> None:
        """Persist the last dispatched conversation to continue round-robin after restart."""
        if owner_id <= 0 or not re.fullmatch(r"[0-9a-f-]{36}", conversation_id):
            raise ValueError("web dispatch fairness identity is invalid")
        self._db.execute(
            "INSERT INTO web_dispatch_fairness(owner_id,last_conversation_id,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(owner_id) DO UPDATE SET last_conversation_id=excluded.last_conversation_id, "
            "updated_at=excluded.updated_at",
            (owner_id, conversation_id, time.time()),
        )

    def record_web_run_timing(self, run_id: str, stage: str, *, occurred_at: float | None = None) -> None:
        """Persist one bounded, secret-free lifecycle timestamp for a durable web run."""
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id) or stage not in _WEB_RUN_TIMING_STAGES:
            raise ValueError("web run timing identity or stage is invalid")
        timestamp = time.time() if occurred_at is None else occurred_at
        if not isinstance(timestamp, (int, float)) or not 0 < timestamp < time.time() + 5:
            raise ValueError("web run timing timestamp is invalid")
        self._db.execute(
            "INSERT OR IGNORE INTO web_run_timings(run_id,stage,occurred_at) VALUES(?,?,?)",
            (run_id, stage, timestamp),
        )

    def web_run_timings(self, run_id: str) -> dict[str, float]:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run timing identity is invalid")
        rows = self._db.execute(
            "SELECT stage,occurred_at FROM web_run_timings WHERE run_id=? ORDER BY occurred_at,stage",
            (run_id,),
        ).fetchall()
        return {str(row["stage"]): float(row["occurred_at"]) for row in rows}

    def record_web_run_duration(self, run_id: str, stage: str, duration_ms: int) -> None:
        """Persist a bounded monotonic duration measured within one process."""
        if (not re.fullmatch(r"[0-9a-f-]{36}", run_id) or stage not in _WEB_RUN_DURATION_STAGES
                or type(duration_ms) is not int or not 0 <= duration_ms <= 3_600_000):
            raise ValueError("web run duration identity or value is invalid")
        self._db.execute(
            "INSERT OR IGNORE INTO web_run_durations(run_id,stage,duration_ms,recorded_at) VALUES(?,?,?,?)",
            (run_id, stage, duration_ms, time.time()),
        )

    def web_run_durations(self, run_id: str) -> dict[str, int]:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run timing identity is invalid")
        rows = self._db.execute(
            "SELECT stage,duration_ms FROM web_run_durations WHERE run_id=? ORDER BY stage", (run_id,),
        ).fetchall()
        return {str(row["stage"]): int(row["duration_ms"]) for row in rows}

    def begin_run_reconciliation(self, run_id: str, *, now: float | None = None) -> int | None:
        """Claim a bounded read-only reconciliation attempt for one durable run ID."""
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run reconciliation identity is invalid")
        current = time.time() if now is None else now
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT attempts,next_attempt_at,last_attempt_at,exhausted "
                "FROM web_run_reconciliation WHERE run_id=?", (run_id,),
            ).fetchone()
            if row is None:
                attempts = 1
                self._db.execute(
                    "INSERT INTO web_run_reconciliation(run_id,attempts,next_attempt_at,last_attempt_at) "
                    "VALUES(?,?,?,?)", (run_id, attempts, current + _RECONCILIATION_ATTEMPT_LEASE_SECONDS, current),
                )
                self._db.commit()
                return attempts
            if bool(row["exhausted"]) or row["next_attempt_at"] is None or float(row["next_attempt_at"]) > current:
                self._db.commit()
                return None
            attempts = int(row["attempts"]) + 1
            if attempts > len(_RECONCILIATION_RETRY_SECONDS):
                self._db.execute(
                    "UPDATE web_run_reconciliation SET exhausted=1,next_attempt_at=NULL WHERE run_id=?",
                    (run_id,),
                )
                self._db.commit()
                return None
            self._db.execute(
                "UPDATE web_run_reconciliation SET attempts=?,next_attempt_at=?,last_attempt_at=? WHERE run_id=?",
                (attempts, current + _RECONCILIATION_ATTEMPT_LEASE_SECONDS, current, run_id),
            )
            self._db.commit()
            return attempts
        except Exception:
            self._db.rollback()
            raise

    def defer_run_reconciliation(
        self, run_id: str, failure_category: str, *, now: float | None = None,
    ) -> float | None:
        """Persist bounded backoff; return the retry time, or None when exhausted."""
        if (not re.fullmatch(r"[0-9a-f-]{36}", run_id)
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", failure_category)):
            raise ValueError("web run reconciliation failure is invalid")
        current = time.time() if now is None else now
        row = self._db.execute(
            "SELECT attempts FROM web_run_reconciliation WHERE run_id=?", (run_id,),
        ).fetchone()
        if row is None:
            raise LookupError("web run reconciliation attempt was not started")
        attempts = int(row["attempts"])
        exhausted = attempts >= len(_RECONCILIATION_RETRY_SECONDS)
        retry_at = None if exhausted else current + _RECONCILIATION_RETRY_SECONDS[attempts - 1]
        self._db.execute(
            "UPDATE web_run_reconciliation SET next_attempt_at=?,failure_category=?,exhausted=? WHERE run_id=?",
            (retry_at, failure_category, int(exhausted), run_id),
        )
        return retry_at

    def run_reconciliation_due(self, run_id: str, *, now: float | None = None) -> bool:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run reconciliation identity is invalid")
        row = self._db.execute(
            "SELECT next_attempt_at,exhausted FROM web_run_reconciliation WHERE run_id=?", (run_id,),
        ).fetchone()
        if row is None:
            return True
        return not bool(row["exhausted"]) and row["next_attempt_at"] is not None and float(row["next_attempt_at"]) <= (time.time() if now is None else now)

    def run_reconciliation_exhausted(self, run_id: str) -> bool:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run reconciliation identity is invalid")
        row = self._db.execute(
            "SELECT exhausted FROM web_run_reconciliation WHERE run_id=?", (run_id,),
        ).fetchone()
        return bool(row and row["exhausted"])

    def clear_run_reconciliation(self, run_id: str) -> None:
        if not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            raise ValueError("web run reconciliation identity is invalid")
        self._db.execute("DELETE FROM web_run_reconciliation WHERE run_id=?", (run_id,))

    def record_service_heartbeat(
        self, service: str, pid: int, *, now: float | None = None, metadata: dict[str, object] | None = None,
    ) -> None:
        if service not in {"core", "web"} or type(pid) is not int or pid <= 0:
            raise ValueError("runtime service identity is invalid")
        timestamp = time.time() if now is None else now
        safe_metadata = _safe_runtime_metadata(metadata or {})
        self._db.execute(
            "INSERT INTO runtime_service_heartbeats(service,pid,started_at,heartbeat_at,metadata_json) "
            "VALUES(?,?,?, ?,?) ON CONFLICT(service) DO UPDATE SET "
            "started_at=CASE WHEN runtime_service_heartbeats.pid=excluded.pid "
            "THEN runtime_service_heartbeats.started_at ELSE excluded.started_at END, "
            "pid=excluded.pid,heartbeat_at=excluded.heartbeat_at,metadata_json=excluded.metadata_json",
            (service, pid, timestamp, timestamp, json.dumps(safe_metadata, separators=(",", ":"))),
        )

    def runtime_service_heartbeats(self) -> list[dict[str, object]]:
        rows = self._db.execute(
            "SELECT service,pid,started_at,heartbeat_at,metadata_json "
            "FROM runtime_service_heartbeats ORDER BY service"
        ).fetchall()
        output: list[dict[str, object]] = []
        for row in rows:
            try:
                metadata = json.loads(str(row["metadata_json"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            output.append({
                "service": str(row["service"]), "pid": int(row["pid"]),
                "started_at": float(row["started_at"]), "heartbeat_at": float(row["heartbeat_at"]),
                "metadata": _safe_runtime_metadata(metadata if isinstance(metadata, dict) else {}),
            })
        return output

    def record_system_event(
        self, event_key: str, service: str, category: str, summary: str, *,
        occurred_at: float | None = None, metadata: dict[str, object] | None = None,
    ) -> bool:
        if (not re.fullmatch(r"[A-Za-z0-9:._-]{1,200}", event_key)
                or service not in {"core", "web", "supervisor", "worker", "database"}
            or category not in {"service_start", "service_stop", "database_connected", "database_unavailable",
                                    "worker_state", "worker_lifecycle", "dispatcher_state", "title_attempt"}
                or not isinstance(summary, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 .,:()_-]{0,239}", summary)):
            raise ValueError("runtime event is invalid")
        timestamp = time.time() if occurred_at is None else occurred_at
        safe_metadata = _safe_runtime_metadata(metadata or {})
        cursor = self._db.execute(
            "INSERT OR IGNORE INTO runtime_system_events(event_key,occurred_at,service,category,summary,metadata_json) "
            "VALUES(?,?,?,?,?,?)",
            (event_key, timestamp, service, category, summary,
             json.dumps(safe_metadata, separators=(",", ":"))),
        )
        if category == "worker_lifecycle" and cursor.rowcount == 1:
            self._db.execute(
                "DELETE FROM runtime_system_events WHERE category='worker_lifecycle' AND occurred_at<?",
                (timestamp - 60 * 24 * 60 * 60,),
            )
            self._db.execute(
                "DELETE FROM runtime_system_events WHERE category='worker_lifecycle' AND event_id NOT IN "
                "(SELECT event_id FROM runtime_system_events WHERE category='worker_lifecycle' "
                "ORDER BY event_id DESC LIMIT 1000)"
            )
        return cursor.rowcount == 1

    def runtime_system_events(self, *, before_id: int | None = None, limit: int = 50) -> list[dict[str, object]]:
        limit = max(1, min(100, int(limit)))
        if before_id is None:
            rows = self._db.execute(
                "SELECT event_id,event_key,occurred_at,service,category,summary,metadata_json "
                "FROM runtime_system_events ORDER BY event_id DESC LIMIT ?", (limit,),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT event_id,event_key,occurred_at,service,category,summary,metadata_json "
                "FROM runtime_system_events WHERE event_id<? ORDER BY event_id DESC LIMIT ?",
                (before_id, limit),
            ).fetchall()
        output: list[dict[str, object]] = []
        for row in rows:
            try:
                metadata = json.loads(str(row["metadata_json"]))
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            output.append({
                "event_id": int(row["event_id"]), "event_key": str(row["event_key"]),
                "occurred_at": float(row["occurred_at"]), "service": str(row["service"]),
                "category": str(row["category"]), "summary": str(row["summary"]),
                "metadata": _safe_runtime_metadata(metadata if isinstance(metadata, dict) else {}),
            })
        return output

    def title_attempt_history(self, *, before_updated_at: float | None = None, limit: int = 50) -> list[dict[str, object]]:
        limit = max(1, min(100, int(limit)))
        if before_updated_at is None:
            rows = self._db.execute(
                "SELECT conversation_id,state,attempts,model,input_tokens,output_tokens,reasoning_tokens,"
                "opencode_step_count,provider_response_count,finish_reason,usage_status,latency_ms,updated_at "
                "FROM web_conversation_titles ORDER BY updated_at DESC,conversation_id DESC LIMIT ?", (limit,),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT conversation_id,state,attempts,model,input_tokens,output_tokens,reasoning_tokens,"
                "opencode_step_count,provider_response_count,finish_reason,usage_status,latency_ms,updated_at "
                "FROM web_conversation_titles WHERE updated_at<? "
                "ORDER BY updated_at DESC,conversation_id DESC LIMIT ?", (before_updated_at, limit),
            ).fetchall()
        return [{
            "conversation_id": str(row["conversation_id"]), "state": str(row["state"]),
            "attempts": int(row["attempts"]), "model": str(row["model"]),
            "input_tokens": row["input_tokens"], "output_tokens": row["output_tokens"],
            "reasoning_tokens": row["reasoning_tokens"], "opencode_step_count": row["opencode_step_count"],
            "provider_response_count": row["provider_response_count"], "finish_reason": row["finish_reason"],
            "usage_status": str(row["usage_status"]), "latency_ms": row["latency_ms"],
            "updated_at": float(row["updated_at"]),
        } for row in rows]

    def run_timing_history(self, *, since: float = 0, limit: int = 5000) -> dict[str, dict[str, float]]:
        limit = max(1, min(10_000, int(limit)))
        rows = self._db.execute(
            "SELECT run_id,stage,occurred_at FROM web_run_timings WHERE occurred_at>=? "
            "ORDER BY occurred_at DESC LIMIT ?", (since, limit),
        ).fetchall()
        output: dict[str, dict[str, float]] = {}
        for row in rows:
            output.setdefault(str(row["run_id"]), {})[str(row["stage"])] = float(row["occurred_at"])
        return output

    def _matches(self, run: dict[str, Any], owner_id: int, *, consume: bool) -> bool:
        objective = run.get("objective")
        run_id = str(run.get("id", ""))
        if not isinstance(objective, str) or not re.fullmatch(r"[0-9a-f-]{36}", run_id):
            return False
        expected = (
            owner_id, str(run.get("conversation_id", "")), str(run.get("client_request_id", "")),
            hashlib.sha256(objective.encode("utf-8")).hexdigest(), "opencode-task-workspace", "workspace", 120, 12,
            run.get("session_id"),
        )
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT owner_id,conversation_id,request_id,objective_sha256,workspace_reference,profile,"
                "timeout_seconds,max_steps,session_id,expires_at,consumed_at FROM web_run_authorizations WHERE run_id=?",
                (run_id,),
            ).fetchone()
            actual = tuple(row[key] for key in (
                "owner_id", "conversation_id", "request_id", "objective_sha256", "workspace_reference",
                "profile", "timeout_seconds", "max_steps", "session_id",
            )) if row is not None else ()
            valid = row is not None and actual == expected and row["expires_at"] > time.time() and row["consumed_at"] is None
            if valid and consume:
                self._db.execute(
                    "UPDATE web_run_authorizations SET consumed_at=? WHERE run_id=? AND consumed_at IS NULL",
                    (time.time(), run_id),
                )
            self._db.commit()
            return bool(valid)
        except Exception:
            self._db.rollback()
            raise

    def claim_title_attempt(self, conversation_id: str, model: str, first_message: str = "") -> int | None:
        if not re.fullmatch(r"[0-9a-f-]{36}", conversation_id):
            return None
        if not model or len(model) > 200 or len(first_message) > 600:
            return None
        now = time.time()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT conversation_id FROM web_conversation_titles WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            if row is None:
                attempt = 1
                self._db.execute(
                    "INSERT INTO web_conversation_titles(conversation_id,state,attempts,model,updated_at,first_message) "
                    "VALUES(?,'pending',1,?,?,?)", (conversation_id, model, now, first_message),
                )
            else:
                self._db.commit()
                return None
            self._db.commit()
            return attempt
        except Exception:
            self._db.rollback()
            raise

    def claim_next_title_job(self) -> dict[str, str] | None:
        """Claim one queued title exactly once; a claimed call is never retried after interruption."""
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT conversation_id,model,first_message FROM web_conversation_titles "
                "WHERE state='pending' AND claimed_at IS NULL AND first_message IS NOT NULL "
                "ORDER BY updated_at,conversation_id LIMIT 1"
            ).fetchone()
            if row is None:
                self._db.commit()
                return None
            changed = self._db.execute(
                "UPDATE web_conversation_titles SET claimed_at=?,updated_at=? "
                "WHERE conversation_id=? AND state='pending' AND claimed_at IS NULL",
                (time.time(), time.time(), row["conversation_id"]),
            ).rowcount
            self._db.commit()
            if changed != 1:
                return None
            return {key: str(row[key]) for key in ("conversation_id", "model", "first_message")}
        except Exception:
            self._db.rollback()
            raise

    def finish_title_attempt(
        self, conversation_id: str, *, succeeded: bool, input_tokens: int | None = None,
        output_tokens: int | None = None, reasoning_tokens: int | None = None,
        opencode_step_count: int | None = None,
        provider_response_count: int | None = None, finish_reason: str | None = None,
        usage_status: str = "not_captured", latency_ms: int | None = None,
    ) -> None:
        self._db.execute(
            "UPDATE web_conversation_titles SET state=?,input_tokens=?,output_tokens=?,reasoning_tokens=?,"
            "opencode_step_count=?,provider_response_count=?,finish_reason=?,usage_status=?,latency_ms=?,updated_at=? "
            "WHERE conversation_id=? AND state='pending'",
            ("completed" if succeeded else "failed", input_tokens, output_tokens, reasoning_tokens,
             opencode_step_count, provider_response_count, finish_reason, usage_status, latency_ms, time.time(), conversation_id),
        )

    def close(self) -> None:
        if self._owns_connection:
            self._db.close()


def _safe_runtime_metadata(value: dict[str, object]) -> dict[str, str | int | float | bool]:
    allowed = {"model", "profile", "version", "state", "run_id", "attempts", "latency_ms", "input_tokens",
               "output_tokens", "reasoning_tokens", "opencode_step_count", "provider_response_count", "finish_reason",
               "event", "reason", "vm", "worker_ready", "softnet_status", "dns_relay_status", "attempt_started_at",
               "attempt_duration_ms", "retry_count", "next_retry_at", "exit_code", "failure_category", "failed_stage",
               "backoff_seconds", "monitor_failures", "monitor_failure_type", "maintenance", "always_on"}
    enum_values = {
        "event": {"state_transition", "readiness_transition", "launcher_start", "launcher_exit", "retry_scheduled",
                  "maintenance_changed", "monitor_recovered"},
        "state": {"stopped", "starting", "checking_readiness", "ready", "failed", "maintenance"},
        "reason": {"policy_disabled", "protected_start_requested", "checking_protected_readiness", "waiting_for_vm",
                   "protected_readiness_passed", "protected_start_failed", "maintenance_enabled",
                   "protected_shutdown_requested", "protected_shutdown_unavailable", "protected_shutdown_failed",
                   "policy_unavailable", "supervisor_stopped", "monitor_failed", "monitor_stopped_unexpectedly"},
        "vm": {"running", "stopped", "unknown"},
        "softnet_status": {"verified", "unverified", "unavailable"},
        "dns_relay_status": {"ready", "unverified", "unavailable"},
        "failure_category": {"launcher_process", "softnet_policy", "dns_readiness", "vm_start", "guest_readiness", "worker_exited"},
        "failed_stage": {"launch_environment", "host_preflight", "softnet", "dns", "tart", "guest", "readiness", "launcher"},
    }
    timestamp_fields = {"attempt_started_at", "next_retry_at"}
    integer_fields = {"attempt_duration_ms", "retry_count", "exit_code", "backoff_seconds", "monitor_failures"}
    boolean_fields = {"worker_ready", "maintenance", "always_on"}
    safe: dict[str, str | int | float | bool] = {}
    for key, item in value.items():
        if key not in allowed:
            continue
        if key in enum_values and isinstance(item, str) and item in enum_values[key]:
            safe[key] = item
        elif key == "monitor_failure_type" and isinstance(item, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", item):
            safe[key] = item
        elif key in boolean_fields and type(item) is bool:
            safe[key] = item
        elif key in integer_fields and type(item) is int and -1 <= item <= 10_000_000:
            safe[key] = item
        elif key in timestamp_fields and isinstance(item, (int, float)) and 0 <= item <= 4_102_444_800:
            safe[key] = float(item)
        elif key not in (enum_values.keys() | timestamp_fields | integer_fields | boolean_fields) and isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,128}", item):
            safe[key] = item
        elif key not in (enum_values.keys() | timestamp_fields | integer_fields | boolean_fields) and isinstance(item, int) and not isinstance(item, bool) and 0 <= item <= 10_000_000:
            safe[key] = item
        elif key not in (enum_values.keys() | timestamp_fields | integer_fields | boolean_fields) and isinstance(item, float) and 0 <= item <= 10_000_000:
            safe[key] = item
    return safe
