from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "autonomous_tool_worker", Path("ops/worker/autonomous_tool_worker.py"),
)
assert _spec is not None and _spec.loader is not None
autonomous_tool_worker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autonomous_tool_worker)


def test_workspace_tool_operations_round_trip_without_following_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(autonomous_tool_worker, "WORKSPACE", workspace)

    assert autonomous_tool_worker.dispatch({"operation": "write_file", "path": "src/example.py", "content": "print('first')\n"}) == {
        "written": True, "bytes": 15,
    }
    assert autonomous_tool_worker.dispatch({"operation": "read_file", "path": "src/example.py"})["content"] == "print('first')\n"
    assert autonomous_tool_worker.dispatch({
        "operation": "edit_file", "path": "src/example.py", "old_text": "first", "new_text": "second",
    })["written"] is True
    assert autonomous_tool_worker.dispatch({"operation": "read_file", "path": "src/example.py"})["content"] == "print('second')\n"
    assert autonomous_tool_worker.dispatch({"operation": "list_files", "path": "src"}) == {
        "entries": [{"name": "example.py", "kind": "file"}],
    }

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("private", encoding="utf-8")
    (workspace / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        autonomous_tool_worker.dispatch({"operation": "read_file", "path": "escape/secret.txt"})
    with pytest.raises(ValueError, match="normalized"):
        autonomous_tool_worker.dispatch({"operation": "read_file", "path": "../outside/secret.txt"})
    for path in ("./file", "nested/./file", "nested//file", "nested/../file"):
        with pytest.raises(ValueError, match="normalized"):
            autonomous_tool_worker._parts(path)


def test_local_command_interface_is_bounded_and_rejects_unknown_executables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(autonomous_tool_worker, "WORKSPACE", workspace)
    with pytest.raises(ValueError, match="allowlist"):
        autonomous_tool_worker.dispatch({"operation": "run_command", "argv": ["/bin/sh", "-c", "true"]})
    with pytest.raises(ValueError, match="timeout"):
        autonomous_tool_worker.dispatch({
            "operation": "run_command", "argv": ["/usr/bin/python3", "-c", "print(1)"],
            "timeout_seconds": 121,
        })


def test_command_cwd_is_opened_without_path_re_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "inside").mkdir()
    monkeypatch.setattr(autonomous_tool_worker, "WORKSPACE", workspace)
    result = autonomous_tool_worker._run({
        "argv": ["/usr/bin/python3", "-c", "import os; print(os.getcwd())"],
        "cwd": "inside", "timeout_seconds": 5,
    })
    assert result["exit_code"] == 0
    assert str(workspace / "inside") in str(result["stdout"])
