# Scylla topology: RF=1 now, RF=3 later (Current Phase 5)

> The measurement scripts and result files named below were removed from the repository with the benchmark folders; the figures are kept as recorded.

Status words follow `docs/README.md`. **Section 1 is deployed. Sections 2 onward are a plan only: nothing in them has been executed, and no three-node
or RF=3 behaviour is claimed for the current deployment.** The historical three-host qualification (`benchmarks/p5-3node/evidence/r3/`) used machines that
are no longer available.

## 1. Current (deployed 2026-12-02)

| Item | Value |
|---|---|
| Machines | NitKit (Scylla, Redis, MinIO, Qdrant) and Dhanush-Ubuntu (crawler client, off-machine backup destination) |
| Scylla nodes | **1**, container `crawler2-scylla-1`, one datacenter `datacenter1`, rack `rack1` |
| Replication | `NetworkTopologyStrategy {'datacenter1': 1}` on `crawler2` and `system_auth` (changed from SimpleStrategy on 2026-12-02; metadata only, one node, no data moved). `fingerprinter*` keyspaces were already NTS dc1:1. Legacy `crawler2_demo`, `crawler2_mh`, `crawler2_p4_it` are still SimpleStrategy RF=1 (test data, left as is) |
| Availability | **None.** NitKit down means Scylla down. Backups give disaster recovery (RPO = backup age), not failover |
| Client contact points | `CRAWLER2_SCYLLA__CONTACT_POINTS` (comma list; one entry today). Never an address in code |
| Consistency | Set in the application settings; on one node all levels behave the same. Do not tune them to chase numbers |

Settings that carry the topology (`crawler2/core/configuration/settings.py`, class `ScyllaSettings`; env prefix `CRAWLER2_SCYLLA__`):
`CONTACT_POINTS`, `PORT`, `LOCAL_DC`, `REPLICATION_STRATEGY`, `REPLICATION_FACTOR`, TLS and credential fields.

**Contact points are not replication.** Listing three contact points only tells the driver where to find the cluster. It never changes where data
is stored. `REPLICATION_STRATEGY`/`REPLICATION_FACTOR` are read **only when the migrator creates a keyspace** (`CREATE KEYSPACE IF NOT EXISTS`); they
never alter an existing keyspace. Changing replication is a schema operation (section 3), not an environment-variable change.
Set `CRAWLER2_SCYLLA__REPLICATION_STRATEGY=NetworkTopologyStrategy` for any new keyspace; the code default is still `SimpleStrategy` (harmless on one node).

RF=2 on two machines is deliberately **not** offered: QUORUM then needs both machines, so it is less available than one node.

## 2. Future production option

Three independent physical nodes, one datacenter (unless the deployment really spans sites), one rack per physical failure domain
(power/switch), `NetworkTopologyStrategy`, RF=3, QUORUM for application reads and writes (survives one node down). Three nodes on one machine is
not a failure-domain improvement.

## 3. Migration procedure RF=1 to RF=3 (not executed)

Do this only with a verified, fresh off-machine backup and the owner's approval. Each step has a stop condition.

1. **Provision** three nodes (same Scylla version as the current pinned image; same `cluster_name`, `fs.aio-max-nr >= 1048576` on each host, see `aio-limit.md`).
   Give each a stable address or certificate renewal procedure (`deploy/tls/`). Stop if a host cannot hold an address.
2. **Identity:** `endpoint_snitch: GossipingPropertyFileSnitch`; set `dc=datacenter1` and a distinct `rack` per node (`cassandra-rackdc.properties`).
   The existing node keeps `datacenter1` (changing its DC name is a different, riskier operation).
3. **TLS:** client TLS exists. Add **internode** encryption (`server_encryption_options`, `internode_encryption: all`) and issue each node a certificate whose
   SAN covers its own address and name (`deploy/tls/provision-scylla-tls.sh` takes `SCYLLA_TLS_NAMES`/`SCYLLA_TLS_IPS`). Never copy the CA key to the nodes.
4. **Authentication on every node:** `PasswordAuthenticator` + `CassandraAuthorizer`, same roles. Roles live in `system_auth`, which must be replicated first (step 7).
5. **Add nodes one at a time** (seeds: the existing node first). Wait for `UN` in `nodetool status` before the next. With tablets enabled, rebalancing is automatic.
6. **Contact points:** set `CRAWLER2_SCYLLA__CONTACT_POINTS=n1,n2,n3` on clients and `LOCAL_DC=datacenter1`. Certificates must cover every address the driver can discover.
7. **Replication (the schema operation), as an admin role:**
   ```cql
   ALTER KEYSPACE system_auth WITH replication = {'class':'NetworkTopologyStrategy','datacenter1':3};
   ALTER KEYSPACE crawler2    WITH replication = {'class':'NetworkTopologyStrategy','datacenter1':3};
   ALTER KEYSPACE fingerprinter WITH replication = {'class':'NetworkTopologyStrategy','datacenter1':3};
   ```
   (also `system_distributed`/`system_traces` per Scylla guidance.) Tablet keyspaces rebuild replicas automatically; for vnode keyspaces run `nodetool repair -full <ks>` on every node, one at a time.
8. **Verify schema agreement** (`nodetool describecluster`: one schema version) and `system_auth` repair, then log in as each role on **each** node.
9. **Verify data:** row counts of the largest tables at `ONE` against each node and at `QUORUM`; compare with the pre-migration backup counts. Stop on any difference.
10. **Application:** run the crawler's bounded test with `QUORUM`; stop one node gracefully, confirm QUORUM still serves; restore the node.
11. **Backups:** point `scheduled-backup.sh` at a node (snapshots are per node; a full backup needs a snapshot of **every** node), run one backup and one isolated restore.
12. **Rollback:** before step 7, nothing is irreversible (remove added nodes with `nodetool decommission`). After step 7, return to RF=1 only by `ALTER KEYSPACE ... 'datacenter1':1` followed by `nodetool cleanup`, or restore from the backup.

Known behaviour from the historical RF=3 test: a hard kill of a node can lose its last ~10 s of commit-log (periodic sync, retained by decision); the other replicas hold the writes and repair restores them.
