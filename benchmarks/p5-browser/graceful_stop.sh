#!/usr/bin/env bash
# Graceful stop of the real browser worker container with tasks in flight (Phase 5, 6.3/6.4). No Scylla (--no-record).
#   benchmarks/p5-browser/graceful_stop.sh [N_SEEDS]    FilmHub budget: N_SEEDS pages x ~15 requests (N=10 -> ~150)
set -euo pipefail
cd "$(dirname "$0")/../.."
N=${1:-10}; B=.venv/bin; [ -x "$B/python" ] || B=env/bin; PORT=16396; RN=c2-p5-gs-redis; W1=c2-p5-gs-w1; W2=c2-p5-gs-w2
trap 'docker rm -f $RN $W1 $W2 >/dev/null 2>&1 || true' EXIT
docker rm -f $RN $W1 $W2 >/dev/null 2>&1 || true
docker run -d --name $RN --network crawler2_backend -p 127.0.0.1:$PORT:6379 docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null
sleep 1
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
"$B/python" -I - "$N" <<'PY'
import sys
from antipiracy_contracts.models.web import UrlRef
from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier, connect_redis
s = Settings(); f = RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)
for i in range(1, int(sys.argv[1]) + 1):
    f.admit(Admission(UrlRef.of(f"http://filmhub.test/movie/movie-{i*7:03d}"), queue=ExecutionQueue.BROWSER))
PY
states() { for k in $(docker exec $RN redis-cli --scan --pattern 'crawler2:fr:task:*'); do docker exec $RN redis-cli hget "$k" st; done | sort | uniq -c | tr '\n' ' '; echo; }
run() { docker run -d --name "$1" --network crawler2_backend --init --read-only --tmpfs /tmp:size=512m --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 1536m --no-healthcheck --add-host filmhub.test:192.168.29.136 \
  -e CRAWLER2_REDIS__HOST=$RN -e CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32 \
  -e CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict -e CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test \
  -e CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0 -e CRAWLER2_FRONTIER__LEASE_TTL_S=10 -e CRAWLER2_WORKERS__RECOVER_EVERY_S=3 \
  localhost/crawler2-browser:dev crawler2-worker --pool browser --no-record >/dev/null; }
echo "seeded: $(states)"
run $W1; sleep 6
echo "before stop: $(states)"
S=$(date +%s.%N); docker stop -t 30 $W1 >/dev/null; E=$(date +%s.%N)
echo "stop_seconds=$(python3 -c "print(round($E-$S,2))") exit=$(docker inspect $W1 --format '{{.State.ExitCode}}') oom=$(docker inspect $W1 --format '{{.State.OOMKilled}}')"
docker logs $W1 2>&1 | grep -a "worker_stop\|Traceback" | sed 's/.*stats=/stats=/' | head -3 | cut -c1-300
echo "after stop: $(states)"
run $W2; sleep 45
echo "after second worker: $(states)"
docker logs $W2 2>&1 | grep -a "worker_stop\|Traceback" | head -2 | cut -c1-200 || true
docker stop -t 30 $W2 >/dev/null; echo "w2 exit=$(docker inspect $W2 --format '{{.State.ExitCode}}')"
