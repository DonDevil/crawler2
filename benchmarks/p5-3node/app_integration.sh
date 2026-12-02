#!/usr/bin/env bash
# Bounded crawler2 application test against the three-physical-host RF=3 Scylla cluster (Current Phase 5).
# Dedicated keyspace c2_p5r3 (NetworkTopologyStrategy dc1:3), TLS verified (CA secrets/p5-3node/ca.pem), auth active.
# Credentials are read from gitignored secrets/p5-3node/app.env (USER=, PASSWORD=) and passed only via the environment.
# Needs a role allowed to CREATE keyspace (for migrate) or a pre-created keyspace. FilmHub fixtures only; throwaway Redis.
#   benchmarks/p5-3node/app_integration.sh [MAX_CLAIMS] [SECONDS]
# Prerequisite: all three nodes UN. Do not run without the coordinator's GO.
set -euo pipefail
cd "$(dirname "$0")/../.."
B=.venv/bin; CLAIMS=${1:-80}; SECS=${2:-150}; PORT=16396; NAME=c2-p5r3-redis; KS=c2_p5r3
HOSTS=${HOSTS:-192.168.29.126,192.168.29.226,192.168.29.225}
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
[ -s secrets/p5-3node/app.env ] || { echo "missing secrets/p5-3node/app.env" >&2; exit 2; }
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:6379" docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
set -a; . ./.env; set +a
. <(sed 's/^/export P5_/' secrets/p5-3node/app.env)
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=$HOSTS CRAWLER2_SCYLLA__PORT=29142 CRAWLER2_SCYLLA__KEYSPACE=$KS
export CRAWLER2_SCYLLA__USERNAME=$P5_USER CRAWLER2_SCYLLA__PASSWORD=$P5_PASSWORD
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/p5-3node/ca.pem
export CRAWLER2_SCYLLA__LOCAL_DC=dc1 CRAWLER2_SCYLLA__REPLICATION_STRATEGY=NetworkTopologyStrategy CRAWLER2_SCYLLA__REPLICATION_FACTOR=3
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-p5r3
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
RUN=p5r3-app-$(date -u +%Y%m%dT%H%M%SZ); echo "RUN=$RUN START=$(date -u +%FT%TZ)"
"$B/crawler2-storage" migrate --keyspace "$KS" --skip-bucket 2>&1 | tail -3
SEEDS=$(mktemp); for i in 26 96 6 11; do printf 'http://filmhub.test/movie/movie-%03d\n' "$i"; done > "$SEEDS"
"$B/crawler2-discover" seeds "$SEEDS" --source "$RUN" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read().splitlines()[-1]); print("seeds:", d["outcomes"])'
timeout "$SECS" "$B/crawler2-storage" relay > "/tmp/$RUN.relay.log" 2>&1 &
timeout "$SECS" "$B/crawler2-extract" > "/tmp/$RUN.extract.log" 2>&1 &
timeout "$SECS" "$B/crawler2-discover" admit > "/tmp/$RUN.admit.log" 2>&1 &
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims "$CLAIMS" > "/tmp/$RUN.worker.log" 2>&1 &
wait || true
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
for f in relay extract admit worker; do echo "$f: tracebacks=$(grep -c Traceback /tmp/$RUN.$f.log || true)"; done
rm -f "$SEEDS"; echo "END=$(date -u +%FT%TZ)  (readback: nav_readback-style CQL read with the read-only role, since START)"
