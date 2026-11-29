#!/usr/bin/env bash
set -euo pipefail

# PREPARED, NOT APPROVED FOR EXECUTION. Installs root-owned guest files but
# deliberately leaves the broker socket and autonomous queue disabled.
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$script_dir/../.." && pwd)"
source "$script_dir/config.sh"
"$script_dir/preflight.sh"
readiness="$(cd "$repo_root" && PYTHONPATH="$repo_root" UV_CACHE_DIR=/tmp/toothless-uv-cache uv run --no-sync python -c 'import json; from nanobot.personal_agent.worker_readiness import worker_readiness; print(json.dumps(worker_readiness(),sort_keys=True))')"
[[ "$(printf '%s' "$readiness" | /usr/bin/python3 -c 'import json,sys; print("yes" if json.load(sys.stdin).get("worker_ready") is True else "no")')" == yes ]] || {
  printf 'Protected worker readiness is not fully verified; no deployment files were sent.\n' >&2
  exit 1
}
worker_state="$(tart get "$WORKER_VM_NAME" | awk 'NR == 2 { print tolower($NF) }')"
[[ "$worker_state" == running ]] || { printf 'Protected worker must be ready first.\n' >&2; exit 1; }
worker_ip="$(tart ip "$WORKER_VM_NAME")"
[[ "$worker_ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]
guest_host_key="$(tart exec "$WORKER_VM_NAME" sudo -n cat /etc/ssh/ssh_host_ed25519_key.pub)"
[[ "$guest_host_key" == ssh-ed25519\ * ]] || { printf 'Trusted guest host key is unavailable.\n' >&2; exit 1; }

known_hosts="$(mktemp "${TMPDIR:-/tmp}/toothless-autonomous-known-hosts.XXXXXX")"
remote_dir="/tmp/toothless-autonomous-$(/usr/bin/uuidgen | tr '[:upper:]' '[:lower:]')"
printf '%s %s\n' "$worker_ip" "$guest_host_key" > "$known_hosts"
chmod 0600 "$known_hosts"
ssh_options=(
  -F /dev/null -T -i "$HOME/.ssh/id_ed25519" -o IdentitiesOnly=yes -o IdentityAgent=none
  -o ForwardAgent=no -o ClearAllForwardings=yes -o BatchMode=yes -o PasswordAuthentication=no
  -o KbdInteractiveAuthentication=no -o PreferredAuthentications=publickey -o StrictHostKeyChecking=yes
  -o GlobalKnownHostsFile=/dev/null -o "UserKnownHostsFile=$known_hosts" -o ProxyCommand=none -o ProxyJump=none
)
cleanup() {
  rm -f "$known_hosts"
  ssh "${ssh_options[@]}" "admin@$worker_ip" "sudo -n rm -rf -- '$remote_dir'" >/dev/null 2>&1 || true
}
trap cleanup EXIT
ssh "${ssh_options[@]}" "admin@$worker_ip" "mkdir -m 0700 -- '$remote_dir'"
for item in autonomous_tool_broker.py autonomous_tool_worker.py autonomous_tool_mcp.py verify_autonomous_profile.py \
    toothless-autonomous-tool-broker.socket toothless-autonomous-tool-broker.service guest_install_autonomous_profile.sh \
    toothless-autonomous-tool-broker.tmpfiles.conf installer_safety.sh; do
  ssh "${ssh_options[@]}" "admin@$worker_ip" "tee '$remote_dir/$item' >/dev/null" < "$script_dir/$item"
done
for spec in "opencode_task_runner.py:$script_dir/opencode_task_runner.py" \
    "title.json:$script_dir/../opencode/phase05/title.json" \
    "autonomous.json:$script_dir/../opencode/phase05/autonomous.json"; do
  name="${spec%%:*}"
  source_file="${spec#*:}"
  ssh "${ssh_options[@]}" "admin@$worker_ip" "tee '$remote_dir/$name' >/dev/null" < "$source_file"
done

for spec in \
  "opencode_task_runner.py:$script_dir/opencode_task_runner.py" \
  "autonomous_tool_broker.py:$script_dir/autonomous_tool_broker.py" \
  "autonomous_tool_worker.py:$script_dir/autonomous_tool_worker.py" \
  "autonomous_tool_mcp.py:$script_dir/autonomous_tool_mcp.py" \
  "verify_autonomous_profile.py:$script_dir/verify_autonomous_profile.py" \
  "title.json:$script_dir/../opencode/phase05/title.json" \
  "autonomous.json:$script_dir/../opencode/phase05/autonomous.json" \
  "toothless-autonomous-tool-broker.service:$script_dir/toothless-autonomous-tool-broker.service" \
  "toothless-autonomous-tool-broker.socket:$script_dir/toothless-autonomous-tool-broker.socket" \
  "toothless-autonomous-tool-broker.tmpfiles.conf:$script_dir/toothless-autonomous-tool-broker.tmpfiles.conf" \
  "installer_safety.sh:$script_dir/installer_safety.sh"; do
  name="${spec%%:*}"
  source_file="${spec#*:}"
  expected="$(shasum -a 256 "$source_file" | awk '{print $1}')"
  actual="$(ssh "${ssh_options[@]}" "admin@$worker_ip" "sha256sum '$remote_dir/$name' | awk '{print \$1}'" | tr -d '\r')"
  [[ "$actual" == "$expected" ]] || { printf 'Staged hash mismatch: %s\n' "$name" >&2; exit 1; }
done
ssh "${ssh_options[@]}" "admin@$worker_ip" \
  "sudo -n bash '$remote_dir/guest_install_autonomous_profile.sh' '$remote_dir'"
printf 'Prepared candidate installed with rollback backup. The broker socket and website autonomous authorization remain disabled. No task or inference was started.\n'
