"""Private, channel-independent configuration shared by core and web services."""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_ALLOWED = {
    "TOOTHLESS_WEB_OWNER_ID", "TOOTHLESS_WEB_REMOTE_ORIGIN", "TOOTHLESS_WEB_HOST_STATE_DB",
    "TOOTHLESS_WEB_TASK_DB", "TOOTHLESS_CORE_EXECUTION_DB",
    "TOOTHLESS_VM_AUTONOMOUS_MAX_SECONDS", "TOOTHLESS_VM_AUTONOMOUS_IDLE_SECONDS",
    "TOOTHLESS_VM_AUTONOMOUS_POLL_SECONDS", "TOOTHLESS_VM_AUTONOMOUS_STALL_GRACE_SECONDS",
}
_ASSIGNMENT = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


@dataclass(frozen=True, slots=True)
class WebRuntimeConfig:
    owner_id: int
    remote_origin: str
    host_state_db: Path
    task_db: Path
    execution_db: Path
    vm_autonomous_max_seconds: int = 7200
    vm_autonomous_idle_seconds: int = 300
    vm_autonomous_poll_seconds: int = 7
    vm_autonomous_stall_grace_seconds: int = 90

    @classmethod
    def load(cls, path: Path | None = None) -> WebRuntimeConfig:
        configured = os.environ.get("TOOTHLESS_WEB_RUNTIME_CONFIG")
        target = path or (Path(configured).expanduser() if configured else
                          Path.home() / ".config/toothless/web-runtime.env")
        values = cls._read(target)
        owner_raw = values.get("TOOTHLESS_WEB_OWNER_ID", "")
        if not owner_raw.isdigit() or int(owner_raw) <= 0:
            raise ValueError("web runtime owner identity is missing or invalid")
        origin = values.get("TOOTHLESS_WEB_REMOTE_ORIGIN", "")
        try:
            parsed = urlsplit(origin)
            valid_origin = (
                parsed.scheme == "https" and bool(parsed.hostname)
                and parsed.hostname.lower().endswith(".ts.net")
                and parsed.username is None and parsed.password is None and parsed.port is None
                and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment
            )
        except ValueError:
            valid_origin = False
        if not valid_origin:
            raise ValueError("web runtime HTTPS origin is invalid")
        data_dir = Path.home() / ".local/share/toothless/telegram"
        worker_dir = Path.home() / ".nanobot/worker"
        paths = (
            _absolute_path(values.get("TOOTHLESS_WEB_HOST_STATE_DB"), data_dir / "updates.sqlite3"),
            _absolute_path(values.get("TOOTHLESS_WEB_TASK_DB"), data_dir / "tasks.sqlite3"),
            _absolute_path(values.get("TOOTHLESS_CORE_EXECUTION_DB"), worker_dir / "executions.sqlite3"),
        )
        for database in paths:
            _validate_existing_database(database)
        limits = (
            _bounded_int(values, "TOOTHLESS_VM_AUTONOMOUS_MAX_SECONDS", 7200, 60, 7200),
            _bounded_int(values, "TOOTHLESS_VM_AUTONOMOUS_IDLE_SECONDS", 300, 60, 3600),
            _bounded_int(values, "TOOTHLESS_VM_AUTONOMOUS_POLL_SECONDS", 7, 5, 10),
            _bounded_int(values, "TOOTHLESS_VM_AUTONOMOUS_STALL_GRACE_SECONDS", 90, 30, 600),
        )
        return cls(
            int(owner_raw), f"https://{parsed.netloc.lower()}",
            *paths, *limits,
        )

    @staticmethod
    def _read(path: Path) -> dict[str, str]:
        parent = path.parent
        parent_info = parent.lstat()
        info = path.lstat()
        if (stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode)
                or parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700):
            raise PermissionError("web runtime configuration directory must be owner-only (0700)")
        if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096):
            raise PermissionError("web runtime configuration file must be owner-only (0600)")
        result: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.startswith("#"):
                continue
            match = _ASSIGNMENT.fullmatch(line)
            if not match or match.group(1) not in _ALLOWED or match.group(1) in result:
                raise ValueError("web runtime configuration contains an unsupported or duplicate setting")
            result[match.group(1)] = match.group(2)
        return result


def _absolute_path(value: str | None, default: Path) -> Path:
    target = Path(value).expanduser() if value else default
    if not target.is_absolute():
        raise ValueError("web runtime database paths must be absolute")
    return target


def _bounded_int(values: dict[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = values.get(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError(f"{name} must be an integer in the reviewed range")
    value = int(raw)
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in the reviewed range")
    return value


def _validate_existing_database(path: Path) -> None:
    try:
        parent = path.parent.lstat()
        info = path.lstat()
    except FileNotFoundError as exc:
        raise FileNotFoundError("configured runtime database is missing; refusing to create a replacement") from exc
    if (stat.S_ISLNK(parent.st_mode) or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077):
        raise PermissionError("runtime database directory must be owner-only")
    if (stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
        raise PermissionError("runtime database must be an owner-only regular file")
