#!/usr/bin/env bash
set -euo pipefail

[[ "$(id -u)" -eq 0 ]] || { printf 'Run this guest installer as root.\n' >&2; exit 1; }
stage_dir="${1:-}"
[[ "$stage_dir" =~ ^/tmp/toothless-autonomous-[a-z0-9-]+$ && -d "$stage_dir" && ! -L "$stage_dir" ]] || {
  printf 'Invalid staged autonomous profile directory.\n' >&2
  exit 1
}
[[ -f "$stage_dir/installer_safety.sh" && ! -L "$stage_dir/installer_safety.sh" ]] || {
  printf 'Installer safety helper is missing from the staged deployment.\n' >&2
  exit 1
}
[[ -f "$stage_dir/toothless-autonomous-tool-broker.tmpfiles.conf" && ! -L "$stage_dir/toothless-autonomous-tool-broker.tmpfiles.conf" ]] || {
  printf 'Broker runtime-directory configuration is missing from the staged deployment.\n' >&2
  exit 1
}
source "$stage_dir/installer_safety.sh"
socket_unit=/etc/systemd/system/toothless-autonomous-tool-broker.socket
service_unit=/etc/systemd/system/toothless-autonomous-tool-broker.service
tmpfiles_config=/etc/tmpfiles.d/toothless-autonomous-tool-broker.conf
workspace=/home/toothless-agent/workspace
install_paths=(
  /usr/local/libexec/toothless/opencode-task-runner
  /usr/local/libexec/toothless/autonomous-tool-broker
  /usr/local/libexec/toothless/autonomous-tool-worker
  /usr/local/libexec/toothless/autonomous-tool-mcp
  /usr/local/libexec/toothless/verify-autonomous-profile
  /etc/toothless/opencode-title.json
  /etc/toothless/opencode-autonomous.json
  "$service_unit"
  "$socket_unit"
  "$tmpfiles_config"
  /etc/toothless/autonomous-security-verified.json
)
systemctl is-active --quiet toothless-autonomous-tool-broker.socket && {
  printf 'The autonomous broker socket is active; refusing to replace a live profile.\n' >&2
  exit 1
}
if systemctl is-enabled --quiet toothless-autonomous-tool-broker.socket; then
  printf 'The autonomous broker socket is enabled; refusing profile installation.\n' >&2
  exit 1
fi
pointer=/var/lib/toothless/autonomous-profile-rollback-path
[[ ! -e "$pointer" && ! -L "$pointer" ]] || {
  printf 'A prior autonomous-profile rollback record exists; restore that baseline before creating a new snapshot.\n' >&2
  exit 1
}
command -v getfacl >/dev/null && command -v setfacl >/dev/null || {
  printf 'The guest ACL tools are missing; no package installation was authorized, so installation stopped.\n' >&2
  exit 1
}
[[ -d "$workspace" && ! -L "$workspace" ]]
command -v findmnt >/dev/null || { printf 'findmnt is required to verify workspace mount boundaries.\n' >&2; exit 1; }
workspace_mounts="$(findmnt --submounts --noheadings --output TARGET --target "$workspace")" || {
  printf 'Workspace mount topology could not be checked.\n' >&2
  exit 1
}
if printf '%s\n' "$workspace_mounts" \
    | awk -v root="$workspace" '$0 == root || index($0, root "/") == 1 { found=1 } END { exit !found }'; then
  printf 'A nested mount exists inside the workspace; refusing to expose it to autonomous tools.\n' >&2
  exit 1
fi
if find -P "$workspace" -xdev -type f -links +1 -print -quit | grep -q .; then
  printf 'The workspace contains a hard-linked file; clean it before autonomous profile installation.\n' >&2
  exit 1
fi
! getent passwd toothless-autonomous >/dev/null && ! getent group toothless-autonomous >/dev/null || {
  printf 'The dedicated sandbox account already exists; refusing to adopt an unreviewed identity.\n' >&2
  exit 1
}
  toothless_run_required unit_syntax_preflight systemd-analyze verify \
    "$stage_dir/toothless-autonomous-tool-broker.socket" "$stage_dir/toothless-autonomous-tool-broker.service" || return $?
  toothless_run_required tmpfiles_syntax_preflight systemd-tmpfiles --create --dry-run \
    "$stage_dir/toothless-autonomous-tool-broker.tmpfiles.conf" || return $?
  toothless_run_required python_syntax_preflight /usr/bin/python3 -m py_compile \
    "$stage_dir/autonomous_tool_broker.py" "$stage_dir/autonomous_tool_worker.py" \
    "$stage_dir/autonomous_tool_mcp.py" "$stage_dir/opencode_task_runner.py" \
    "$stage_dir/verify_autonomous_profile.py" || return $?

backup_root="/var/lib/toothless/autonomous-profile-backups/$(date -u +%Y%m%dT%H%M%SZ)-$$"
state_parent_mode="$(stat -c '%a' /var/lib/toothless 2>/dev/null || true)"
[[ -d /var/lib/toothless && ! -L /var/lib/toothless && "$(stat -c '%u' /var/lib/toothless)" == 0 ]] \
  && (( (8#$state_parent_mode & 8#022) == 0 )) || {
  printf 'Rollback-state parent must be root-owned and not group/world writable.\n' >&2
  exit 1
}
backup_parent=/var/lib/toothless/autonomous-profile-backups
if [[ ! -e "$backup_parent" ]]; then install -d -o root -g root -m 0700 "$backup_parent"; fi
[[ -d "$backup_parent" && ! -L "$backup_parent" && "$(stat -c '%u:%a' "$backup_parent")" == "0:700" ]] || {
  printf 'Autonomous profile backup directory has unsafe ownership or permissions.\n' >&2
  exit 1
}
mkdir -m 0700 "$backup_root"
mkdir -m 0700 "$backup_root/present" "$backup_root/absent"
manifest="$backup_root/manifest"
: > "$manifest"
for target in "${install_paths[@]}"; do
  if [[ -e "$target" || -L "$target" ]]; then
    backup_path="$backup_root/present/${target#/}"
    mkdir -p "$(dirname "$backup_path")"
    cp -a "$target" "$backup_path"
    printf 'present %s\n' "$target" >> "$manifest"
  else
    printf 'absent %s\n' "$target" >> "$manifest"
  fi
done
chmod 0600 "$manifest"
getfacl -R -p "$workspace" > "$backup_root/workspace.acl"
chmod 0600 "$backup_root/workspace.acl"
pointer=/var/lib/toothless/autonomous-profile-rollback-path
pointer_tmp="$(mktemp /var/lib/toothless/.autonomous-profile-rollback.XXXXXX)"
printf '%s\n' "$backup_root" > "$pointer_tmp"
chmod 0600 "$pointer_tmp"
mv -f -- "$pointer_tmp" "$pointer"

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
  [[ -f "$backup_root/workspace.acl" && ! -L "$backup_root/workspace.acl" ]] || return 1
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
    if [[ "$state" == present ]]; then
      rm -rf -- "$target" || return $?
      mkdir -p "$(dirname "$target")" || return $?
      cp -a "$backup_root/present/${target#/}" "$target" || return $?
    elif [[ "$state" == absent ]]; then
      rm -f -- "$target" || return $?
    else
      return 1
    fi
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
      && "$(sha256sum "$tmpfiles_config" | awk '{print $1}')" == "3548c0944f6f9dbd70a360e1a1bfd1b3cdd58826cf85e18382a64317482a9ade" ]] || return 1
    rm -f -- "$tmpfiles_config" || return $?
  fi
  if [[ -L "$runtime_dir" ]]; then return 1; fi
  if [[ -S "$socket_path" ]]; then
    metadata="$(stat -c '%u:%g:%a' "$socket_path")" || return $?
    [[ "$metadata" == "0:$(getent group toothless-agent | cut -d: -f3):660" ]] || return 1
    rm -f -- "$socket_path" || return $?
  elif [[ -e "$socket_path" ]]; then
    return 1
  fi
  if [[ -d "$runtime_dir" ]]; then rmdir -- "$runtime_dir" || return $?; fi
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
restore_backup() {
  if toothless_run_rollback_steps rollback_disable_socket rollback_workspace_owner rollback_workspace_acl \
      rollback_files rollback_systemd rollback_runtime_directory rollback_user rollback_group rollback_verify; then
    toothless_run_required rollback_pointer_remove rm -f -- "$pointer"
  else
    return $?
  fi
}

install_candidate() {
  toothless_run_required runner_install install -o root -g root -m 0755 "$stage_dir/opencode_task_runner.py" /usr/local/libexec/toothless/opencode-task-runner || return $?
  toothless_run_required broker_install install -o root -g root -m 0755 "$stage_dir/autonomous_tool_broker.py" /usr/local/libexec/toothless/autonomous-tool-broker || return $?
  toothless_run_required worker_install install -o root -g root -m 0755 "$stage_dir/autonomous_tool_worker.py" /usr/local/libexec/toothless/autonomous-tool-worker || return $?
  toothless_run_required mcp_install install -o root -g root -m 0755 "$stage_dir/autonomous_tool_mcp.py" /usr/local/libexec/toothless/autonomous-tool-mcp || return $?
  toothless_run_required verifier_install install -o root -g root -m 0755 "$stage_dir/verify_autonomous_profile.py" /usr/local/libexec/toothless/verify-autonomous-profile || return $?
  toothless_run_required title_config_install install -o root -g root -m 0644 "$stage_dir/title.json" /etc/toothless/opencode-title.json || return $?
  toothless_run_required autonomous_config_install install -o root -g root -m 0644 "$stage_dir/autonomous.json" /etc/toothless/opencode-autonomous.json || return $?
  toothless_run_required service_install install -o root -g root -m 0644 "$stage_dir/toothless-autonomous-tool-broker.service" "$service_unit" || return $?
  toothless_run_required socket_install install -o root -g root -m 0644 "$stage_dir/toothless-autonomous-tool-broker.socket" "$socket_unit" || return $?
  toothless_run_required tmpfiles_install install -o root -g root -m 0644 "$stage_dir/toothless-autonomous-tool-broker.tmpfiles.conf" "$tmpfiles_config" || return $?
  toothless_run_required remove_old_attestation rm -f /etc/toothless/autonomous-security-verified.json || return $?
  toothless_run_required systemd_verify systemd-analyze verify "$socket_unit" "$service_unit" || return $?
  toothless_run_required title_config_verify /usr/bin/python3 /usr/local/libexec/toothless/opencode-task-runner --verify-title-config || return $?
  toothless_run_required autonomous_config_verify /usr/bin/python3 /usr/local/libexec/toothless/opencode-task-runner --verify-autonomous-config || return $?
  toothless_run_required group_create groupadd --system toothless-autonomous || return $?
  toothless_run_required user_create useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --gid toothless-autonomous toothless-autonomous || return $?
  toothless_run_required workspace_acl setfacl -R -m u:toothless-autonomous:rwX,u:toothless-agent:rwX "$workspace" || return $?
  toothless_run_required workspace_default_acl find -P "$workspace" -xdev -type d -exec setfacl -m d:u:toothless-agent:rwx,d:u:toothless-autonomous:rwx,d:m:rwx {} + || return $?
  toothless_run_required systemd_reload systemctl daemon-reload || return $?
  toothless_run_required runtime_directory_create systemd-tmpfiles --create "$tmpfiles_config" || return $?
  toothless_verify_installed_file runner "$stage_dir/opencode_task_runner.py" /usr/local/libexec/toothless/opencode-task-runner 0755 || return $?
  toothless_verify_installed_file broker "$stage_dir/autonomous_tool_broker.py" /usr/local/libexec/toothless/autonomous-tool-broker 0755 || return $?
  toothless_verify_installed_file worker "$stage_dir/autonomous_tool_worker.py" /usr/local/libexec/toothless/autonomous-tool-worker 0755 || return $?
  toothless_verify_installed_file mcp "$stage_dir/autonomous_tool_mcp.py" /usr/local/libexec/toothless/autonomous-tool-mcp 0755 || return $?
  toothless_verify_installed_file verifier "$stage_dir/verify_autonomous_profile.py" /usr/local/libexec/toothless/verify-autonomous-profile 0755 || return $?
  toothless_verify_installed_file title_config "$stage_dir/title.json" /etc/toothless/opencode-title.json 0644 || return $?
  toothless_verify_installed_file autonomous_config "$stage_dir/autonomous.json" /etc/toothless/opencode-autonomous.json 0644 || return $?
  toothless_verify_installed_file service "$stage_dir/toothless-autonomous-tool-broker.service" "$service_unit" 0644 || return $?
  toothless_verify_installed_file socket "$stage_dir/toothless-autonomous-tool-broker.socket" "$socket_unit" 0644 || return $?
  toothless_verify_installed_file tmpfiles_config "$stage_dir/toothless-autonomous-tool-broker.tmpfiles.conf" "$tmpfiles_config" 0644 || return $?
  [[ "$(stat -c '%u:%g:%a' /run/toothless-autonomous-tool)" == "0:$(getent group toothless-agent | cut -d: -f3):750" ]] || {
    printf 'INSTALL_STEP_FAILED step=broker_runtime_directory_permissions\n' >&2
    return 1
  }
  toothless_run_required identity_present getent passwd toothless-autonomous >/dev/null || return $?
  toothless_run_required group_present getent group toothless-autonomous >/dev/null || return $?
  [[ "$(id -gn toothless-autonomous)" == toothless-autonomous ]] || {
    printf 'INSTALL_STEP_FAILED step=identity_primary_group\n' >&2
    return 1
  }
  acl_state="$(getfacl -cp "$workspace")" || return $?
  grep -Fqx 'user:toothless-autonomous:rwx' <<< "$acl_state" || {
    printf 'INSTALL_STEP_FAILED step=workspace_acl_user\n' >&2
    return 1
  }
  grep -Fqx 'default:user:toothless-autonomous:rwx' <<< "$acl_state" || {
    printf 'INSTALL_STEP_FAILED step=workspace_acl_default\n' >&2
    return 1
  }
}

if install_candidate; then
  printf 'Installed the candidate title/runner/autonomous files. The broker socket is NOT enabled or started; automatic execution remains disabled. Rollback backup: %s\n' "$backup_root"
else
  install_status=$?
  printf 'INSTALL_FAILED exit=%s; attempting rollback from %s\n' "$install_status" "$backup_root" >&2
  if restore_backup; then
    printf 'INSTALL_FAILED_ROLLBACK_RESTORED exit=%s backup=%s\n' "$install_status" "$backup_root" >&2
  else
    rollback_status=$?
    printf 'INSTALL_FAILED_ROLLBACK_FAILED install_exit=%s rollback_exit=%s backup=%s\n' \
      "$install_status" "$rollback_status" "$backup_root" >&2
  fi
  exit "$install_status"
fi
