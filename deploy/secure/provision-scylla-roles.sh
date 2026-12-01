#!/usr/bin/env bash
# Create the least-privilege Scylla service roles on a node that ALREADY has PasswordAuthenticator +
# CassandraAuthorizer enabled. Idempotent: re-running re-asserts passwords and grants. Never prints a secret.
#
# Roles (names are prefixed by ROLE_PREFIX, default none):
#   admin      SUPERUSER, operations only (replaces the default `cassandra`; never given to a service)
#   migrator   SELECT/MODIFY/CREATE/ALTER on the keyspace: runs `crawler2-storage migrate`; no superuser
#   app        SELECT/MODIFY on the keyspace: the crawler runtime. No DDL.
#   reader     SELECT on the keyspace: read-only consumers (Control Center views)
#
# Limitation (verified 2026-12-01): in Scylla, TRUNCATE needs only MODIFY, so `app` can truncate every table
# in its keyspace. It cannot be withheld without removing write access. Mitigations: backups, one keyspace per
# service, and no credential sharing. See docs/phases/p02-storage/scylla-security.md.
#
# Secrets are read from $SECRETS_DIR (default ./secrets): scylla_admin_password, scylla_migrator_password,
# scylla_app_password, scylla_reader_password (see provision-secrets.sh). The CQL, which contains the passwords,
# goes to cqlsh over stdin; no secret appears in argv, the process list or the output.
#
#   SCYLLA_CONTAINER=scylla-tls-xhost BOOTSTRAP_USER=cassandra BOOTSTRAP_PASSWORD_FILE=<file> \
#     KEYSPACE=crawler2 deploy/secure/provision-scylla-roles.sh [--tls]
#   --tls   connect with `cqlsh --ssl` using CA_IN_CONTAINER (default /etc/scylla/tls/ca.pem)
#   CQL_HOST  address cqlsh connects to inside the container (default: loopback if open, else the container IP)
set -euo pipefail
cd "$(dirname "$0")/../.."
SECRETS_DIR=${SECRETS_DIR:-secrets}
: "${SCYLLA_CONTAINER:?set SCYLLA_CONTAINER}"
: "${KEYSPACE:?set KEYSPACE}"
: "${BOOTSTRAP_USER:?set BOOTSTRAP_USER (an existing superuser)}"
: "${BOOTSTRAP_PASSWORD_FILE:?set BOOTSTRAP_PASSWORD_FILE}"
P=${ROLE_PREFIX:-}
tls=(); ca=${CA_IN_CONTAINER:-/etc/scylla/tls/ca.pem}
[ "${1:-}" = "--tls" ] && tls=(--ssl)
[[ "$KEYSPACE" =~ ^[a-z][a-z0-9_]*$ && "$P" =~ ^[a-z0-9_]*$ ]] || { echo "bad KEYSPACE/ROLE_PREFIX" >&2; exit 2; }
for f in scylla_admin_password scylla_migrator_password scylla_app_password scylla_reader_password; do
  [ -s "$SECRETS_DIR/$f" ] || { echo "missing $SECRETS_DIR/$f (run provision-secrets.sh)" >&2; exit 2; }
done
pw() { cat "$SECRETS_DIR/$1"; }
cc=/tmp/.c2-roles-$$.cqlshrc   # inside the container, mode 0600, removed on exit
cleanup() { docker exec "$SCYLLA_CONTAINER" rm -f "$cc" >/dev/null 2>&1 || true; }
trap cleanup EXIT
{ printf '[ssl]\ncertfile = %s\nvalidate = true\n\n[authentication]\nusername = %s\npassword = %s\n' \
    "$ca" "$BOOTSTRAP_USER" "$(cat "$BOOTSTRAP_PASSWORD_FILE")"; } \
  | docker exec -i "$SCYLLA_CONTAINER" sh -c "umask 077; cat > $cc"

# A --cqlshrc without [connection] drops the container's default host, and the dev image listens on the
# container address (rpc_address), not on loopback. Use loopback when it answers, else the container IP;
# CQL_HOST overrides. (Found when rehearsing on a plaintext dev-style node.)
host=${CQL_HOST:-}
if [ -z "$host" ]; then
  if docker exec "$SCYLLA_CONTAINER" bash -c 'exec 3<>/dev/tcp/127.0.0.1/9042' 2>/dev/null; then host=127.0.0.1
  else host=$(docker exec "$SCYLLA_CONTAINER" hostname -i | awk '{print $1}'); fi
fi
role() { # name password superuser(true|false)
  printf "CREATE ROLE IF NOT EXISTS %s WITH PASSWORD = '%s' AND LOGIN = true AND SUPERUSER = %s;\n" "$P$1" "$2" "$3"
  printf "ALTER ROLE %s WITH PASSWORD = '%s' AND LOGIN = true AND SUPERUSER = %s;\n" "$P$1" "$2" "$3"
}
{
  role admin "$(pw scylla_admin_password)" true
  role migrator "$(pw scylla_migrator_password)" false
  role app "$(pw scylla_app_password)" false
  role reader "$(pw scylla_reader_password)" false
  for perm in SELECT MODIFY CREATE ALTER; do echo "GRANT $perm ON KEYSPACE $KEYSPACE TO ${P}migrator;"; done
  for perm in SELECT MODIFY; do echo "GRANT $perm ON KEYSPACE $KEYSPACE TO ${P}app;"; done
  echo "GRANT SELECT ON KEYSPACE $KEYSPACE TO ${P}reader;"
} | docker exec -i "$SCYLLA_CONTAINER" cqlsh "${tls[@]}" --cqlshrc "$cc" "$host" >/dev/null
echo "roles ${P}{admin,migrator,app,reader} provisioned for keyspace $KEYSPACE (passwords not printed)" >&2
echo "NOT done here (operator step, needs approval on a live node): disable the default role with" >&2
echo "  ALTER ROLE cassandra WITH LOGIN = false;   -- only after ${P}admin is verified to log in" >&2
