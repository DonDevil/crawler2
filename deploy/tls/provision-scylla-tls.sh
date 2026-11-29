#!/usr/bin/env bash
# Generates a private CA and a Scylla server certificate for the database host (run it ON the host that will run Scylla).
# Output: ./secrets/tls/{ca.pem,ca.key,scylla.pem,scylla.key}  (git-ignored, key files 0600/0640)
#
#   SCYLLA_TLS_NAMES="scylla,localhost" SCYLLA_TLS_IPS="127.0.0.1,192.168.2.3" \
#     deploy/tls/provision-scylla-tls.sh
#
# SAN must contain every name/IP the clients type as a contact point AND every address the
# server advertises (broadcast_rpc_address), because the driver verifies each node it discovers.
# Distribute ONLY ca.pem to crawler hosts. Never copy ca.key or scylla.key off the database host.
set -euo pipefail
OUT="${1:-./secrets/tls}"
NAMES="${SCYLLA_TLS_NAMES:-scylla,localhost}"
IPS="${SCYLLA_TLS_IPS:-127.0.0.1}"
DAYS="${SCYLLA_TLS_DAYS:-365}"
umask 077
mkdir -p "$OUT"
[ -s "$OUT/ca.key" ] || openssl genrsa -out "$OUT/ca.key" 4096 2>/dev/null
[ -s "$OUT/ca.pem" ] || openssl req -x509 -new -key "$OUT/ca.key" -sha256 -days 1825 \
  -subj "/CN=crawler2-scylla-ca" -out "$OUT/ca.pem"
san=""
i=1; IFS=, read -ra n <<<"$NAMES"; for x in "${n[@]}"; do san+="DNS.$i=$x"$'\n'; i=$((i+1)); done
i=1; IFS=, read -ra a <<<"$IPS";   for x in "${a[@]}"; do san+="IP.$i=$x"$'\n'; i=$((i+1)); done
cat > "$OUT/.san.cnf" <<CNF
[req]
distinguished_name=dn
prompt=no
req_extensions=ext
[dn]
CN=${n[0]}
[ext]
subjectAltName=@alt
extendedKeyUsage=serverAuth
[alt]
$san
CNF
openssl genrsa -out "$OUT/scylla.key" 2048 2>/dev/null
openssl req -new -key "$OUT/scylla.key" -config "$OUT/.san.cnf" -out "$OUT/.scylla.csr"
openssl x509 -req -in "$OUT/.scylla.csr" -CA "$OUT/ca.pem" -CAkey "$OUT/ca.key" -CAcreateserial \
  -days "$DAYS" -sha256 -extfile "$OUT/.san.cnf" -extensions ext -out "$OUT/scylla.pem" 2>/dev/null
rm -f "$OUT/.san.cnf" "$OUT/.scylla.csr"
chmod 644 "$OUT/ca.pem" "$OUT/scylla.pem"
chmod 640 "$OUT/scylla.key"   # readable by the container's scylla group via the bind mount
echo "certificates written to $OUT (SAN: $NAMES | $IPS)" >&2
