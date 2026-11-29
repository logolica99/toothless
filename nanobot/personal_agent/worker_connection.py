"""Protected pinned-key SSH connection used by channel-independent services."""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

from nanobot.personal_agent.worker_readiness import (
    TART_HOME,
    TART_PATH,
    WORKER_NAME,
    worker_readiness,
)
from nanobot.worker.execution_store import SqliteExecutionStore
from nanobot.worker.interface import WorkerInterface, WorkerUnavailableError
from nanobot.worker.ssh_backend import SSHWorkerConfig, create_persistent_worker


def worker_state() -> str:
    """Query the existing VM through Tart without starting or modifying it."""
    result = _run_tart(["tart", "get", WORKER_NAME], timeout=8)
    if result is None or result.returncode != 0:
        return "unavailable"
    lines = result.stdout.splitlines()
    state = lines[1].split()[-1].lower() if len(lines) > 1 else "unknown"
    return state if state in {"running", "stopped"} else "unknown"


@contextlib.contextmanager
def remote_worker(
    execution_db: Path | None = None,
    *,
    accepted_callback: Callable[[str], None] | None = None,
    state_provider: Callable[[], str] = worker_state,
    readiness_provider: Callable[[], dict[str, object]] = worker_readiness,
) -> Iterator[WorkerInterface]:
    """Connect only to a running, protected guest with its current pinned host key."""
    if state_provider() != "running":
        raise WorkerUnavailableError("Ubuntu worker is not running")
    readiness = readiness_provider()
    if readiness.get("softnet_policy") != "verified" or readiness.get("dns_relay") != "ready":
        raise WorkerUnavailableError("Protected Softnet/DNS launcher is not verified; start only with ops/worker/start.sh")
    address_result = _run_tart(["tart", "ip", WORKER_NAME], timeout=8)
    if address_result is None or address_result.returncode != 0:
        raise WorkerUnavailableError("Could not obtain the running worker's trusted SSH identity")
    try:
        address = str(ipaddress.IPv4Address(address_result.stdout.strip()))
    except ipaddress.AddressValueError as exc:
        raise WorkerUnavailableError("Could not obtain the running worker's trusted SSH identity") from exc
    host_key_result = _run_tart(
        ["tart", "exec", WORKER_NAME, "sudo", "-n", "cat", "/etc/ssh/ssh_host_ed25519_key.pub"], timeout=8,
    )
    if host_key_result is None or host_key_result.returncode != 0:
        raise WorkerUnavailableError("Could not obtain the running worker's trusted SSH identity")
    key_parts = host_key_result.stdout.strip().split()
    if len(key_parts) < 2 or key_parts[0] != "ssh-ed25519":
        raise WorkerUnavailableError("Could not obtain the running worker's trusted SSH identity")
    try:
        base64.b64decode(key_parts[1], validate=True)
    except ValueError as exc:
        raise WorkerUnavailableError("Could not obtain the running worker's trusted SSH identity") from exc

    fd, name = tempfile.mkstemp(prefix="toothless-worker-known-hosts-")
    known_hosts = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(f"{address} {key_parts[0]} {key_parts[1]}\n")
        yield create_persistent_worker(
            SSHWorkerConfig(
                host=address, username="admin", identity_file=Path.home() / ".ssh/id_ed25519",
                known_hosts_file=known_hosts,
            ),
            execution_store=SqliteExecutionStore(execution_db) if execution_db else SqliteExecutionStore.default(),
            accepted_callback=accepted_callback,
        )
    except (OSError, ValueError) as exc:
        raise WorkerUnavailableError("Pinned-key SSH worker configuration is unavailable") from exc
    finally:
        known_hosts.unlink(missing_ok=True)


def _run_tart(args: list[str], *, timeout: float) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            args, check=False, capture_output=True, text=True, timeout=timeout,
            env={"TART_HOME": TART_HOME, "PATH": TART_PATH, "HOME": str(Path.home()), "LANG": "C.UTF-8"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
