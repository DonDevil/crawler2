#!/usr/bin/env bash
# Phase 5 Redis ACL verification for the fingerprinter and the Control Center, on THROWAWAY Redis containers
# (127.0.0.1:16380 / :16381 only; never the dev or live Redis). Passwords are random, kept in a 0700 temp dir, never printed.
# Usage: run_acl_probe.sh {fingerprinter|control_center}
set -euo pipefail
cd "$(dirname "$0")/../.."
ROOT=$(cd .. && pwd)
WHO=${1:?fingerprinter|control_center}
T=$(mktemp -d); chmod 700 "$T"; trap 'docker rm -f acl-probe >/dev/null 2>&1 || true; rm -rf "$T"' EXIT
pw() { openssl rand -hex 16; }
OP=$(pw); APP=$(pw)
FP_CMDS="+ping +hello +select +client|setname +client|setinfo +client|id +multi +exec +discard +evalsha +script|load +script|exists \
+xadd +xack +xautoclaim +xgroup|create +xinfo|groups +xinfo|consumers +xlen +xpending +xrange +xreadgroup \
+hget +hgetall +hset +get +set +del +exists +ttl +type +scan +sadd +smembers +srem +zadd +zcard +zrange +zrangebyscore +zrem +zscore"
CC_CMDS="+ping +hello +select +client|setname +client|setinfo +client|id +info +exists +get +hgetall +lrange +scan +scard +smembers \
+xinfo|groups +xinfo|consumers +xlen +xrange +zcard +zrevrange"
case "$WHO" in
  fingerprinter)
    PORT=16380
    # fixtures of the fingerprinter's own test suite need FLUSHDB and KEYS; they are test-only and listed apart
    echo "user default off
user operator on >$OP ~* &* +@all
user app on >$APP ~fingerprint:* resetchannels -@all $FP_CMDS +flushdb +keys" > "$T/users.acl";;
  control_center)
    PORT=16381
    echo "user default off
user operator on >$OP ~* &* +@all
user app on >$APP %R~test_crawl:* %R~test_evidence:* %R~fingerprint:* %R~events:* %R~crawler2:fr:* resetchannels -@all $CC_CMDS" > "$T/users.acl";;
  *) exit 2;;
esac
chmod 644 "$T/users.acl"; chmod 755 "$T"
docker run -d --rm --name acl-probe -p 127.0.0.1:$PORT:6379 -v "$T:/acl:ro" redis:7.4.2-alpine redis-server --aclfile /acl/users.acl >/dev/null
sleep 2
if [ "$WHO" = fingerprinter ]; then
  cd "$ROOT/fingerprinter"
  FINGERPRINTER_TEST_REDIS_URL="redis://app:$APP@127.0.0.1:$PORT/15" timeout 600 env/bin/python -m pytest -q -rf -p no:cacheprovider \
    tests/test_producer.py tests/test_worker_acquisition.py tests/test_target_lock.py tests/test_results.py tests/test_worker.py \
    tests/test_worker_main.py tests/test_retry.py tests/test_crash_recovery.py tests/test_target.py tests/test_admin.py \
    tests/test_worker_observability.py tests/test_shared_target_storage.py tests/test_integration_e2e.py \
    tests/test_integration_submission.py tests/test_matching_handler.py tests/test_target_build_on_miss.py tests/test_target_service.py \
    tests/test_segment_cache.py 2>&1 | grep -E '^FAILED|passed|failed' | cut -c1-230 || true
else
  PY="$ROOT/crawler2/env/bin/python"; S="$ROOT/crawler2/benchmarks/p5-redis-acl/control_center_probe.py"
  SEED_USER=operator SEED_PASSWORD=$OP "$PY" -I "$S" $PORT seed
  PROBE_USER=app PROBE_PASSWORD=$APP "$PY" -I "$S" $PORT | cut -c1-150
  echo "negative control (a write by the CC user must be denied):"
  docker exec acl-probe redis-cli --user app --pass "$APP" --no-auth-warning SET test_crawl:x 1 || true
fi
echo "--- ACL LOG (denials; user, reason, object/context, command) ---"
docker exec acl-probe redis-cli --user operator --pass "$OP" --no-auth-warning ACL LOG 100 | awk '/^reason$/{getline;r=$0} /^context$/{getline;c=$0} /^object$/{getline;o=$0} /^username$/{getline;u=$0; print u" "r" "c" "o}' | sort | uniq -c
