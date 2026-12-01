#!/usr/bin/env bash
# Browser-pool load inside the hardened browser container (Phase 5, 6.3). Local fixture site only (loopback in the container).
#   benchmarks/p5-browser/container_load.sh OUT_PREFIX DURATION CONCURRENCY CONTEXTS RSS_LIMIT_MB
set -euo pipefail
cd "$(dirname "$0")/../.."
OUT=${1:?out prefix}; DUR=${2:-60}; CONC=${3:-4}; CTX=${4:-2}; RSS=${5:-1100}
NAME=c2-p5-bload; trap 'docker rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker run -d --name "$NAME" --init --read-only --tmpfs /tmp:size=512m --cap-drop ALL --security-opt no-new-privileges:true \
  --memory 1536m --no-healthcheck \
  -v "$PWD/benchmarks/p5-browser/load.py:/bench/benchmarks/p5-browser/load.py:ro" -v "$PWD/tests:/bench/tests:ro" \
  localhost/crawler2-browser:dev python -I /bench/benchmarks/p5-browser/load.py /tmp/result.json \
  --duration "$DUR" --concurrency "$CONC" --contexts "$CTX" --rss-limit-mb "$RSS" >/dev/null
( while docker ps -q --filter name=$NAME | grep -q .; do docker stats --no-stream --format '{{.MemUsage}} {{.CPUPerc}}' $NAME; sleep 5; done ) > "$OUT.stats.txt" 2>/dev/null &
timeout $((DUR + 120)) docker wait "$NAME" >/dev/null || true
wait || true
docker logs "$NAME" > "$OUT.container.log" 2>&1 || true
docker logs "$NAME" 2>&1 | grep -a "^t=\|Traceback\|Error" | tail -5 | cut -c1-160 || true
echo "oom_killed=$(docker inspect $NAME --format '{{.State.OOMKilled}}') exit=$(docker inspect $NAME --format '{{.State.ExitCode}}')"
docker logs "$NAME" 2>/dev/null | grep -a "^RESULT_JSON:" | sed "s/^RESULT_JSON://" | python3 -m json.tool > "$OUT.json" || echo "no result file"
