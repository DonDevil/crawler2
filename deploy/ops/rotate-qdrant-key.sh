#!/usr/bin/env bash
# Rotate the Qdrant API key of a compose project whose key comes from an env file. The key is never printed.
#   deploy/ops/rotate-qdrant-key.sh --env-file F --compose-file C [--url URL] [--var NAME] [--dry-run]
#   deploy/ops/rotate-qdrant-key.sh --env-file F --finalize        # shred the saved old-key copy after consumers are updated
# Steps: save the old env file (0600) -> write a new random key -> recreate the container -> verify the NEW key works and the OLD
# key and no key are refused -> on any failure restore the old file and recreate again. The index data volume is kept.
# After a successful rotation every client holding the old key must be updated (they will get 401 until then).
set -euo pipefail
envf=""; comp=""; url="http://127.0.0.1:16333"; var="FINGERPRINTER_INDEX__API_KEY"; mode=rotate
while [ $# -gt 0 ]; do case "$1" in --env-file) envf=$2; shift 2;; --compose-file) comp=$2; shift 2;; --url) url=$2; shift 2;;
  --var) var=$2; shift 2;; --dry-run) mode=dry; shift;; --finalize) mode=finalize; shift;; *) echo "unknown $1" >&2; exit 2;; esac; done
[ -f "$envf" ] || { echo "--env-file is required and must exist" >&2; exit 2; }
[[ "$var" =~ ^[A-Z_][A-Z0-9_]*$ ]] || { echo "bad --var" >&2; exit 2; }
if [ "$mode" = finalize ]; then
  shopt -s nullglob; n=0; for f in "$envf".prev-*; do shred -u "$f" && n=$((n+1)); done; echo "shredded $n saved old-key file(s)"; exit 0; fi
[ -f "$comp" ] || { echo "--compose-file is required" >&2; exit 2; }
getkey(){ sed -n "s/^$var=//p" "$envf" | tr -d '\n'; }
old=$(getkey); [ -n "$old" ] || { echo "$var not found in $envf" >&2; exit 2; }
http(){ curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$@" "$url/collections" || true; }
echo "current key works: $(http -H "api-key: $old")   no key: $(http)"
[ "$mode" = dry ] && { echo "dry run: nothing changed"; exit 0; }
umask 077
ts=$(date -u +%Y%m%dT%H%M%SZ); prev="$envf.prev-$ts"; cp -p "$envf" "$prev"; chmod 600 "$prev"
new=$(openssl rand -hex 24); tmp=$(mktemp "$envf.XXXXXX")
{ grep -v "^$var=" "$envf" || true; printf '%s=%s\n' "$var" "$new"; } >"$tmp"; chmod 600 "$tmp"; mv "$tmp" "$envf"
up(){ docker compose -f "$comp" --env-file "$envf" up -d --force-recreate >/dev/null; }
rollback(){ echo "FAILED: restoring the previous key file" >&2; cp -p "$prev" "$envf"; up || true; exit 1; }
up || rollback
ok=""; for _ in $(seq 1 60); do [ "$(http -H "api-key: $new")" = 200 ] && { ok=1; break; }; sleep 1; done
[ -n "$ok" ] || rollback
o=$(http -H "api-key: $old"); n=$(http)
[[ "$o" =~ ^(401|403)$ && "$n" =~ ^(401|403)$ ]] || { echo "old key returned $o, no key returned $n (expected 401/403)" >&2; rollback; }
echo "rotated: new key works (200), old key refused ($o), no key refused ($n)"
echo "Old key saved at $prev (0600). Update every client, then run: $0 --env-file $envf --finalize"
