#!/usr/bin/env bash
# Followed by (live, tell the Scylla owner first): relay --once; crawler2-extract with CRAWLER2_EXTRACTION__CONSUMER_GROUP=<own>; relay; optionally admit with CRAWLER2_DISCOVERY__CONSUMER_GROUP=<own, created at the click event>.
# FIXTURE-BASED live browser-queue click test (local page, labelled fixture). Real ACL Redis, live Scylla, M1 MinIO.
set -uo pipefail
cd ~/anti_piracy/crawler2; B=env/bin; TAG=p5click-$(date -u +%Y%m%d-%H%M); LOG=/tmp/$TAG; mkdir -p $LOG
export SCYLLA_HOST=192.168.29.226
eval "$(sed -n '/^set -a/,/^export CRAWLER2_FRONTIER/p' benchmarks/p5-live/live_e2e.sh)"
export CRAWLER2_WORKERS__BROWSER_ENGINE__CLICK_DISCOVERY=on CRAWLER2_BROWSER_ENGINE__CLICK_DISCOVERY=on
D=$(mktemp -d); cat > $D/$TAG.html <<HTML
<html><head><title>Click fixture $TAG</title></head><body><noscript>You need to enable JavaScript to run this app.</noscript><div id="root"></div>
<script>document.getElementById('root').innerHTML='<button id="b">Watch now</button>';document.getElementById('b').onclick=function(){window.open(['http:','','filmhub.test','movie','movie-0'+(50+1)].join('/'),'_blank')}</script></body></html>
HTML
python3 -m http.server 18099 --bind 127.0.0.1 --directory $D >/dev/null 2>&1 & SRV=$!; trap 'kill $SRV 2>/dev/null; rm -rf $D' EXIT; sleep 1
curl -sf http://localhost:18099/$TAG.html >/dev/null || { echo "fixture not served"; exit 1; }
echo "TAG=$TAG URL=http://localhost:18099/$TAG.html"
S=$(mktemp); echo "http://localhost:18099/$TAG.html" > $S
$B/crawler2-discover seeds $S --source $TAG 2>/dev/null | tail -1 | python3 -c 'import json,sys;d=json.loads(sys.stdin.read());print("JOB="+d["crawl_job_id"],d["outcomes"])'
timeout 60 $B/crawler2-worker --pool http --max-claims 1 > $LOG/http.log 2>&1; grep -h 'attempt \|worker_stop' $LOG/http.log | cut -c1-260
timeout 120 $B/crawler2-worker --pool browser --max-claims 1 > $LOG/browser.log 2>&1; grep -h 'attempt \|worker_stop\|click\|Traceback' $LOG/browser.log | cut -c1-300 | head -8
echo "logs=$LOG"
