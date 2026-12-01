#!/usr/bin/env bash
# One command after a boot or a network change on the DB host: is everything the isolated TLS node needs still true?
# Read-only unless --fix is given.
#
#   deploy/ops/post-boot-check.sh --iface wlp45s0            # report
#   deploy/ops/post-boot-check.sh --iface wlp45s0 --fix      # renew the server cert if the address changed, recreate the node
#
# Reports: boot time; AIO limit (runtime vs persisted in /etc/sysctl.conf, /etc/sysctl.d); dev-stack container state;
# the isolated node (running? bound to the CURRENT address? certificate covers it?). --fix only ever removes the
# *container* (never the data volume) and recreates it through run-isolated-tls-node.sh. Exit 0 healthy, 1 attention needed.
set -uo pipefail
cd "$(dirname "$0")/../.."
iface=""; fix=0; name=${NODE_NAME:-scylla-tls-xhost}; port=${NODE_PORT:-29042}
while [ $# -gt 0 ]; do case "$1" in --iface) iface=$2; shift 2;; --fix) fix=1; shift;; *) echo "unknown option $1" >&2; exit 2;; esac; done
[ -n "$iface" ] || { echo "--iface is required" >&2; exit 2; }
rc=0; bad() { echo "  !! $*"; rc=1; }
ip=$(ip -4 -o addr show "$iface" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
echo "boot        : $(uptime -s)"
echo "address     : ${ip:-NONE} on $iface"; [ -n "$ip" ] || { bad "no IPv4 address on $iface"; exit 1; }
run=$(cat /proc/sys/fs/aio-max-nr); used=$(cat /proc/sys/fs/aio-nr)
conf=$(grep -hsE '^\s*fs\.aio-max-nr\s*=' /etc/sysctl.conf /etc/sysctl.d/*.conf 2>/dev/null | tail -1 | sed 's/.*=\s*//')
echo "aio         : aio-max-nr runtime=$run persisted=${conf:-none} in-use=$used"
[ -n "$conf" ] && [ "$run" = "$conf" ] || bad "runtime aio-max-nr differs from (or lacks) the persisted value; a second Scylla node may fail to start"
echo "containers  :"; while read -r n st; do printf '  %-30s %s\n' "$n" "$st"; done < <(docker ps -a --format '{{.Names}} {{.Status}}' | grep -vE 'romantic_|compassionate_')
for c in crawler2-scylla-1 crawler2-redis-1 crawler2-minio-1; do docker ps --format '{{.Names}} {{.Status}}' | grep -q "^$c .*(healthy)" || bad "$c is not running+healthy"; done
echo "isolated node ($name):"
state=$(docker inspect "$name" --format '{{.State.Status}}' 2>/dev/null || echo missing)
bound=$(docker inspect "$name" --format '{{range $p,$b := .HostConfig.PortBindings}}{{(index $b 0).HostIp}}{{end}}' 2>/dev/null)
echo "  state=$state bound-to=${bound:-n/a} current-address=$ip"
need=0
[ "$state" = running ] || { bad "node is $state (restart policy is 'no' by design: its bind address can change)"; need=1; }
[ "$state" = running ] && [ "$bound" != "$ip" ] && { bad "node is bound to $bound, not the current address $ip"; need=1; }
deploy/tls/check-scylla-cert.sh --iface "$iface" | sed 's/^/  /'; [ "${PIPESTATUS[0]}" -ge 2 ] && { bad "certificate does not cover $ip"; need=1; }
if [ "$need" -eq 1 ] && [ "$fix" -eq 1 ]; then
  echo "--fix:"
  deploy/tls/check-scylla-cert.sh --iface "$iface" >/dev/null || deploy/tls/renew-scylla-server-cert.sh --iface "$iface" || exit 1
  docker volume inspect "$name-data" >/dev/null 2>&1 || { echo "  data volume $name-data is missing: refusing to create an empty node silently" >&2; exit 1; }
  docker rm -f "$name" >/dev/null 2>&1; LAN_IP=$ip NODE_NAME=$name NODE_PORT=$port deploy/tls/run-isolated-tls-node.sh up
  for _ in $(seq 1 60); do docker logs "$name" 2>&1 | grep -q 'init - serving' && break; sleep 1; done
  docker logs "$name" 2>&1 | grep -q 'init - serving' && echo "  node serving at $ip:$port (tell client hosts the new contact point)" || { bad "node did not reach 'serving'"; exit 1; }
  rc=0
elif [ "$need" -eq 1 ]; then echo "  -> re-run with --fix to renew/recreate (data volume is kept)"; fi
exit $rc
