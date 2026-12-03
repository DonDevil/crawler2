#!/usr/bin/env bash
set -uo pipefail
cd ~/anti_piracy/crawler2
B=env/bin; PORT=16410; KS=c2_rehearsal; LOG=${LOG:-/tmp/c2-rehearsal}; mkdir -p $LOG
set -a; . ./.env; set +a
export CRAWLER2_REDIS__HOST=127.0.0.1 CRAWLER2_REDIS__PORT=$PORT
export CRAWLER2_SCYLLA__CONTACT_POINTS=127.0.0.1 CRAWLER2_SCYLLA__PORT=19042 CRAWLER2_SCYLLA__KEYSPACE=$KS CRAWLER2_SCYLLA__LOCAL_DC=datacenter1
export CRAWLER2_MINIO__ENDPOINT=127.0.0.1:19000 CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
export CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32,127.0.0.1/32
export CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test,localhost
export CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-rehearsal
export CRAWLER2_FRONTIER__BASE_BACKOFF_S=2 CRAWLER2_FRONTIER__DEFAULT_INTERVAL_S=0
step(){ # $1 label, rest = seed urls
  L=$1; shift; S=$(mktemp); printf '%s\n' "$@" > $S
  $B/crawler2-discover seeds $S --source reh-$L 2>&1 | tail -1 | python3 -c 'import json,sys;d=json.loads(sys.stdin.read());print("'$L'",d["crawl_job_id"],d["outcomes"])'
  timeout 40 $B/crawler2-worker --pool http --max-claims ${MAXC:-3} > $LOG/worker-$L.log 2>&1
  grep -h worker_stop $LOG/worker-$L.log | sed 's/.*stats=/  stats /' | cut -c1-200
  $B/crawler2-storage relay --once >/dev/null 2>&1
  timeout 60 $B/crawler2-extract --exit-when-idle 5 > $LOG/extract-$L.log 2>&1; echo "  extract tracebacks=$(grep -c Traceback $LOG/extract-$L.log)"
  $B/crawler2-storage relay --once >/dev/null 2>&1; rm -f $S; }
MAXC=2 step B http://filmhub.test/movie/movie-026 http://filmhub.test/movie/movie-011
# local page whose <title> flips; body otherwise identical
D=$(mktemp -d); python3 - "$D" <<'PY'
import sys,pathlib
p=pathlib.Path(sys.argv[1]);(p/"page.html").write_text("<html><head><title>Rehearsal Title ONE</title></head><body><h1>Same body</h1><p>Stable text for the rehearsal page.</p><a href='http://filmhub.test/movie/movie-050'>m</a></body></html>")
PY
(cd $D && python3 -m http.server 18099 --bind 127.0.0.1 >/dev/null 2>&1 & echo $! > $D/pid); sleep 1
MAXC=1 step T1 http://localhost:18099/page.html
sed -i 's/Rehearsal Title ONE/Rehearsal Title TWO/' $D/page.html
MAXC=1 step T2 http://localhost:18099/page.html
kill $(cat $D/pid) 2>/dev/null; rm -rf $D
