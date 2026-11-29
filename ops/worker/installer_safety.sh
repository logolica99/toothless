#!/usr/bin/env bash

# Helpers shared by the guest installer and rollback path. Every critical
# command is checked explicitly because callers may run inside `if` groups.
toothless_run_required() {
  local step="$1" status
  shift
  if "$@"; then
    return 0
  else
    status=$?
    printf 'INSTALL_STEP_FAILED step=%s exit=%s\n' "$step" "$status" >&2
    return "$status"
  fi
}

toothless_run_rollback_steps() {
  local failed=0 step status
  for step in "$@"; do
    if "$step"; then
      :
    else
      status=$?
      printf 'ROLLBACK_STEP_FAILED step=%s exit=%s\n' "$step" "$status" >&2
      failed=1
    fi
  done
  return "$failed"
}

toothless_systemd_diagnostic() {
  local action="$1" unit="$2" detail="$3"
  detail="$(printf '%s' "$detail" | tr '\r\n\t' '   ' | cut -c1-240)"
  printf 'SYSTEMD_CLEANUP_FAILED action=%s unit=%s diagnostic=%s\n' "$action" "$unit" "${detail:-no diagnostic}" >&2
}

toothless_systemd_load_state() {
  local unit="$1" result status
  if result="$(systemctl show -p LoadState --value "$unit" 2>&1)"; then
    case "$result" in
      not-found|loaded) printf '%s' "$result"; return 0 ;;
      *) toothless_systemd_diagnostic inspect-load-state "$unit" "unexpected LoadState: $result"; return 1 ;;
    esac
  else
    status=$?
    toothless_systemd_diagnostic inspect-load-state "$unit" "$result"
    return "$status"
  fi
}

toothless_systemd_disable_if_loaded() {
  local unit="$1" load_state result status active_state
  load_state="$(toothless_systemd_load_state "$unit")" || return $?
  [[ "$load_state" == loaded ]] || return 0
  if result="$(systemctl disable --now "$unit" 2>&1)"; then
    :
  else
    status=$?
    toothless_systemd_diagnostic disable "$unit" "$result"
    return "$status"
  fi
  if active_state="$(systemctl show -p ActiveState --value "$unit" 2>&1)"; then
    case "$active_state" in
      inactive|failed) return 0 ;;
      *) toothless_systemd_diagnostic verify-inactive "$unit" "ActiveState=$active_state"; return 1 ;;
    esac
  else
    status=$?
    toothless_systemd_diagnostic verify-inactive "$unit" "$active_state"
    return "$status"
  fi
}

toothless_systemd_reset_failed_if_applicable() {
  local unit="$1" load_state active_state result status
  load_state="$(toothless_systemd_load_state "$unit")" || return $?
  [[ "$load_state" == loaded ]] || return 0
  if active_state="$(systemctl show -p ActiveState --value "$unit" 2>&1)"; then
    case "$active_state" in
      inactive) return 0 ;;
      failed) ;;
      *) toothless_systemd_diagnostic reset-failed "$unit" "unexpected ActiveState=$active_state"; return 1 ;;
    esac
  else
    status=$?
    toothless_systemd_diagnostic inspect-active-state "$unit" "$active_state"
    return "$status"
  fi
  if result="$(systemctl reset-failed "$unit" 2>&1)"; then
    return 0
  else
    status=$?
    toothless_systemd_diagnostic reset-failed "$unit" "$result"
    return "$status"
  fi
}

toothless_verify_restored_acl() {
  local workspace="$1" snapshot="$2" current status
  current="$(mktemp /tmp/toothless-rollback-acl.XXXXXX)" || return $?
  if getfacl -R -p "$workspace" > "$current"; then
    if cmp -s -- "$snapshot" "$current"; then status=0; else status=1; fi
  else
    status=$?
  fi
  if rm -f -- "$current"; then
    :
  else
    local cleanup_status=$?
    printf 'ROLLBACK_VERIFY_FAILED step=acl_snapshot_cleanup exit=%s\n' "$cleanup_status" >&2
    return "$cleanup_status"
  fi
  if ((status != 0)); then
    printf 'ROLLBACK_VERIFY_FAILED step=workspace_acl_exact_match exit=%s\n' "$status" >&2
    return "$status"
  fi
}

toothless_verify_installed_file() {
  local step="$1" staged="$2" installed="$3" mode="$4" metadata expected_mode
  [[ "$mode" =~ ^0[0-7]{3,4}$ ]] || {
    printf 'INSTALL_STEP_FAILED step=%s_metadata expected_mode_invalid\n' "$step" >&2
    return 1
  }
  toothless_run_required "${step}_content" cmp -s -- "$staged" "$installed" || return $?
  metadata="$(stat -c '%u:%g:%a' "$installed")" || return $?
  expected_mode="${mode#0}"
  [[ "$metadata" == "0:0:$expected_mode" ]] || {
    printf 'INSTALL_STEP_FAILED step=%s_metadata owner_group_mode=%s expected=0:0:%s\n' "$step" "$metadata" "$expected_mode" >&2
    return 1
  }
}
