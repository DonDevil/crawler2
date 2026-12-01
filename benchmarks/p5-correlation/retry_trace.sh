#!/usr/bin/env bash
# Runs retry_trace.py against the isolated Scylla node. Usage: retry_trace.sh SCYLLA_IP
set -euo pipefail
cd "$(dirname "$0")/../.."
IP=${1:?scylla ip}; PORT=16398; NAME=c2-p5-corr-redis; B=.venv/bin; [ -x "$B/python" ] || B=env/bin
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:6379" docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
set -a; . ./.env; set +a
. <(sed 's/^/export XH_/' secrets/xhost/creds.env)
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_SCYLLA__CONTACT_POINTS=$IP CRAWLER2_SCYLLA__PORT=29042 CRAWLER2_SCYLLA__KEYSPACE=c2_xhost
export CRAWLER2_SCYLLA__USERNAME=$XH_APP_USER CRAWLER2_SCYLLA__PASSWORD=$XH_APP_PASSWORD
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__TLS_SERVER_NAME=$IP
"$B/python" -I benchmarks/p5-correlation/retry_trace.py
