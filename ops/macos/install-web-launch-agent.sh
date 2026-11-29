#!/usr/bin/env bash

set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python_path="$repo_root/.venv/bin/python"
runtime_config="$HOME/.config/toothless/web-runtime.env"
state_dir="$HOME/.local/share/toothless/web"
agent_dir="$HOME/Library/LaunchAgents"
label="com.toothless.web"
plist_path="$agent_dir/$label.plist"
uid="$(id -u)"

[[ -x "$python_path" ]] || { printf 'Missing project interpreter: %s\n' "$python_path" >&2; exit 1; }
[[ -f "$runtime_config" && ! -L "$runtime_config" ]] || { printf 'Missing channel-independent web runtime configuration.\n' >&2; exit 1; }
[[ "$(stat -f '%Lp' "$runtime_config")" == '600' ]] || { printf 'Web runtime configuration must have mode 0600.\n' >&2; exit 1; }
PYTHONPATH="$repo_root" "$python_path" - <<'PY'
from nanobot.personal_agent.web_console_config import WebConsoleConfig
from nanobot.personal_agent.web_runtime_config import WebRuntimeConfig
try:
    WebRuntimeConfig.load()
    config = WebConsoleConfig()
    if not config.get_dsn():
        raise ValueError("database connection is unavailable")
    config.create_ssl_context()
except Exception as exc:
    raise SystemExit(f"Runtime config preflight failed ({type(exc).__name__}).") from None
PY
if pgrep -f '[n]anobot.personal_agent.telegram_controller' >/dev/null; then
  printf 'The Telegram controller still owns the website child; stop it only as part of the approved cutover.\n' >&2
  exit 75
fi
if pgrep -f '[n]anobot.personal_agent.memory_explorer' >/dev/null; then
  printf 'A Memory Explorer process is already running; refusing a duplicate listener.\n' >&2
  exit 75
fi
mkdir -p "$agent_dir" "$state_dir/logs"
chmod 700 "$agent_dir" "$state_dir" "$state_dir/logs"

python3 - "$plist_path" "$repo_root" "$python_path" "$runtime_config" "$state_dir" <<'PY'
import os
import plistlib
import sys
import tempfile

destination, repo, python, config, state = sys.argv[1:]
label = "com.toothless.web"
document = {
    "Label": label,
    "ProgramArguments": [python, "-m", "nanobot.personal_agent.memory_explorer", "--managed", "--web-runtime"],
    "WorkingDirectory": repo,
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 5,
    "ProcessType": "Background",
    "Umask": 63,
    "LimitLoadToSessionType": "Aqua",
    "EnvironmentVariables": {
        "HOME": os.path.expanduser("~"),
        "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin",
        "PYTHONUNBUFFERED": "1",
        "TOOTHLESS_WEB_RUNTIME_CONFIG": config,
        "TOOTHLESS_WEB_CONSOLE_CONFIG": os.path.join(os.path.expanduser("~"), ".config/toothless/web-console.env"),
        "TOOTHLESS_LOG_DIR": os.path.join(state, "logs"),
    },
    "StandardOutPath": os.path.join(state, "logs/web.stdout.log"),
    "StandardErrorPath": os.path.join(state, "logs/web.stderr.log"),
}
fd, temporary = tempfile.mkstemp(prefix=f".{label}.", dir=os.path.dirname(destination))
try:
    with os.fdopen(fd, "wb") as stream:
        plistlib.dump(document, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, destination)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY

launchctl bootstrap "gui/$uid" "$plist_path"
launchctl print "gui/$uid/$label" >/dev/null
printf 'Installed %s on 127.0.0.1:8768. It has no dependency on Telegram polling.\n' "$label"
