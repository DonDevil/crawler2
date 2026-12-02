#!/usr/bin/env bash
# Bounded V015 verification on NitKit's LIVE Scylla as crawler2_app (verified TLS), same limits as app_least_privilege.sh:
# throwaway local Redis, FilmHub seeds only, no relay/extract/admit. Two jobs admit overlapping seeds BEFORE the worker
# runs, so job B joins job A's active task for movie-096. Then the worker drains the queue and the job-to-URL rows are read back.
#   benchmarks/p5-live/job_url_live.sh [SECONDS]
set -euo pipefail
cd "$(dirname "$0")/../.."
B=env/bin; SECS=${1:-90}; PORT=16398; NAME=c2-live-v015-redis
SCYLLA_HOST=${SCYLLA_HOST:-192.168.29.226}
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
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
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-live-v015
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
RUN=live-v015-$(date -u +%Y%m%dT%H%M%SZ); echo "RUN=$RUN START=$(date -u +%FT%TZ) commit=$(git rev-parse --short HEAD)"
seeds() { for i in "$@"; do printf 'http://filmhub.test/movie/movie-%03d\n' "$i"; done; }
A=$(mktemp); Bf=$(mktemp); seeds 26 96 6 > "$A"; seeds 96 11 > "$Bf"
for pair in "A:$A" "B:$Bf"; do
  "$B/crawler2-discover" seeds "${pair#*:}" --source "$RUN-${pair%%:*}" | python3 -c '
import json,sys; d=json.loads(sys.stdin.read().splitlines()[-1]); print("seeds '"${pair%%:*}"':", d["outcomes"]); print("JOB_'"${pair%%:*}"'=" + d["crawl_job_id"])'
done
rm -f "$A" "$Bf"
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims 20 > "/tmp/$RUN.worker.log" 2>&1 &
wait || true
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
echo "worker: tracebacks=$(grep -c Traceback /tmp/$RUN.worker.log || true) unauthorized=$(grep -ci 'unauthorized' /tmp/$RUN.worker.log || true) job_outcome_failed=$(grep -c job_outcome_failed /tmp/$RUN.worker.log || true)"
echo "END=$(date -u +%FT%TZ) log=/tmp/$RUN.worker.log"
