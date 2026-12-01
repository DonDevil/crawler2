"""Read navigation_by_link_v2 / review_candidates rows for filmhub.test written by a run (app role, verified TLS, read-only).
    python -I benchmarks/p5-overnight/nav_readback.py SCYLLA_IP OUT.json [since_iso]"""
from __future__ import annotations
import json, sys
from datetime import UTC, datetime
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from crawler2.core.configuration.settings import ScyllaSettings
from crawler2.storage.scylla import ScyllaSession, ScyllaStorage

ip, out = sys.argv[1], Path(sys.argv[2])
DOM = sys.argv[4] if len(sys.argv) > 4 else "filmhub.test"
since = datetime.fromisoformat(sys.argv[3]).replace(tzinfo=UTC) if len(sys.argv) > 3 else None
kv = dict(l.split("=", 1) for l in (ROOT / "secrets/xhost/creds.env").read_text().splitlines() if "=" in l)
s = ScyllaSession.connect(ScyllaSettings(contact_points=[ip], port=29042, keyspace="c2_xhost", username=kv["APP_USER"],
    password=kv["APP_PASSWORD"], tls_enabled=True, tls_ca_file=ROOT / "secrets/tls/ca.pem", tls_server_name=ip))
st = ScyllaStorage.over(s)
rcs = st.review_candidates.by_domain(DOM, limit=2000)
res = {"nav_rows": [], "review_candidates": []}
for r in rcs:
    if since and r.last_seen and r.last_seen < since:
        continue
    res["review_candidates"].append({"candidate_id": str(r.candidate_id), "link_id": r.link_id, "correlation_id": r.correlation_id,
        "attempt_id": str(r.attempt_id) if r.attempt_id else None, "attempt_number": r.attempt_number, "status": r.review_status})
    for n in st.navigation.by_link(r.link_id, limit=20):
        if since and n.recorded_at < since:
            continue
        res["nav_rows"].append({"link_id": n.link_id, "recorded_at": n.recorded_at.isoformat(), "status": n.status,
            "stop_reason": n.stop_reason, "hops": n.external_hops_consumed, "correlation_id": n.correlation_id,
            "attempt_id": n.attempt_id, "fetch_attempt_id": n.fetch_attempt_id})
from datetime import timedelta
now = datetime.now(UTC)
res["nav_by_domain_filmhub"] = []
for n in st.navigation.for_domain(DOM, newest=now, oldest=since or now - timedelta(days=1), limit=500):
    if since and n.recorded_at < since:
        continue
    res["nav_by_domain_filmhub"].append({"link_id": n.link_id, "recorded_at": n.recorded_at.isoformat(), "status": n.status,
        "stop_reason": n.stop_reason, "hops": n.external_hops_consumed, "correlation_id": n.correlation_id,
        "attempt_id": n.attempt_id, "fetch_attempt_id": n.fetch_attempt_id, "link_url": n.link_url, "final_status": n.final_status})
for r in res["nav_by_domain_filmhub"]:
    for n in st.navigation.by_link(r["link_id"], limit=5):
        r.setdefault("by_link", []).append({"recorded_at": n.recorded_at.isoformat(), "correlation_id": n.correlation_id,
            "attempt_id": n.attempt_id, "status": n.status})
res["n_nav_domain"] = len(res["nav_by_domain_filmhub"])
res["n_nav"], res["n_rc"] = len(res["nav_rows"]), len(res["review_candidates"])
out.write_text(json.dumps(res, indent=1)); print(json.dumps({k: res[k] for k in ("n_nav", "n_rc", "n_nav_domain")}))
