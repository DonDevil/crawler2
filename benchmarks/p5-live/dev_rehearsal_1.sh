#!/usr/bin/env bash
# Rehearsal of the full chain on the M1 DEV Scylla (throwaway keyspace) + throwaway Redis + real MinIO. NOT live NitKit evidence.
set -uo pipefail
cd ~/anti_piracy/crawler2
B=env/bin; PORT=16410; NAME=c2-rehearsal-redis; KS=c2_rehearsal
LOG=${LOG:-/tmp/c2-rehearsal}; mkdir -p $LOG
docker rm -f $NAME >/dev/null 2>&1; docker run -d --name $NAME -p 127.0.0.1:$PORT:6379 docker.io/library/redis:7.4.2-alpine redis-server --appendonly no >/dev/null; sleep 1
set -a; . ./.env; set +a
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=127.0.0.1 CRAWLER2_SCYLLA__PORT=19042 CRAWLER2_SCYLLA__KEYSPACE=$KS CRAWLER2_SCYLLA__LOCAL_DC=datacenter1
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-rehearsal
export CRAWLER2_WORKERS__BROWSER_ENGINE__CLICK_DISCOVERY=auto
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
echo "commit=$(git rev-parse --short HEAD) start=$(date -u +%FT%TZ)"
$B/crawler2-storage migrate 2>&1 | tail -3
$B/crawler2-storage status 2>&1 | tail -3
RUN=rehearsal-$(date -u +%Y%m%dT%H%M%SZ)
S=$(mktemp); for i in 26 96 6; do printf 'http://filmhub.test/movie/movie-%03d\n' $i; done > $S
$B/crawler2-discover seeds $S --source $RUN 2>&1 | tail -2 | tee $LOG/seeds.out
rm -f $S
timeout 90 $B/crawler2-worker --pool http --max-claims 20 > $LOG/worker.log 2>&1
grep -h worker_stop $LOG/worker.log | tail -1 | cut -c1-300
echo "worker tracebacks=$(grep -c Traceback $LOG/worker.log)"
timeout 60 $B/crawler2-storage relay --once > $LOG/relay.log 2>&1; tail -2 $LOG/relay.log | cut -c1-250
timeout 90 $B/crawler2-extract --exit-when-idle 6 > $LOG/extract.log 2>&1; echo "extract exit=$? tracebacks=$(grep -c Traceback $LOG/extract.log)"; tail -3 $LOG/extract.log | cut -c1-250
timeout 60 $B/crawler2-storage relay --once > $LOG/relay2.log 2>&1
echo end=$(date -u +%FT%TZ)
