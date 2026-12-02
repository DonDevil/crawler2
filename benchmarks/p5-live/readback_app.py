"""Bounded read-only readback of the live-keyspace app test, as crawler2_app (verified TLS). No scans of big tables:
only the seed URLs of one run. python -I benchmarks/p5-live/readback_app.py SEEDS_FILE START_ISO"""

import ssl
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from antipiracy_contracts.models.web import UrlRef
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster

R = Path(__file__).resolve().parents[2]
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.load_verify_locations(R / "secrets/tls/ca.pem")
ctx.verify_mode = ssl.CERT_REQUIRED
ctx.check_hostname = True
c = Cluster(
    ["192.168.29.226"],
    port=19042,
    ssl_context=ctx,
    auth_provider=PlainTextAuthProvider(
        "crawler2_app", (R / "secrets/scylla_app_password").read_text().strip()
    ),
)
s = c.connect("crawler2")
start = datetime.fromisoformat(sys.argv[2].replace("Z", "")).replace(tzinfo=None)
tot = Counter()
for line in Path(sys.argv[1]).read_text().split():
    ref = UrlRef.of(line)
    rows = [
        r
        for r in s.execute(
            "SELECT finished_at, outcome, http_status FROM fetch_attempts_by_url WHERE url_id=%s",
            (ref.url_id.uuid,),
        )
        if r.finished_at >= start
    ]
    print(
        line.rsplit("/", 1)[-1],
        "attempts_since_start:",
        len(rows),
        dict(Counter(r.outcome for r in rows)),
    )
    tot.update(r.outcome for r in rows)
print("total", dict(tot))
c.shutdown()
