"""Navigation persistence latency: ScyllaNavigationRepository.record / latest (sequential).

Env: CRAWLER2_SCYLLA__* (contact point, port, TLS, CA, keyspace, user, password). N via NAV_N.
Writes rows under a unique throwaway origin_domain in the isolated test keyspace only.
"""

from __future__ import annotations

import json
import os
import statistics
import time
import uuid
from datetime import UTC, datetime

from crawler2.core.configuration import Settings
from crawler2.storage.scylla import ScyllaSession
from crawler2.storage.scylla.navigation import ScyllaNavigationRepository
from tests.integration.storage.test_navigation import _record

N = int(os.environ.get("NAV_N", "200"))
WARM = 5


def stats(xs: list[float]) -> dict[str, float]:
    s = sorted(xs)
    p95 = s[min(len(s) - 1, round(0.95 * (len(s) - 1)))]
    return {
        "n": len(s),
        "min_ms": round(s[0], 2),
        "median_ms": round(statistics.median(s), 2),
        "p95_ms": round(p95, 2),
        "max_ms": round(s[-1], 2),
    }


def main() -> None:
    cfg = Settings().scylla
    session = ScyllaSession.connect(cfg, keyspace=cfg.keyspace)
    repo = ScyllaNavigationRepository(session)
    run = uuid.uuid4().hex[:8]
    domain = f"bench{run}.example"
    recorded_at = datetime.now(UTC)
    w: list[float] = []
    r: list[float] = []
    for i in range(N + WARM):
        link = f"{domain}#{i}"
        rec = _record(domain, link)
        t = time.perf_counter()
        repo.record(rec, recorded_at=recorded_at)
        dw = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        row = repo.latest(link)
        dr = (time.perf_counter() - t) * 1000
        if row is None or row.link_id != link:
            raise SystemExit(f"read-back mismatch for {link}")
        if i >= WARM:
            w.append(dw)
            r.append(dr)
    print(json.dumps({"run": run, "domain": domain, "write": stats(w), "latest": stats(r)}))
    session.close()


main()
