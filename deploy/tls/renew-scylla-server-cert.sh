#!/usr/bin/env bash
# Reissue ONLY the Scylla server certificate (same CA, same CA key, new key pair) for the current address. The
# CA is never replaced, so certificates already distributed to clients (ca.pem) stay valid.
#
#   deploy/tls/renew-scylla-server-cert.sh --ip 192.168.29.226 [--tls-dir secrets/tls] [--names NitKit,localhost,scylla] [--days 365]
#   deploy/tls/renew-scylla-server-cert.sh --iface wlp45s0 ...
#
# It backs up the old pair to <tls-dir>-prev-<timestamp>/ (0700), reissues through provision-scylla-tls.sh, then verifies the
# chain and that the IP is in the SAN. It does NOT touch any container: recreate the node afterwards with the data volume
# kept (see the printed command; never `run-isolated-tls-node.sh down`, which deletes the volume).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); dir=secrets/tls; ip=""; iface=""; names="NitKit,localhost,scylla"; days=365
while [ $# -gt 0 ]; do case "$1" in
  --tls-dir) dir=$2; shift 2;; --ip) ip=$2; shift 2;; --iface) iface=$2; shift 2;; --names) names=$2; shift 2;; --days) days=$2; shift 2;;
  *) echo "unknown option $1" >&2; exit 2;; esac; done
[ -z "$ip" ] && [ -n "$iface" ] && ip=$(ip -4 -o addr show "$iface" | awk '{print $4}' | cut -d/ -f1 | head -1)
[[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "need --ip A.B.C.D or --iface IF with an IPv4 address" >&2; exit 2; }
[ -s "$dir/ca.pem" ] && [ -s "$dir/ca.key" ] || { echo "$dir has no CA (ca.pem + ca.key): refusing to create a NEW CA here" >&2; exit 2; }
fp_before=$(openssl x509 -in "$dir/ca.pem" -outform der | sha256sum | cut -c1-64)
prev="${dir}-prev-$(date -u +%Y%m%dT%H%M%SZ)"; mkdir -m 700 "$prev"; cp -p "$dir/scylla.pem" "$dir/scylla.key" "$prev/" 2>/dev/null || true
SCYLLA_TLS_NAMES="$names" SCYLLA_TLS_IPS="127.0.0.1,$ip" SCYLLA_TLS_DAYS="$days" "$here/provision-scylla-tls.sh" "$dir"
[ "$(openssl x509 -in "$dir/ca.pem" -outform der | sha256sum | cut -c1-64)" = "$fp_before" ] || { echo "CA changed unexpectedly" >&2; exit 3; }
"$here/check-scylla-cert.sh" --tls-dir "$dir" --ip "$ip" >/dev/null || { echo "verification FAILED; old pair is in $prev" >&2; exit 3; }
echo "renewed for $ip; CA unchanged (sha256 ${fp_before:0:16}...); previous pair kept in $prev"
echo "next (data volume is kept): docker rm -f scylla-tls-xhost && LAN_IP=$ip deploy/tls/run-isolated-tls-node.sh up"
