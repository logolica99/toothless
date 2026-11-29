#!/usr/bin/env python3
"""Copy only the non-secret web owner/origin identity out of Telegram config once."""

from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path
from urllib.parse import urlsplit


def main() -> None:
    source = Path.home() / ".config/toothless/telegram.env"
    destination = Path.home() / ".config/toothless/web-runtime.env"
    parent = source.parent
    parent_info = parent.lstat()
    source_info = source.lstat()
    if (stat.S_ISLNK(parent_info.st_mode) or parent_info.st_uid != os.getuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise SystemExit("Private Toothless config directory is not owner-only.")
    if (stat.S_ISLNK(source_info.st_mode) or not stat.S_ISREG(source_info.st_mode)
            or source_info.st_uid != os.getuid() or stat.S_IMODE(source_info.st_mode) != 0o600):
        raise SystemExit("Existing Telegram config is not an owner-only regular file.")
    if destination.exists() or destination.is_symlink():
        raise SystemExit("Web runtime config already exists; refusing to overwrite it.")
    selected: dict[str, str] = {}
    for line in source.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"\s*(TOOTHLESS_TELEGRAM_OWNER_ID|TOOTHLESS_REMOTE_ORIGIN)\s*=\s*(.*?)\s*", line)
        if match:
            key, value = match.groups()
            if key in selected:
                raise SystemExit("Telegram config contains duplicate owner/origin settings.")
            selected[key] = value.strip("\"'")
    owner_id = selected.get("TOOTHLESS_TELEGRAM_OWNER_ID", "")
    if not owner_id.isdigit() or int(owner_id) <= 0:
        raise SystemExit("Configured web owner identity is invalid.")
    origin = selected.get("TOOTHLESS_REMOTE_ORIGIN", "")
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
        raise SystemExit("Configured web HTTPS origin is invalid.")
    content = (
        f"TOOTHLESS_WEB_OWNER_ID={owner_id}\n"
        f"TOOTHLESS_WEB_REMOTE_ORIGIN=https://{parsed.netloc.lower()}\n"
    )
    temporary = parent / f".web-runtime.env.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
        directory_fd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)
    print("Created private channel-independent web runtime config; no Telegram credential was copied.")


if __name__ == "__main__":
    main()
