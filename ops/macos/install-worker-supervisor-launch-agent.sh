#!/usr/bin/env bash

set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python_path="$repo_root/.venv/bin/python"
agent_dir="$HOME/Library/LaunchAgents"
state_dir="$HOME/.local/share/toothless/worker"
label="com.toothless.protected-worker-supervisor"
plist_path="$agent_dir/$label.plist"
uid="$(id -u)"

[[ -x "$python_path" ]] || { printf 'Missing documented project interpreter: %s\n' "$python_path" >&2; exit 1; }
[[ -x "$repo_root/ops/worker/start.sh" && -x "$repo_root/ops/worker/shutdown.sh" ]] || {
  printf 'Protected worker lifecycle scripts must be executable.\n' >&2
  exit 1
}
mkdir -p "$agent_dir" "$state_dir"
chmod 700 "$agent_dir" "$state_dir"

python3 - "$plist_path" "$repo_root" "$python_path" "$state_dir" <<'PY'
import os
import plistlib
import sys
import tempfile

destination, repo, python, state = sys.argv[1:]
label = "com.toothless.protected-worker-supervisor"
document = {
    "Label": label,
    "ProgramArguments": [
        python, "-m", "nanobot.personal_agent.worker_supervisor",
        "--start-script", os.path.join(repo, "ops/worker/start.sh"),
        "--shutdown-script", os.path.join(repo, "ops/worker/shutdown.sh"),
    ],
    "WorkingDirectory": repo,
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 30,
    "ProcessType": "Background",
    "Umask": 63,
    "LimitLoadToSessionType": "Aqua",
    "EnvironmentVariables": {
        "HOME": os.path.expanduser("~"),
        "PATH": "/usr/local/bin:/opt/homebrew/bin:/Volumes/toothless/Tools/bin:/usr/bin:/usr/sbin:/bin:/sbin",
        "PYTHONUNBUFFERED": "1",
    },
    "StandardOutPath": "/dev/null",
    "StandardErrorPath": "/dev/null",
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

if launchctl print "gui/$uid/$label" >/dev/null 2>&1; then
  launchctl bootout "gui/$uid/$label"
fi
launchctl bootstrap "gui/$uid" "$plist_path"
launchctl print "gui/$uid/$label" >/dev/null
printf 'Installed the user-scoped protected worker supervisor. The existing owner availability policy was preserved.\n'
