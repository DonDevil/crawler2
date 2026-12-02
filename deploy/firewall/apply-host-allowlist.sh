#!/usr/bin/env bash
# Render, check and (optionally) load the host allowlist with an AUTOMATIC REVERT, so a bad rule set cannot
# lock the machine out. Nothing is changed unless you pass --apply. Needs root (uses `sudo -A` when SUDO_ASKPASS is set).
#
#   deploy/firewall/apply-host-allowlist.sh --config deploy/firewall/firewall.conf --check   # or pass --db-client/--ssh-from/--db-port directly
#   deploy/firewall/apply-host-allowlist.sh ... --apply [--revert-after 180]   # then verify and run: ... --keep
#   deploy/firewall/apply-host-allowlist.sh --remove                            # delete the table now
#
# Options: --config FILE (see firewall.conf.example; every option below can live there), --db-client IP-or-CIDR (repeatable; REQUIRED unless --no-db: crawler host, input chain only), --db-port N (default 29042; the live node uses 19042), --lan-iface IF (optional, unused),
#   --ssh-from CIDR (repeatable) | --no-ssh (explicitly block ssh), --allow-kdeconnect, --allow-mdns.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
clients=(); no_db=0; ssh_from=(); no_ssh=0; kde=0; mdns=0; iface=""; port=29042; mode=""; revert=180
# Configuration file (no addresses or ports are hardcoded): --config FILE, else $C2_FIREWALL_CONF, else deploy/firewall/firewall.conf
# if present. KEY=VALUE lines, parsed (never sourced); command-line options override the file. See firewall.conf.example.
conf="${C2_FIREWALL_CONF:-}"; args=("$@"); for ((i=0;i<${#args[@]};i++)); do [ "${args[i]}" = "--config" ] && conf="${args[i+1]:-}"; done
[ -z "$conf" ] && [ -f "$here/firewall.conf" ] && conf="$here/firewall.conf"
cli_clients=0; cli_ssh=0
if [ -n "$conf" ]; then
  [ -f "$conf" ] || { echo "config file not found: $conf" >&2; exit 2; }
  while IFS='=' read -r k v; do
    k=${k//[[:space:]]/}; v=${v%%#*}; v=$(echo "$v" | xargs 2>/dev/null || true)
    case "$k" in ""|\#*) continue;; esac
    case "$k" in
      DB_CLIENTS) read -r -a clients <<<"$v";; SSH_FROM) read -r -a ssh_from <<<"$v";; DB_PORT) port=$v;; LAN_IFACE) iface=$v;;
      NO_DB) [ "$v" = 1 ] && no_db=1;; NO_SSH) [ "$v" = 1 ] && no_ssh=1;; ALLOW_MDNS) [ "$v" = 1 ] && mdns=1;;
      ALLOW_KDECONNECT) [ "$v" = 1 ] && kde=1;; REVERT_AFTER) revert=$v;;
      *) echo "unknown key in $conf: $k" >&2; exit 2;;
    esac
  done <"$conf"
fi
while [ $# -gt 0 ]; do case "$1" in
  --config) shift 2;;
  --db-client) [ "$cli_clients" -eq 0 ] && clients=(); cli_clients=1; clients+=("$2"); shift 2;; --db-port) port=$2; shift 2;; --lan-iface) iface=$2; shift 2;;
  --ssh-from) [ "$cli_ssh" -eq 0 ] && ssh_from=(); cli_ssh=1; ssh_from+=("$2"); shift 2;; --no-ssh) no_ssh=1; shift;; --allow-kdeconnect) kde=1; shift;;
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
