#!/usr/bin/env bash
# Bounded crawler2 application test against NitKit's LIVE Scylla (keyspace crawler2) as the least-privilege role crawler2_app.
# TLS verified (CA + hostname/IP SAN), password auth. Credentials are read from gitignored secrets/ files and never printed.
# No `migrate` step: crawler2_app has no DDL by design; the schema is applied by the migrator role on NitKit.
# FilmHub fixtures only; throwaway local Redis; local MinIO. Approved by the owner 2026-12-02 (live keyspace).
#   benchmarks/p5-live/app_least_privilege.sh [MAX_CLAIMS] [SECONDS]
set -euo pipefail
cd "$(dirname "$0")/../.."
B=env/bin; CLAIMS=${1:-60}; SECS=${2:-120}; PORT=16397; NAME=c2-live-app-redis
SCYLLA_HOST=${SCYLLA_HOST:-192.168.29.226}
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
[ -s secrets/scylla_app_password ] && [ -s secrets/tls/ca.pem ] || { echo "missing secrets/scylla_app_password or secrets/tls/ca.pem" >&2; exit 2; }
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:6379" docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
set -a; . ./.env; set +a
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=$SCYLLA_HOST CRAWLER2_SCYLLA__PORT=19042 CRAWLER2_SCYLLA__KEYSPACE=crawler2
export CRAWLER2_SCYLLA__USERNAME=crawler2_app CRAWLER2_SCYLLA__PASSWORD="$(cat secrets/scylla_app_password)"
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__LOCAL_DC=datacenter1
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-live-app
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
RUN=live-app-$(date -u +%Y%m%dT%H%M%SZ); echo "RUN=$RUN START=$(date -u +%FT%TZ) commit=$(git rev-parse --short HEAD)"
SEEDS=$(mktemp); for i in 26 96 6 11; do printf 'http://filmhub.test/movie/movie-%03d\n' "$i"; done > "$SEEDS"
printf 'http://filmhub.test:9/retry-probe\n' >> "$SEEDS"   # connection refused -> network_error -> retry with backoff
cp "$SEEDS" "/tmp/$RUN.seeds"
"$B/crawler2-discover" seeds "$SEEDS" --source "$RUN" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read().splitlines()[-1]); print("seeds:", d["outcomes"]); print("CRAWL_JOB_ID=" + d["crawl_job_id"])'
# NOT run here: relay / extract / admit. The outbox relay uses the SHARED outbox_relay_checkpoints of the live keyspace
# (the 2026-12-02 first run advanced shards 0-13 and published pre-existing rows into a throwaway Redis). Never start them
# from M1 against the live keyspace.
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims "$CLAIMS" > "/tmp/$RUN.worker.log" 2>&1 &
wait || true
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
for f in worker; do echo "$f: tracebacks=$(grep -c Traceback /tmp/$RUN.$f.log || true) unauthorized=$(grep -ci 'unauthorized' /tmp/$RUN.$f.log || true)"; done
rm -f "$SEEDS"; echo "END=$(date -u +%FT%TZ) logs=/tmp/$RUN.*.log seeds=/tmp/$RUN.seeds"
