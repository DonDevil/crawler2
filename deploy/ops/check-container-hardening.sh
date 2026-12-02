#!/usr/bin/env bash
# Verifies that the RUNNING (or created) crawler2 app container still has the restrictions docker-compose.yml declares.
# A container keeps the settings it was created with: editing Compose does nothing until it is recreated
# (found 2026-12-02: crawler2-app-1 pre-dated cap_drop/no-new-privileges and showed CapDrop=[] SecurityOpt=[]).
#
#   deploy/ops/check-container-hardening.sh [container ...]     # default: crawler2-app-1
#   exit 0 = all expected restrictions present; 1 = at least one missing; 2 = container not found
#
# Expected (app service): non-root user, read-only root filesystem, cap_drop ALL, no-new-privileges, not privileged,
# memory limit set. Prints only inspection facts, never environment values or secrets.
set -u
rc=0
for c in "${@:-crawler2-app-1}"; do
  if ! docker inspect "$c" >/dev/null 2>&1; then echo "FAIL $c: container not found"; rc=2; continue; fi
  q() { docker inspect "$c" --format "$1"; }
  user=$(q '{{.Config.User}}'); ro=$(q '{{.HostConfig.ReadonlyRootfs}}'); cd=$(q '{{.HostConfig.CapDrop}}')
  so=$(q '{{.HostConfig.SecurityOpt}}'); pv=$(q '{{.HostConfig.Privileged}}'); mem=$(q '{{.HostConfig.Memory}}')
  ca=$(q '{{.HostConfig.CapAdd}}'); bad=()
  case "$user" in ""|root|0|0:0) bad+=("runs as root (User='$user')");; esac
  [ "$ro" = "true" ] || bad+=("root filesystem is writable")
  case "$cd" in *ALL*|*all*) ;; *) bad+=("capabilities not dropped (CapDrop=$cd)");; esac
  case "$so" in *no-new-privileges*) ;; *) bad+=("no-new-privileges missing (SecurityOpt=$so)");; esac
  [ "$pv" = "false" ] || bad+=("privileged")
  [ "$ca" = "[]" ] || bad+=("capabilities added (CapAdd=$ca)")
  [ "${mem:-0}" -gt 0 ] || bad+=("no memory limit")
  if [ ${#bad[@]} -eq 0 ]; then echo "OK   $c: user=$user read_only=$ro cap_drop=$cd security_opt=$so memory=$mem"
  else for b in "${bad[@]}"; do echo "FAIL $c: $b"; done; [ $rc -eq 0 ] && rc=1; fi
done
exit $rc
