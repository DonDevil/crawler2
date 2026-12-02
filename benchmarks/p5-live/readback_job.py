"""Bounded read-only readback of one crawl job on the live keyspace, as crawler2_app (verified TLS).

Reads: the crawl_jobs registry row, attempts_by_crawl_job for the run's day, the authoritative
fetch_attempts rows of those attempts (crawl_job_id column), the outbox rows the run added (only
the run's minute buckets), and the relay checkpoints (must be untouched). No table scans.
    python -I benchmarks/p5-live/readback_job.py JOB_ID START_ISO END_ISO
"""

import ssl
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from antipiracy_contracts.ids import CrawlJobId
from cassandra.auth import PlainTextAuthProvider
from cassandra.cluster import Cluster

R = Path(__file__).resolve().parents[2]
job_text, start_s, end_s = sys.argv[1:4]
start = datetime.fromisoformat(start_s.replace("Z", "")).replace(tzinfo=UTC)
end = datetime.fromisoformat(end_s.replace("Z", "")).replace(tzinfo=UTC)
job = CrawlJobId(job_text)

ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.load_verify_locations(R / "secrets/tls/ca.pem")
ctx.verify_mode = ssl.CERT_REQUIRED
ctx.check_hostname = True
password = (R / "secrets/scylla_app_password").read_text().strip()
cluster = Cluster(
    ["192.168.29.226"],
    port=19042,
    ssl_context=ctx,
    auth_provider=PlainTextAuthProvider("crawler2_app", password),
)
s = cluster.connect("crawler2")
out: dict[str, object] = {"job": job_text}

reg = list(
    s.execute(
        "SELECT kind, source, label, started_at, finished_at FROM crawl_jobs WHERE crawl_job_id=%s",
        (job.uuid,),
    )
)
out["registry"] = (
    {
        "kind": reg[0].kind,
        "source": reg[0].source,
        "label": reg[0].label,
        "finished_at_is_null": reg[0].finished_at is None,
    }
    if reg
    else None
)

from crawler2.storage.scylla.web import day_bucket  # noqa: E402

rows = []
d = start.replace(hour=0, minute=0, second=0, microsecond=0)
for day in {start, end}:
    rows += list(
        s.execute(
            "SELECT fetch_attempt_id, outcome, correlation_id, attempt_number FROM attempts_by_crawl_job "
            "WHERE crawl_job_id=%s AND day=%s",
            (job.uuid, day_bucket(day)),
        )
    )
rows = list({r.fetch_attempt_id: r for r in rows}.values())
out["attempts_by_crawl_job"] = {
    "rows": len(rows),
    "outcomes": dict(Counter(r.outcome for r in rows)),
    "distinct_correlation_ids": len({r.correlation_id for r in rows if r.correlation_id}),
    "attempt_numbers": dict(sorted(Counter(r.attempt_number for r in rows).items())),
}
auth_rows = [
    list(
        s.execute(
            "SELECT crawl_job_id FROM fetch_attempts WHERE fetch_attempt_id=%s",
            (r.fetch_attempt_id,),
        )
    )
    for r in rows
]
out["fetch_attempts_with_this_job"] = sum(
    1 for a in auth_rows if a and a[0].crawl_job_id == job.uuid
)

first = int(start.timestamp() // 60)
last = int(end.timestamp() // 60)
added = Counter()
unpublished = 0
for shard in range(32):
    for bucket in range(first, last + 1):
        for r in s.execute(
            "SELECT event_type, published_at, enqueued_at FROM outbox WHERE shard=%s AND bucket=%s",
            (shard, bucket),
        ):
            if r.enqueued_at is not None and start <= r.enqueued_at.replace(tzinfo=UTC) <= end:
                added[r.event_type] += 1
                unpublished += r.published_at is None
out["outbox_rows_added_in_window"] = {
    "total": sum(added.values()),
    "by_type": dict(added),
    "unpublished": unpublished,
}
cp = list(s.execute("SELECT shard, next_bucket, updated_by FROM outbox_relay_checkpoints"))
out["relay_checkpoints"] = {
    "distinct_next_bucket": sorted({r.next_bucket for r in cp}),
    "updated_by": sorted(
        {str(r.updated_by).split(":")[0] + ":" + str(r.updated_by).split(":")[1] for r in cp}
    ),
}
for k, v in out.items():
    print(k, v)
cluster.shutdown()
