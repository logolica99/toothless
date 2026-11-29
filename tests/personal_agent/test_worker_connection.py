from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from nanobot.personal_agent import worker_connection
from nanobot.worker.interface import WorkerUnavailableError


def test_worker_connection_refuses_unprotected_state_before_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    readiness_calls: list[bool] = []
    monkeypatch.setattr(worker_connection, "_run_tart", lambda *_args, **_kwargs: pytest.fail("Tart SSH lookup must not run"))

    def readiness() -> dict[str, object]:
        readiness_calls.append(True)
        return {"softnet_policy": "verified", "dns_relay": "ready"}

    with pytest.raises(WorkerUnavailableError, match="not running"):
        with worker_connection.remote_worker(state_provider=lambda: "stopped", readiness_provider=readiness):
            pass
    assert readiness_calls == []


def test_worker_connection_refuses_missing_protected_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_connection, "_run_tart", lambda *_args, **_kwargs: pytest.fail("SSH lookup must not run"))

    with pytest.raises(WorkerUnavailableError, match="Softnet/DNS"):
        with worker_connection.remote_worker(
            state_provider=lambda: "running",
            readiness_provider=lambda: {"softnet_policy": "verified", "dns_relay": "unavailable"},
        ):
            pass


def test_worker_connection_uses_temporary_pinned_host_key_and_existing_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = "AAAAC3NzaC1lZDI1NTE5AAAAIGZha2U="
    results = [
        subprocess.CompletedProcess([], 0, "192.0.2.18\n", ""),
        subprocess.CompletedProcess([], 0, f"ssh-ed25519 {identity} worker\n", ""),
    ]
    observed: dict[str, object] = {}
    monkeypatch.setattr(worker_connection, "_run_tart", lambda *_args, **_kwargs: results.pop(0))
    monkeypatch.setattr(
        worker_connection, "create_persistent_worker",
        lambda config, execution_store, accepted_callback=None: (
            observed.update({
                "host": config.host,
                "known_hosts": config.known_hosts_file.read_text(encoding="utf-8"),
                "ledger": execution_store.path,
                "accepted_callback": accepted_callback,
            }) or object()
        ),
    )

    with worker_connection.remote_worker(
        tmp_path / "executions.sqlite3", state_provider=lambda: "running",
        readiness_provider=lambda: {"softnet_policy": "verified", "dns_relay": "ready"},
    ) as worker:
        assert worker is not None
        assert observed["known_hosts"] == f"192.0.2.18 ssh-ed25519 {identity}\n"

    assert observed["host"] == "192.0.2.18"
    assert observed["ledger"] == tmp_path / "executions.sqlite3"
