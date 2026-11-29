#!/usr/bin/env python3
"""Unprivileged tool implementation executed inside a per-call systemd sandbox."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

WORKSPACE = Path("/home/toothless-agent/workspace")
MAX_REQUEST = 16_384
MAX_RESULT = 48_000
MAX_FILE = 1_000_000
ALLOWED_COMMANDS = {
    "/usr/bin/python3", "/usr/bin/python3.12", "/usr/bin/bash", "/bin/bash",
    "/usr/bin/git", "/usr/bin/make", "/usr/bin/pytest",
}


def _parts(value: object, *, allow_root: bool = False) -> tuple[str, ...]:
    if not isinstance(value, str) or len(value) > 1024 or "\x00" in value:
        raise ValueError("invalid workspace path")
    if value == "" and allow_root:
        return ()
    if not value:
        raise ValueError("invalid workspace path")
    raw_parts = value.split("/")
    path = Path(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in raw_parts):
        raise ValueError("workspace path must be relative and normalized")
    if not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("workspace path must be relative and normalized")
    return path.parts


def _open_directory(parts: tuple[str, ...], *, create: bool = False) -> int:
    fd = os.open(WORKSPACE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                # Default workspace ACLs share new directories with the trusted
                # OpenCode owner while keeping the sandbox as the creator.
                os.mkdir(part, 0o770, dir_fd=fd)
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _parent_and_name(value: object, *, create: bool = False) -> tuple[int, str]:
    parts = _parts(value)
    return _open_directory(parts[:-1], create=create), parts[-1]


def _read(request: dict[str, Any]) -> dict[str, object]:
    parent, name = _parent_and_name(request.get("path"))
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RESULT - 1024:
                raise ValueError("file is not regular or exceeds the read limit")
            with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
                content = stream.read(MAX_RESULT)
            return {"content": content, "bytes": info.st_size}
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _write(request: dict[str, Any], *, edit: bool = False) -> dict[str, object]:
    parent, name = _parent_and_name(request.get("path"), create=True)
    if edit:
        old, new = request.get("old_text"), request.get("new_text")
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise ValueError("edit requires non-empty old_text and new_text")
        read_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            info = os.fstat(read_fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
                raise ValueError("edit target is not a regular bounded file")
            with os.fdopen(read_fd, "r", encoding="utf-8", closefd=False) as stream:
                current = stream.read(MAX_FILE + 1)
        finally:
            os.close(read_fd)
        if current.count(old) != 1:
            raise ValueError("edit match must occur exactly once")
        content = current.replace(old, new, 1)
    else:
        content = request.get("content")
        if not isinstance(content, str):
            raise ValueError("file content is invalid")
    if len(content.encode("utf-8")) > MAX_FILE:
        raise ValueError("file content is too large")
    temp_name = ".toothless-write-" + os.urandom(12).hex()
    try:
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o660, dir_fd=parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.rename(temp_name, name, src_dir_fd=parent, dst_dir_fd=parent)
        os.fsync(parent)
        return {"written": True, "bytes": len(content.encode("utf-8"))}
    finally:
        try:
            os.unlink(temp_name, dir_fd=parent)
        except FileNotFoundError:
            pass
        os.close(parent)


def _list(request: dict[str, Any]) -> dict[str, object]:
    parts = _parts(request.get("path", ""), allow_root=True)
    fd = _open_directory(parts)
    try:
        entries = []
        for name in sorted(os.listdir(fd))[:500]:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                continue
            entries.append({"name": name, "kind": "directory" if stat.S_ISDIR(info.st_mode) else "file"})
        return {"entries": entries}
    finally:
        os.close(fd)


def _run(request: dict[str, Any]) -> dict[str, object]:
    argv = request.get("argv")
    if (not isinstance(argv, list) or not argv or len(argv) > 64
            or not all(isinstance(arg, str) and len(arg) <= 4096 and "\x00" not in arg for arg in argv)
            or argv[0] not in ALLOWED_COMMANDS):
        raise ValueError("command is not in the bounded local-command allowlist")
    cwd_parts = _parts(request.get("cwd", ""), allow_root=True)
    cwd_fd = _open_directory(cwd_parts)
    timeout = request.get("timeout_seconds", 30)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 120:
        raise ValueError("command timeout is outside the allowed range")
    started = time.monotonic()
    try:
        result = subprocess.run(
            argv, cwd=WORKSPACE, pass_fds=(cwd_fd,), preexec_fn=lambda: os.fchdir(cwd_fd),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False, env={"PATH": "/usr/bin:/bin", "HOME": str(WORKSPACE), "LANG": "C.UTF-8"},
        )
    finally:
        os.close(cwd_fd)
    stdout, stderr = result.stdout[:MAX_RESULT], result.stderr[:MAX_RESULT]
    return {
        "exit_code": result.returncode, "stdout": stdout.decode("utf-8", "replace"),
        "stderr": stderr.decode("utf-8", "replace"), "duration_ms": round((time.monotonic() - started) * 1000),
        "truncated": len(result.stdout) > MAX_RESULT or len(result.stderr) > MAX_RESULT,
    }


def dispatch(request: object) -> dict[str, object]:
    if not isinstance(request, dict) or set(request) - {"operation", "path", "content", "old_text", "new_text", "argv", "cwd", "timeout_seconds"}:
        raise ValueError("request has invalid fields")
    data = cast(dict[str, Any], request)
    operation = data.get("operation")
    if operation == "list_files":
        return _list(data)
    if operation == "read_file":
        return _read(data)
    if operation == "write_file":
        return _write(data)
    if operation == "edit_file":
        return _write(data, edit=True)
    if operation == "run_command":
        return _run(data)
    raise ValueError("operation is not supported")


def main() -> int:
    raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
    try:
        if len(raw) > MAX_REQUEST:
            raise ValueError("request exceeds size limit")
        result = dispatch(json.loads(raw))
        encoded = json.dumps({"ok": True, "result": result}, separators=(",", ":")).encode()
    except (ValueError, OSError, UnicodeError, json.JSONDecodeError, subprocess.SubprocessError) as exc:
        encoded = json.dumps({"ok": False, "error": str(exc)[:200]}, separators=(",", ":")).encode()
    sys.stdout.buffer.write(encoded[:MAX_RESULT] + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
