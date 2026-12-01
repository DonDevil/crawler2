"""Row counts and review-candidate ids persisted in the isolated Scylla node (read-only, as the app role over verified TLS).

Credentials come from the gitignored secrets/xhost/creds.env and secrets/tls/ca.pem; nothing secret is printed or stored.
    python -I benchmarks/p5-filmhub/persisted_counts.py SCYLLA_IP OUT.json
"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from crawler2.core.configuration.settings import ScyllaSettings
from crawler2.storage.scylla import ScyllaSession, ScyllaStorage

TABLES = (
    "fetch_attempts",
    "page_observations",
    "page_versions_by_url",
    "page_revisions_by_url",
    "links_by_page_version",
    "media",
    "outbox",
    "navigation_by_link_v2",
    "review_candidates",
    "review_candidate_sightings",
    "url_state",
    "domains",
)


def main() -> None:
    ip, out = sys.argv[1], Path(sys.argv[2])
    kv = dict(
        ln.split("=", 1)
        for ln in (ROOT / "secrets/xhost/creds.env").read_text().splitlines()
        if "=" in ln
    )
    session = ScyllaSession.connect(
        ScyllaSettings(
            contact_points=[ip],
            port=29042,
            keyspace="c2_xhost",
            username=kv["APP_USER"],
            password=kv["APP_PASSWORD"],
            tls_enabled=True,
            tls_ca_file=ROOT / "secrets/tls/ca.pem",
            tls_server_name=ip,
        )
    )
    storage = ScyllaStorage.over(session)
    counts = {}
    for t in TABLES:
        counts[t] = session.execute_raw(f"SELECT count(*) AS n FROM c2_xhost.{t}")[0].n
    rc = storage.review_candidates.by_domain("filmhub.test", limit=500)
    result = {
        "scylla": f"{ip}:29042 keyspace c2_xhost (verified TLS, app role, read-only)",
        "table_row_counts": counts,
        "review_candidates_filmhub": {
            "count": len(rc),
            "by_candidate_domain": dict(collections.Counter(r.candidate_domain for r in rc)),
            "confidence": sorted({round(r.classification_confidence, 3) for r in rc}),
            "status": dict(collections.Counter(r.review_status for r in rc)),
            "rows": [
                {
                    "candidate_id": str(r.candidate_id),
                    "link_id": r.link_id,
                    "candidate_url": r.candidate_url,
                    "origin_page_url": r.origin_page_url,
                    "strict_mode": r.strict_mode,
                }
                for r in sorted(rc, key=lambda r: r.candidate_url)
            ],
        },
    }
    out.write_text(json.dumps(result, indent=1))
    print(
        json.dumps({k: v for k, v in result.items() if k != "review_candidates_filmhub"}, indent=1)
    )
    print("review candidates (filmhub.test):", result["review_candidates_filmhub"]["count"])
    session.close()


if __name__ == "__main__":
    main()
