#!/usr/bin/env bash
# Browser pool INSIDE the hardened container recording to the isolated Scylla node over verified TLS (Phase 5, 5.3/6.3).
#   benchmarks/p5-filmhub/container_persist.sh SCYLLA_IP [N_SEEDS] [SECONDS]
# Container: localhost/crawler2-browser:dev, uid 10001, read-only root, cap-drop ALL, no-new-privileges, --init, 512 MB /tmp
# tmpfs, 1536 MB limit, CA mounted read-only, credentials only through 0600 env-files (never argv, never printed).
# Redis: throwaway, ACL user `crawler2` from deploy/secure/redis.acl.template (default user off). The relay, extractor and
# admission processes run on the host (they are not the browser pool); only the browser worker is containerised.
# FilmHub request budget: N_SEEDS pages plus their sub-resources (about 15 requests per page), asserted from FilmHub's ledger by the caller.
set -euo pipefail
cd "$(dirname "$0")/../.."
IP=${1:?scylla ip}; N=${2:-6}; SECS=${3:-150}
B=.venv/bin; [ -x "$B/crawler2-worker" ] || B=env/bin
PORT=16399; RNAME=c2-p5-bredis; WNAME=c2-p5-bworker; NET=crawler2_backend
TMP=$(mktemp -d); chmod 700 "$TMP"
cleanup() { docker rm -f "$RNAME" "$WNAME" >/dev/null 2>&1 || true; rm -rf "$TMP"; }
trap cleanup EXIT
docker rm -f "$RNAME" "$WNAME" >/dev/null 2>&1 || true
nc -z -w3 "$IP" 29042 || { echo "scylla $IP:29042 unreachable"; exit 2; }
set -a; . ./.env; set +a
. <(sed 's/^/export XH_/' secrets/xhost/creds.env)
RP=$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)
grep -v '^[[:space:]]*#' deploy/secure/redis.acl.template | grep '^user \(default\|crawler2\) ' \
  | sed -e "s|@NAMESPACE@|crawler2|g" -e "s|@EVENTS_PREFIX@|events:|g" -e "s|@REDIS_APP_PASSWORD@|$RP|g" > "$TMP/users.acl"
chmod 644 "$TMP/users.acl"
docker run -d --name "$RNAME" --network "$NET" -p "127.0.0.1:$PORT:6379" -v "$TMP/users.acl:/etc/redis-acl/users.acl:ro" \
  docker.io/library/redis:7.4.2-alpine redis-server --aclfile /etc/redis-acl/users.acl --appendonly no >/dev/null
sleep 1
cat > "$TMP/worker.env" <<EOF
CRAWLER2_REDIS__HOST=$RNAME
CRAWLER2_REDIS__USERNAME=crawler2
CRAWLER2_REDIS__PASSWORD=$RP
CRAWLER2_SCYLLA__CONTACT_POINTS=$IP
CRAWLER2_SCYLLA__PORT=29042
CRAWLER2_SCYLLA__KEYSPACE=c2_xhost
CRAWLER2_SCYLLA__USERNAME=$XH_APP_USER
CRAWLER2_SCYLLA__PASSWORD=$XH_APP_PASSWORD
CRAWLER2_SCYLLA__TLS_ENABLED=true
CRAWLER2_SCYLLA__TLS_CA_FILE=/run/secrets/ca.pem
CRAWLER2_SCYLLA__TLS_SERVER_NAME=$IP
CRAWLER2_MINIO__ENDPOINT=minio:9000
CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER
CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD
CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32
CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict
CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test
CRAWLER2_WORKERS__FETCH__USER_AGENT=crawler2-p5-container
CRAWLER2_WORKERS__BROWSER_ENGINE__CLICK_DISCOVERY=true
CRAWLER2_WORKERS__BROWSER_ENGINE__NAVIGATION_TIMEOUT_S=25
CRAWLER2_HOST_ID=browser-ctr-1
CRAWLER2_ROLES=browser
EOF
chmod 600 "$TMP/worker.env"
cat > "$TMP/host.env" <<EOF
CRAWLER2_REDIS__HOST=127.0.0.1
CRAWLER2_REDIS__PORT=$PORT
CRAWLER2_REDIS__USERNAME=crawler2
CRAWLER2_REDIS__PASSWORD=$RP
EOF
chmod 600 "$TMP/host.env"
RUN=p5-ctr-$(date -u +%Y%m%dT%H%M%SZ)
START=$(date -u +%Y-%m-%dT%H:%M:%SZ)
IMG_REV=$(docker inspect localhost/crawler2-browser:dev --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')
echo "RUN=$RUN start=$START image_revision=$IMG_REV"
hostenv() { env $(grep -v '^$' "$TMP/host.env" | xargs) CRAWLER2_SCYLLA__CONTACT_POINTS=$IP CRAWLER2_SCYLLA__PORT=29042 CRAWLER2_SCYLLA__KEYSPACE=c2_xhost \
  CRAWLER2_SCYLLA__USERNAME=$XH_APP_USER CRAWLER2_SCYLLA__PASSWORD=$XH_APP_PASSWORD CRAWLER2_SCYLLA__TLS_ENABLED=true \
  CRAWLER2_SCYLLA__TLS_CA_FILE=$PWD/secrets/tls/ca.pem CRAWLER2_SCYLLA__TLS_SERVER_NAME=$IP \
  CRAWLER2_MINIO__ENDPOINT=127.0.0.1:${MINIO_HOST_PORT:-19000} CRAWLER2_MINIO__ACCESS_KEY=$MINIO_ROOT_USER CRAWLER2_MINIO__SECRET_KEY=$MINIO_ROOT_PASSWORD \
  CRAWLER2_WORKERS__FETCH__SSRF_ALLOWED_NETWORKS=192.168.29.136/32 CRAWLER2_WORKERS__FETCH__STRICT__MODE=external_strict \
  CRAWLER2_WORKERS__FETCH__STRICT__ALLOWED_DOMAINS=filmhub.test "$@"; }
# seed N movie pages straight into the BROWSER queue
hostenv "$B/python" -I - "$N" <<'PY'
import sys
from antipiracy_contracts.models.web import UrlRef
from crawler2.core.configuration import ExecutionQueue, Settings
from crawler2.frontier import Admission
from crawler2.frontier.redis import RedisFrontier, connect_redis
s = Settings(); f = RedisFrontier(connect_redis(s.redis), s.frontier, namespace=s.redis.namespace)
n = int(sys.argv[1]); out = []
for i in range(1, n + 1):
    u = UrlRef.of(f"http://filmhub.test/movie/movie-{i * 9:03d}")
    out.append(f.admit(Admission(u, queue=ExecutionQueue.BROWSER)).outcome.value)
print("seeds:", out)
PY
hostenv timeout "$SECS" "$B/crawler2-storage" relay > "/tmp/$RUN.relay.log" 2>&1 &
hostenv timeout "$SECS" "$B/crawler2-extract" > "/tmp/$RUN.extract.log" 2>&1 &
hostenv timeout "$SECS" "$B/crawler2-discover" admit > "/tmp/$RUN.admit.log" 2>&1 &
docker run -d --name "$WNAME" --network "$NET" --init --read-only --tmpfs /tmp:size=512m --cap-drop ALL \
  --security-opt no-new-privileges:true --memory 1536m --no-healthcheck \
  --add-host filmhub.test:192.168.29.136 \
  -v "$PWD/secrets/tls/ca.pem:/run/secrets/ca.pem:ro" --env-file "$TMP/worker.env" \
  localhost/crawler2-browser:dev crawler2-worker --pool browser --max-claims "$N" >/dev/null
timeout "$SECS" docker wait "$WNAME" >/dev/null || true
docker logs "$WNAME" > "/tmp/$RUN.worker.log" 2>&1 || true
sleep 25   # let relay/extract/admission drain the streams
wait || true
END=$(date -u +%Y-%m-%dT%H:%M:%SZ)
echo "container: user=$(docker inspect "$WNAME" --format '{{.Config.User}}') readonly=$(docker inspect "$WNAME" --format '{{.HostConfig.ReadonlyRootfs}}') capdrop=$(docker inspect "$WNAME" --format '{{.HostConfig.CapDrop}}') secopt=$(docker inspect "$WNAME" --format '{{.HostConfig.SecurityOpt}}') exit=$(docker inspect "$WNAME" --format '{{.State.ExitCode}}')"
grep -h worker_stop "/tmp/$RUN.worker.log" | sed 's/.*stats=/worker stats: /' | head -1
for f in relay extract admit worker; do echo "$f: tracebacks=$(grep -c Traceback /tmp/$RUN.$f.log || true) tls_or_auth_errors=$(grep -ciE 'ssl|certificate|authenticat|unauthorized|NOAUTH|WRONGPASS' /tmp/$RUN.$f.log || true)"; done
echo "window_utc: $START .. $END"
echo "$RUN" > /tmp/p5-ctr.last
