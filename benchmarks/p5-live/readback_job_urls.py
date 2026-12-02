"""Bounded read-only readback of job-to-URL rows (V015) on the live keyspace as crawler2_app (verified TLS).
Reads 16 buckets per job from crawl_job_urls and the reverse rows of those URLs. No scans.
    python -I benchmarks/p5-live/readback_job_urls.py JOB_ID [JOB_ID ...]
"""

import ssl
import sys
import uuid
from pathlib import Path

from antipiracy_contracts.ids import CrawlJobId
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster

R = Path(__file__).resolve().parents[2]
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.load_verify_locations(R / "secrets/tls/ca.pem")
ctx.verify_mode = ssl.CERT_REQUIRED
ctx.check_hostname = True
pw = (R / "secrets/scylla_app_password").read_text().strip()
cluster = Cluster(["192.168.29.226"], port=19042, ssl_context=ctx,
                  auth_provider=PlainTextAuthProvider("crawler2_app", pw))
s = cluster.connect("crawler2")
names = {}
urls: set[uuid.UUID] = set()
for jt in sys.argv[1:]:
    job = CrawlJobId(jt).uuid
    names[job] = jt
    print(f"== {jt}")
    for b in range(16):
        for r in s.execute(
            "SELECT url, url_id, state, task_id, shared_with_job, first_associated_at, last_associated_at "
            "FROM crawl_job_urls WHERE crawl_job_id=%s AND bucket=%s", (job, b)):
            urls.add(r.url_id)
            sh = names.get(r.shared_with_job, str(r.shared_with_job)) if r.shared_with_job else None
            print(f"  {r.url.rsplit('/',1)[-1]:10} state={r.state:10} shared_with_job={sh} task={str(r.task_id)[:8]}")
print("== reverse (crawl_jobs_by_url)")
for u in sorted(urls, key=str):
    rows = list(s.execute("SELECT crawl_job_id FROM crawl_jobs_by_url WHERE url_id=%s", (u,)))
    print(f"  {str(u)[:8]} jobs={len(rows)}")
cluster.shutdown()
