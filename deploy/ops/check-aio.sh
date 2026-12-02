#!/usr/bin/env bash
# Check the kernel AIO budget a Scylla node needs (fs.aio-max-nr), runtime AND persisted. Read-only; needs no root.
#   deploy/ops/check-aio.sh [--required N] [--shards N] [--per-shard N]
# Defaults (override on the command line or via C2_AIO_REQUIRED / C2_AIO_SHARDS / C2_AIO_PER_SHARD):
#   --per-shard 51026   AIO slots one Scylla shard (--smp 1) held in the 2026-12-02 measurement (Scylla 6.2.3, developer mode)
#   --shards    1       shards you intend to ADD on top of what is already running
#   --required          absolute minimum for fs.aio-max-nr; default = current usage + shards * per-shard
# Exit 0 = fits and is persisted; 1 = does not fit or not persisted.
set -euo pipefail
per=${C2_AIO_PER_SHARD:-51026}; shards=${C2_AIO_SHARDS:-1}; required=${C2_AIO_REQUIRED:-}
while [ $# -gt 0 ]; do case "$1" in --required) required=$2; shift 2;; --shards) shards=$2; shift 2;; --per-shard) per=$2; shift 2;; *) echo "unknown $1" >&2; exit 2;; esac; done
max=$(cat /proc/sys/fs/aio-max-nr); used=$(cat /proc/sys/fs/aio-nr)
[ -n "$required" ] || required=$(( used + shards * per ))
persisted=$(cat /etc/sysctl.conf /etc/sysctl.d/*.conf /usr/lib/sysctl.d/*.conf /run/sysctl.d/*.conf 2>/dev/null | grep -E '^[[:space:]]*fs\.aio-max-nr' | tail -1 | sed 's/.*=[[:space:]]*//' || true)
echo "fs.aio-max-nr runtime=$max persisted=${persisted:-none} in-use=$used free=$((max-used)) required=$required"
rc=0
[ "$max" -ge "$required" ] || { echo "FAIL: runtime limit $max < required $required (a new shard would fail to start)"; rc=1; }
[ -n "$persisted" ] && [ "$persisted" -ge "$required" ] || { echo "FAIL: not persisted at >= $required (a reboot would restore the kernel default)"; rc=1; }
[ "$rc" -eq 0 ] && echo "OK: fits $(( (max-used) / per )) more shard(s) now, and the setting survives a reboot"
exit $rc
