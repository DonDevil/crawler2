#!/usr/bin/env bash
# Render, check and (optionally) load the host allowlist with an AUTOMATIC REVERT, so a bad rule set cannot
# lock the machine out. Nothing is changed unless you pass --apply. Needs root (uses `sudo -A` when SUDO_ASKPASS is set).
#
#   deploy/firewall/apply-host-allowlist.sh --lan-iface wlp45s0 --db-client 192.168.29.126 --ssh-from 192.168.29.0/24 --check
#   deploy/firewall/apply-host-allowlist.sh ... --apply [--revert-after 180]   # then verify and run: ... --keep
#   deploy/firewall/apply-host-allowlist.sh --remove                            # delete the table now
#
# Options: --db-client IP-or-CIDR (repeatable; REQUIRED unless --no-db: crawler host, input chain only), --db-port N (default 29042; the live node uses 19042), --lan-iface IF (optional, unused),
#   --ssh-from CIDR (repeatable) | --no-ssh (explicitly block ssh), --allow-kdeconnect, --allow-mdns.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
clients=(); no_db=0; ssh_from=(); no_ssh=0; kde=0; mdns=0; iface=""; port=29042; mode=""; revert=180
while [ $# -gt 0 ]; do case "$1" in
  --db-client) clients+=("$2"); shift 2;; --db-port) port=$2; shift 2;; --lan-iface) iface=$2; shift 2;;
  --ssh-from) ssh_from+=("$2"); shift 2;; --no-ssh) no_ssh=1; shift;; --allow-kdeconnect) kde=1; shift;;
  --allow-mdns) mdns=1; shift;; --no-db) no_db=1; shift;; --revert-after) revert=$2; shift 2;;
  --check|--apply|--keep|--remove) mode=${1#--}; shift;; *) echo "unknown option $1" >&2; exit 2;; esac; done
[ -n "$mode" ] || { echo "choose --check, --apply, --keep or --remove" >&2; exit 2; }
S=(sudo); [ -n "${SUDO_ASKPASS:-}" ] && S=(sudo -A -p "")
case $mode in
  remove) "${S[@]}" nft delete table inet c2_host 2>/dev/null && echo "table inet c2_host removed" || echo "table was not loaded"
          "${S[@]}" systemctl stop c2-host-allowlist-revert.timer 2>/dev/null || true; exit 0;;
  keep)   "${S[@]}" systemctl stop c2-host-allowlist-revert.timer && echo "revert timer cancelled: rules stay until reboot or --remove"; exit 0;;
esac
[ "${#clients[@]}" -gt 0 ] || [ "$no_db" -eq 1 ] || { echo "--db-client is required (address or CIDR), or --no-db for a host that publishes no database port" >&2; exit 2; }
[[ "$port" =~ ^[0-9]+$ && "$iface" =~ ^[A-Za-z0-9_.-]*$ ]] || { echo "bad --db-port/--lan-iface" >&2; exit 2; }
for c in "${clients[@]}" "${ssh_from[@]}"; do [[ "$c" =~ ^[0-9./]+$ ]] || { echo "bad address $c" >&2; exit 2; }; done
if [ "${#ssh_from[@]}" -eq 0 ] && [ "$no_ssh" -eq 0 ]; then
  echo "refusing: decide about SSH explicitly (--ssh-from CIDR or --no-ssh); ssh.socket listens on :22 today" >&2; exit 2; fi
extra=""
for c in "${ssh_from[@]}"; do extra+="        tcp dport 22 ip saddr $c accept"$'\n'; done
[ "$kde" -eq 1 ] && extra+="        tcp dport 1714-1764 accept"$'\n'"        udp dport 1714-1764 accept"$'\n'
[ "$mdns" -eq 1 ] && extra+="        udp dport 5353 accept"$'\n'
rules=$(mktemp); trap 'rm -f "$rules"' EXIT
python3 - "$here/host-allowlist.nft.template" "$rules" "$iface" "$port" "$(IFS=,; echo "${clients[*]}")" "$extra" "$no_db" <<'PY'
import sys
src, dst, iface, port, clients, extra, no_db = sys.argv[1:8]
t = open(src).read().replace("@LAN_IFACE@", iface).replace("@DB_PORT@", port)
t = t.replace("@DB_CLIENT_IPS@", clients.replace(",", ", ")).replace("@EXTRA_INPUT_RULES@\n", extra)
if no_db == "1":  # crawler host: input chain only (no published database port, so no forward chain)
    import re
    t = re.sub(r"    set db_clients \{.*?\n    \}\n\n", "", t, flags=re.S)
    t = re.sub(r"\n    chain forward \{.*?\n    \}\n", "\n", t, flags=re.S)
open(dst, "w").write(t)
PY
"${S[@]}" nft -c -f "$rules" && echo "ruleset syntax OK (check only; nothing loaded)"
[ "$mode" = check ] && { echo "--- rendered:"; cat "$rules"; exit 0; }
"${S[@]}" nft delete table inet c2_host 2>/dev/null || true
# arm the revert BEFORE loading, so a failure after loading cannot leave the rules in place unattended
"${S[@]}" systemd-run --quiet --unit=c2-host-allowlist-revert --on-active="${revert}s" nft delete table inet c2_host
"${S[@]}" nft -f "$rules"
echo "LOADED. Auto-revert in ${revert}s unless you run --keep. Verify now: DB clients can connect; others cannot; ssh/dhcp as intended."
