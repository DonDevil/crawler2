#!/usr/bin/env bash
# Bounded Scylla outage/retry test on the LIVE secured node as crawler2_app (verified TLS), from main (V015+V016 code).
# Throwaway local Redis, FilmHub seeds only, one crawl job, NO relay/extract/admit. The peer (NitKit) stops and restarts
# the Scylla container mid-run; the worker keeps running. Pacing (default interval) stretches 40 seeds over ~160 s.
#   benchmarks/p5-live/outage_live.sh [SEEDS=40] [INTERVAL_S=4] [TIMEOUT_S=300]
#   Rerun of a subset: SEED_LIST="5 9 11" MAX_CLAIMS=60 benchmarks/p5-live/outage_live.sh 19 2 200
set -euo pipefail
cd "$(dirname "$0")/../.."
B=env/bin; N=${1:-40}; IV=${2:-4}; SECS=${3:-300}; PORT=16399; NAME=c2-live-outage-redis
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:6379" docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
set -a; . ./.env; set +a
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=192.168.29.226 CRAWLER2_SCYLLA__PORT=19042 CRAWLER2_SCYLLA__KEYSPACE=crawler2
export CRAWLER2_SCYLLA__USERNAME=crawler2_app CRAWLER2_SCYLLA__PASSWORD="$(cat secrets/scylla_app_password)"
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__LOCAL_DC=datacenter1
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-live-outage
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=$IV
RUN=live-outage-$(date -u +%Y%m%dT%H%M%SZ); echo "RUN=$RUN START=$(date -u +%FT%TZ) commit=$(git rev-parse --short HEAD)"
SEEDS=/tmp/$RUN.seeds; for i in ${SEED_LIST:-$(seq 1 "$N")}; do printf 'http://filmhub.test/movie/movie-%03d\n' "$i"; done > "$SEEDS"
"$B/crawler2-discover" seeds "$SEEDS" --source "$RUN" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read().splitlines()[-1]); print("seeds:", d["outcomes"]); print("CRAWL_JOB_ID=" + d["crawl_job_id"])'
echo "WORKER_START=$(date -u +%FT%TZ)"
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims "${MAX_CLAIMS:-$N}" > "/tmp/$RUN.worker.log" 2>&1 || true
echo "WORKER_END=$(date -u +%FT%TZ)"
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
echo "worker: tracebacks=$(grep -c Traceback /tmp/$RUN.worker.log || true) unauthorized=$(grep -ci 'unauthorized' /tmp/$RUN.worker.log || true) job_outcome_failed=$(grep -c job_outcome_failed /tmp/$RUN.worker.log || true) record_failed=$(grep -c record_failed /tmp/$RUN.worker.log || true)"
echo "END=$(date -u +%FT%TZ) log=/tmp/$RUN.worker.log seeds=$SEEDS"
