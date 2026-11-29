"""Short, tool-free titles generated from only the first user message."""

from __future__ import annotations

import asyncio
import base64
import json
import shlex
from dataclasses import dataclass
from typing import Callable, ContextManager, cast

from nanobot.personal_agent.web_console_config import TITLE_MODEL
from nanobot.worker.interface import (
    ExecuteRequest,
    ExecutionStatus,
    WorkerInterface,
    WorkerOperationError,
)

_MAX_INPUT_CHARS = 600
_MAX_TITLE_CHARS = 80


@dataclass(frozen=True, slots=True)
class GeneratedTitle:
    title: str | None
    input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None = None
    opencode_step_count: int | None = None
    provider_response_count: int | None = None
    finish_reason: str | None = None
    usage_status: str = "not_captured"
    latency_ms: int | None = None
    status: str = "not_captured"


def _clean_title(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    title = " ".join(value.replace("\x00", " ").split()).strip(" \t\r\n\"'`*_#-:.")
    title = title[:_MAX_TITLE_CHARS].rstrip()
    words = title.split()
    if not 3 <= len(words) <= 6 or not title:
        return None
    return title


async def generate_conversation_title(
    first_message: str,
    model: str,
    worker_provider: Callable[[], ContextManager[WorkerInterface]],
    *,
    execution_id: str,
) -> GeneratedTitle | None:
    """Use the guest's pinned OpenCode title-only profile for one bounded inference."""
    if model != TITLE_MODEL or len(first_message) > _MAX_INPUT_CHARS:
        return None
    request = json.dumps(
        {"mode": "conversation_title", "model": model, "first_message": first_message},
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.b64encode(request).decode("ascii")
    command = "sudo -n -- /usr/local/libexec/toothless/opencode-task-runner " + shlex.quote(encoded)
    started = asyncio.get_running_loop().time()
    with worker_provider() as worker:
        snapshot = await worker.execute(ExecuteRequest(
            command=command, working_directory="opencode-task-workspace", timeout_seconds=42,
            execution_id=execution_id,
        ))
        deadline = asyncio.get_running_loop().time() + 42
        while snapshot.status is ExecutionStatus.RUNNING and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.25)
            snapshot = await worker.poll(execution_id)
        if snapshot.status is ExecutionStatus.RUNNING:
            try:
                await worker.terminate(execution_id)
            except WorkerOperationError:
                pass
            return None
    if snapshot.status is not ExecutionStatus.SUCCEEDED or snapshot.stdout_truncated:
        return GeneratedTitle(None, None, None, latency_ms=round((asyncio.get_running_loop().time() - started) * 1000), status="execution_failed")
    try:
        value: object = json.loads(snapshot.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return GeneratedTitle(None, None, None, latency_ms=round((asyncio.get_running_loop().time() - started) * 1000), status="response_unavailable")
    if not isinstance(value, dict):
        return GeneratedTitle(None, None, None, latency_ms=round((asyncio.get_running_loop().time() - started) * 1000), status="response_unavailable")
    result = cast(dict[str, object], value)
    raw_title = result.get("title")
    def token(key: str) -> int | None:
        value = result.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    steps = token("opencode_step_count")
    responses = token("provider_response_count")
    finish_reason = result.get("finish_reason")
    valid_response = (
        result.get("status") == "succeeded" and result.get("model") == model
        and result.get("tools", []) == [] and isinstance(raw_title, str)
    )
    title = _clean_title(raw_title) if valid_response else None
    return GeneratedTitle(
        title, token("input_tokens"), token("output_tokens"), token("reasoning_tokens"), steps, responses,
        finish_reason if isinstance(finish_reason, str) else None,
        "observed" if result.get("usage_status") == "observed" else "not_captured",
        round((asyncio.get_running_loop().time() - started) * 1000),
        "succeeded" if title is not None else "failed",
    )


def fallback_conversation_title(first_message: str) -> str:
    normalized = " ".join(first_message.split())
    return normalized[:77].rstrip() + ("…" if len(normalized) > 77 else "")
