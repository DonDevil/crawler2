#!/usr/bin/env bash
# Is the Scylla server certificate still valid for the address clients will use? Read-only; prints no key material.
#
#   deploy/tls/check-scylla-cert.sh [--tls-dir secrets/tls] [--iface wlp45s0 | --ip 192.168.29.226] [--warn-days 30]
#
# Exit 0 ok; 1 expires within --warn-days; 2 expired, not signed by the CA, or the IP is not in the IP SAN.
# Run it from cron/systemd (see docs) so an address change or a near expiry is noticed before clients fail.
set -euo pipefail
dir=secrets/tls; ip=""; iface=""; warn=30
while [ $# -gt 0 ]; do case "$1" in
  --tls-dir) dir=$2; shift 2;; --ip) ip=$2; shift 2;; --iface) iface=$2; shift 2;; --warn-days) warn=$2; shift 2;;
  *) echo "unknown option $1" >&2; exit 2;; esac; done
[ -z "$ip" ] && [ -n "$iface" ] && ip=$(ip -4 -o addr show "$iface" | awk '{print $4}' | cut -d/ -f1 | head -1)
cert=$dir/scylla.pem; ca=$dir/ca.pem
[ -r "$cert" ] && [ -r "$ca" ] || { echo "cannot read $cert / $ca" >&2; exit 2; }
status=0
end=$(openssl x509 -in "$cert" -noout -enddate | cut -d= -f2)
days=$(( ( $(date -d "$end" +%s) - $(date +%s) ) / 86400 ))
cadays=$(( ( $(date -d "$(openssl x509 -in "$ca" -noout -enddate | cut -d= -f2)" +%s) - $(date +%s) ) / 86400 ))
echo "server cert: expires $end (${days} days)"; echo "CA         : sha256 $(openssl x509 -in "$ca" -outform der | sha256sum | cut -c1-64), ${cadays} days left"
san=$(openssl x509 -in "$cert" -noout -ext subjectAltName | tail -n +2 | tr -d ' ')
echo "SAN        : $san"
if openssl verify -CAfile "$ca" "$cert" >/dev/null 2>&1; then echo "chain      : OK (signed by this CA)"; else echo "chain      : FAIL"; status=2; fi
[ "$days" -lt 0 ] && { echo "EXPIRED"; status=2; }
[ "$status" -eq 0 ] && [ "$days" -lt "$warn" ] && { echo "WARNING: server cert expires in ${days} days (< ${warn})"; status=1; }
[ "$cadays" -lt 180 ] && echo "NOTE: the CA expires in ${cadays} days; plan a CA rotation (clients must be given the new ca.pem first)"
if [ -n "$ip" ]; then
  if grep -q "IPAddress:$ip\(,\|$\)" <<<"$san"; then echo "address    : $ip is in the IP SAN"; else
    echo "address    : $ip is NOT in the IP SAN -> clients using it fail verification; run renew-scylla-server-cert.sh"; status=2; fi
fi
exit $status
