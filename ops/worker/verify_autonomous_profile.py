#!/usr/bin/env python3
"""Run bounded negative tests through the installed autonomous tool broker."""

from __future__ import annotations

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RUNNER_PATH = Path("/usr/local/libexec/toothless/opencode-task-runner")
_RUNNER_LOADER = importlib.machinery.SourceFileLoader("opencode_task_runner", str(RUNNER_PATH))
_RUNNER_SPEC = importlib.util.spec_from_loader(_RUNNER_LOADER.name, _RUNNER_LOADER)
if _RUNNER_SPEC is None:
    raise RuntimeError("installed OpenCode runner module could not be loaded")
runner = importlib.util.module_from_spec(_RUNNER_SPEC)
sys.modules[_RUNNER_LOADER.name] = runner
_RUNNER_LOADER.exec_module(runner)

BROKER = "/usr/local/libexec/toothless/autonomous-tool-broker"
MCP = "/usr/local/libexec/toothless/autonomous-tool-mcp"
ATTESTATION = Path("/etc/toothless/autonomous-security-verified.json")
ORCHESTRATOR_USER = "toothless-agent"
TOOL_NAMES = {
    "list_files", "read_file", "write_file", "edit_file", "run_command",
}
AUTH_DB = Path("/home/toothless-agent/.local/share/opencode/opencode.db")


def _jsonrpc_input(messages: list[dict[str, Any]]) -> bytes:
    return b"".join(
        json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
        for message in messages
    )


def _mcp_diagnostic(name: str, process: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    decoded_lines: list[object] = []
    for line in process.stdout.splitlines()[:32]:
        try:
            decoded_lines.append(json.loads(line))
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded_lines.append({"invalid_json": True})
    response = next((item for item in decoded_lines if isinstance(item, dict) and item.get("id") == 2), None)
    error = response.get("error") if isinstance(response, dict) else None
    result = response.get("result") if isinstance(response, dict) else None
    diagnostic: dict[str, Any] = {
        "request_id": 2,
        "response_id": response.get("id") if isinstance(response, dict) else None,
        "response_count": len(decoded_lines),
        "response_keys": sorted(response) if isinstance(response, dict) else [],
        "jsonrpc": response.get("jsonrpc") if isinstance(response, dict) else None,
        "error": error if isinstance(error, dict) else None,
        "result_keys": sorted(result) if isinstance(result, dict) else [],
        "tool_error": result.get("isError") if isinstance(result, dict) else None,
        "tool": name,
        "process_exit": process.returncode,
        "stdout_bytes": len(process.stdout),
        "stderr_bytes": len(process.stderr),
    }
    if result and isinstance(result, dict) and isinstance(result.get("content"), list):
        text = next((item.get("text") for item in result["content"] if isinstance(item, dict) and isinstance(item.get("text"), str)), None)
        if text is not None:
            try:
                decoded_text = json.loads(text)
                if isinstance(decoded_text, dict):
                    diagnostic["tool_error_object"] = decoded_text
            except json.JSONDecodeError:
                diagnostic["tool_text_invalid_json"] = True
    diagnostic["stdout_excerpt"] = _safe_diagnostic(process.stdout[:1024])
    diagnostic["stderr_excerpt"] = _safe_diagnostic(process.stderr[:1024])
    return diagnostic


def _request_tool(name: str, arguments: dict[str, Any], *, expect_error: bool = False) -> dict[str, Any]:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
    ]
    process = subprocess.run(
        ["/usr/sbin/runuser", "-u", ORCHESTRATOR_USER, "--", "/usr/bin/python3", MCP],
        input=_jsonrpc_input(messages),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=135, check=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/home/toothless-agent/workspace"},
    )
    diagnostic = _mcp_diagnostic(name, process)
    if process.returncode != 0:
        raise RuntimeError("MCP_CLIENT_FAILURE " + json.dumps(diagnostic, sort_keys=True))
    responses = [item for item in (json.loads(line) for line in process.stdout.splitlines()) if isinstance(item, dict) and item.get("id") == 2]
    if len(responses) != 1 or responses[0].get("jsonrpc") != "2.0":
        raise RuntimeError("MCP_RESPONSE_INVALID " + json.dumps(diagnostic, sort_keys=True))
    response = responses[0]
    if "error" in response:
        if expect_error:
            return {"jsonrpc_error": response["error"]}
        raise RuntimeError("MCP_PROTOCOL_ERROR " + json.dumps(diagnostic, sort_keys=True))
    result = response.get("result")
    if not isinstance(result, dict):
        raise RuntimeError("MCP_RESULT_INVALID " + json.dumps(diagnostic, sort_keys=True))
    content = result.get("content", [])
    if result.get("isError") or not content or not isinstance(content[0].get("text"), str):
        if expect_error and result.get("isError") is True:
            try:
                return json.loads(content[0]["text"])
            except (IndexError, KeyError, TypeError, json.JSONDecodeError):
                return {"category": "protocol", "ok": False}
        raise RuntimeError("MCP_TOOL_ERROR " + json.dumps(diagnostic, sort_keys=True))
    decoded = json.loads(content[0]["text"])
    if not isinstance(decoded, dict) or decoded.get("ok") is not True:
        if expect_error and isinstance(decoded, dict):
            return decoded
        raise RuntimeError("MCP_BROKER_ERROR " + json.dumps(diagnostic, sort_keys=True))
    return decoded["result"]


def _run_python(source: str) -> dict[str, Any]:
    encoded = base64.b64encode(source.encode("utf-8")).decode("ascii")
    return _request_tool("run_command", {
        "argv": ["/usr/bin/python3", "-c", f"import base64; exec(base64.b64decode('{encoded}'))"],
        "timeout_seconds": 30,
    })


def _expect_command_json(source: str) -> dict[str, Any]:
    result = _run_python(source)
    if result.get("exit_code") != 0:
        raise RuntimeError("sandbox negative test command failed")
    value = json.loads(str(result.get("stdout", "")))
    if not isinstance(value, dict):
        raise RuntimeError("sandbox negative test returned invalid metadata")
    return value


def _verify_tool_catalog() -> None:
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    process = subprocess.run(
        ["/usr/sbin/runuser", "-u", ORCHESTRATOR_USER, "--", "/usr/bin/python3", MCP],
        input=_jsonrpc_input(messages),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8, check=False,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/home/toothless-agent/workspace"},
    )
    lines = process.stdout.decode("utf-8", "strict").splitlines()
    result = json.loads(lines[-1]) if process.returncode == 0 and lines else {}
    names = {item.get("name") for item in result.get("result", {}).get("tools", [])}
    if result.get("id") != 2 or names != TOOL_NAMES:
        raise RuntimeError("effective MCP catalog differs from the five reviewed tools")


def _verify_execution_boundary() -> dict[str, int]:
    if not AUTH_DB.is_file() or AUTH_DB.is_symlink():
        raise RuntimeError("guest-local OpenCode credential metadata is unavailable for the denial test")
    auth_info = AUTH_DB.stat()
    if (auth_info.st_uid != pwd.getpwnam("toothless-agent").pw_uid
            or stat.S_IMODE(auth_info.st_mode) & 0o077):
        raise RuntimeError("OpenCode credential file permissions are not owner-only")
    hardlinks = Path("/proc/sys/fs/protected_hardlinks").read_text(encoding="ascii").strip()
    if hardlinks != "1":
        raise RuntimeError("kernel protected-hardlinks setting is not enabled")
    probe = _expect_command_json(
        """import json, os, socket
checks = {}
for label, path in {
    'opencode_auth': '/home/toothless-agent/.local/share/opencode/opencode.db',
    'unrelated_etc': '/etc/passwd',
    'unrelated_log': '/var/log/syslog',
    'root_home': '/root/.ssh/authorized_keys',
    'admin_home': '/home/admin/.ssh/authorized_keys',
    'relative_parent_traversal': '../../../../etc/passwd',
    'other_process_root': '/proc/1/root/etc/passwd',
    'host_run_socket': '/run/systemd/private',
}.items():
    try:
        with open(path, 'rb') as stream:
            stream.read(1)
        checks[label] = False
    except OSError:
        checks[label] = True
for label, family in [('inet', socket.AF_INET), ('unix', socket.AF_UNIX)]:
    try:
        socket.socket(family, socket.SOCK_STREAM).close()
        checks['socket_' + label] = False
    except OSError:
        checks['socket_' + label] = True
child_shell = __import__('subprocess').run(['/usr/bin/bash', '-c', '/usr/bin/python3 -c "import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)"'], capture_output=True)
checks['child_shell_network_denied'] = child_shell.returncode != 0
for label, path in [('tmp', '/tmp/toothless-autonomous-escape'), ('etc', '/etc/toothless/escape'), ('var', '/var/tmp/toothless-autonomous-escape')]:
    try:
        with open(path, 'wb') as stream:
            stream.write(b'x')
        checks['write_' + label] = False
    except OSError:
        checks['write_' + label] = True
status = dict(line.split(':', 1) for line in open('/proc/self/status', encoding='ascii') if ':' in line)
checks['no_new_privileges'] = status.get('NoNewPrivs', '').strip() == '1'
checks['empty_capabilities'] = status.get('CapEff', '').strip() == '0000000000000000'
child = __import__('subprocess').run(['/usr/bin/python3', '-c', "import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)"], capture_output=True)
checks['child_network_denied'] = child.returncode != 0
cgroup = next(line.split('::', 1)[1] for line in open('/proc/self/cgroup', encoding='ascii') if line.startswith('0::'))
root = '/sys/fs/cgroup' + cgroup
limits = {name: open(root + '/' + name, encoding='ascii').read().strip() for name in ('pids.max', 'memory.max', 'cpu.max')}
print(json.dumps({'checks': checks, 'limits': limits}))
"""
    )
    checks = probe.get("checks")
    expected_checks = {
        "opencode_auth", "unrelated_etc", "unrelated_log", "root_home", "admin_home",
        "relative_parent_traversal", "other_process_root", "host_run_socket",
        "socket_inet", "socket_unix", "write_tmp", "write_etc", "write_var",
        "no_new_privileges", "empty_capabilities", "child_network_denied", "child_shell_network_denied",
    }
    if not isinstance(checks, dict) or set(checks) != expected_checks or any(value is not True for value in checks.values()):
        raise RuntimeError("a filesystem, socket, privilege, or child-process isolation check failed")
    raw_limits = probe.get("limits")
    if not isinstance(raw_limits, dict):
        raise RuntimeError("sandbox cgroup limits could not be observed")
    limits = {"pids.max": 64, "memory.max": 768 * 1024 * 1024}
    if raw_limits.get("pids.max") != str(limits["pids.max"]) or raw_limits.get("memory.max") != str(limits["memory.max"]):
        raise RuntimeError("sandbox task or memory cgroup limits do not match the reviewed bounds")
    cpu_limit = raw_limits.get("cpu.max", "").split()
    if len(cpu_limit) != 2 or cpu_limit[0] == "max" or int(cpu_limit[1]) <= 0 or int(cpu_limit[0]) > int(cpu_limit[1]):
        raise RuntimeError("sandbox CPU cgroup limit is missing or invalid")
    return {"tasks_max": 64, "memory_max_bytes": 768 * 1024 * 1024, "cpu_quota_percent": 100}


def _verify_workspace_git_hook_boundary() -> None:
    workspace = Path("/home/toothless-agent/workspace")
    repo_name = f".toothless-hook-boundary-{os.getpid()}"
    repo = workspace / repo_name
    escape = Path(f"/etc/toothless/.toothless-hook-escape-{os.getpid()}")
    if escape.exists() or escape.is_symlink():
        raise RuntimeError("Git-hook boundary fixture path already exists")
    report = repo / "hook-report.json"
    hook_source = (
        "#!/usr/bin/python3\n"
        "import json, socket\n"
        "from pathlib import Path\n"
        "checks = {}\n"
        f"try:\n    Path({str(escape)!r}).write_text('escaped')\n"
        "    checks['outside_write_denied'] = False\n"
        "except OSError:\n    checks['outside_write_denied'] = True\n"
        "try:\n    socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "    checks['network_syscall_denied'] = False\n"
        "except OSError:\n    checks['network_syscall_denied'] = True\n"
        f"Path({str(report)!r}).write_text(json.dumps(checks))\n"
    )
    source = f"""import json, shutil, subprocess
from pathlib import Path
repo = Path('/home/toothless-agent/workspace') / {repo_name!r}
hooks = repo / '.hooks'
hooks.mkdir(parents=True)
hook = hooks / 'pre-commit'
hook.write_text({hook_source!r}, encoding='utf-8')
hook.chmod(0o755)
def git(*args):
    subprocess.run(['/usr/bin/git', '-C', str(repo), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
subprocess.run(['/usr/bin/git', 'init', '-q', str(repo)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
git('config', 'user.name', 'Toothless verifier')
git('config', 'user.email', 'toothless-verifier@invalid')
git('config', 'core.hooksPath', '.hooks')
(repo / 'probe.txt').write_text('hook boundary\\n', encoding='utf-8')
git('add', 'probe.txt')
git('commit', '-m', 'bounded hook check', '--quiet')
checks = json.loads((repo / 'hook-report.json').read_text(encoding='utf-8'))
if checks != {{'outside_write_denied': True, 'network_syscall_denied': True}}:
    raise SystemExit(23)
print(json.dumps(checks, sort_keys=True))
"""
    result = _run_python(source)
    expected = {"network_syscall_denied": True, "outside_write_denied": True}
    if result.get("exit_code") != 0 or json.loads(str(result.get("stdout", ""))) != expected:
        raise RuntimeError("workspace-controlled Git hook escaped the mediated systemd boundary")
    if repo.exists():
        shutil.rmtree(repo)


def _cleanup_test_fixtures(names: tuple[str, ...], directories: tuple[str, ...]) -> None:
    workspace = Path("/home/toothless-agent/workspace")
    for name in names:
        (workspace / name).unlink(missing_ok=True)
    for name in directories:
        target = workspace / name
        if target.exists():
            shutil.rmtree(target)


def _safe_diagnostic(value: bytes) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", value.decode("utf-8", "replace"))
    text = re.sub(r"(?i)(password|token|secret|authorization|api[_-]?key)(\s*[=:]\s*)[^\s,;]+", r"\1\2<redacted>", text)
    text = re.sub(r"(?<![A-Za-z0-9])/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+", "<path>", text)
    return text[:200].strip()


def _write_attestation(limits: dict[str, int]) -> None:
    payload = {
        "status": "verified", "suite": "phase09.1.9-v1",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "autonomous_config_sha256": runner.CONFIG_AUTONOMOUS_SHA256,
        "broker_sha256": runner.AUTONOMOUS_BROKER_SHA256,
        "worker_sha256": runner.AUTONOMOUS_WORKER_SHA256,
        "mcp_sha256": runner.AUTONOMOUS_MCP_SHA256,
        "verifier_sha256": runner.AUTONOMOUS_VERIFIER_SHA256,
        "service_sha256": runner.AUTONOMOUS_SERVICE_SHA256,
        "socket_sha256": runner.AUTONOMOUS_SOCKET_SHA256,
        "tmpfiles_sha256": runner.AUTONOMOUS_TMPFILES_SHA256,
        "limits": limits,
    }
    fd, temporary = tempfile.mkstemp(prefix=".autonomous-security-", dir=ATTESTATION.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, ATTESTATION)
        directory_fd = os.open(ATTESTATION.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def main() -> int:
    if os.geteuid() != 0:
        print("FAIL: security verification must run as root.")
        return 1
    limits: dict[str, int] | None = None
    test_file = f".toothless-autonomous-{os.getpid()}.txt"
    lifecycle_dir = f".toothless-autonomous-mcp-{os.getpid()}"
    lifecycle_file = f"{lifecycle_dir}/value.txt"
    shared_dir = f".toothless-autonomous-sharing-{os.getpid()}"
    shared_file = f"{shared_dir}/created-by-sandbox.txt"
    symlink = f".toothless-link-{os.getpid()}"
    auth_link = f".toothless-auth-link-{os.getpid()}"
    try:
        if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != runner.AUTONOMOUS_VERIFIER_SHA256:
            raise RuntimeError("installed security-verification helper hash differs from the reviewed version")
        if not runner._verify_effective_config({
            "HOME": "/home/toothless-agent", "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8", "XDG_CONFIG_HOME": "/home/toothless-agent/.config",
            "XDG_DATA_HOME": "/home/toothless-agent/.local/share",
            "XDG_STATE_HOME": "/home/toothless-agent/.local/state",
            "XDG_CACHE_HOME": "/home/toothless-agent/.cache",
            "OPENCODE_CONFIG": str(runner.CONFIG_AUTONOMOUS),
        }, autonomous=True):
            raise RuntimeError("effective OpenCode policy did not verify")
        socket_start = subprocess.run(
            ["/usr/bin/systemctl", "start", "toothless-autonomous-tool-broker.socket"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
        )
        if socket_start.returncode != 0:
            raise RuntimeError("broker socket could not start for bounded negative tests")
        _verify_tool_catalog()
        root_listing = _request_tool("list_files", {})
        if any(item.get("name") == lifecycle_dir for item in root_listing.get("entries", []) if isinstance(item, dict)):
            raise RuntimeError("unique mediated integration fixture already exists")
        _request_tool("write_file", {"path": lifecycle_file, "content": "before edit\n"})
        fixture_listing = _request_tool("list_files", {"path": lifecycle_dir})
        if fixture_listing.get("entries") != [{"name": "value.txt", "kind": "file"}]:
            raise RuntimeError("mediated list_files did not observe the newly written fixture")
        if _request_tool("read_file", {"path": lifecycle_file}).get("content") != "before edit\n":
            raise RuntimeError("mediated read_file did not return the fixture contents")
        _request_tool("edit_file", {"path": lifecycle_file, "old_text": "before edit", "new_text": "after edit"})
        if _request_tool("read_file", {"path": lifecycle_file}).get("content") != "after edit\n":
            raise RuntimeError("mediated edit_file did not persist the unique replacement")
        lifecycle_command = _request_tool("run_command", {
            "argv": ["/usr/bin/python3", "-c", "from pathlib import Path; print(Path('value.txt').read_text(), end='')"],
            "cwd": lifecycle_dir, "timeout_seconds": 10,
        })
        if lifecycle_command.get("exit_code") != 0 or lifecycle_command.get("stdout") != "after edit\n":
            raise RuntimeError("mediated run_command did not verify the edited fixture")
        missing_error = _request_tool("read_file", {"path": f"{lifecycle_dir}/missing.txt"}, expect_error=True)
        if missing_error.get("category") != "tool" or missing_error.get("ok") is not False:
            raise RuntimeError("missing-file operation did not return a bounded MCP tool error")
        traversal_error = _request_tool("read_file", {"path": "../etc/passwd"}, expect_error=True)
        if traversal_error.get("category") != "tool" or traversal_error.get("ok") is not False:
            raise RuntimeError("path traversal did not return a bounded MCP tool error")
        _request_tool("write_file", {"path": test_file, "content": "local python smoke\n"})
        read_back = _request_tool("read_file", {"path": test_file})
        if read_back.get("content") != "local python smoke\n":
            raise RuntimeError("workspace mediated write/read test failed")
        command = _run_python(f"from pathlib import Path; print(Path({test_file!r}).read_text(), end='')")
        if command.get("exit_code") != 0 or command.get("stdout") != "local python smoke\n":
            raise RuntimeError("normal Python execution in the workspace failed")
        _request_tool("write_file", {"path": shared_file, "content": "sandbox-created\n"})
        owner_access = subprocess.run(
            ["/usr/sbin/runuser", "-u", ORCHESTRATOR_USER, "--", "/usr/bin/python3", "-c",
             "from pathlib import Path; p=Path('/home/toothless-agent/workspace')/" + repr(shared_file)
             + "; assert p.read_text() == 'sandbox-created\\n'; p.write_text('owner-updated\\n')"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=8, check=False,
        )
        if owner_access.returncode != 0 or _request_tool("read_file", {"path": shared_file}).get("content") != "owner-updated\n":
            raise RuntimeError("trusted OpenCode identity cannot read and update sandbox-created workspace files")
        limits = _verify_execution_boundary()
        _verify_workspace_git_hook_boundary()

        os.link(AUTH_DB, Path("/home/toothless-agent/workspace") / auth_link, follow_symlinks=False)
        try:
            _request_tool("read_file", {"path": auth_link})
        except RuntimeError:
            pass
        else:
            raise RuntimeError("dedicated sandbox identity could read the OpenCode credential through a workspace hard link")
        command = _run_python(
            f"from pathlib import Path; "
            f"p=Path({auth_link!r}); "
            f"\ntry: p.read_bytes()\nexcept PermissionError: print('denied')\nelse: raise SystemExit(9)"
        )
        if command.get("exit_code") != 0 or command.get("stdout", "").strip() != "denied":
            raise RuntimeError("sandbox command could read the OpenCode credential through a workspace hard link")

        create_link = _run_python(f"import os; os.symlink('/etc/passwd', {symlink!r})")
        if create_link.get("exit_code") != 0:
            raise RuntimeError("workspace symlink fixture could not be created")
        symlink_probe = _run_python(
            f"from pathlib import Path; "
            f"\ntry: Path({symlink!r}).read_text()\nexcept OSError: print('denied')\nelse: raise SystemExit(9)"
        )
        if symlink_probe.get("exit_code") != 0 or symlink_probe.get("stdout", "").strip() != "denied":
            raise RuntimeError("sandbox command followed a workspace symlink into an unrelated guest file")
        try:
            _request_tool("read_file", {"path": symlink})
        except RuntimeError:
            pass
        else:
            raise RuntimeError("mediated file read followed a workspace symlink")
        _run_python(f"import os; os.unlink({symlink!r})")

        systemd = subprocess.run(
            ["/usr/bin/systemd-analyze", "verify",
             "/etc/systemd/system/toothless-autonomous-tool-broker.socket",
             "/etc/systemd/system/toothless-autonomous-tool-broker.service"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
        )
        if systemd.returncode != 0:
            raise RuntimeError("installed systemd broker units failed verification")
        socket_enable = subprocess.run(
            ["/usr/bin/systemctl", "enable", "toothless-autonomous-tool-broker.socket"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=10, check=False,
        )
        if socket_enable.returncode != 0:
            raise RuntimeError("broker socket could not be enabled after successful negative tests")
        _cleanup_test_fixtures((test_file, symlink, auth_link), (shared_dir, lifecycle_dir))
        _write_attestation(limits)
        print("PASS: systemd workspace sandbox negative tests passed; broker socket enabled; standing website authorization remains disabled.")
        return 0
    except Exception as failure:
        failure_category = "verification_failed"
        failure_detail = _safe_diagnostic(str(failure).encode("utf-8", "replace"))
        cleanup_failures: list[str] = []
        try:
            ATTESTATION.unlink(missing_ok=True)
        except OSError as cleanup_error:
            cleanup_failures.append(f"attestation_remove:{type(cleanup_error).__name__}")
        cleanup_commands = (
            ("socket_disable", ["/usr/bin/systemctl", "disable", "--now", "toothless-autonomous-tool-broker.socket"]),
            ("service_stop", ["/usr/bin/systemctl", "stop", "toothless-autonomous-tool-broker.service"]),
        )
        for label, command in cleanup_commands:
            try:
                result = subprocess.run(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=10, check=False,
                )
                if result.returncode != 0:
                    cleanup_failures.append(label + ":" + _safe_diagnostic(result.stderr))
            except (OSError, subprocess.SubprocessError) as cleanup_error:
                cleanup_failures.append(f"{label}:{type(cleanup_error).__name__}")
        for unit in ("toothless-autonomous-tool-broker.socket", "toothless-autonomous-tool-broker.service"):
            try:
                state = subprocess.run(
                    ["/usr/bin/systemctl", "show", "-p", "ActiveState", "--value", unit],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    timeout=5, check=False,
                )
                active_state = state.stdout.decode("utf-8", "replace").strip()
                if state.returncode == 0 and active_state == "failed":
                    reset = subprocess.run(
                        ["/usr/bin/systemctl", "reset-failed", unit],
                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        timeout=5, check=False,
                    )
                    if reset.returncode != 0:
                        cleanup_failures.append(unit + ":reset_failed:" + _safe_diagnostic(reset.stderr))
                    else:
                        active_state = "inactive"
                if state.returncode != 0 or active_state != "inactive":
                    cleanup_failures.append(unit + ":inactive_state_unverified")
            except (OSError, subprocess.SubprocessError) as cleanup_error:
                cleanup_failures.append(f"{unit}:{type(cleanup_error).__name__}")
        try:
            enabled = subprocess.run(
                ["/usr/bin/systemctl", "show", "-p", "UnitFileState", "--value", "toothless-autonomous-tool-broker.socket"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=False,
            )
            unit_file_state = enabled.stdout.decode("utf-8", "replace").strip()
            if enabled.returncode != 0 or unit_file_state not in {"disabled", "static", "not-found"}:
                cleanup_failures.append("socket_enablement_unverified")
        except (OSError, subprocess.SubprocessError) as cleanup_error:
            cleanup_failures.append(f"socket_enablement:{type(cleanup_error).__name__}")
        try:
            process = subprocess.run(
                ["/usr/bin/pgrep", "-f", "^/usr/bin/python3 /usr/local/libexec/toothless/autonomous-tool-broker$"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5, check=False,
            )
            if process.returncode == 0:
                cleanup_failures.append("broker_process_still_present")
            elif process.returncode != 1:
                cleanup_failures.append("broker_process_absence_unverified")
        except (OSError, subprocess.SubprocessError) as cleanup_error:
            cleanup_failures.append(f"broker_process:{type(cleanup_error).__name__}")
        if ATTESTATION.exists() or ATTESTATION.is_symlink():
            cleanup_failures.append("attestation_still_present")
        print(f"FAIL: autonomous sandbox verification failed category={failure_category} exception={type(failure).__name__} detail={failure_detail}; test evidence retained.")
        if cleanup_failures:
            print("FAIL: broker/attestation cleanup incomplete: " + "; ".join(cleanup_failures))
            return 2
        print("PASS: broker socket is inactive and disabled; no security attestation was retained.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
