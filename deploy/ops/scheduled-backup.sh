#!/usr/bin/env bash
# Scheduled Scylla backup: snapshot + verify + off-box copy + retention + status file. Configurable; see backup.conf.example.
#   deploy/ops/scheduled-backup.sh [--config FILE] run      create, verify, copy off-box, prune, write status
#   deploy/ops/scheduled-backup.sh [--config FILE] check    exit 1 if the newest verified backup is older than MAX_AGE_HOURS (or missing)
# Credentials: a read-only role; the password file is read here, written to a 0600 cqlshrc, copied into the container for the
# run and removed afterwards. Nothing secret is printed, logged or stored in the backup set or the status file.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd); root=$(cd "$here/../.." && pwd); cd "$root"
conf="${C2_BACKUP_CONF:-}"; mode=""
while [ $# -gt 0 ]; do case "$1" in --config) conf=$2; shift 2;; run|check) mode=$1; shift;; *) echo "unknown argument $1" >&2; exit 2;; esac; done
[ -n "$mode" ] || { echo "usage: $0 [--config FILE] run|check" >&2; exit 2; }
[ -z "$conf" ] && [ -f "$here/backup.conf" ] && conf="$here/backup.conf"
[ -n "$conf" ] && [ -f "$conf" ] || { echo "no config (use --config, \$C2_BACKUP_CONF or deploy/ops/backup.conf)" >&2; exit 2; }
CONTAINER=""; KEYSPACES=""; CQL_USER=""; CQL_PASSWORD_FILE=""; CA_FILE=""; BACKUP_BIN="env/bin/crawler2-backup"
LOCAL_DIR=""; KEEP_LOCAL=7; REMOTE=""; REMOTE_SSH_OPTS="-o BatchMode=yes -o ConnectTimeout=15"; KEEP_REMOTE=14; MAX_AGE_HOURS=26
while IFS='=' read -r k v; do
  k=${k//[[:space:]]/}; case "$k" in ""|\#*) continue;; esac
  v=${v%%#*}; v=$(echo "$v" | xargs 2>/dev/null || true)
  case "$k" in CONTAINER|KEYSPACES|CQL_USER|CQL_PASSWORD_FILE|CA_FILE|BACKUP_BIN|LOCAL_DIR|KEEP_LOCAL|REMOTE|REMOTE_SSH_OPTS|KEEP_REMOTE|MAX_AGE_HOURS) printf -v "$k" '%s' "$v";;
    *) echo "unknown key in $conf: $k" >&2; exit 2;; esac
done <"$conf"
[ -n "$LOCAL_DIR" ] || { echo "LOCAL_DIR is required" >&2; exit 2; }
[[ "$KEEP_LOCAL" =~ ^[0-9]+$ && "$KEEP_REMOTE" =~ ^[0-9]+$ && "$MAX_AGE_HOURS" =~ ^[0-9]+$ ]] || { echo "numeric setting is not a number" >&2; exit 2; }
mkdir -p "$LOCAL_DIR"; status="$LOCAL_DIR/status.json"

if [ "$mode" = check ]; then
  python3 - "$status" "$MAX_AGE_HOURS" <<'PY'
import json, sys, datetime as d
try: s = json.load(open(sys.argv[1]))
except Exception: print("FAIL: no status file (no backup has completed)"); sys.exit(1)
age = (d.datetime.now(d.UTC) - d.datetime.fromisoformat(s["last_success_utc"])).total_seconds() / 3600
ok = age <= float(sys.argv[2])
print(("OK" if ok else "FAIL") + f": last verified backup {s['tag']} is {age:.1f} h old (limit {sys.argv[2]} h); off-box: {s['offbox']}")
sys.exit(0 if ok else 1)
PY
  exit $?
fi

exec 9>"$LOCAL_DIR/.lock"; flock -n 9 || { echo "another backup is running" >&2; exit 3; }
tag="bk$(date -u +%Y%m%dT%H%M%SZ)"; dest="$LOCAL_DIR/$tag"; t0=$(date +%s)
rc="/tmp/c2bk-$tag.cqlshrc"; carc="/tmp/c2bk-$tag-ca.pem"; local_rc=$(mktemp)
cleanup(){ docker exec "$CONTAINER" rm -f "$rc" "$carc" >/dev/null 2>&1 || true; rm -f "$local_rc"; }
trap cleanup EXIT
umask 077
{ printf '[authentication]\nusername = %s\npassword = ' "$CQL_USER"; tr -d '\n' <"$CQL_PASSWORD_FILE"
  printf '\n[connection]\nhostname = 127.0.0.1\nport = 9042\nssl = true\n[ssl]\ncertfile = %s\nvalidate = true\n' "$carc"; } >"$local_rc"
docker cp "$CA_FILE" "$CONTAINER:$carc" >/dev/null; docker cp "$local_rc" "$CONTAINER:$rc" >/dev/null
args=(); for ks in $KEYSPACES; do args+=(--keyspace "$ks"); done
"$BACKUP_BIN" create "$dest" "${args[@]}" --scylla-container "$CONTAINER" --scylla-cqlshrc "$rc" --tag "$tag" --repo "$root" >"$LOCAL_DIR/.last-create.json"
grep -q '"verify_ok": true' "$LOCAL_DIR/.last-create.json" || { echo "backup verification FAILED for $tag" >&2; exit 1; }
# remove the node-side snapshots for this tag (they hardlink SSTables and would otherwise grow the volume)
for ks in $KEYSPACES; do docker exec "$CONTAINER" curl -sfS -X DELETE "http://127.0.0.1:10000/storage_service/snapshots?tag=$tag&kn=$ks" >/dev/null || echo "warning: could not clear snapshot $tag/$ks" >&2; done
offbox="skipped (REMOTE not set)"
if [ -n "$REMOTE" ]; then
  # REMOTE=user@host (the restricted key's forced command, deploy/ops/c2-backup-recv.py, chooses the directory). The key can only:
  # rsync-push into the backup base, verify a tag against its MANIFEST.json, list, and prune (keeps >= 3 verified sets).
  host=${REMOTE%%:*}
  # shellcheck disable=SC2086
  if rsync -a -e "ssh $REMOTE_SSH_OPTS" "$dest" "$host:./" \
     && ssh $REMOTE_SSH_OPTS "$host" "verify $tag" >"$LOCAL_DIR/.last-remote-verify" 2>&1; then
    offbox="ok, remote-verified ($host)"
    ssh $REMOTE_SSH_OPTS "$host" "prune $KEEP_REMOTE" >/dev/null 2>&1 || echo "warning: remote prune failed" >&2
  else
    offbox="FAILED"; cat "$LOCAL_DIR/.last-remote-verify" >&2 2>/dev/null || true
  fi
fi
"$BACKUP_BIN" prune "$LOCAL_DIR" --keep "$KEEP_LOCAL" --yes >/dev/null
size=$(du -sb "$dest" | cut -f1)
python3 - "$status" "$tag" "$size" "$(( $(date +%s) - t0 ))" "$offbox" "${REMOTE:+1}" <<'PY'
import json, sys, datetime as d
path, tag, size, secs, offbox, remote_required = sys.argv[1:7]
now = d.datetime.now(d.UTC).isoformat(timespec="seconds")
try: st = json.load(open(path))
except Exception: st = {}
st.update({"last_attempt_utc": now, "last_attempt_tag": tag, "last_attempt_offbox": offbox})
# success = verified locally AND (no off-box configured OR verified off-box). A local-only archive never counts when REMOTE is set.
if offbox != "FAILED" and (offbox.startswith("ok") or not remote_required):
    st.update({"last_success_utc": now, "tag": tag, "bytes": int(size), "seconds": int(secs), "offbox": offbox})
json.dump(st, open(path, "w"), indent=2)
PY
echo "backup $tag done: $size bytes, $(( $(date +%s) - t0 )) s, off-box: $offbox"
[ "$offbox" != "FAILED" ] || exit 4
