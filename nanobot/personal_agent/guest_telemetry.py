"""Fixed read-only guest telemetry over the pinned-key worker interface."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from nanobot.personal_agent.worker_readiness import TART_HOME, TART_PATH
from nanobot.worker.interface import WorkerInterface
from nanobot.worker.ssh_backend import SSHWorkerBackend, SSHWorkerConfig

WORKER_NAME = "toothless-worker"
_SSH_IDENTITY = Path.home() / ".ssh" / "id_ed25519"


async def read_guest_telemetry(readiness: dict[str, Any]) -> dict[str, int | float | list[float]] | None:
    """Return one bounded metric sample only when protected readiness is verified."""
    if readiness.get("worker_ready") is not True:
        return None
    config, known_hosts = await asyncio.to_thread(_pinned_worker_config)
    try:
        worker = WorkerInterface(SSHWorkerBackend(config))
        sample = await asyncio.wait_for(worker.guest_telemetry(), timeout=18)
        return {
            "allocated_vcpus": sample.allocated_vcpus,
            "cpu_utilization_percent": sample.cpu_utilization_percent,
            "load_average": list(sample.load_average),
            "memory_total_bytes": sample.memory_total_bytes,
            "memory_available_bytes": sample.memory_available_bytes,
            "memory_used_bytes": sample.memory_used_bytes,
            "swap_total_bytes": sample.swap_total_bytes,
            "swap_used_bytes": sample.swap_used_bytes,
            "disk_total_bytes": sample.disk_total_bytes,
            "disk_used_bytes": sample.disk_used_bytes,
            "disk_free_bytes": sample.disk_free_bytes,
            "uptime_seconds": sample.uptime_seconds,
            "process_count": sample.process_count,
            "network_rx_bytes": sample.network_rx_bytes,
            "network_tx_bytes": sample.network_tx_bytes,
        }
    finally:
        known_hosts.unlink(missing_ok=True)


def _pinned_worker_config() -> tuple[SSHWorkerConfig, Path]:
    env = {"TART_HOME": TART_HOME, "PATH": TART_PATH, "HOME": str(Path.home()), "LANG": "C.UTF-8"}
    try:
        address_result = subprocess.run(
            ["tart", "ip", WORKER_NAME], check=True, capture_output=True, text=True, timeout=8, env=env,
        )
        address = str(ipaddress.IPv4Address(address_result.stdout.strip()))
        key_result = subprocess.run(
            ["tart", "exec", WORKER_NAME, "sudo", "-n", "cat", "/etc/ssh/ssh_host_ed25519_key.pub"],
            check=True, capture_output=True, text=True, timeout=8, env=env,
        )
        key_parts = key_result.stdout.strip().split()
        if len(key_parts) < 2 or key_parts[0] != "ssh-ed25519":
            raise ValueError("Tart returned an unexpected guest SSH host key")
        base64.b64decode(key_parts[1], validate=True)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError("Could not obtain the running worker's trusted SSH identity") from exc

    descriptor, filename = tempfile.mkstemp(prefix="toothless-telemetry-known-hosts-")
    known_hosts = Path(filename)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(f"{address} {key_parts[0]} {key_parts[1]}\n")
        os.chmod(known_hosts, 0o600)
        return SSHWorkerConfig(
            host=address,
            username="admin",
            identity_file=_SSH_IDENTITY,
            known_hosts_file=known_hosts,
        ), known_hosts
    except (OSError, ValueError):
        known_hosts.unlink(missing_ok=True)
        raise
