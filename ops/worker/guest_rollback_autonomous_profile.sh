#!/usr/bin/env bash
set -euo pipefail

[[ "$(id -u)" -eq 0 ]] || { printf 'Run this guest rollback as root.\n' >&2; exit 1; }
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[[ -f "$script_dir/installer_safety.sh" && ! -L "$script_dir/installer_safety.sh" ]] || {
  printf 'Rollback safety helper is missing.\n' >&2
  exit 1
}
source "$script_dir/installer_safety.sh"
pointer=/var/lib/toothless/autonomous-profile-rollback-path
state_parent_mode="$(stat -c '%a' /var/lib/toothless 2>/dev/null || true)"
[[ -d /var/lib/toothless && ! -L /var/lib/toothless && "$(stat -c '%u' /var/lib/toothless)" == 0 ]] \
  && (( (8#$state_parent_mode & 8#022) == 0 )) || {
  printf 'Rollback-state parent is not root-owned or is group/world writable.\n' >&2
  exit 1
}
[[ -f "$pointer" && ! -L "$pointer" && "$(stat -c '%u:%a' "$pointer")" == "0:600" ]] || {
  printf 'No owner-protected autonomous profile rollback record exists.\n' >&2
  exit 1
}
backup_root="$(< "$pointer")"
[[ "$backup_root" =~ ^/var/lib/toothless/autonomous-profile-backups/[0-9]{8}T[0-9]{6}Z-[0-9]+$ && -d "$backup_root" && ! -L "$backup_root" ]] || {
  printf 'The rollback backup path is invalid.\n' >&2
  exit 1
}
[[ "$(stat -c '%u:%a' "$(dirname "$backup_root")")" == "0:700" \
  && "$(stat -c '%u:%a' "$backup_root")" == "0:700" ]] || {
  printf 'Rollback backup directory permissions are unsafe.\n' >&2
  exit 1
}
manifest="$backup_root/manifest"
[[ -f "$manifest" && ! -L "$manifest" && "$(stat -c '%u:%a' "$manifest")" == "0:600" ]] || {
  printf 'The rollback manifest is unavailable or has unsafe permissions.\n' >&2
  exit 1
}
workspace=/home/toothless-agent/workspace
autonomous_uid=""
if getent passwd toothless-autonomous >/dev/null; then autonomous_uid="$(id -u toothless-autonomous)"; fi
[[ -f "$backup_root/workspace.acl" && ! -L "$backup_root/workspace.acl" ]] || {
  printf 'Workspace ACL rollback record is missing; refusing partial rollback.\n' >&2
  exit 1
}
rollback_disable_socket() {
  toothless_systemd_disable_if_loaded toothless-autonomous-tool-broker.socket
}
rollback_workspace_owner() {
  if getent passwd toothless-autonomous >/dev/null; then
  autonomous_uid="$(id -u toothless-autonomous)"
    find -P "$workspace" -xdev -uid "$autonomous_uid" -exec chown --no-dereference toothless-agent:admin {} + || return $?
    setfacl -R -x u:toothless-autonomous "$workspace" >/dev/null 2>&1 || return $?
    setfacl -R -d -x u:toothless-autonomous "$workspace" >/dev/null 2>&1 || return $?
  fi
}
rollback_workspace_acl() {
  setfacl --restore="$backup_root/workspace.acl"
}
rollback_files() {
  while read -r state target; do
    case "$target" in
      /usr/local/libexec/toothless/opencode-task-runner|/usr/local/libexec/toothless/autonomous-tool-broker|\
      /usr/local/libexec/toothless/autonomous-tool-worker|/usr/local/libexec/toothless/autonomous-tool-mcp|\
      /usr/local/libexec/toothless/verify-autonomous-profile|/etc/toothless/opencode-title.json|\
      /etc/toothless/opencode-autonomous.json|/etc/toothless/autonomous-security-verified.json|\
      /etc/systemd/system/toothless-autonomous-tool-broker.service|/etc/systemd/system/toothless-autonomous-tool-broker.socket|\
      /etc/tmpfiles.d/toothless-autonomous-tool-broker.conf) ;;
      *) return 1 ;;
    esac
    case "$state" in
      present)
        source="$backup_root/present/${target#/}"
        [[ -e "$source" || -L "$source" ]] || { printf 'Backup object missing: %s\n' "$target" >&2; return 1; }
        rm -rf -- "$target" || return $?
        mkdir -p "$(dirname "$target")" || return $?
        cp -a "$source" "$target" || return $?
        ;;
      absent) rm -f -- "$target" || return $? ;;
      *) printf 'Invalid rollback manifest entry.\n' >&2; return 1 ;;
    esac
  done < "$manifest"
}
rollback_systemd() {
  systemctl daemon-reload || return $?
  toothless_systemd_reset_failed_if_applicable toothless-autonomous-tool-broker.service || return $?
  toothless_systemd_reset_failed_if_applicable toothless-autonomous-tool-broker.socket || return $?
}
rollback_runtime_directory() {
  local runtime_dir=/run/toothless-autonomous-tool socket_path=/run/toothless-autonomous-tool/broker.sock
  local tmpfiles_config=/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf metadata state
  state="$(awk -v path="$tmpfiles_config" '$2 == path { print $1 }' "$manifest")"
  if [[ "$state" != present && ( -e "$tmpfiles_config" || -L "$tmpfiles_config" ) ]]; then
    [[ -f "$tmpfiles_config" && ! -L "$tmpfiles_config" \
      && "$(stat -c '%u:%g:%a' "$tmpfiles_config")" == "0:0:644" \
      && "$(sha256sum "$tmpfiles_config" | awk '{print $1}')" == "3548c0944f6f9dbd70a360e1a1bfd1b3cdd58826cf85e18382a64317482a9ade" ]] || {
      printf 'Rollback verification failed: broker tmpfiles configuration metadata is unexpected.\n' >&2
      return 1
    }
    rm -f -- "$tmpfiles_config" || return $?
  fi
  if [[ -L "$runtime_dir" ]]; then
    printf 'Rollback verification failed: broker runtime directory became a symlink.\n' >&2
    return 1
  fi
  if [[ -S "$socket_path" ]]; then
    metadata="$(stat -c '%u:%g:%a' "$socket_path")" || return $?
    [[ "$metadata" == "0:$(getent group toothless-agent | cut -d: -f3):660" ]] || {
      printf 'Rollback verification failed: broker socket metadata is unexpected.\n' >&2
      return 1
    }
    rm -f -- "$socket_path" || return $?
  elif [[ -e "$socket_path" ]]; then
    printf 'Rollback verification failed: broker socket path is not a socket.\n' >&2
    return 1
  fi
  if [[ -d "$runtime_dir" ]]; then
    rmdir -- "$runtime_dir" 2>/dev/null || {
      printf 'Rollback verification failed: broker runtime directory is not empty.\n' >&2
      return 1
    }
  fi
}
rollback_user() {
  if getent passwd toothless-autonomous >/dev/null; then userdel toothless-autonomous || return $?; fi
}
rollback_group() {
  if getent group toothless-autonomous >/dev/null; then groupdel toothless-autonomous || return $?; fi
}
rollback_verify() {
  socket_load_state="$(toothless_systemd_load_state toothless-autonomous-tool-broker.socket)" || return $?
  socket_active=inactive
  socket_enablement=not-found
  if [[ "$socket_load_state" == loaded ]]; then
    socket_active="$(systemctl show -p ActiveState --value toothless-autonomous-tool-broker.socket)" || return $?
    socket_enablement="$(systemctl show -p UnitFileState --value toothless-autonomous-tool-broker.socket)" || return $?
  fi
  if [[ "$socket_active" != inactive || "$socket_enablement" == enabled \
      || "$socket_enablement" == enabled-runtime || "$socket_enablement" == linked || "$socket_enablement" == linked-runtime ]]; then
    printf 'Rollback verification failed: broker socket is active or enabled.\n' >&2
    return 1
  fi
  if getent passwd toothless-autonomous >/dev/null || getent group toothless-autonomous >/dev/null; then
    printf 'Rollback verification failed: dedicated identity remains.\n' >&2
    return 1
  fi
  if pgrep -f '^/usr/bin/python3 /usr/local/libexec/toothless/autonomous-tool-broker$' >/dev/null; then
    printf 'Rollback verification failed: an autonomous broker process remains.\n' >&2
    return 1
  else
    process_status=$?
    [[ "$process_status" -eq 1 ]] || return "$process_status"
  fi
  while read -r state target; do
    case "$target" in
      /usr/local/libexec/toothless/opencode-task-runner|/usr/local/libexec/toothless/autonomous-tool-broker|\
      /usr/local/libexec/toothless/autonomous-tool-worker|/usr/local/libexec/toothless/autonomous-tool-mcp|\
      /usr/local/libexec/toothless/verify-autonomous-profile|/etc/toothless/opencode-title.json|\
      /etc/toothless/opencode-autonomous.json|/etc/toothless/autonomous-security-verified.json|\
      /etc/systemd/system/toothless-autonomous-tool-broker.service|/etc/systemd/system/toothless-autonomous-tool-broker.socket|\
      /etc/tmpfiles.d/toothless-autonomous-tool-broker.conf) ;;
      *) return 1 ;;
    esac
    if [[ "$state" == absent ]]; then
      [[ ! -e "$target" && ! -L "$target" ]] || { printf 'Rollback verification failed: expected absent %s.\n' "$target" >&2; return 1; }
    elif [[ "$state" == present ]]; then
      source_path="$backup_root/present/${target#/}"
      [[ -f "$source_path" && -f "$target" ]] || return 1
      cmp -s -- "$source_path" "$target" || { printf 'Rollback verification failed: content mismatch for %s.\n' "$target" >&2; return 1; }
      [[ "$(stat -c '%u:%g:%a' "$source_path")" == "$(stat -c '%u:%g:%a' "$target")" ]] || return 1
    else
      return 1
    fi
  done < "$manifest"
  if ! grep -Fq "present /etc/tmpfiles.d/toothless-autonomous-tool-broker.conf" "$manifest"; then
    [[ ! -e /etc/tmpfiles.d/toothless-autonomous-tool-broker.conf \
      && ! -L /etc/tmpfiles.d/toothless-autonomous-tool-broker.conf ]] || return 1
  fi
  [[ ! -e /etc/toothless/autonomous-security-verified.json && ! -L /etc/toothless/autonomous-security-verified.json ]] || return 1
  toothless_verify_restored_acl "$workspace" "$backup_root/workspace.acl" || return $?
}
if toothless_run_rollback_steps rollback_disable_socket rollback_workspace_owner rollback_workspace_acl \
    rollback_files rollback_systemd rollback_runtime_directory rollback_user rollback_group rollback_verify; then
  toothless_run_required rollback_pointer_remove rm -f -- "$pointer"
else
  printf 'ROLLBACK_INCOMPLETE backup=%s; rollback pointer retained for recovery.\n' "$backup_root" >&2
  exit 1
fi
printf 'Restored the prior runner/title files and removed/restored only the Phase 09.1.9 broker profile. Backup retained at %s\n' "$backup_root"
