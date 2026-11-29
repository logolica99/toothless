#!/usr/bin/env python3
"""One-shot, owner-armed web-restart independence acceptance test.

This is an operator tool, not part of either production service or dispatcher.
It does not submit or approve work. With --execute-restart, it waits for the
exact unique task marker printed at startup, then restarts only com.toothless.web
after Supabase and the host ledger both establish the same active execution.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from nanobot.personal_agent.supabase_store import SupabaseWebStore, owner_uuid  # noqa: E402
from nanobot.personal_agent.web_console_config import WebConsoleConfig  # noqa: E402
from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig  # noqa: E402
from nanobot.personal_agent.worker_connection import remote_worker  # noqa: E402
from nanobot.personal_agent.worker_readiness import (  # noqa: E402
    TART_HOME,
    TART_PATH,
    WORKER_NAME,
    worker_readiness,
)
from nanobot.personal_agent.worker_supervisor import read_policy, read_status  # noqa: E402

MARKER_PREFIX = "RESTART-INDEPENDENCE-0919-"
DEFAULT_TIMEOUT_SECONDS = 600
MAX_TIMEOUT_SECONDS = 900
ACTIVE_STATES = frozenset({"running", "working"})
WAIT_STATES = frozenset({"awaiting_approval", "queued", "dispatching", "cancelling"})
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "incomplete", "timed_out", "uncertain", "interrupted"})
WEB_LABEL = "com.toothless.web"


@dataclass(frozen=True)
class RuntimeIdentity:
    core_pid: int
    web_pid: int
    supervisor_pid: int
    tart_pid: int
    virtualization_pid: int
    guest_boot_id: str


def task_prompt(marker: str) -> str:
    """Return the one harmless, bounded task used by this acceptance harness."""
    if not re.fullmatch(re.escape(MARKER_PREFIX) + r"[0-9a-f]{16}", marker):
        raise ValueError("acceptance marker is invalid")
    return (
        f"{marker}: In this run's task-export directory, create "
        "restart-independence.txt containing exactly the plain text "
        "restart independence smoke test. After writing it, wait 45 seconds without making other "
        "changes, then read it back and report its path. Do not access external "
        "services or modify anything outside this run's task-export directory."
    )


def expected_execution_id(run_id: str) -> str:
    """Derive the production runtime's deterministic execution identity."""
    parsed = uuid.UUID(run_id)
    return f"opencode-{parsed.hex}"


def classify_run(run: dict[str, Any], marker: str) -> str:
    """Classify a marker run without treating normal queue transitions as failure."""
    objective = run.get("objective")
    state = run.get("state")
    if not isinstance(objective, str) or not objective.startswith(marker + ":"):
        raise ValueError("marker objective mismatch")
    if objective != task_prompt(marker):
        raise ValueError("test objective does not match the printed prompt")
    if run.get("permission_scope") != "workspace-v1-once":
        raise ValueError("run is not a manually approved one-shot execution")
    run_id = str(run.get("id", ""))
    expected = expected_execution_id(run_id)
    execution_id = run.get("execution_id")
    if execution_id not in {None, expected}:
        raise ValueError("execution identity does not match its run")
    if state in WAIT_STATES:
        return "wait"
    if state in ACTIVE_STATES and execution_id == expected:
        return "active"
    if state in TERMINAL_STATES:
        return "terminal"
    return "wait"


def artifact_is_expected(data: bytes) -> bool:
    """Validate the exact bounded text artifact returned by the protected worker."""
    return data in {b"restart independence smoke test", b"restart independence smoke test\n"}


def _safe_error(exc: BaseException) -> str:
    return type(exc).__name__


def _launchd_pid(label: str) -> int | None:
    result = subprocess.run(
        ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    match = re.search(r"^\s*pid\s*=\s*(\d+)\s*$", result.stdout, re.MULTILINE)
    return int(match.group(1)) if result.returncode == 0 and match else None


def _named_pid(executable: str) -> int:
    result = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="], capture_output=True, text=True,
        timeout=3, check=True,
    )
    matches: list[int] = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(maxsplit=1)
        if len(fields) != 2:
            continue
        pid_text, command = fields
        first = Path(command.split()[0]).name if command.split() else ""
        if executable == "tart":
            if first == "tart" and re.search(r"(?:^|\s)run(?:\s|$)", command) and WORKER_NAME in command:
                matches.append(int(pid_text))
        elif first == executable:
            matches.append(int(pid_text))
    if len(matches) != 1:
        raise RuntimeError(f"expected exactly one {executable} VM process")
    return matches[0]


def _guest_boot_id() -> str:
    result = subprocess.run(
        ["tart", "exec", WORKER_NAME, "cat", "/proc/sys/kernel/random/boot_id"],
        capture_output=True, text=True, timeout=8, check=False,
        env={"HOME": str(Path.home()), "TART_HOME": TART_HOME, "PATH": TART_PATH, "LANG": "C.UTF-8"},
    )
    value = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f-]{36}", value):
        raise RuntimeError("protected guest boot identity is unavailable")
    return value


def capture_identity(*, guest_boot_id: str | None = None) -> RuntimeIdentity:
    values = RuntimeIdentity(
        core_pid=_launchd_pid("com.toothless.core") or 0,
        web_pid=_launchd_pid(WEB_LABEL) or 0,
        supervisor_pid=_launchd_pid("com.toothless.protected-worker-supervisor") or 0,
        tart_pid=_named_pid("tart"),
        virtualization_pid=_named_pid("com.apple.Virtualization.VirtualMachine"),
        guest_boot_id=guest_boot_id or _guest_boot_id(),
    )
    if not values.core_pid or not values.web_pid or not values.supervisor_pid:
        raise RuntimeError("required LaunchAgent is not running")
    return values


def _readonly_rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        return connection.execute(sql, params).fetchall()
    finally:
        connection.close()


def _host_ledger_idle(execution_db: Path, supabase_runs: list[dict[str, Any]]) -> bool:
    records = _readonly_rows(
        execution_db,
        "SELECT execution_id,status FROM worker_executions WHERE status IN ('running','unknown')",
    )
    by_execution = {str(run.get("execution_id")): run for run in supabase_runs}
    return all(
        row["status"] == "unknown"
        and by_execution.get(str(row["execution_id"]), {}).get("state") in TERMINAL_STATES
        for row in records
    )


def _no_unconsumed_approvals(host_state_db: Path) -> bool:
    rows = _readonly_rows(
        host_state_db,
        "SELECT COUNT(*) AS n FROM web_run_authorizations WHERE consumed_at IS NULL AND expires_at>?",
        (time.time(),),
    )
    return int(rows[0]["n"]) == 0


def _check_consumed_grant(
    host_state_db: Path, run: dict[str, Any], marker: str, owner_id: int,
) -> bool:
    rows = _readonly_rows(
        host_state_db,
        "SELECT owner_id,conversation_id,request_id,objective_sha256,workspace_reference,profile,"
        "timeout_seconds,max_steps,consumed_at FROM web_run_authorizations WHERE run_id=?",
        (str(run["id"]),),
    )
    if len(rows) != 1:
        return False
    row = rows[0]
    return (
        int(row["owner_id"]) == owner_id
        and row["conversation_id"] == str(run.get("conversation_id"))
        and row["request_id"] == str(run.get("client_request_id"))
        and row["objective_sha256"] == hashlib.sha256(str(run.get("objective", "")).encode()).hexdigest()
        and row["workspace_reference"] == "opencode-task-workspace"
        and row["profile"] == "workspace"
        and row["timeout_seconds"] == 120
        and row["max_steps"] == 12
        and row["consumed_at"] is not None
        and str(run.get("objective", "")).startswith(marker + ":")
    )


def _execution_is_running(execution_db: Path, execution_id: str) -> bool:
    rows = _readonly_rows(
        execution_db,
        "SELECT status,finished_at FROM worker_executions WHERE execution_id=?",
        (execution_id,),
    )
    return len(rows) == 1 and rows[0]["status"] == "running" and rows[0]["finished_at"] is None


def _restart_web_only() -> None:
    # This is deliberately the only mutating subprocess in the harness.
    result = subprocess.run(
        ["/bin/launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{WEB_LABEL}"],
        capture_output=True, text=True, timeout=12, check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"web-only restart command failed (exit {result.returncode})")


def _login_route_ready() -> bool:
    request = urllib.request.Request("http://127.0.0.1:8768/memory/app/login", method="GET")
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError, TimeoutError):
        return False


def _loopback_listener_ready() -> bool:
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-iTCP:8768", "-sTCP:LISTEN"],
        capture_output=True, text=True, timeout=3, check=False,
    )
    lines = result.stdout.splitlines()[1:]
    return bool(lines) and all("127.0.0.1:8768" in line for line in lines)


def _expected_artifact_path(run_id: str) -> str:
    return f"opencode-task-workspace/exports/task-{uuid.UUID(run_id).hex}/restart-independence.txt"


async def _wait_for_completion(
    store: SupabaseWebStore,
    run_id: uuid.UUID,
    execution_id: str,
    deadline: float,
) -> dict[str, Any] | None:
    while time.monotonic() < deadline:
        run = await store.get_agent_run(run_id)
        if run is None:
            return None
        if str(run.get("execution_id")) != execution_id:
            return None
        if run.get("state") in TERMINAL_STATES:
            return run
        await asyncio.sleep(1)
    return None


async def run_acceptance(timeout_seconds: int) -> int:
    runtime = WebRuntimeConfig.load()
    console = WebConsoleConfig()
    dsn = console.get_dsn()
    if not dsn:
        raise RuntimeError("database configuration unavailable")
    policy = read_policy()
    supervisor = read_status()
    readiness = worker_readiness()
    if policy != {"always_on": True, "maintenance": False}:
        raise RuntimeError("worker policy is not always-on and out of maintenance")
    if (supervisor.get("state") != "ready" or supervisor.get("vm") != "running"
            or supervisor.get("monitor_healthy") is not True or readiness.get("worker_ready") is not True):
        raise RuntimeError("protected worker readiness did not pass")
    if console.get_execution_policy() is not None:
        raise RuntimeError("standing automatic execution policy is enabled")
    if _launchd_pid("com.toothless.telegram-controller") is not None:
        raise RuntimeError("Telegram controller is active")
    if not _loopback_listener_ready() or not _login_route_ready():
        raise RuntimeError("managed web listener or login route is not healthy")
    baseline = capture_identity()
    marker = MARKER_PREFIX + secrets.token_hex(8)
    expected_objective = task_prompt(marker)
    armed_at = dt.datetime.now(dt.timezone.utc)
    deadline = time.monotonic() + timeout_seconds
    store = SupabaseWebStore(dsn, owner_uuid(runtime.owner_id), ssl_context=console.create_ssl_context())
    await store.connect()
    try:
        approvals = await store.pending_agent_run_approvals(10)
        queued = await store.queued_one_shot_runs(20)
        unresolved = await store.unresolved_agent_runs()
        history = (await store.agent_run_history(limit=100)).get("runs", [])
        if approvals or queued or unresolved or not _host_ledger_idle(runtime.execution_db, history):
            raise RuntimeError("execution slot or approval state is not idle")
        if not _no_unconsumed_approvals(runtime.host_state_db):
            raise RuntimeError("an unconsumed one-shot grant exists")
        if any(marker in str(row.get("objective", "")) for row in history):
            raise RuntimeError("generated marker unexpectedly already exists")
        print(json.dumps({
            "event": "armed",
            "marker": marker,
            "timeout_seconds": timeout_seconds,
            "baseline": asdict(baseline),
            "prompt": expected_objective,
        }, sort_keys=True), flush=True)

        run: dict[str, Any] | None = None
        run_id: uuid.UUID | None = None
        execution_id: str | None = None
        while time.monotonic() < deadline:
            since = armed_at - dt.timedelta(seconds=2)
            current = (await store.agent_run_history(limit=100, since=since)).get("runs", [])
            matches = [row for row in current if marker in str(row.get("objective", ""))]
            if len(matches) > 1:
                print(json.dumps({"event": "aborted", "reason": "multiple_marker_runs"}), flush=True)
                return 2
            if not matches:
                await asyncio.sleep(0.75)
                continue
            run = matches[0]
            try:
                decision = classify_run(run, marker)
            except (ValueError, TypeError, KeyError):
                print(json.dumps({"event": "aborted", "reason": "marker_run_validation_failed"}), flush=True)
                return 2
            if decision == "terminal":
                print(json.dumps({"event": "not_restarted", "run_id": str(run.get("id")), "state": run.get("state")}), flush=True)
                return 0
            if decision != "active":
                await asyncio.sleep(0.75)
                continue
            run_id = uuid.UUID(str(run["id"]))
            execution_id = expected_execution_id(str(run_id))
            # Final authority check: exact active Supabase run, consumed bound grant,
            # and matching running host execution record. Next operation is launchctl.
            bound_run = await store.get_agent_run(run_id)
            if (bound_run is None or classify_run(bound_run, marker) != "active"
                    or str(bound_run.get("execution_id")) != execution_id
                    or not _check_consumed_grant(runtime.host_state_db, bound_run, marker, runtime.owner_id)
                    or not _execution_is_running(runtime.execution_db, execution_id)):
                await asyncio.sleep(0.75)
                continue
            unresolved_now = await store.unresolved_agent_runs()
            if len(unresolved_now) != 1 or str(unresolved_now[0].get("id")) != str(run_id):
                await asyncio.sleep(0.75)
                continue
            fresh = await store.get_agent_run(run_id)
            if (fresh is None or classify_run(fresh, marker) != "active"
                    or str(fresh.get("execution_id")) != execution_id):
                await asyncio.sleep(0.75)
                continue
            # This final durable active-state check is immediately followed by
            # launchctl: no file/tool-event wait or LLM-mediated decision.
            _restart_web_only()
            print(json.dumps({
                "event": "web_restart_issued",
                "run_id": str(run_id), "execution_id": execution_id,
                "confirmed_state": fresh.get("state"),
            }), flush=True)
            break
        else:
            print(json.dumps({"event": "expired", "restart_performed": False}), flush=True)
            return 0

        assert run_id is not None and execution_id is not None
        web_deadline = min(deadline, time.monotonic() + 30)
        after_web: RuntimeIdentity | None = None
        while time.monotonic() < web_deadline:
            try:
                after_web = capture_identity(guest_boot_id=baseline.guest_boot_id)
                if after_web.web_pid != baseline.web_pid and _login_route_ready():
                    break
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            await asyncio.sleep(0.5)
        if (after_web is None or after_web.web_pid == baseline.web_pid
                or not _login_route_ready() or not _loopback_listener_ready()):
            print(json.dumps({"event": "failed", "reason": "web_service_did_not_recover"}), flush=True)
            return 3
        identity_ok = (
            after_web.core_pid == baseline.core_pid
            and after_web.supervisor_pid == baseline.supervisor_pid
            and after_web.tart_pid == baseline.tart_pid
            and after_web.virtualization_pid == baseline.virtualization_pid
            and after_web.guest_boot_id == baseline.guest_boot_id
        )
        if not identity_ok:
            print(json.dumps({"event": "failed", "reason": "non_web_runtime_identity_changed"}), flush=True)
            return 3

        completion_deadline = time.monotonic() + min(timeout_seconds, 180)
        terminal = await _wait_for_completion(store, run_id, execution_id, completion_deadline)
        if terminal is None or terminal.get("state") != "completed":
            print(json.dumps({"event": "incomplete", "run_id": str(run_id), "state": terminal.get("state") if terminal else "timeout"}), flush=True)
            return 4
        messages = await store.messages(uuid.UUID(str(terminal["conversation_id"])))
        related_messages = [m for m in (messages or {}).get("messages", []) if str(m.get("associated_run_id")) == str(run_id)]
        assistant_results = [m for m in related_messages if m.get("role") == "assistant"]
        events_after = await store.agent_events(run_id, limit=200)
        history_after = (await store.agent_run_history(limit=100)).get("runs", [])
        marker_runs_after = [row for row in history_after if marker in str(row.get("objective", ""))]
        with remote_worker(runtime.execution_db) as worker:
            artifact_data = await worker.read_file(_expected_artifact_path(str(run_id)))
        ledger = _readonly_rows(
            runtime.execution_db,
            "SELECT status,finished_at FROM worker_executions WHERE execution_id=?",
            (execution_id,),
        )
        grants = _readonly_rows(
            runtime.host_state_db,
            "SELECT consumed_at FROM web_run_authorizations WHERE run_id=?",
            (str(run_id),),
        )
        final_identity = capture_identity()
        success = (
            len(marker_runs_after) == 1
            and len(assistant_results) == 1
            and bool(events_after)
            and len(ledger) == 1 and ledger[0]["status"] == "succeeded" and ledger[0]["finished_at"] is not None
            and len(grants) == 1 and grants[0]["consumed_at"] is not None
            and artifact_is_expected(artifact_data)
            and final_identity.web_pid != baseline.web_pid
            and final_identity.core_pid == baseline.core_pid
            and final_identity.supervisor_pid == baseline.supervisor_pid
            and final_identity.tart_pid == baseline.tart_pid
            and final_identity.virtualization_pid == baseline.virtualization_pid
            and final_identity.guest_boot_id == baseline.guest_boot_id
            and _login_route_ready()
        )
        print(json.dumps({
            "event": "passed" if success else "failed",
            "run_id": str(run_id), "execution_id": execution_id,
            "state": terminal.get("state"),
            "assistant_results": len(assistant_results),
            "persisted_events_after_completion": len(events_after),
            "marker_runs": len(marker_runs_after),
            "authorization_records": len(grants), "consumed_authorizations": sum(g["consumed_at"] is not None for g in grants),
            "execution_records": len(ledger), "execution_status": ledger[0]["status"] if ledger else None,
            "artifact_exact": artifact_is_expected(artifact_data),
            "identities_before": asdict(baseline),
            "identities_after": asdict(final_identity),
            "login_route_http_200": _login_route_ready(),
        }, sort_keys=True), flush=True)
        return 0 if success else 5
    finally:
        await store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute-restart", action="store_true", required=True,
        help="explicitly arm this one-shot test to restart only com.toothless.web after exact active-run validation",
    )
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    args = parser.parse_args()
    if not 60 <= args.timeout_seconds <= MAX_TIMEOUT_SECONDS:
        parser.error(f"--timeout-seconds must be between 60 and {MAX_TIMEOUT_SECONDS}")
    try:
        return asyncio.run(run_acceptance(args.timeout_seconds))
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(json.dumps({"event": "aborted", "reason": _safe_error(exc)}), flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
