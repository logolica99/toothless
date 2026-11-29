from __future__ import annotations

from pathlib import Path

import pytest

from nanobot.personal_agent import guest_telemetry
from nanobot.worker.interface import GuestTelemetry


@pytest.mark.asyncio
async def test_guest_telemetry_is_skipped_until_protected_readiness_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_config() -> object:
        raise AssertionError("SSH identity must not be queried for an unready worker")

    monkeypatch.setattr(guest_telemetry, "_pinned_worker_config", unexpected_config)

    assert await guest_telemetry.read_guest_telemetry({"worker_ready": False}) is None


@pytest.mark.asyncio
async def test_guest_telemetry_uses_worker_interface_and_cleans_ephemeral_host_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("test pin", encoding="utf-8")
    sample = GuestTelemetry(
        allocated_vcpus=4, cpu_utilization_percent=13.5, load_average=(0.1, 0.2, 0.3),
        memory_total_bytes=1000, memory_available_bytes=400, memory_used_bytes=600,
        swap_total_bytes=200, swap_used_bytes=20, disk_total_bytes=5000, disk_used_bytes=3000,
        disk_free_bytes=2000, uptime_seconds=123.0, process_count=32, network_rx_bytes=44, network_tx_bytes=55,
    )

    class FakeWorker:
        async def guest_telemetry(self) -> GuestTelemetry:
            return sample

    monkeypatch.setattr(guest_telemetry, "_pinned_worker_config", lambda: (object(), known_hosts))
    monkeypatch.setattr(guest_telemetry, "SSHWorkerBackend", lambda _config: object())
    monkeypatch.setattr(guest_telemetry, "WorkerInterface", lambda _backend: FakeWorker())

    result = await guest_telemetry.read_guest_telemetry({"worker_ready": True})

    assert result == {
        "allocated_vcpus": 4, "cpu_utilization_percent": 13.5, "load_average": [0.1, 0.2, 0.3],
        "memory_total_bytes": 1000, "memory_available_bytes": 400, "memory_used_bytes": 600,
        "swap_total_bytes": 200, "swap_used_bytes": 20, "disk_total_bytes": 5000,
        "disk_used_bytes": 3000, "disk_free_bytes": 2000, "uptime_seconds": 123.0,
        "process_count": 32, "network_rx_bytes": 44, "network_tx_bytes": 55,
    }
    assert not known_hosts.exists()


@pytest.mark.asyncio
async def test_guest_telemetry_cleans_pin_after_backend_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("test pin", encoding="utf-8")

    class FailedWorker:
        async def guest_telemetry(self) -> GuestTelemetry:
            raise TimeoutError("bounded telemetry request timed out")

    monkeypatch.setattr(guest_telemetry, "_pinned_worker_config", lambda: (object(), known_hosts))
    monkeypatch.setattr(guest_telemetry, "SSHWorkerBackend", lambda _config: object())
    monkeypatch.setattr(guest_telemetry, "WorkerInterface", lambda _backend: FailedWorker())

    with pytest.raises(TimeoutError):
        await guest_telemetry.read_guest_telemetry({"worker_ready": True})
    assert not known_hosts.exists()
