from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "ops" / "macos"))

from phase0919_restart_acceptance import (  # noqa: E402
    MARKER_PREFIX,
    artifact_is_expected,
    classify_run,
    expected_execution_id,
    task_prompt,
)


def _run(marker: str, *, state: str, execution_id: str | None = None) -> dict[str, object]:
    run_id = "9710a022-c034-575c-b60c-683eb01a7e5d"
    return {
        "id": run_id,
        "objective": task_prompt(marker),
        "permission_scope": "workspace-v1-once",
        "execution_id": execution_id,
        "state": state,
    }


def test_prompt_uses_unique_marker_and_one_bounded_task_contract() -> None:
    marker = MARKER_PREFIX + "0123456789abcdef"
    prompt = task_prompt(marker)

    assert prompt.startswith(marker + ":")
    assert "wait 45 seconds" in prompt
    assert "Do not access external services" in prompt
    assert "`" not in prompt
    assert "\\" not in prompt
    assert "containing exactly the plain text restart independence smoke test." in prompt
    assert expected_execution_id("9710a022-c034-575c-b60c-683eb01a7e5d") == (
        "opencode-9710a022c034575cb60c683eb01a7e5d"
    )


@pytest.mark.parametrize("state", ["awaiting_approval", "queued", "dispatching", "cancelling"])
def test_dispatch_transitions_are_observed_not_treated_as_failure(state: str) -> None:
    marker = MARKER_PREFIX + "0123456789abcdef"

    assert classify_run(_run(marker, state=state), marker) == "wait"


def test_restart_requires_running_run_with_deterministic_execution_identity() -> None:
    marker = MARKER_PREFIX + "0123456789abcdef"
    expected = expected_execution_id("9710a022-c034-575c-b60c-683eb01a7e5d")

    assert classify_run(_run(marker, state="running", execution_id=expected), marker) == "active"
    assert classify_run(_run(marker, state="completed", execution_id=expected), marker) == "terminal"
    with pytest.raises(ValueError, match="execution identity"):
        classify_run(_run(marker, state="running", execution_id="opencode-wrong"), marker)


def test_marker_run_must_match_exact_printed_objective_and_one_shot_scope() -> None:
    marker = MARKER_PREFIX + "0123456789abcdef"
    wrong_objective = _run(marker, state="running", execution_id="opencode-9710a022c034575cb60c683eb01a7e5d")
    wrong_objective["objective"] = f"{marker}: a different task"
    with pytest.raises(ValueError, match="printed prompt"):
        classify_run(wrong_objective, marker)

    wrong_scope = _run(marker, state="running", execution_id="opencode-9710a022c034575cb60c683eb01a7e5d")
    wrong_scope["permission_scope"] = "workspace-v1"
    with pytest.raises(ValueError, match="one-shot"):
        classify_run(wrong_scope, marker)


def test_artifact_acceptance_requires_exact_expected_content() -> None:
    assert artifact_is_expected(b"restart independence smoke test\n")
    assert artifact_is_expected(b"restart independence smoke test")
    assert not artifact_is_expected(b"different content\n")
