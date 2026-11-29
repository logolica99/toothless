from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SAFETY_HELPER = ROOT / "ops/worker/installer_safety.sh"


def test_failed_verification_cannot_be_masked_by_a_later_success(tmp_path: Path) -> None:
    marker = tmp_path / "later-step-ran"
    script = f"""
    source {str(SAFETY_HELPER)!r}
    install_candidate() {{
      toothless_run_required verification false || return $?
      touch {str(marker)!r}
      toothless_run_required later_success true || return $?
    }}
    if install_candidate; then
      printf 'INSTALL_SUCCESS\\n'
      exit 0
    else
      status=$?
      printf 'INSTALL_FAILED exit=%s\\n' "$status"
      exit "$status"
    fi
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode != 0
    assert "INSTALL_STEP_FAILED step=verification exit=1" in result.stderr
    assert "INSTALL_SUCCESS" not in result.stdout
    assert not marker.exists()


def test_rollback_reports_failure_even_when_later_restore_step_succeeds(tmp_path: Path) -> None:
    later = tmp_path / "later-rollback-ran"
    script = f"""
    source {str(SAFETY_HELPER)!r}
    failed_step() {{ return 23; }}
    successful_step() {{ touch {str(later)!r}; }}
    toothless_run_rollback_steps failed_step successful_step
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode != 0
    assert "ROLLBACK_STEP_FAILED step=failed_step exit=23" in result.stderr
    assert later.exists()


def _systemd_cleanup_result(tmp_path: Path, load_state: str, active_state: str) -> subprocess.CompletedProcess[str]:
    calls = tmp_path / "systemctl-calls"
    script = f"""
    source {str(SAFETY_HELPER)!r}
    systemctl() {{
      printf '%s\\n' "$*" >> {str(calls)!r}
      case "$*" in
        show*LoadState*) printf '%s\\n' {load_state!r} ;;
        show*ActiveState*) printf '%s\\n' {active_state!r} ;;
        'disable --now toothless-autonomous-tool-broker.socket') return 0 ;;
        'reset-failed toothless-autonomous-tool-broker.service') return 0 ;;
        *) printf 'unexpected systemctl call\\n' >&2; return 64 ;;
      esac
    }}
    toothless_systemd_disable_if_loaded toothless-autonomous-tool-broker.socket || exit $?
    toothless_systemd_reset_failed_if_applicable toothless-autonomous-tool-broker.service || exit $?
    """
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def test_systemd_cleanup_treats_absent_units_as_already_clean(tmp_path: Path) -> None:
    result = _systemd_cleanup_result(tmp_path, "not-found", "inactive")

    assert result.returncode == 0, result.stderr
    assert "disable --now" not in (tmp_path / "systemctl-calls").read_text()
    assert "reset-failed" not in (tmp_path / "systemctl-calls").read_text()


def test_systemd_cleanup_disables_loaded_inactive_socket_without_resetting_it(tmp_path: Path) -> None:
    result = _systemd_cleanup_result(tmp_path, "loaded", "inactive")

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "systemctl-calls").read_text()
    assert "disable --now toothless-autonomous-tool-broker.socket" in calls
    assert "reset-failed toothless-autonomous-tool-broker.service" not in calls


def test_systemd_cleanup_resets_a_loaded_failed_service(tmp_path: Path) -> None:
    calls = tmp_path / "systemctl-calls"
    script = f"""
    source {str(SAFETY_HELPER)!r}
    systemctl() {{
      printf '%s\\n' "$*" >> {str(calls)!r}
      case "$*" in
        show*LoadState*) printf 'loaded\\n' ;;
        show*ActiveState*) printf 'failed\\n' ;;
        'reset-failed toothless-autonomous-tool-broker.service') return 0 ;;
        *) return 64 ;;
      esac
    }}
    toothless_systemd_reset_failed_if_applicable toothless-autonomous-tool-broker.service
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    assert "reset-failed toothless-autonomous-tool-broker.service" in calls.read_text()


def test_systemd_cleanup_rejects_unexpectedly_active_units(tmp_path: Path) -> None:
    result = _systemd_cleanup_result(tmp_path, "loaded", "active")

    assert result.returncode != 0
    assert "SYSTEMD_CLEANUP_FAILED action=verify-inactive" in result.stderr
    assert "reset-failed toothless-autonomous-tool-broker.service" not in (tmp_path / "systemctl-calls").read_text()


def test_systemd_cleanup_preserves_sanitized_systemctl_diagnostics(tmp_path: Path) -> None:
    script = f"""
    source {str(SAFETY_HELPER)!r}
    systemctl() {{
      if [[ "$1 $2" == 'show -p' ]]; then printf 'loaded\\n'; return 0; fi
      printf 'cannot stop unit\\npermission denied\\n' >&2
      return 17
    }}
    toothless_systemd_disable_if_loaded toothless-autonomous-tool-broker.socket
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 17
    assert "cannot stop unit permission denied" in result.stderr
    assert "\\n" not in result.stderr


def test_installer_preflight_failures_use_explicit_status_propagation() -> None:
    installer = (ROOT / "ops/worker/guest_install_autonomous_profile.sh").read_text()

    assert "toothless_run_required unit_syntax_preflight systemd-analyze verify" in installer
    assert "toothless_run_required tmpfiles_syntax_preflight systemd-tmpfiles --create --dry-run" in installer
    assert "toothless_run_required python_syntax_preflight /usr/bin/python3 -m py_compile" in installer
    assert 'toothless_run_required runtime_directory_create systemd-tmpfiles --create "$tmpfiles_config"' in installer
    assert '"$tmpfiles_config"' in installer


def test_broker_runtime_directory_is_group_traversable_only_by_the_orchestrator() -> None:
    config = (ROOT / "ops/worker/toothless-autonomous-tool-broker.tmpfiles.conf").read_text().strip()

    assert config == "d /run/toothless-autonomous-tool 0750 root toothless-agent -"


def test_installed_file_verification_normalizes_octal_mode_and_checks_root_group(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    installed = tmp_path / "installed"
    staged.write_text("same bytes")
    installed.write_text("same bytes")
    script = f"""
    source {str(SAFETY_HELPER)!r}
    stat() {{ printf '0:0:755\\n'; }}
    toothless_verify_installed_file runner {str(staged)!r} {str(installed)!r} 0755
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_installed_file_verification_rejects_wrong_owner_group(tmp_path: Path) -> None:
    staged = tmp_path / "staged"
    installed = tmp_path / "installed"
    staged.write_text("same bytes")
    installed.write_text("same bytes")
    script = f"""
    source {str(SAFETY_HELPER)!r}
    stat() {{ printf '0:100:755\\n'; }}
    toothless_verify_installed_file runner {str(staged)!r} {str(installed)!r} 0755
    """
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 1
    assert "expected=0:0:755" in result.stderr


def test_verifier_loader_supports_the_installed_hyphenated_runner_name(tmp_path: Path) -> None:
    runner = tmp_path / "opencode-task-runner"
    runner.write_text("VERIFIER_TEST_VALUE = 'loaded'\n")
    script = f"""
    import importlib.machinery, importlib.util, sys
    path = {str(runner)!r}
    loader = importlib.machinery.SourceFileLoader('opencode_task_runner', path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = module
    loader.exec_module(module)
    assert module.VERIFIER_TEST_VALUE == 'loaded'
    """
    result = subprocess.run(["python3", "-c", script], capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr


def test_verifier_jsonrpc_stdin_is_encoded_for_subprocess() -> None:
    source = ast.parse((ROOT / "ops/worker/verify_autonomous_profile.py").read_text())
    helper = next(node for node in source.body if isinstance(node, ast.FunctionDef) and node.name == "_jsonrpc_input")
    module = ast.Module(body=[helper], type_ignores=[])
    namespace: dict[str, Any] = {"json": json, "Any": Any}
    exec(compile(module, "verify_autonomous_profile.py", "exec"), namespace)

    payload = namespace["_jsonrpc_input"]([{"jsonrpc": "2.0", "id": 1, "method": "initialize"}])

    assert isinstance(payload, bytes)
    assert [json.loads(line) for line in payload.splitlines()] == [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    ]


def test_verifier_expected_mcp_catalog_matches_the_server_wire_names() -> None:
    verifier_tree = ast.parse((ROOT / "ops/worker/verify_autonomous_profile.py").read_text())
    catalog_node = next(
        node.value for node in verifier_tree.body
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "TOOL_NAMES" for target in node.targets
        )
    )
    expected = ast.literal_eval(catalog_node)
    server_path = ROOT / "ops/worker/autonomous_tool_mcp.py"
    spec = importlib.util.spec_from_file_location("autonomous_tool_mcp_test", server_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    actual = {tool[0] for tool in module.TOOLS}

    assert expected == actual
    assert len(actual) == 5


def test_live_guest_verifier_exercises_every_mediated_operation_and_error_result() -> None:
    tree = ast.parse((ROOT / "ops/worker/verify_autonomous_profile.py").read_text())
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "main")
    calls = [node for node in ast.walk(main) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "_request_tool"]
    operation_names = {
        node.args[0].value for node in calls
        if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)
    }

    assert operation_names == {"list_files", "read_file", "write_file", "edit_file", "run_command"}
    assert any(any(keyword.arg == "expect_error" and isinstance(keyword.value, ast.Constant)
                   and keyword.value.value is True for keyword in node.keywords) for node in calls)
    assert "response_id" in (ROOT / "ops/worker/verify_autonomous_profile.py").read_text()
