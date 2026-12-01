#!/usr/bin/env bash
# TEMPORARY Phase 5 three-physical-host ScyllaDB RF=3 qualification node (NOT production, not the live node).
# Host networking (Docker bridge addresses are not valid cross-host node addresses). Unique ports so it
# never collides with crawler2-scylla-1 / scylla-tls-xhost: storage 7100, ssl-storage 7101, CQL 29142,
# REST api 10100, prometheus 9280. Data lives only in $DATA_DIR (must be an explicit dir; no default).
#
#   LAN_IP=.. RACK=r1 DATA_DIR=/path SEEDS=192.168.29.226 MEM=2G SMP=1 deploy/three-node/node.sh up
#   LAN_IP=.. deploy/three-node/node.sh csr      # makes key+CSR under $TLS_DIR (key never leaves the host)
#   deploy/three-node/node.sh stop|start|status|nt <nodetool args>|cql   (container p5-node)
set -euo pipefail
NAME="${NAME:-p5-node}"; IMG=docker.io/scylladb/scylla:6.2.3
TLS_DIR="${TLS_DIR:-$PWD/secrets/p5-3node}"; HERE="$(cd "$(dirname "$0")" && pwd)"
case "${1:-}" in
  csr)
    : "${LAN_IP:?}"; mkdir -p "$TLS_DIR"; umask 077
    openssl req -new -newkey rsa:3072 -nodes -keyout "$TLS_DIR/node.key" -out "$TLS_DIR/node.csr" \
      -subj "/CN=p5-node-$LAN_IP" -addext "subjectAltName=IP:$LAN_IP,IP:127.0.0.1"
    echo "CSR at $TLS_DIR/node.csr (public); key stays in $TLS_DIR/node.key" >&2 ;;
  up)
    : "${LAN_IP:?}" "${RACK:?}" "${DATA_DIR:?}" "${SEEDS:?}"
    [ -s "$TLS_DIR/node.pem" ] && [ -s "$TLS_DIR/node.key" ] && [ -s "$TLS_DIR/ca.pem" ] || { echo "need node.pem node.key ca.pem in $TLS_DIR" >&2; exit 2; }
    case "$DATA_DIR" in /*) ;; *) echo "DATA_DIR must be absolute" >&2; exit 2;; esac
    mountpoint -q "$DATA_DIR" || true
    mkdir -p "$DATA_DIR/data" "$DATA_DIR/conf"
    sudo -n true 2>/dev/null && SUDO=sudo || SUDO=
    $SUDO chown -R 102:103 "$DATA_DIR/data" 2>/dev/null || docker run --rm -v "$DATA_DIR/data:/d" --entrypoint chown "$IMG" -R scylla:scylla /d
    printf 'dc=dc1\nrack=%s\n' "$RACK" > "$DATA_DIR/conf/cassandra-rackdc.properties"
    cat > "$DATA_DIR/conf/p5.yaml" <<YAML
cluster_name: p5-three-node-qual
endpoint_snitch: GossipingPropertyFileSnitch
listen_address: $LAN_IP
broadcast_address: $LAN_IP
rpc_address: $LAN_IP
broadcast_rpc_address: $LAN_IP
storage_port: 7100
ssl_storage_port: 7101
native_transport_port: 29142
api_port: 10100
api_address: 127.0.0.1
prometheus_port: 9280
prometheus_address: 127.0.0.1
authenticator: PasswordAuthenticator
authorizer: CassandraAuthorizer
seed_provider:
  - class_name: org.apache.cassandra.locator.SimpleSeedProvider
    parameters:
      - seeds: "$SEEDS"
server_encryption_options:
  internode_encryption: all
  certificate: /etc/scylla/p5tls/node.pem
  keyfile: /etc/scylla/p5tls/node.key
  truststore: /etc/scylla/p5tls/ca.pem
  require_client_auth: false
client_encryption_options:
  enabled: true
  certificate: /etc/scylla/p5tls/node.pem
  keyfile: /etc/scylla/p5tls/node.key
  require_client_auth: false
  priority_string: "SECURE128:-VERS-SSL3.0:-VERS-TLS1.0:-VERS-TLS1.1"
YAML
    docker run -d --name "$NAME" --network "${NETWORK:-host}" ${NET_IP:+--ip $NET_IP} --memory "${MEM:-2g}" --restart no \
      -v "$DATA_DIR/data:/var/lib/scylla" -v "$DATA_DIR/conf/p5.yaml:/etc/scylla/p5.yaml:ro" \
      -v "$DATA_DIR/conf/cassandra-rackdc.properties:/etc/scylla/cassandra-rackdc.properties:ro" \
      -v "$TLS_DIR:/etc/scylla/p5tls:ro" "$IMG" --smp "${SMP:-1}" --memory "${MEM_SCYLLA:-1536M}" \
      --reserve-memory 256M --overprovisioned 1 --developer-mode 1 --options-file /etc/scylla/p5.yaml \
      --listen-address "$LAN_IP" --broadcast-address "$LAN_IP" --rpc-address "$LAN_IP" --broadcast-rpc-address "$LAN_IP" \
      --seed-provider-parameters "seeds=$SEEDS" ${EXTRA_ARGS:-} >/dev/null
    echo "started $NAME; watch: docker logs -f $NAME" >&2 ;;
  stop) docker stop -t 120 "$NAME" ;;
  start) docker start "$NAME" ;;
  status) docker ps -a --filter "name=^$NAME\$" --format '{{.Names}} {{.Status}}'; docker exec "$NAME" nodetool -p 10100 status ;;
  nt) shift; docker exec "$NAME" nodetool -p 10100 "$@" ;;
  *) echo "usage: see header" >&2; exit 2 ;;
esac
