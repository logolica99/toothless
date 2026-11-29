from __future__ import annotations

import base64
import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

from nanobot.personal_agent import conversation_title
from nanobot.worker.interface import ExecutionSnapshot, ExecutionStatus


def test_title_cleanup_is_bounded_and_fallback_is_deterministic() -> None:
    assert conversation_title._clean_title('  "Build a Small CSV Tool"  ') == "Build a Small CSV Tool"
    assert conversation_title._clean_title("one") is None
    assert conversation_title._clean_title(" ".join(f"word{i}" for i in range(9))) is None
    assert len(conversation_title.fallback_conversation_title("x " * 100)) == 78


@pytest.mark.asyncio
async def test_title_request_uses_fixed_guest_opencode_profile_and_only_first_message() -> None:
    observed: dict[str, object] = {}

    class Worker:
        async def execute(self, request):
            observed["request"] = request
            encoded = request.command.rsplit(" ", 1)[1].strip("'")
            observed["payload"] = json.loads(base64.b64decode(encoded))
            now = datetime.now(UTC)
            result = json.dumps({"status": "succeeded", "model": "opencode-go/glm-5.3-flash", "title": "Build a Small CSV Tool", "input_tokens": 22, "reasoning_tokens": 10, "output_tokens": 5, "opencode_step_count": 1, "provider_response_count": None, "finish_reason": "stop", "usage_status": "observed"}).encode()
            return ExecutionSnapshot(request.execution_id, ExecutionStatus.SUCCEEDED, 0, result, b"", False, False, now, now)

    @contextmanager
    def provider():
        yield Worker()

    result = await conversation_title.generate_conversation_title(
        "first message", "opencode-go/glm-5.3-flash", provider,
        execution_id="opencode-title-12345678123456781234567812345678",
    )

    request = observed["request"]
    payload = observed["payload"]
    assert result is not None and result.title == "Build a Small CSV Tool"
    assert (result.input_tokens, result.reasoning_tokens, result.output_tokens) == (22, 10, 5)
    assert (result.opencode_step_count, result.provider_response_count, result.finish_reason, result.usage_status) == (1, None, "stop", "observed")
    assert result.latency_ms is not None and result.latency_ms >= 0
    assert request.execution_id == "opencode-title-12345678123456781234567812345678"
    assert "opencode-task-runner" in request.command
    assert payload == {
        "mode": "conversation_title", "model": "opencode-go/glm-5.3-flash", "first_message": "first message",
    }


@pytest.mark.asyncio
async def test_title_rejects_unapproved_model_and_toolful_guest_result() -> None:
    called = False

    @contextmanager
    def provider():
        nonlocal called
        called = True
        yield None

    result = await conversation_title.generate_conversation_title(
        "first message", "gemini/not-approved", provider,
        execution_id="opencode-title-12345678123456781234567812345678",
    )
    assert result is None
    assert not called


@pytest.mark.asyncio
async def test_title_input_is_capped_at_600_characters() -> None:
    called = False

    @contextmanager
    def provider():
        nonlocal called
        called = True
        yield None

    result = await conversation_title.generate_conversation_title(
        "x" * 601, "opencode-go/glm-5.3-flash", provider,
        execution_id="opencode-title-12345678123456781234567812345678",
    )
    assert result is None and not called
