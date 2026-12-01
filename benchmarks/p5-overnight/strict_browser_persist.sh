#!/usr/bin/env bash
# Strict-navigation scenario with the BROWSER pool (click discovery) feeding an HTTP worker that follows candidate downloads.
# Strict-navigation retry scenario (seeds with a temporary_failure mirror). Based on p5-filmhub/pipeline_persist.sh.
# Real pipeline run against FilmHub, recording to the isolated Scylla node over verified TLS (Current Phase 5).
# Strict mode external_strict (allowed domain filmhub.test), throwaway Redis, dev MinIO. Bounded: N seeds, worker
# --max-claims. Credentials are read from the gitignored secrets/ files and passed only through the environment.
#   benchmarks/p5-filmhub/pipeline_persist.sh SCYLLA_IP [N_SEEDS] [MAX_CLAIMS] [SECONDS]
set -euo pipefail
cd "$(dirname "$0")/../.."
B=.venv/bin; IP=${1:?scylla ip}; CLAIMS=${2:-80}; SECS=${3:-150}; PORT=16394; NAME=c2-p5-strictbrowser-redis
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
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-p5-strictbrowser
RUN=p5-strictbrowser-$(date -u +%Y%m%dT%H%M%SZ)
# movie-026 and movie-096 have a temporary_failure mirror (503 first); 006/011 have instant mirrors
SEEDS=$(mktemp); for i in 26 96 6 11; do printf 'http://filmhub.test/movie/movie-%03d\n' "$i"; done > "$SEEDS"
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
echo "RUN=$RUN"
export CRAWLER2_WORKERS__BROWSER_ENGINE__CLICK_DISCOVERY=true
"$B/python" -I - "$SEEDS" <<'PY'
import sys
from antipiracy_contracts.models.web import UrlRef
from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier, connect_redis
s = Settings(); f = RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)
print("seeds:", [f.admit(Admission(UrlRef.of(u.strip()), queue=ExecutionQueue.BROWSER)).outcome.value for u in open(sys.argv[1]) if u.strip()])
PY
timeout "$SECS" "$B/crawler2-storage" relay > "/tmp/$RUN.relay.log" 2>&1 &
timeout "$SECS" "$B/crawler2-extract" > "/tmp/$RUN.extract.log" 2>&1 &
timeout "$SECS" "$B/crawler2-discover" admit > "/tmp/$RUN.admit.log" 2>&1 &
timeout "$SECS" "$B/crawler2-worker" --pool http --max-claims "$CLAIMS" > "/tmp/$RUN.worker.log" 2>&1 &
timeout "$SECS" "$B/crawler2-worker" --pool browser --max-claims 8 > "/tmp/$RUN.bworker.log" 2>&1 &
wait || true
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
for f in relay extract admit worker bworker; do echo "$f: tracebacks=$(grep -c Traceback /tmp/$RUN.$f.log || true)"; done
for s in $(docker exec "$NAME" redis-cli --scan --pattern 'events:*'); do
  echo "stream $s len=$(docker exec "$NAME" redis-cli xlen "$s") groups(name,pending,lag)=$(docker exec "$NAME" redis-cli xinfo groups "$s" | paste -sd' ' | grep -oE 'name [^ ]+|pending [0-9]+|lag [0-9]+' | paste -sd' ')"
done
rm -f "$SEEDS"
echo "$RUN" > /tmp/p5-strictbrowser.last
