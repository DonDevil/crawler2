#!/usr/bin/env bash
# Strict-navigation retry scenario (seeds with a temporary_failure mirror). Based on p5-filmhub/pipeline_persist.sh.
# Real pipeline run against FilmHub, recording to the isolated Scylla node over verified TLS (Current Phase 5).
# Strict mode external_strict (allowed domain filmhub.test), throwaway Redis, dev MinIO. Bounded: N seeds, worker
# --max-claims. Credentials are read from the gitignored secrets/ files and passed only through the environment.
#   benchmarks/p5-filmhub/pipeline_persist.sh SCYLLA_IP [N_SEEDS] [MAX_CLAIMS] [SECONDS]
set -euo pipefail
cd "$(dirname "$0")/../.."
B=.venv/bin; IP=${1:?scylla ip}; CLAIMS=${2:-80}; SECS=${3:-150}; PORT=16393; NAME=c2-p5-strictflaky-redis
trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:6379" docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
set -a; . ./.env; set +a
. <(sed 's/^/export XH_/' secrets/xhost/creds.env)
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=$IP CRAWLER2_SCYLLA__PORT=29042 CRAWLER2_SCYLLA__KEYSPACE=c2_xhost
export CRAWLER2_SCYLLA__USERNAME=$XH_APP_USER CRAWLER2_SCYLLA__PASSWORD=$XH_APP_PASSWORD
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__TLS_SERVER_NAME=$IP
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=127.0.0.0/24
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=127.0.0.1
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-p5-strictflaky
RUN=p5-strictflaky-$(date -u +%Y%m%dT%H%M%SZ)
# movie-026 and movie-096 have a temporary_failure mirror (503 first); 006/011 have instant mirrors
SP=18773; SEEDS=$(mktemp); echo "http://127.0.0.1:$SP/seed" > "$SEEDS"
python3 -I benchmarks/p5-overnight/flaky_site.py $SP "$SECS" "benchmarks/p5-overnight/result-strict-flaky-server-hits-20261202.json" > /dev/null &
sleep 1; export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
echo "RUN=$RUN"
"$B/crawler2-discover" seeds "$SEEDS" --source "$RUN" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read().splitlines()[-1]); print("seeds:", d["outcomes"])'
timeout "$SECS" "$B/crawler2-storage" relay > "/tmp/$RUN.relay.log" 2>&1 &
timeout "$SECS" "$B/crawler2-extract" > "/tmp/$RUN.extract.log" 2>&1 &
timeout "$SECS" "$B/crawler2-discover" admit > "/tmp/$RUN.admit.log" 2>&1 &
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims "$CLAIMS" > "/tmp/$RUN.worker.log" 2>&1 &
wait || true
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
for f in relay extract admit worker; do echo "$f: tracebacks=$(grep -c Traceback /tmp/$RUN.$f.log || true)"; done
for s in $(docker exec "$NAME" redis-cli --scan --pattern 'events:*'); do
  echo "stream $s len=$(docker exec "$NAME" redis-cli xlen "$s") groups(name,pending,lag)=$(docker exec "$NAME" redis-cli xinfo groups "$s" | paste -sd' ' | grep -oE 'name [^ ]+|pending [0-9]+|lag [0-9]+' | paste -sd' ')"
done
rm -f "$SEEDS"
echo "$RUN" > /tmp/p5-strictflaky.last
