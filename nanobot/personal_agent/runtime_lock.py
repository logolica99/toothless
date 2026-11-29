"""Cross-service singleton guard for the one durable execution dispatcher."""

from __future__ import annotations

import fcntl
import os
import stat
from pathlib import Path


def _acquire_private_lock(target: Path, label: str) -> int:
    parent = target.parent
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent_info = parent.lstat()
    if (stat.S_ISLNK(parent_info.st_mode) or not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.getuid() or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise PermissionError(f"{label} lock directory must be owner-only (0700)")
    descriptor = os.open(target, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        os.close(descriptor)
        raise PermissionError(f"{label} lock must be an owner-only regular file (0600)")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise RuntimeError(f"another Toothless process already owns the {label}") from None
    return descriptor


def acquire_dispatcher_lock(path: Path | None = None) -> int:
    """Acquire the shared core/legacy-controller lock; caller closes the returned fd."""
    target = path or Path.home() / ".local/share/toothless/worker/dispatcher.lock"
    return _acquire_private_lock(target, "execution dispatcher")


def acquire_web_lock(path: Path | None = None) -> int:
    """Acquire the standalone website singleton lock; caller closes the returned fd."""
    target = path or Path.home() / ".local/share/toothless/web/web.lock"
    return _acquire_private_lock(target, "private web service")
