"""Independent CQL readback of the c2_p5r3 app test (verified TLS, auth, QUORUM over all three nodes). Creds from secrets/p5-3node/app.env.
    python -I benchmarks/p5-3node/app_readback.py OUT.json"""
import json, ssl, sys
from collections import Counter
from pathlib import Path
from cassandra import ConsistencyLevel
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster
from cassandra.query import SimpleStatement
R = Path(__file__).resolve().parents[2]
kv = dict(l.split("=", 1) for l in (R / "secrets/p5-3node/app.env").read_text().splitlines() if "=" in l)
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); ctx.load_verify_locations(R / "secrets/p5-3node/ca.pem")
ctx.verify_mode = ssl.CERT_REQUIRED; ctx.check_hostname = True
c = Cluster(["192.168.29.126", "192.168.29.226", "192.168.29.225"], port=29142, ssl_context=ctx,
            auth_provider=PlainTextAuthProvider(kv["USER"], kv["PASSWORD"]))
s = c.connect("c2_p5r3")
q = lambda cql: list(s.execute(SimpleStatement(cql, consistency_level=ConsistencyLevel.QUORUM, fetch_size=500)))
out = {"tls_verify": "CERT_REQUIRED+check_hostname", "auth": "PasswordAuthenticator", "cl": "QUORUM", "hosts": len(c.metadata.all_hosts())}
ks = q("SELECT replication FROM system_schema.keyspaces WHERE keyspace_name='c2_p5r3'")[0].replication
out["replication"] = dict(ks)
tabs = ["attempts_by_correlation", "navigation_by_link_v2", "review_candidates", "links_by_page_version", "attempts_by_url", "page_versions"]
have = {r.table_name for r in q("SELECT table_name FROM system_schema.tables WHERE keyspace_name='c2_p5r3'")}
out["tables_present"] = len(have); out["counts"] = {t: len(q(f"SELECT * FROM {t}")) for t in tabs if t in have}
ac = q("SELECT correlation_id, attempt_number, fetch_attempt_id, outcome FROM attempts_by_correlation") if "attempts_by_correlation" in have else []
out["attempts_by_correlation"] = {"rows": len(ac), "distinct_correlation_ids": len({r.correlation_id for r in ac}),
    "null_correlation": sum(1 for r in ac if not r.correlation_id),
    "outcomes": dict(Counter(r.outcome for r in ac)), "attempt_numbers": dict(Counter(r.attempt_number for r in ac))}
out["attempts_by_correlation"]["multi_attempt_correlations"] = sum(1 for v in Counter(r.correlation_id for r in ac).values() if v > 1)
nav = q("SELECT status, correlation_id, attempt_id, link_id FROM navigation_by_link_v2")
out["navigation_by_link_v2"] = {"rows": len(nav), "status": dict(Counter(r.status for r in nav)),
    "with_correlation_id": sum(1 for r in nav if r.correlation_id), "with_attempt_id": sum(1 for r in nav if r.attempt_id)}
rc = q("SELECT review_status, correlation_id, attempt_id, attempt_number FROM review_candidates")
out["review_candidates"] = {"rows": len(rc), "status": dict(Counter(r.review_status for r in rc)),
    "with_correlation_id": sum(1 for r in rc if r.correlation_id), "with_attempt_id": sum(1 for r in rc if r.attempt_id),
    "attempt_numbers": dict(Counter(r.attempt_number for r in rc))}
lk = q("SELECT method, relation FROM links_by_page_version")
out["links_by_page_version"] = {"rows": len(lk), "method": dict(Counter(r.method for r in lk)), "null_method": sum(1 for r in lk if r.method is None)}
Path(sys.argv[1]).write_text(json.dumps(out, indent=1)); print(json.dumps(out))
c.shutdown()
