# Firewall rollout package (prepared 2026-12-02; **NOT applied on any machine**)

Status: **prepared, deferred by the owner until the final deployment, when the network environment is stable.** Nothing here has
been loaded on NitKit or Dhanush; no rule is persisted; the only firewall-related actions taken were read-only inspection and a test
in an isolated network namespace (section 7). Dhanush facts come from M1's read-only report (2026-12-02 ~10:45 UTC), not measured by M2.

## 1. Current exposure (measured on NitKit, 2026-12-02)

* No host firewall: `ufw` inactive, no `nftables`/`firewalld`; the only nft tables are Docker's (`ip nat`, `ip filter`, `ip raw`, v6 equivalents).
  `iptables FORWARD` policy is `DROP` (Docker's default) with `DOCKER-USER` and `DOCKER-FORWARD` chains.
* Listeners reachable from the LAN: **tcp 22** (ssh.socket, IPv4 and IPv6), **tcp+udp 1716** (KDE Connect, **not needed**, per the owner),
  **udp 5353** (mDNS, **keep**, per the owner), **tcp 192.168.29.226:19042** (Scylla CQL TLS, published by Docker on the LAN address only), and DHCP/ephemeral UDP.
* Loopback only: Redis container `127.0.0.1:16379`, MinIO `127.0.0.1:19000/19001`, Qdrant `127.0.0.1:16333/16334`, a **host** Redis on `127.0.0.1:6379`
  and `::1:6379` (separate from the container; its owner is not recorded here), CUPS `631`, DNS stubs.
* Docker bridges: `docker0`, `br-*` (`crawler2_backend` 172.18.0.0/16, `fingerprinter-index_default` 172.19.0.0/16, `p5-br-net` 172.30.50.0/24).
* The address of NitKit is DHCP (`192.168.29.226` today) and the owner works from several networks: **no address in this package is permanent.**

### 1b. Current exposure of Dhanush (reported by M1, 2026-12-02)

* Interface `wlp3s0` `192.168.29.126/24` (Wi-Fi, DHCP, constant across M1's sessions on Dec 1-2, but not reserved); Docker bridges `docker0`, `br-*`.
* LAN-reachable listeners: **tcp 22** (v4 and v6), **tcp+udp 1716** (KDE Connect, not ours), **udp 5353** (mDNS), a few ephemeral UDP ports. Everything else is loopback, **including every Docker published port**
  (dev Scylla 19042, Redis 16379, MinIO 19000/19001, Qdrant 16333/16334, a host Redis on 6379 that M1 did not start, metrics 9104-9106 while the pipeline runs).
* **Inbound needs besides SSH: none.** The browser egress proxy is loopback with a per-instance credential; Playwright exposes no debug port; there is no Control Center listener on Dhanush.
  If Control Center or Prometheus must scrape Dhanush, that is a new requirement (decision needed).
* **Outbound:** tcp 80/443 to the Internet (egress proxy and netguard allow only those plus configured extras; private ranges blocked by the SSRF guard except an explicit test allowlist), DNS via the local stub to the router,
  optional local Tor SOCKS probes, and **NitKit `192.168.29.226:19042` only**.

## 2. Port matrix (what must be reachable)

| # | From | To | Proto/port | Purpose | Notes |
|---|---|---|---|---|---|
| 1 | Dhanush (crawler) | NitKit | tcp **19042** | Scylla CQL, TLS + password, CA-verified | the only data-plane port currently published to the LAN |
| 2 | Operator and Dhanush | NitKit | tcp **22** | SSH management | the recovery path; IPv4 rule only (see lockout risks) |
| 3 | Operator and NitKit | Dhanush | tcp 22 | SSH management | IPv4 rule only; Dhanush needs nothing else inbound |
| 4 | LAN | NitKit | udp 5353 | mDNS | owner decision: keep |
| 5 | Control Center host | NitKit | tcp 8765 (configurable) | `crawler2-ops` operational API, TLS required off loopback | only if the API is bound off loopback; default is loopback |
| 6 | Dhanush workers | Redis | tcp 6379 | frontier, event bus | **not open and not recommended while Redis has no TLS** (below) |
| 7 | Dhanush workers | MinIO | tcp 9000 | evidence/raw objects (S3 API, plain HTTP today) | same as 6 |
| 8 | any | NitKit | tcp/udp **1716** | KDE Connect | **not needed: stays blocked** (the user stopped the KDE Connect daemon on NitKit 2026-12-02; Dhanush not touched) |
| 9 | NitKit and Dhanush | Internet | tcp 80/443 and DNS | package/image pulls (NitKit); crawl traffic (Dhanush workers, in-process egress proxy and netguard) | outbound is **not filtered** by this package; the application's SSRF guard already restricts crawl egress |

**Gap to resolve before rows 6/7 are ever opened:** the crawler's Redis and MinIO connections are not encrypted (Redis ACL password over plain TCP,
MinIO over HTTP). Across a Wi-Fi LAN that exposes credentials and data. Either keep Redis and MinIO on the same host as their clients, or add TLS
(or an SSH/WireGuard tunnel) first; do not simply open the ports. **M1's recommendation** (subject to the owner's decision): keep Redis and MinIO on the worker host (Dhanush), loopback only, so Scylla over TLS is the only LAN-crossing service. That is what this matrix assumes.
Scylla is the only service that currently needs a cross-host rule.

## 3. Docker, NAT and forwarding implications

* Docker publishes ports with DNAT: traffic to `192.168.29.226:19042` is rewritten in PREROUTING and takes the **FORWARD** path, never INPUT.
  An INPUT rule for 19042 would do nothing, so the template filters it in a **forward** chain at priority -10 using `ct original proto-dst`
  (the destination port before DNAT), and everything else in an **input** chain.
* Rules live in a **separate table `inet c2_host`**; Docker's `iptables-nft` tables are never edited, so Docker restarts and `docker compose up`
  (which recreate Docker chains and DNAT rules) do not remove or conflict with it. Removing the table restores the previous state exactly.
* Container-to-host and container-to-container traffic arrives on `docker0`/`br-*`: accepted by the input chain, and exempt from the forward drop.
  Container egress to the Internet is MASQUERADE'd by Docker's `ip nat` table and is untouched (no output filtering in this package).
* The forward rule drops traffic to the DB port from **any interface except `lo`, `docker0`, `br-*`**, unless the source is in the allowed set.
  (An earlier version matched only the Wi-Fi interface name; plugging in Ethernet would have bypassed it. Fixed 2026-12-02.)
* Published-on-loopback ports (Redis/MinIO/Qdrant) are not reachable from the LAN regardless of this table: the listener is bound to 127.0.0.1.

## 4. The ruleset (`deploy/firewall/host-allowlist.nft.template`, rendered by `apply-host-allowlist.sh`)

* Input chain, **default drop**: accept `lo`; established/related; drop invalid; accept Docker bridges; DHCP; ICMP echo/unreachable/time-exceeded (rate limited) and ICMPv6;
  `tcp 22` from the allowed management CIDR; `udp 5353` if `--allow-mdns`; everything else is counted, logged (`c2_host_drop`, 5/min) and dropped.
* Forward chain: the DB port only from `db_clients`, an **interval set** (single addresses or CIDR blocks; overlaps merged, because a client's DHCP address changes).
* No output filtering, no IPv6 rules for SSH, no KDE Connect (`--allow-kdeconnect` exists and must not be used).

All addresses, ports and options come from a **config file** (`deploy/firewall/firewall.conf`, git-ignored; template `firewall.conf.example`) or command-line
options, which override it. Nothing is hardcoded and no individual device address is required: a subnet, a single address or several entries all work.

Render and syntax-check (loads nothing; asks for sudo through the zenity askpass):

```
cp deploy/firewall/firewall.conf.example deploy/firewall/firewall.conf   # then edit DB_CLIENTS, DB_PORT, SSH_FROM, ...
SUDO_ASKPASS=<zenity script> deploy/firewall/apply-host-allowlist.sh --check
```

Choose the CIDRs on the day: the **LAN's current subnet** for SSH and the DB client set. A /24 is wider than one host; a /32 breaks when DHCP renews. That
trade-off is the owner's to make.

## 5. Rollout procedure (when the network is stable)

1. **Before:** two independent ways in: an SSH session from Dhanush **and** physical/local access to NitKit. Know the current address and subnet of both machines
   (`ip -4 addr`). Confirm backup state (`ls backups/`) and that no maintenance is running. Do not connect via IPv6 (the SSH rule is IPv4 only).
2. **Check** the rendered ruleset (section 4). Read it.
3. **Apply with the automatic revert armed** (default 180 s): `... --apply --revert-after 180`. The script arms a systemd timer **before** loading, so a failure after loading
   still removes the table.
4. **Within the window, from Dhanush:** open a **new** SSH session (proves rule 2); `nc -vz 192.168.29.226 19042` (rule 1); a Scylla login with verified TLS as `crawler2_app`
   (`benchmarks/p5-live/app_least_privilege.sh` is the existing bounded check; do not run relay/extract/admit on the live keyspace). From NitKit: `sudo nft list table inet c2_host`
   (drop counters), `journalctl -k | grep c2_host_drop`.
5. **Negative test:** apply once (also with the revert timer) with a client set that does **not** contain Dhanush and confirm Dhanush is refused on 19042 while SSH still works; then re-render correctly.
6. **Keep:** only after steps 4-5: `... --keep` cancels the revert timer. The rules remain **runtime-only**: a reboot (or `--remove`) clears them. Persisting across reboot is a separate,
   later step that needs its own approval and its own lockout analysis (it is **not** part of this package).
7. Repeat on Dhanush with the crawler-host rendering: `deploy/firewall/apply-host-allowlist.sh --no-db --ssh-from <subnet> --allow-mdns --check` (input chain only; no database port is published there). Same revert discipline; Dhanush's interface is `wlp3s0` but the ruleset does not name interfaces. Do Dhanush **after** NitKit is verified, from a session that does not depend on the Dhanush rules.

## 6. Rollback and lockout prevention

* **Automatic:** the revert timer deletes `inet c2_host` after the window unless `--keep` ran. If a step fails or you lose the session, wait for the timer.
* **Manual:** `deploy/firewall/apply-host-allowlist.sh --remove` (or `sudo nft delete table inet c2_host`) from any remaining session or the local console.
* **Reboot:** the table is not persisted, so a power cycle restores the pre-rollout state.
* **Known lockout risks:**
  1. **Network change.** The SSH and client CIDRs are tied to the current subnet. After moving to another network, the rules drop SSH and Scylla from the new subnet. Use the local console, or reboot, and re-render. This is the main reason the rollout is last.
  2. **IPv6 SSH** is not allowed. Connect over IPv4.
  3. **DHCP renewal** of Dhanush changes its address; a /32 client entry would then drop Scylla (`19042`). Prefer the subnet CIDR, accept the wider scope, or reserve the address.
  4. **Wrong CIDR typed:** the check mode prints the rendered rules; read them. The revert timer is the safety net.
  5. **Docker restart** does not affect the table (separate table). `systemctl restart nftables` is not used (service inactive).
* Do not use `ufw` for this: it is inactive and would rewrite iptables chains that Docker also manages.

## 7. Test evidence (what was and was not verified)

* **Verified (M2, 2026-12-02):** `nft -c` syntax check of the rendered ruleset for port 19042 with a single client, a CIDR client, and an overlapping pair (the last one fails without `auto-merge`, passes with it).
  **Functional test of the input chain** in an isolated network namespace (veth pair; rules loaded in the namespace only; host table list unchanged afterwards): SSH from the allowed range open, SSH from an unlisted
  source blocked, an unlisted TCP port blocked from both sources (listener present), UDP 5353 open, an unlisted UDP port blocked, ICMP echo answered, an outbound connection from the protected side gets its reply
  (established/related). 8/8 as expected.
* `--no-db` rendering syntax-checked (input chain only). 
* **Not verified:** the **forward chain with real Docker DNAT** (Dhanush reaching 19042 through the published port, and an unlisted host being refused) needs the real rollout; the namespace test did not
  include it. Nothing was tested on Dhanush. KDE Connect was not disabled (it is simply blocked by default-deny once applied; stopping the service is a separate choice). The persistence step does not exist.

## 8. Decisions still needed from the owner

1. Subnet CIDRs to allow for SSH and for the DB client on the rollout day (or a DHCP reservation for both machines).
2. Confirm Redis and MinIO stay loopback on the worker host (M1's recommendation), or choose TLS/tunnel for a cross-host path (rows 6 and 7 stay closed until then).
3. Whether `crawler2-ops` is bound off loopback (row 5) and from which host.
4. Whether to persist the rules after the rollout (needs a separate lockout analysis), and whether to stop the KDE Connect service.
