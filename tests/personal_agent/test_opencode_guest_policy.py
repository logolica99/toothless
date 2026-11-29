from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ops.worker import opencode_task_runner
from ops.worker.opencode_task_runner import (
    _conversation_activity_status,
    _emit_conversation_event,
    _event_diagnostics,
    _events,
    _observe_conversation_activity,
    _partial_assistant_output,
    _partial_event_metadata,
    _task_timeout,
    _tool_policy_is_safe,
    _valid_conversation_execution,
)


def _runner_env(config_path: Path) -> dict[str, str]:
    return {
        "HOME": opencode_task_runner.AGENT_HOME,
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "XDG_CONFIG_HOME": opencode_task_runner.CONFIG_HOME,
        "XDG_DATA_HOME": f"{opencode_task_runner.AGENT_HOME}/.local/share",
        "XDG_STATE_HOME": f"{opencode_task_runner.AGENT_HOME}/.local/state",
        "XDG_CACHE_HOME": f"{opencode_task_runner.AGENT_HOME}/.cache",
        "OPENCODE_CONFIG": str(config_path),
    }


def test_guest_config_allows_only_bounded_tools_and_denies_elevation() -> None:
    config = json.loads(Path("ops/opencode/phase05/opencode.json").read_text(encoding="utf-8"))
    permissions = config["permissions"]
    agent = config["agents"]["toothless-worker"]

    assert _tool_policy_is_safe(permissions)
    assert _tool_policy_is_safe(agent["permissions"])
    assert agent["steps"] == 12
    assert config["model"] == "opencode-go/glm-5.3"
    assert config["plugin"] == []
    assert config["mcp"] == {}
    assert hashlib.sha256(Path("ops/opencode/phase05/opencode.json").read_bytes()).hexdigest() == opencode_task_runner.CONFIG_SHA256


def test_vm_autonomous_agent_has_long_deadline_and_separate_large_step_budget() -> None:
    config = json.loads(Path("ops/opencode/phase05/opencode.json").read_text(encoding="utf-8"))
    assert config["agents"]["toothless-worker"]["steps"] == 12
    assert config["agents"]["toothless-vm-autonomous"]["steps"] == 1000
    assert config["providers"]["opencode-go"]["settings"] == {
        "timeout": 7_200_000, "headerTimeout": 7_200_000, "chunkTimeout": 7_200_000,
    }
    request = {
        "conversation_id": "0a0d526d-40a2-42e1-ae7e-6f7a553b0685",
        "run_id": "2c2d8bc0-1b7b-4267-8f91-09d826da8c9a",
        "workspace_reference": "opencode-task-workspace", "profile": "vm-autonomous",
        "timeout_seconds": 7200, "max_steps": 1000, "idle_timeout_seconds": 300,
        "stall_grace_seconds": 90, "poll_seconds": 7,
        "cancellation_id": "68ff0ee6-a8cb-5bd1-91ec-282119ff5419", "session_id": None,
    }
    assert _valid_conversation_execution(request)
    assert _task_timeout({"conversation_execution": request, "timeout_seconds": 7200}, browser=False) == 7200
    assert _event_diagnostics(b'{"type":"step_start"}\n', step_limit=1000)["step_limit"] == 1000


def test_activity_monitor_keeps_silent_tool_alive_and_ignores_heartbeat_as_progress() -> None:
    opencode_task_runner._conversation_activity = {
        "started_at": 10.0, "last_process_heartbeat": 400.0, "last_meaningful_activity": 10.0,
        "last_tool_activity": 20.0, "active_tool": "shell", "active_tool_started_at": 20.0,
        "last_subprocess_progress": 25.0, "retry_until": None, "retry_attempt": None,
        "session_id": "ses_test", "session_status": "busy", "idle_observed_at": None,
        "phase": "executing_tool",
    }
    payload, stalled = _conversation_activity_status(400.0, idle_timeout_seconds=300, stall_grace_seconds=90)
    assert payload["status"] == "waiting_for_subprocess"
    assert payload["process_heartbeat_age_seconds"] == 0
    assert payload["last_activity_age_seconds"] == 390
    assert payload["active_tool_age_seconds"] == 380
    assert payload["last_subprocess_progress_age_seconds"] == 375
    assert stalled is False


def test_activity_monitor_only_terminates_explicitly_idle_session_after_grace() -> None:
    opencode_task_runner._conversation_activity = {
        "started_at": 10.0, "last_process_heartbeat": 400.0, "last_meaningful_activity": 10.0,
        "active_tool": None, "retry_until": None, "session_id": "ses_test", "session_status": "idle",
        "idle_observed_at": 310.0, "phase": "thinking",
    }
    before_grace, before_stall = _conversation_activity_status(
        399.0, idle_timeout_seconds=300, stall_grace_seconds=90,
    )
    after_grace, stalled = _conversation_activity_status(
        400.0, idle_timeout_seconds=300, stall_grace_seconds=90,
    )
    assert before_grace["status"] == "potentially_stalled" and before_stall is False
    assert after_grace["status"] == "potentially_stalled" and stalled is True


def test_native_reasoning_and_retry_events_update_state_without_persisting_reasoning() -> None:
    opencode_task_runner._conversation_activity = {
        "started_at": 10.0, "last_process_heartbeat": 10.0, "last_meaningful_activity": 10.0,
        "active_tool": None, "session_status": None, "phase": "starting",
    }
    _observe_conversation_activity({"type": "reasoning", "text": "private reasoning"}, now=20.0)
    state = opencode_task_runner._conversation_activity
    assert state["phase"] == "generating" and state["last_meaningful_activity"] == 20.0
    assert "text" not in state and "private reasoning" not in repr(state)
    _observe_conversation_activity({"type": "retry", "attempt": 2, "next": time.time() + 5}, now=21.0)
    assert state["phase"] == "retrying" and state["retry_attempt"] == 2
    retry_status, stalled = _conversation_activity_status(22.0, idle_timeout_seconds=60, stall_grace_seconds=30)
    assert retry_status["status"] == "retrying" and stalled is False


def test_native_activity_event_is_emitted_without_persisting_private_reasoning(capsys: pytest.CaptureFixture[str]) -> None:
    opencode_task_runner._conversation_stream_enabled = True
    opencode_task_runner._conversation_stream_events = 0
    opencode_task_runner._conversation_stream_bytes = 0
    opencode_task_runner._conversation_activity_events = 0
    opencode_task_runner._conversation_activity = {
        "started_at": 10.0, "last_process_heartbeat": 10.0, "last_meaningful_activity": 10.0,
        "active_tool": None, "session_status": None, "phase": "starting",
    }

    _emit_conversation_event(b'{"type":"reasoning","text":"private reasoning"}')

    output = capsys.readouterr().out
    assert '"type":"activity"' in output and '"status":"thinking"' in output
    assert "private reasoning" not in output
    assert opencode_task_runner._conversation_activity_events == 1


def test_guest_stall_recovery_extracts_bounded_partial_native_text() -> None:
    raw = (
        b'{"type":"step_start"}\n'
        b'{"type":"text","part":{"text":"Partial answer."}}\n'
        b'{malformed}\n'
    )
    assert _partial_assistant_output(raw) == "Partial answer."


def test_browser_source_manifest_requires_private_helper_directory_and_bounds_metadata(tmp_path: Path) -> None:
    directory = tmp_path / "toothless-browser-test"
    directory.mkdir(mode=0o700)
    directory.chmod(0o700)
    source = directory / "sources.json"
    source.write_text(json.dumps({"version": 1, "sources": [
        {"title": "AI", "url": "https://blogs.example.com/tags/ai", "label": "AI",
         "http_status": 200, "verification_status": "observed"},
        {"title": "Guess", "url": "https://blogs.example.com/tags/guess", "label": "Guess",
         "http_status": None, "verification_status": "inferred"},
        {"title": "Private", "url": "http://127.0.0.1/", "label": "Private",
         "http_status": 200, "verification_status": "observed"},
    ]}), encoding="utf-8")
    source.chmod(0o600)

    result = opencode_task_runner._read_browser_source_manifest(directory, owner_uid=directory.stat().st_uid)

    assert result == [{
        "title": "AI", "url": "https://blogs.example.com/tags/ai", "label": "AI", "http_status": 200,
        "verification_status": "observed",
    }]
    source.chmod(0o640)
    assert opencode_task_runner._read_browser_source_manifest(directory, owner_uid=directory.stat().st_uid) == []


def test_browser_profiles_keep_loopback_allowance_separate_from_helper_filter() -> None:
    browser = json.loads(Path("ops/opencode/phase05/browser.json").read_text(encoding="utf-8"))
    strict = json.loads(Path("ops/opencode/phase05/browser-network-policy.json").read_text(encoding="utf-8"))
    control = json.loads(Path("ops/opencode/phase05/browser-control-network-policy.json").read_text(encoding="utf-8"))
    command = browser["mcp"]["servers"]["toothless_browser"]["command"]
    timeout = browser["mcp"]["servers"]["toothless_browser"]["timeout"]

    assert command[1].endswith("browser_mcp_bridge.py")
    assert timeout == {"startup": 20_000, "catalog": 20_000, "execution": 20_000}
    assert control["allow"] == ["127.0.0.1/32", *strict["allow"]]
    assert control["deny"] == strict["deny"]
    assert "127.0.0.0/8" in strict["deny"]
    assert hashlib.sha256(Path("ops/opencode/phase05/browser.json").read_bytes()).hexdigest() == opencode_task_runner.CONFIG_BROWSER_SHA256
    assert hashlib.sha256(Path("ops/opencode/phase05/browser-control-network-policy.json").read_bytes()).hexdigest() == opencode_task_runner.BROWSER_CONTROL_POLICY_SHA256


def test_guest_config_rejects_unapproved_tool_permission() -> None:
    config = json.loads(Path("ops/opencode/phase05/opencode.json").read_text(encoding="utf-8"))
    unsafe = [*config["permissions"], {"action": "webfetch", "resource": "*", "effect": "allow"}]

    assert not _tool_policy_is_safe(unsafe)


def test_conversation_title_profile_is_separate_and_denies_every_tool() -> None:
    path = Path("ops/opencode/phase05/title.json")
    config = json.loads(path.read_text(encoding="utf-8"))
    deny_all = [{"action": "*", "resource": "*", "effect": "deny"}]
    assert config["model"] == "opencode-go/glm-5.3-flash"
    assert config["permissions"] == deny_all
    assert config["agents"]["toothless-title"]["permissions"] == deny_all
    assert config["agents"]["toothless-title"]["steps"] == 1
    assert config["plugin"] == [] and config["mcp"] == {}
    variant = config["providers"]["opencode-go"]["models"]["glm-5.3-flash"]["variants"][0]
    assert variant["settings"] == {"reasoningEffort": "low"}
    assert variant["id"] == "toothless-title-256"
    assert variant["body"] == {"max_completion_tokens": 256}
    assert config["providers"]["opencode-go"]["models"]["glm-5.3-flash"]["compatibility"] == {
        "maxTokensField": "max_completion_tokens",
    }
    assert hashlib.sha256(path.read_bytes()).hexdigest() == opencode_task_runner.TITLE_CONFIG_SHA256


def test_autonomous_profile_is_separate_and_only_allows_reviewed_broker_tools() -> None:
    path = Path("ops/opencode/phase05/autonomous.json")
    config = json.loads(path.read_text(encoding="utf-8"))
    deny_all = {"action": "*", "resource": "*", "effect": "deny"}
    tool_names = (
        "toothless_autonomous_tools_list_files", "toothless_autonomous_tools_read_file",
        "toothless_autonomous_tools_write_file", "toothless_autonomous_tools_edit_file",
        "toothless_autonomous_tools_run_command",
    )
    broker_permissions = [deny_all, {"action": "provider.use", "resource": "opencode-go", "effect": "allow"},
                          {"action": "mcp.use", "resource": "toothless_autonomous_tools", "effect": "allow"},
                          *({"action": name, "resource": "*", "effect": "allow"} for name in tool_names)]
    agent_permissions = [deny_all, *({"action": name, "resource": "*", "effect": "allow"} for name in tool_names)]
    assert config["permissions"] == broker_permissions
    assert config["agents"]["toothless-autonomous"]["permissions"] == agent_permissions
    assert config["agents"]["toothless-autonomous"]["steps"] == 12
    assert config["plugin"] == []
    assert config["policies"] == [
        {"action": "provider.use", "resource": "*", "effect": "deny"},
        {"action": "provider.use", "resource": "opencode-go", "effect": "allow"},
        {"action": "mcp.use", "resource": "*", "effect": "deny"},
        {"action": "plugin.use", "resource": "*", "effect": "deny"},
        {"action": "skill.use", "resource": "*", "effect": "deny"},
        {"action": "mcp.use", "resource": "toothless_autonomous_tools", "effect": "allow"},
    ]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == opencode_task_runner.CONFIG_AUTONOMOUS_SHA256


def test_autonomous_profile_verifier_rejects_native_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = Path("ops/opencode/phase05/autonomous.json")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["agents"]["toothless-autonomous"]["permissions"].append(
        {"action": "shell", "resource": "*", "effect": "allow"},
    )
    monkeypatch.setattr(opencode_task_runner, "CONFIG_AUTONOMOUS", config_path)

    def probe(command, _timeout):
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        source = [{"path": str(config_path), "info": config}]
        return SimpleNamespace(returncode=0, stdout=json.dumps(source).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: args)
    monkeypatch.setattr(opencode_task_runner, "_run_probe", probe)
    assert not opencode_task_runner._verify_effective_config(_runner_env(config_path), autonomous=True)
    assert "autonomous_agent_tool_policy_mismatch" in ";".join(opencode_task_runner._config_diagnostics)
    assert opencode_task_runner._approved_title_model("opencode-go/glm-5.3-flash")
    assert opencode_task_runner._approved_title_model({"providerID": "opencode-go", "model": "glm-5.3-flash"})
    assert not opencode_task_runner._approved_title_model({"providerID": "opencode-go", "model": "glm-5.3"})


def test_effective_runtime_metadata_is_returned_only_after_config_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = Path("ops/opencode/phase05/opencode.json").resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    monkeypatch.setattr(opencode_task_runner, "CONFIG", config_path)

    def probe(command, _timeout):
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        source = [{"path": str(config_path), "info": config}]
        return SimpleNamespace(returncode=0, stdout=json.dumps(source).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: args)
    monkeypatch.setattr(opencode_task_runner, "_run_probe", probe)
    metadata: dict[str, object] = {}
    assert opencode_task_runner._verify_effective_config(_runner_env(config_path), metadata=metadata)
    assert metadata == {
        "opencode_version": "2.3.0", "effective_model": "opencode-go/glm-5.3",
        "active_profile": "workspace", "timeout_seconds": 120, "max_steps": 12,
    }
    altered = json.loads(json.dumps(config))
    altered["agents"]["toothless-worker"]["steps"] = 100

    def unsafe_probe(command, _timeout):
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"path": str(config_path), "info": altered}]).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_run_probe", unsafe_probe)
    assert not opencode_task_runner._verify_effective_config(_runner_env(config_path), metadata={})
    assert "agent_runtime_limits_mismatch" in opencode_task_runner._config_diagnostics


def test_autonomous_effective_config_accepts_cross_action_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = Path("ops/opencode/phase05/autonomous.json").resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    expected = config["policies"]
    config["policies"] = [*expected[:3], *expected[4:], expected[3]]
    model = {"providerID": "opencode-go", "model": "glm-5.3"}
    config["model"] = model
    config["agents"]["toothless-autonomous"]["model"] = model
    source = [
        {"path": f"{opencode_task_runner.CONFIG_HOME}/opencode", "info": None},
        {"path": str(config_path), "info": config},
        {"path": None, "info": {"providers": {"opencode-go": {"models": {}}}}},
    ]
    monkeypatch.setattr(opencode_task_runner, "CONFIG_AUTONOMOUS", config_path)

    def probe(command: list[str], _timeout: float) -> SimpleNamespace:
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=json.dumps(source).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: args)
    monkeypatch.setattr(opencode_task_runner, "_run_probe", probe)

    assert opencode_task_runner._verify_effective_config(_runner_env(config_path), autonomous=True), (
        opencode_task_runner._config_diagnostics
    )


def test_autonomous_effective_config_rejects_same_action_reordering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = Path("ops/opencode/phase05/autonomous.json").resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["policies"][0], config["policies"][1] = config["policies"][1], config["policies"][0]
    config["model"] = {"providerID": "opencode-go", "model": "glm-5.3"}
    config["agents"]["toothless-autonomous"]["model"] = config["model"]
    source = [{"path": str(config_path), "info": config}]
    monkeypatch.setattr(opencode_task_runner, "CONFIG_AUTONOMOUS", config_path)

    def probe(command: list[str], _timeout: float) -> SimpleNamespace:
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=json.dumps(source).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: args)
    monkeypatch.setattr(opencode_task_runner, "_run_probe", probe)

    assert not opencode_task_runner._verify_effective_config(_runner_env(config_path), autonomous=True)
    assert "provider_or_extension_policy_mismatch" in opencode_task_runner._config_diagnostics


@pytest.mark.parametrize(
    "unexpected_source",
    [
        "/home/toothless-agent/.config/opencode/opencode.json",
        "/home/toothless-agent/workspace/.opencode/opencode.json",
    ],
)
def test_autonomous_effective_config_rejects_user_or_workspace_inheritance(
    monkeypatch: pytest.MonkeyPatch, unexpected_source: str,
) -> None:
    config_path = Path("ops/opencode/phase05/autonomous.json").resolve()
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["model"] = {"providerID": "opencode-go", "model": "glm-5.3"}
    config["agents"]["toothless-autonomous"]["model"] = config["model"]
    source = [
        {"path": str(config_path), "info": config},
        {"path": unexpected_source, "info": {"plugin": ["unapproved-extension"]}},
    ]
    monkeypatch.setattr(opencode_task_runner, "CONFIG_AUTONOMOUS", config_path)

    def probe(command: list[str], _timeout: float) -> SimpleNamespace:
        if "--version" in command:
            return SimpleNamespace(returncode=0, stdout=b"OpenCode 2.3.0", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=json.dumps(source).encode(), stderr=b"")

    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: args)
    monkeypatch.setattr(opencode_task_runner, "_run_probe", probe)

    assert not opencode_task_runner._verify_effective_config(_runner_env(config_path), autonomous=True)
    assert "unexpected_config_sources" in opencode_task_runner._config_diagnostics


def test_effective_config_rejects_environment_overrides_before_open_code_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = Path("ops/opencode/phase05/autonomous.json").resolve()
    calls: list[list[str]] = []
    monkeypatch.setattr(opencode_task_runner, "_agent_command", lambda args, _env: calls.append(args) or args)

    assert not opencode_task_runner._verify_effective_config(
        {**_runner_env(config_path), "OPENCODE_CONFIG_CONTENT": '{"plugin":["unapproved"]}'},
        autonomous=True,
    )
    assert opencode_task_runner._config_diagnostics == ["opencode_environment_mismatch"]
    assert calls == []


@pytest.mark.parametrize("attestation_state", ["missing", "mismatched", "valid"])
def test_autonomous_readiness_requires_hash_bound_attestation(
    monkeypatch: pytest.MonkeyPatch, attestation_state: str,
) -> None:
    file_specs = [
        ("/etc/toothless/opencode-autonomous.json", "CONFIG_AUTONOMOUS_SHA256", 0o644),
        ("/usr/local/libexec/toothless/autonomous-tool-broker", "AUTONOMOUS_BROKER_SHA256", 0o755),
        ("/usr/local/libexec/toothless/autonomous-tool-worker", "AUTONOMOUS_WORKER_SHA256", 0o755),
        ("/usr/local/libexec/toothless/autonomous-tool-mcp", "AUTONOMOUS_MCP_SHA256", 0o755),
        ("/usr/local/libexec/toothless/verify-autonomous-profile", "AUTONOMOUS_VERIFIER_SHA256", 0o755),
        ("/etc/systemd/system/toothless-autonomous-tool-broker.service", "AUTONOMOUS_SERVICE_SHA256", 0o644),
        ("/etc/systemd/system/toothless-autonomous-tool-broker.socket", "AUTONOMOUS_SOCKET_SHA256", 0o644),
        ("/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf", "AUTONOMOUS_TMPFILES_SHA256", 0o644),
    ]
    file_data: dict[str, bytes] = {}
    fixture_modes: dict[str, int] = {}
    for path, hash_constant, mode in file_specs:
        data = f"verified fixture {path}".encode()
        file_data[path] = data
        fixture_modes[path] = mode
        monkeypatch.setattr(opencode_task_runner, hash_constant, hashlib.sha256(data).hexdigest())

    class FakePath:
        def __init__(self, value: str) -> None:
            self.value = value

        def lstat(self) -> SimpleNamespace:
            if self.value == "/run/toothless-autonomous-tool":
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o750, st_uid=0, st_gid=988)
            if self.value == "/etc/toothless/autonomous-security-verified.json" and attestation_state == "missing":
                raise FileNotFoundError(self.value)
            if self.value not in file_data and self.value != "/etc/toothless/autonomous-security-verified.json":
                raise FileNotFoundError(self.value)
            mode = fixture_modes.get(self.value, 0o644)
            data = file_data.get(self.value, b"{}")
            return SimpleNamespace(st_mode=stat.S_IFREG | mode, st_uid=0, st_size=len(data))

        def read_bytes(self) -> bytes:
            return file_data[self.value]

        def read_text(self, *, encoding: str) -> str:
            return json.dumps(attestation)

    attestation = {
        "status": "verified", "suite": "phase09.1.9-v1",
        "autonomous_config_sha256": opencode_task_runner.CONFIG_AUTONOMOUS_SHA256,
        "broker_sha256": opencode_task_runner.AUTONOMOUS_BROKER_SHA256,
        "worker_sha256": opencode_task_runner.AUTONOMOUS_WORKER_SHA256,
        "mcp_sha256": opencode_task_runner.AUTONOMOUS_MCP_SHA256,
        "verifier_sha256": opencode_task_runner.AUTONOMOUS_VERIFIER_SHA256,
        "service_sha256": opencode_task_runner.AUTONOMOUS_SERVICE_SHA256,
        "socket_sha256": opencode_task_runner.AUTONOMOUS_SOCKET_SHA256,
        "tmpfiles_sha256": opencode_task_runner.AUTONOMOUS_TMPFILES_SHA256,
    }
    if attestation_state == "mismatched":
        attestation["autonomous_config_sha256"] = "0" * 64

    monkeypatch.setattr(opencode_task_runner, "Path", FakePath)
    monkeypatch.setattr(opencode_task_runner, "CONFIG_AUTONOMOUS", FakePath("/etc/toothless/opencode-autonomous.json"))
    monkeypatch.setattr(opencode_task_runner.pwd, "getpwnam", lambda _name: SimpleNamespace(pw_gid=997, pw_dir="/nonexistent", pw_shell="/usr/sbin/nologin"))
    monkeypatch.setattr(opencode_task_runner.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=988 if name == "toothless-agent" else 997))
    monkeypatch.setattr(opencode_task_runner.os, "getgrouplist", lambda _name, _gid: [997])
    monkeypatch.setattr(opencode_task_runner, "_verify_effective_config", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(opencode_task_runner.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))

    assert opencode_task_runner._autonomous_readiness({"OPENCODE_CONFIG": "isolated"}) == (
        ("ready", "verified") if attestation_state == "valid" else
        ("ready", "unverified") if attestation_state == "mismatched" else
        ("unavailable", "unverified")
    )


def test_title_profile_failure_exposes_only_a_sanitized_category(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = tmp_path / "title.json"
    config_path.write_text('{"not":"the pinned profile"}', encoding="utf-8")
    monkeypatch.setattr(opencode_task_runner, "TITLE_CONFIG", config_path)

    assert not opencode_task_runner._title_config_ready({})
    assert opencode_task_runner._config_diagnostics == ["title_config_hash_mismatch"]


def test_title_effective_config_accepts_opencode_normalized_256_token_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile_path = Path("ops/opencode/phase05/title.json")
    monkeypatch.setattr(opencode_task_runner, "TITLE_CONFIG", profile_path)
    title_config = json.loads(profile_path.read_text(encoding="utf-8"))
    model = {"providerID": "opencode-go", "model": "glm-5.3-flash"}
    title_config["model"] = model
    title_config["agents"]["toothless-title"]["model"] = model
    title_config["providers"]["opencode-go"]["models"]["glm-5.3-flash"]["variants"] = [{
        "id": "toothless-title-256",
        "settings": {"reasoningEffort": "low"},
        "body": {"max_completion_tokens": 256},
    }]
    response = [{"path": str(opencode_task_runner.TITLE_CONFIG), "info": title_config}]
    monkeypatch.setattr(
        opencode_task_runner, "_run_probe",
        lambda _command, _timeout: SimpleNamespace(returncode=0, stdout=json.dumps(response).encode()),
    )

    assert opencode_task_runner._title_config_ready({}), opencode_task_runner._config_diagnostics
    assert opencode_task_runner._config_diagnostics == []


def test_title_request_rejects_tool_use_and_accepts_only_the_fixed_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(opencode_task_runner, "_has_active_opencode_go_credential", lambda: True)
    monkeypatch.setattr(opencode_task_runner, "_title_config_ready", lambda _env: True)
    observed: dict[str, object] = {}

    class Child:
        def __init__(self, command, **kwargs):
            observed["command"] = command
            kwargs["stdout"].write(
                b'{"type":"tool_use","part":{"tool":"shell"}}\n'
                b'{"type":"text","part":{"text":"Unsafe title"}}\n'
            )

        @staticmethod
        def poll():
            return 0

        @staticmethod
        def wait(**_kwargs):
            return 0

    monkeypatch.setattr(opencode_task_runner.subprocess, "Popen", Child)
    code = opencode_task_runner._run_title_request({
        "mode": "conversation_title", "model": "opencode-go/glm-5.3-flash", "first_message": "hello",
    })
    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    command = observed["command"]
    assert isinstance(command, list)
    assert command[command.index("--model") + 1] == opencode_task_runner.TITLE_MODEL_RUN
    assert command[-1] == "Create a 3–6 word chat title. Return only the title.\n\nhello"
    assert opencode_task_runner.TITLE_INPUT_CHAR_LIMIT == 600
    assert opencode_task_runner._run_title_request({
        "mode": "conversation_title", "model": "opencode-go/glm-5.3", "first_message": "hello",
    }) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "failed"


def test_title_runner_stops_after_first_output_limit_response(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(opencode_task_runner, "_has_active_opencode_go_credential", lambda: True)
    monkeypatch.setattr(opencode_task_runner, "_title_config_ready", lambda _env: True)
    monkeypatch.setattr(opencode_task_runner.os, "killpg", lambda *_args: None)

    class Child:
        pid = 123

        def __init__(self, _command, **kwargs):
            kwargs["stdout"].write(
                b'{"type":"step_finish","part":{"reason":"length","tokens":{"input":15,"output":0,"reasoning":256}}}\n'
                b'{"type":"step_finish","part":{"reason":"stop","tokens":{"input":15,"output":5,"reasoning":8}}}\n'
                b'{"type":"text","part":{"text":"A Garden Project"}}\n'
            )
            kwargs["stdout"].flush()

        @staticmethod
        def poll():
            return None

        @staticmethod
        def wait(**_kwargs):
            return -15

    monkeypatch.setattr(opencode_task_runner.subprocess, "Popen", Child)
    assert opencode_task_runner._run_title_request({
        "mode": "conversation_title", "model": "opencode-go/glm-5.3-flash", "first_message": "planning",
    }) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert result["finish_reason"] == "length"
    assert result["opencode_step_count"] == 1
    assert result["reasoning_tokens"] == 256
    assert result["provider_response_count"] is None
    assert "title" not in result


def test_opencode_events_distinguish_step_counts_from_uncaptured_provider_requests() -> None:
    parsed = opencode_task_runner._events(
        b'{"type":"step_finish","part":{"reason":"length","tokens":{"input":24,"output":0,"reasoning":256}}}\n'
        b'{"type":"step_finish","part":{"reason":"stop","tokens":{"input":24,"output":6,"reasoning":31}}}\n'
        b'{"type":"text","part":{"text":"Small garden planning"}}\n',
        0, "",
    )
    assert parsed["status"] == "succeeded"
    assert parsed["input_tokens"] == 48
    assert parsed["reasoning_tokens"] == 287
    assert parsed["output_tokens"] == 6
    assert parsed["opencode_step_count"] == 2
    assert parsed["provider_response_count"] is None
    assert parsed["finish_reason"] == "stop"
    assert "text" not in parsed["diagnostics"]


def test_file_task_gets_a_fixed_extended_deadline_only_when_host_marked() -> None:
    assert _task_timeout({"profile": "worker"}, browser=False) == 120
    assert _task_timeout(
        {"profile": "worker", "file_task": True, "timeout_seconds": 300}, browser=False
    ) == 300
    assert _task_timeout({"profile": "browser"}, browser=True) == 300
    with pytest.raises(ValueError, match="not authorized"):
        _task_timeout({"profile": "worker", "timeout_seconds": 300}, browser=False)
    with pytest.raises(ValueError, match="fixed"):
        _task_timeout(
            {"profile": "browser", "file_task": True, "timeout_seconds": 300}, browser=True
        )


def test_conversation_worker_metadata_is_typed_bounded_and_session_safe() -> None:
    import uuid

    run_id = str(uuid.uuid4())
    metadata = {
        "conversation_id": str(uuid.uuid4()), "run_id": run_id,
        "workspace_reference": "opencode-task-workspace", "profile": "workspace",
        "timeout_seconds": 45, "max_steps": 12, "cancellation_id": run_id,
        "idle_timeout_seconds": 300, "stall_grace_seconds": 90, "poll_seconds": 1,
        "session_id": "ses_safe_123",
    }
    assert _valid_conversation_execution(metadata)
    assert _task_timeout({"timeout_seconds": 45, "conversation_execution": metadata}, browser=False) == 45
    assert not _valid_conversation_execution({**metadata, "workspace_reference": "/etc"})
    assert not _valid_conversation_execution({**metadata, "session_id": "x;touch /tmp/pwned"})
    assert not _valid_conversation_execution({**metadata, "max_steps": 13})


def test_conversation_stream_emits_bounded_tool_metadata_without_arguments(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_enabled", True)
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_events", 0)
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_bytes", 0)
    opencode_task_runner._emit_conversation_event(json.dumps({
        "type": "tool_use", "part": {
            "tool": "shell", "state": {"status": "running"}, "input": {"command": "secret command"},
        },
    }).encode())
    emitted = json.loads(capsys.readouterr().out)["toothless_event"]
    assert {key: emitted[key] for key in ("type", "tool_name", "status")} == {
        "type": "tool", "tool_name": "shell", "status": "running",
    }
    assert isinstance(emitted["guest_emitted_at_ms"], int) and emitted["guest_emitted_at_ms"] > 0
    assert "input" not in emitted


def test_conversation_stream_emits_bounded_opencode_process_start(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_enabled", True)
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_events", 0)
    monkeypatch.setattr(opencode_task_runner, "_conversation_stream_bytes", 0)

    opencode_task_runner._emit_conversation_status("opencode_started")
    opencode_task_runner._emit_conversation_status("unexpected")

    emitted = json.loads(capsys.readouterr().out.splitlines()[0])["toothless_event"]
    assert emitted["type"] == "opencode_started"
    assert isinstance(emitted["guest_emitted_at_ms"], int)
    assert opencode_task_runner._conversation_stream_events == 1


def test_guest_event_parser_records_tool_names_without_arguments() -> None:
    events = b'\n'.join(
        (
            b'{"type":"tool_use","part":{"tool":"write","state":{"input":{"filePath":"private.txt"}}}}',
            b'{"type":"tool_use","part":{"tool":"shell","state":{"input":{"command":"secret command"}}}}',
            b'{"type":"text","part":{"text":"Done."}}',
        )
    )

    result = _events(events, 0, "")

    assert result["status"] == "succeeded"
    assert result["tools"] == ["write", "shell"]
    assert result["event_types"] == ["tool_use", "tool_use", "text"]
    assert "secret command" not in json.dumps(result)


def test_browser_tool_failure_keeps_only_structured_sanitized_diagnostics() -> None:
    execution_id = "opencode-" + "f" * 32
    marker = {
        "failure_category": "browser_target_crashed",
        "tool_name": "navigate",
        "invocation_sequence": 2,
        "session_state": "invalidated",
        "browser_connected": False,
        "browser_process_alive": False,
        "exception_class": "TargetCrashedError",
        "elapsed_ms": 148,
        "execution_id": execution_id,
    }
    state = {
        "status": "error",
        "output": "RuntimeError: TOOTHLESS_BROWSER_DIAGNOSTIC:" + json.dumps(marker)
        + " private page text https://example.com/?secret=token",
    }
    raw = json.dumps({
        "type": "tool_use",
        "part": {"tool": "toothless_browser_navigate", "state": state},
    }, separators=(",", ":")).encode()

    diagnostics = _events(raw, 0, "", execution_id=execution_id)["diagnostics"]

    assert diagnostics["execution_id"] == execution_id
    assert diagnostics["browser_tool_failure_count"] == 1
    assert diagnostics["timeline"][0] == {
        "sequence": 1,
        "type": "tool_use",
        "activity": "browser_failure",
        "tool": "toothless_browser_navigate",
        "tool_status": "error",
        "failure_category": "browser_target_crashed",
        "exception_class": "TargetCrashedError",
        "tool_name": "navigate",
        "invocation_sequence": 2,
        "elapsed_ms": 148,
        "session_state": "invalidated",
        "browser_connected": False,
        "browser_process_alive": False,
        "execution_id": execution_id,
    }
    serialized = json.dumps(diagnostics)
    assert "private page text" not in serialized
    assert "secret=token" not in serialized


def test_fatal_browser_signal_is_task_bound_and_keeps_only_lifecycle_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = "task-" + "a" * 32
    execution_id = "opencode-" + "b" * 32
    runtime = tmp_path / "toothless-browser-test"
    runtime.mkdir(mode=0o700)
    runtime.chmod(0o700)
    fatal_path = runtime / "fatal.json"
    fatal_path.write_text(json.dumps({
        "version": 1,
        "task_id": task_id,
        "execution_id": execution_id,
        "failure_category": "browser_context_closed",
        "page_text": "private page contents must be discarded",
        "lifecycle": [{
            "event": "browser_disconnected", "timestamp": "2026-11-21T20:00:00.000Z",
            "browser_connected": False, "browser_process_alive": False,
            "browser_termination": "process_disappeared", "fd_count": 9,
        }],
    }), encoding="utf-8")
    fatal_path.chmod(0o600)
    real_path = Path
    monkeypatch.setattr(opencode_task_runner, "Path", lambda value: tmp_path if value == "/run" else real_path(value))
    monkeypatch.setattr(opencode_task_runner, "_browser_fatal_signal_path", fatal_path)
    monkeypatch.setattr(opencode_task_runner.pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=fatal_path.stat().st_uid))

    signal_data = opencode_task_runner._read_browser_fatal_signal(task_id, execution_id)
    wrong_task = opencode_task_runner._read_browser_fatal_signal("task-" + "c" * 32, execution_id)

    assert signal_data == {
        "task_id": task_id,
        "execution_id": execution_id,
        "failure_category": "browser_context_closed",
        "lifecycle": [{
            "event": "browser_disconnected", "timestamp": "2026-11-21T20:00:00.000Z",
            "browser_connected": False, "browser_process_alive": False,
            "browser_termination": "process_disappeared", "fd_count": 9,
        }],
    }
    assert wrong_task is None
    assert "private page contents" not in json.dumps(signal_data)


def test_fatal_browser_abort_preserves_bounded_partial_text_as_incomplete() -> None:
    execution_id = "opencode-" + "d" * 32
    task_id = "task-" + "e" * 32
    partial = b'{"type":"text","part":{"text":"Visited one page; categories remain unverified."}}\n'
    signal_data = {
        "task_id": task_id, "execution_id": execution_id,
        "failure_category": "browser_context_closed",
        "lifecycle": [{"event": "browser_disconnected", "browser_process_alive": False}],
    }

    result = opencode_task_runner._fatal_browser_abort_result(
        partial, execution_id=execution_id, task_id=task_id, signal_data=signal_data, elapsed=3.25,
    )

    assert result["status"] == "incomplete", result
    assert result["text"] == "Visited one page; categories remain unverified."
    assert result["diagnostics"]["failure_category"] == "fatal_browser_session"
    assert result["diagnostics"]["fatal_browser_session"]["failure_category"] == "browser_context_closed"
    assert result["diagnostics"]["retry_count"] == 0
    assert "not retried" in result["error"]


def test_runner_stops_child_promptly_when_task_bound_fatal_signal_arrives(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    task_id = "task-" + "f" * 32
    execution_id = "opencode-" + "a" * 32
    request = {
        "model": opencode_task_runner.MODEL, "profile": "browser", "visible_browser": True,
        "task_id": task_id, "execution_id": execution_id, "prompt": "Read one public page.",
    }

    class Child:
        pid = 12345
        returncode: int | None = None
        polls = 0

        def poll(self) -> int | None:
            self.polls += 1
            return self.returncode

        def wait(self) -> int:
            assert self.returncode is not None
            return self.returncode

    child = Child()
    signal_data = {
        "task_id": task_id, "execution_id": execution_id,
        "failure_category": "browser_context_closed", "lifecycle": [],
    }
    fatal_reads = iter((None, signal_data))
    killed: list[int] = []
    helper_stopped: list[bool] = []
    monkeypatch.setattr(opencode_task_runner.os, "geteuid", lambda: 0)
    monkeypatch.setattr(opencode_task_runner.signal, "signal", lambda *_args: None)
    monkeypatch.setattr(
        opencode_task_runner.sys, "argv",
        ["opencode-task-runner", base64.b64encode(json.dumps(request).encode()).decode()],
    )
    browser_config = Path("ops/opencode/phase05/browser.json").resolve()
    monkeypatch.setattr(opencode_task_runner, "CONFIG_BROWSER", browser_config)
    monkeypatch.setattr(opencode_task_runner, "CONFIG_BROWSER_SHA256", hashlib.sha256(browser_config.read_bytes()).hexdigest())
    monkeypatch.setattr(opencode_task_runner, "_has_active_opencode_go_credential", lambda: True)
    monkeypatch.setattr(opencode_task_runner, "_verify_effective_config", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(opencode_task_runner, "_browser_control_network_properties", lambda: [])
    monkeypatch.setattr(opencode_task_runner, "_authorize_visible_browser", lambda *_args: None)
    monkeypatch.setattr(opencode_task_runner, "_start_browser_helper", lambda *_args, **_kwargs: "/run/test.sock")
    monkeypatch.setattr(opencode_task_runner, "_stop_browser_helper", lambda: helper_stopped.append(True))
    monkeypatch.setattr(opencode_task_runner, "_read_browser_fatal_signal", lambda *_args: next(fatal_reads))
    monkeypatch.setattr(opencode_task_runner.subprocess, "Popen", lambda *_args, **_kwargs: child)

    def stop_child(_signum: int, _frame: object) -> None:
        killed.append(child.pid)
        child.returncode = -15

    monkeypatch.setattr(opencode_task_runner, "_kill_child", stop_child)

    assert opencode_task_runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete", result
    assert result["diagnostics"]["fatal_browser_session"]["failure_category"] == "browser_context_closed"
    assert child.polls == 2
    assert killed == [child.pid]
    assert helper_stopped == [True]


def test_guest_event_size_limit_is_exact_bytes_and_keeps_bounded_header_only() -> None:
    execution_id = "opencode-" + "a" * 32
    prefix = b'{"type":"tool_use","part":{"tool":"toothless_browser_extract_text"},"padding":"'
    suffix = b'"}'
    exact = prefix + b"x" * (opencode_task_runner.MAX_EVENT_BYTES - len(prefix) - len(suffix)) + suffix
    assert len(exact) == opencode_task_runner.MAX_EVENT_BYTES
    assert _events(exact, 0, "", execution_id=execution_id)["status"] == "succeeded"

    oversized = prefix + b"SECRET_PAGE_TEXT" + b"x" * (
        opencode_task_runner.MAX_EVENT_BYTES + 1 - len(prefix) - len(suffix) - len(b"SECRET_PAGE_TEXT")
    ) + suffix
    assert len(oversized) == opencode_task_runner.MAX_EVENT_BYTES + 1
    result = _events(oversized, 0, "", execution_id=execution_id)

    assert result["status"] == "output_limited"
    diagnostics = result["diagnostics"]
    assert diagnostics["failure_category"] == "event_size_limit"
    assert diagnostics["event_count"] == 0
    assert diagnostics["oversized_event"] == {
        "sequence": 1,
        "observed_bytes": opencode_task_runner.MAX_EVENT_BYTES + 1,
        "limit_bytes": opencode_task_runner.MAX_EVENT_BYTES,
        "event_type": "tool_use",
        "failure_category": "event_size_limit",
        "execution_id": execution_id,
        "tool_name": "toothless_browser_extract_text",
    }
    assert "SECRET_PAGE_TEXT" not in json.dumps(result)


def test_guest_event_size_uses_encoded_utf8_bytes() -> None:
    line = json.dumps({"type": "step_start", "padding": "é" * 33_000}, ensure_ascii=False).encode("utf-8")
    assert len(line) > opencode_task_runner.MAX_EVENT_BYTES
    result = _events(line, 0, "")
    assert result["status"] == "output_limited"
    assert result["diagnostics"]["oversized_event"]["observed_bytes"] == len(line)
    assert "é" not in json.dumps(result)


def test_guest_event_size_counts_json_escape_expansion() -> None:
    value = {"type": "text", "part": {"text": "\n" * 34_000}}
    line = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(line) > opencode_task_runner.MAX_EVENT_BYTES
    result = _events(line, 0, "")
    assert result["status"] == "output_limited"
    assert result["diagnostics"]["oversized_event"]["event_type"] == "text"
    assert result["diagnostics"]["oversized_event"]["observed_bytes"] == len(line)
    assert "\\n" not in json.dumps(result)


def test_total_output_cap_records_lower_bound_for_oversized_event_without_contents() -> None:
    execution_id = "opencode-" + "e" * 32
    prefix = b'{"type":"tool_use","part":{"tool":"toothless_browser_extract_text"},"padding":"'
    raw = prefix + b"PRIVATE_PAGE" + b"x" * (opencode_task_runner.MAX_OUTPUT_BYTES + 1 - len(prefix) - len(b"PRIVATE_PAGE"))

    metadata = _partial_event_metadata(raw, execution_id)

    assert metadata["failure_category"] == "event_size_limit"
    assert metadata["oversized_event"] == {
        "sequence": 1,
        "limit_bytes": opencode_task_runner.MAX_EVENT_BYTES,
        "event_type": "tool_use",
        "failure_category": "event_size_limit",
        "execution_id": execution_id,
        "tool_name": "toothless_browser_extract_text",
        "observed_bytes_at_least": opencode_task_runner.MAX_OUTPUT_BYTES + 1,
    }
    assert "PRIVATE_PAGE" not in json.dumps(metadata)


def test_guest_event_parser_classifies_transport_timeout_without_model_text() -> None:
    raw = b'{"type":"error","error":{"type":"Transport","message":"ETIMEDOUT: Unable to connect. Is the computer able to access the url?"}}'

    result = _events(raw, 0, "")

    assert result["status"] == "network_error"
    assert result["event_types"] == ["error"]
    assert result["tools"] == []
    assert result["text"] == ""


def test_timeout_metadata_keeps_event_structure_without_partial_content() -> None:
    raw = b'\n'.join((
        b'{"type":"tool_use","part":{"tool":"write","state":{"input":{"content":"sensitive"}}}}',
        b'{"type":"text","part":{"text":"unfinished answer"}}',
    ))

    metadata = _partial_event_metadata(raw)

    assert metadata["event_count"] == 2
    assert metadata["event_types"] == ["tool_use", "text"]
    assert metadata["tools"] == ["write"]
    assert metadata["retry_count"] == 0
    assert metadata["timeline"] == [
        {"sequence": 1, "type": "tool_use", "activity": "tool", "tool": "write"},
        {"sequence": 2, "type": "text"},
    ]
    assert metadata["metadata_truncated"] is False
    assert "sensitive" not in json.dumps(metadata)


def test_retry_metadata_keeps_safe_order_timing_and_category_only() -> None:
    raw = b'\n'.join((
        b'{"type":"step_start","timestamp":"2026-11-18T07:24:09Z"}',
        b'{"type":"session.status","timestamp":1794986690000,"status":{"type":"retry","attempt":3,"message":"Rate Limited: private provider payload","next":1794986700000}}',
    ))
    metadata = _partial_event_metadata(raw)

    assert metadata["retry_count"] == 1
    assert metadata["timeline"] == [
        {"sequence": 1, "type": "step_start", "timestamp": "2026-11-18T07:24:09Z"},
        {
            "sequence": 2, "type": "session.status", "activity": "retry",
            "timestamp": 1794986690000, "retry_attempt": 3, "error_category": "rate_limit",
            "retry_at": 1794986700000, "backoff_ms": 10000,
        },
    ]
    assert "private provider payload" not in json.dumps(metadata)


def test_guest_entry_point_refuses_non_root_callers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(opencode_task_runner.os, "geteuid", lambda: 999)

    assert opencode_task_runner.main() == 1
    assert "root-owned worker helper" in capsys.readouterr().out


def test_guest_auth_readiness_checks_active_opencode_go_metadata_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "opencode.db"
    monkeypatch.setattr(opencode_task_runner, "AUTH_DATABASE", database)
    monkeypatch.setattr(
        opencode_task_runner.pwd,
        "getpwnam",
        lambda _name: SimpleNamespace(pw_uid=database.stat().st_uid),
    )
    assert not opencode_task_runner._has_active_opencode_go_credential()

    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE credential (integration_id TEXT, active INTEGER, value TEXT)"
        )
        connection.execute("INSERT INTO credential VALUES (?, ?, ?)", ("opencode-go", 0, "test-secret"))
        connection.execute("INSERT INTO credential VALUES (?, ?, ?)", ("other-provider", 1, "other-secret"))
    assert not opencode_task_runner._has_active_opencode_go_credential()

    with sqlite3.connect(database) as connection:
        connection.execute("INSERT INTO credential VALUES (?, ?, ?)", ("opencode-go", 1, "go-test-secret"))
    assert opencode_task_runner._has_active_opencode_go_credential()


def test_guest_runner_returns_actionable_auth_error_before_opencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = Path("ops/opencode/phase05/opencode.json").resolve()
    monkeypatch.setattr(opencode_task_runner, "CONFIG", config)
    monkeypatch.setattr(opencode_task_runner, "CONFIG_SHA256", hashlib.sha256(config.read_bytes()).hexdigest())
    monkeypatch.setattr(opencode_task_runner, "AUTH_DATABASE", tmp_path / "missing-opencode.db")
    monkeypatch.setattr(opencode_task_runner.os, "geteuid", lambda: 0)
    monkeypatch.setattr(opencode_task_runner, "_verify_effective_config", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        opencode_task_runner.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("OpenCode must not start without active auth"),
    )
    request = {"model": "opencode-go/glm-5.3", "profile": "worker", "prompt": "Do not infer."}
    monkeypatch.setattr(
        opencode_task_runner.sys,
        "argv",
        ["opencode-task-runner", base64.b64encode(json.dumps(request).encode()).decode()],
    )

    assert opencode_task_runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "auth_required"
    assert "bash ops/worker/opencode-auth-login.sh" in result["error"]
    assert "Ubuntu guest prompt" in result["error"]
