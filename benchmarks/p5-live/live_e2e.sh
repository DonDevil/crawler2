#!/usr/bin/env bash
# LIVE end-to-end smoke (NOT a dev-node rehearsal): real M1 Redis (ACL, `crawler2` user), real M1 MinIO, and NitKit's LIVE Scylla
# (verified TLS, role crawler2_app). Bounded: 2 FilmHub pages + 1 local title-flip page.
#   PHASE=fetch   benchmarks/p5-live/live_e2e.sh      # discover + http worker only (no relay/extract)
#   PHASE=full    benchmarks/p5-live/live_e2e.sh      # + relay/extract/relay. Only after the Scylla owner confirms the outbox backlog is harmless
#                                                     # (relay checkpoints are shared; never run two relays against the live keyspace)
# Prints JOB_* ids; the Scylla owner reads them back. Secrets are read from files and never printed.
set -uo pipefail
cd "$(dirname "$0")/../.."
B=env/bin; PHASE=${PHASE:-fetch}; TAG=${TAG:-p5live-$(date -u +%Y%m%d-%H%M)}; LOG=${LOG:-/tmp/$TAG}; mkdir -p "$LOG"
SCYLLA_HOST=${SCYLLA_HOST:-192.168.29.226}
set -a; . ./.env; . ./secrets/app.redis.env; set +a
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=16379
export CRAWLER2_SCYLLA__CONTACT_POINTS=$SCYLLA_HOST CRAWLER2_SCYLLA__PORT=19042 CRAWLER2_SCYLLA__KEYSPACE=crawler2
export CRAWLER2_SCYLLA__USERNAME=crawler2_app CRAWLER2_SCYLLA__PASSWORD="$(cat secrets/scylla_app_password)"
export CRAWLER2_SCYLLA__TLS_ENABLED=true CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__LOCAL_DC=datacenter1
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:19000 CRAWLER2_MINIO__ACCESS_KEY="$(cat secrets/minio_app_access_key)" CRAWLER2_MINIO__SECRET_KEY="$(cat secrets/minio_app_secret)"
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32,127.0.0.1/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test,localhost
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-p5live
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
echo "TAG=$TAG PHASE=$PHASE START=$(date -u +%FT%TZ) commit=$(git rev-parse --short HEAD) scylla=$SCYLLA_HOST redis=127.0.0.1:16379(user=$CRAWLER2_REDIS__USERNAME)"
step() { # label maxclaims urls...
  local L=$1 M=$2; shift 2; local S; S=$(mktemp); printf '%s\n' "$@" > "$S"
  $B/crawler2-discover seeds "$S" --source "$TAG-$L" 2>"$LOG/discover-$L.err" | tail -1 | python3 -c 'import json,sys;d=json.loads(sys.stdin.read());print("JOB_'"$L"'="+d["crawl_job_id"],d["outcomes"])'
  timeout 60 $B/crawler2-worker --pool http --max-claims "$M" > "$LOG/worker-$L.log" 2>&1
  grep -h worker_stop "$LOG/worker-$L.log" | sed 's/.*stats=/  worker stats: /' | cut -c1-220
  echo "  worker tracebacks=$(grep -c Traceback "$LOG/worker-$L.log") unauthorized=$(grep -ci unauthorized "$LOG/worker-$L.log")"
  if [ "$PHASE" = full ]; then
    $B/crawler2-storage relay --once >/dev/null 2>&1
    timeout 90 $B/crawler2-extract --exit-when-idle 5 > "$LOG/extract-$L.log" 2>&1; echo "  extract tracebacks=$(grep -c Traceback "$LOG/extract-$L.log")"
    $B/crawler2-storage relay --once >/dev/null 2>&1
  fi
  rm -f "$S"
}
if [ -z "${ONLY_T:-}" ]; then
step A 2 http://filmhub.test/movie/movie-026 http://filmhub.test/movie/movie-011
step B 1 http://filmhub.test/movie/movie-026          # V015: same URL, second job (joins A's active task or gets its own association)
fi
D=$(mktemp -d); python3 - "$D" "$TAG" <<'PY'
import sys,pathlib
p=pathlib.Path(sys.argv[1]);(p/f"{sys.argv[2]}.html").write_text("<html><head><title>Live Title ONE</title></head><body><h1>Same body</h1><p>Stable text for the live smoke page.</p><a href='http://filmhub.test/movie/movie-050'>m</a></body></html>")
PY
PORT_T=${PORT_T:-18097}
if ss -ltn | grep -q "127.0.0.1:$PORT_T "; then echo "port $PORT_T already in use; set PORT_T" >&2; exit 1; fi
python3 -m http.server "$PORT_T" --bind 127.0.0.1 --directory "$D" >/dev/null 2>&1 &
SRV=$!; trap 'kill $SRV 2>/dev/null' EXIT; sleep 1
curl -sf "http://localhost:$PORT_T/$TAG.html" >/dev/null || { echo "local page not served" >&2; exit 1; }
echo "T_URL=http://localhost:$PORT_T/$TAG.html"
step T1 1 "http://localhost:$PORT_T/$TAG.html"
sed -i 's/Live Title ONE/Live Title TWO/' "$D/$TAG.html"
step T2 1 "http://localhost:$PORT_T/$TAG.html"
kill $SRV 2>/dev/null; rm -rf "$D"
echo "END=$(date -u +%FT%TZ) logs=$LOG"
