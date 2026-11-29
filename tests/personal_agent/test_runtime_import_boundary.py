from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_core_and_web_entrypoints_import_without_telegram_runtime() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import nanobot.personal_agent.core_runtime; "
            "assert 'nanobot.personal_agent.telegram_controller' not in sys.modules; "
            "import nanobot.personal_agent.memory_explorer; "
            "assert 'nanobot.personal_agent.telegram_controller' not in sys.modules",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_one_time_config_migration_does_not_copy_telegram_token(tmp_path: Path) -> None:
    config_dir = tmp_path / ".config/toothless"
    config_dir.mkdir(parents=True, mode=0o700)
    source = config_dir / "telegram.env"
    source.write_text(
        "TOOTHLESS_TELEGRAM_BOT_TOKEN=do-not-copy-this\n"
        "TOOTHLESS_TELEGRAM_OWNER_ID=42\n"
        "TOOTHLESS_REMOTE_ORIGIN=https://machine.tailnet.ts.net\n",
        encoding="utf-8",
    )
    source.chmod(0o600)
    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    result = subprocess.run(
        [sys.executable, str(ROOT / "ops/macos/prepare-web-runtime-config.py")],
        check=False, capture_output=True, text=True, timeout=10, env=env,
    )

    destination = config_dir / "web-runtime.env"
    assert result.returncode == 0, result.stderr
    assert "do-not-copy-this" not in result.stdout
    assert destination.stat().st_mode & 0o777 == 0o600
    content = destination.read_text(encoding="utf-8")
    assert "TOOTHLESS_WEB_OWNER_ID=42" in content
    assert "https://machine.tailnet.ts.net" in content
    assert "do-not-copy-this" not in content
