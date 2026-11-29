#!/usr/bin/env bash
# OPT-IN: a throwaway TLS-only + password-auth Scylla for a cross-machine connectivity test, on
# its own volume and port. It never touches crawler2-scylla-1 or its data. NOT executed by the project.
#
# Prerequisites (operator): (1) fs.aio-max-nr headroom (sudo sysctl -w fs.aio-max-nr=1048576) --
# the dev node uses all of the default 65536; (2) certificates from provision-scylla-tls.sh whose SAN
# contains $LAN_IP; (3) a conscious firewall decision: the port is bound to $LAN_IP only, never 0.0.0.0.
#
#   LAN_IP=192.168.2.3 deploy/tls/run-isolated-tls-node.sh up     # start
#   deploy/tls/run-isolated-tls-node.sh down                      # stop + remove container and volume
set -euo pipefail
: "${LAN_IP:?set LAN_IP to the address clients will use (must be in the certificate SAN)}"
NAME="${NODE_NAME:-scylla-tls-xhost}"; PORT="${NODE_PORT:-29042}"; TLS="${TLS_DIR:-$PWD/secrets/tls}"
case "${1:-}" in
  up)
    [ "$LAN_IP" != "0.0.0.0" ] || { echo "refusing to bind 0.0.0.0" >&2; exit 2; }
    docker volume create "$NAME-data" >/dev/null
    docker run -d --name "$NAME" --memory 2g --cpus 2 -p "$LAN_IP:$PORT:9042" \
      -v "$NAME-data:/var/lib/scylla" -v "$TLS:/etc/scylla/tls:ro" \
      -v "$PWD/deploy/tls/scylla-tls.yaml:/etc/scylla/tls.yaml:ro" \
      docker.io/scylladb/scylla:6.2.3 --smp 2 --memory 1400M --reserve-memory 512M \
      --overprovisioned 1 --developer-mode 1 --authenticator PasswordAuthenticator \
      --authorizer CassandraAuthorizer --options-file /etc/scylla/tls.yaml \
      --rpc-address 0.0.0.0 --broadcast-rpc-address "$LAN_IP" --listen-address 127.0.0.1 >/dev/null
    echo "started $NAME on $LAN_IP:$PORT (wait for 'init - serving' in: docker logs $NAME)" >&2 ;;
  down) docker rm -f "$NAME" >/dev/null; docker volume rm "$NAME-data" >/dev/null; echo removed >&2 ;;
  *) echo "usage: LAN_IP=<ip> $0 up|down" >&2; exit 2 ;;
esac
