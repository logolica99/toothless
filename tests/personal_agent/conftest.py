"""Isolate personal-agent tests from the owner's live Toothless runtime."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest


def pytest_configure(config: Any) -> None:
    runtime = tempfile.TemporaryDirectory(prefix="tl-pa-", dir="/tmp")
    root = Path(runtime.name)
    home = root / "bootstrap-home"
    home.mkdir(mode=0o700)
    config._toothless_test_runtime = runtime
    config._toothless_test_runtime_root = root

    # Never inherit credentials, live database paths, worker endpoints, or
    # user-level socket/config overrides into deterministic personal-agent tests.
    for name in tuple(os.environ):
        if name.startswith("TOOTHLESS_"):
            os.environ.pop(name)
    os.environ["HOME"] = str(home)


@pytest.fixture(autouse=True)
def isolate_toothless_runtime(request: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = Path(request.config._toothless_test_runtime_root)
    name = hashlib.sha256(request.node.nodeid.encode()).hexdigest()[:12]
    runtime = root / name
    home = runtime / "home"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOOTHLESS_DISPATCHER_SOCKET", str(runtime / "dispatcher.sock"))
    monkeypatch.setenv("TOOTHLESS_TELEGRAM_DB", str(home / ".local/share/toothless/telegram/updates.sqlite3"))
    monkeypatch.setenv("TOOTHLESS_TASK_DB", str(home / ".local/share/toothless/telegram/tasks.sqlite3"))
    monkeypatch.setenv("TOOTHLESS_EXECUTION_DB", str(home / ".local/share/toothless/worker/executions.sqlite3"))
    monkeypatch.setenv("TOOTHLESS_TELEGRAM_ENV_FILE", str(home / ".config/toothless/telegram.env"))
    monkeypatch.setenv("TOOTHLESS_WEB_CONSOLE_CONFIG", str(home / ".config/toothless/web-console.env"))
    monkeypatch.setenv("TOOTHLESS_LOG_DIR", str(home / ".local/share/toothless/telegram/logs"))


def pytest_unconfigure(config: Any) -> None:
    runtime = getattr(config, "_toothless_test_runtime", None)
    if runtime is not None:
        runtime.cleanup()
