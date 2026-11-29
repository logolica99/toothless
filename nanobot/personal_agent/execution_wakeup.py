"""Best-effort host-local scheduler wakeups; durable queues remain authoritative."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import uuid


def dispatcher_socket_path() -> Path:
    configured = os.environ.get("TOOTHLESS_DISPATCHER_SOCKET")
    return Path(configured).expanduser() if configured else Path.home() / ".local/share/toothless/worker/dispatcher.sock"


async def wake_dispatcher(
    *, socket_path: Path | None = None, timeout: float = 0.35, run_id: str | None = None,
) -> bool:
    """Notify the controller after durable admission; lost signals fall back to polling."""
    target = socket_path or dispatcher_socket_path()
    request = {"action": "wake"}
    if run_id is not None:
        try:
            normalized_run_id = str(uuid.UUID(run_id))
        except (TypeError, ValueError, AttributeError):
            return False
        request["run_id"] = normalized_run_id
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(target)), timeout)
        try:
            writer.write((json.dumps(request, separators=(",", ":")) + "\n").encode())
            await asyncio.wait_for(writer.drain(), timeout)
            response = await asyncio.wait_for(reader.readline(), timeout)
            return response == b'{"accepted":true}\n'
        finally:
            writer.close()
            await writer.wait_closed()
    except (OSError, asyncio.TimeoutError):
        return False
