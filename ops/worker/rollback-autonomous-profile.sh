#!/usr/bin/env bash
set -euo pipefail

# PREPARED, NOT APPROVED FOR EXECUTION. Restores the exact pre-install files.
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$script_dir/config.sh"
"$script_dir/preflight.sh"
worker_state="$(tart get "$WORKER_VM_NAME" | awk 'NR == 2 { print tolower($NF) }')"
[[ "$worker_state" == running ]] || { printf 'Protected worker must be running for guest rollback.\n' >&2; exit 1; }
worker_ip="$(tart ip "$WORKER_VM_NAME")"
[[ "$worker_ip" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]
guest_host_key="$(tart exec "$WORKER_VM_NAME" sudo -n cat /etc/ssh/ssh_host_ed25519_key.pub)"
[[ "$guest_host_key" == ssh-ed25519\ * ]] || { printf 'Trusted guest host key is unavailable.\n' >&2; exit 1; }
known_hosts="$(mktemp "${TMPDIR:-/tmp}/toothless-autonomous-rollback-known-hosts.XXXXXX")"
remote_dir="/tmp/toothless-autonomous-rollback-$(/usr/bin/uuidgen | tr '[:upper:]' '[:lower:]')"
remote_script="$remote_dir/guest_rollback_autonomous_profile.sh"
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
ssh "${ssh_options[@]}" "admin@$worker_ip" "tee '$remote_script' >/dev/null" < "$script_dir/guest_rollback_autonomous_profile.sh"
ssh "${ssh_options[@]}" "admin@$worker_ip" "tee '$remote_dir/installer_safety.sh' >/dev/null" < "$script_dir/installer_safety.sh"
expected="$(shasum -a 256 "$script_dir/guest_rollback_autonomous_profile.sh" | awk '{print $1}')"
actual="$(ssh "${ssh_options[@]}" "admin@$worker_ip" "sha256sum '$remote_script' | awk '{print \$1}'" | tr -d '\r')"
[[ "$actual" == "$expected" ]] || { printf 'Staged rollback helper hash mismatch.\n' >&2; exit 1; }
expected="$(shasum -a 256 "$script_dir/installer_safety.sh" | awk '{print $1}')"
actual="$(ssh "${ssh_options[@]}" "admin@$worker_ip" "sha256sum '$remote_dir/installer_safety.sh' | awk '{print \$1}'" | tr -d '\r')"
[[ "$actual" == "$expected" ]] || { printf 'Staged installer safety helper hash mismatch.\n' >&2; exit 1; }
ssh "${ssh_options[@]}" "admin@$worker_ip" "sudo -n bash '$remote_script'"
printf 'Guest autonomous profile rollback completed; original files were restored and the backup was retained.\n'
