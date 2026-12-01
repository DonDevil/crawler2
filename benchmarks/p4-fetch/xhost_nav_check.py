"""Cross-machine crawler->Scylla persistence check over verified TLS (crawler2_app, c2_xhost).
Credentials come from secrets/xhost/creds.env (gitignored; never printed). Usage:
  python -I benchmarks/p4-fetch/xhost_nav_check.py OUT.json [SCYLLA_IP]"""

import json
import statistics as st
import sys
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from antipiracy_contracts.ids import FetchAttemptId

from crawler2.core.configuration.settings import ScyllaSettings
from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError
from crawler2.storage.scylla import ScyllaSession
from crawler2.storage.scylla.navigation import ScyllaNavigationRepository
from tests.integration.storage.test_navigation import _record

ROOT = Path(__file__).resolve().parents[2]
IP = sys.argv[2] if len(sys.argv) > 2 else "192.168.29.226"
c = dict(
    l.split("=", 1) for l in (ROOT / "secrets/xhost/creds.env").read_text().splitlines() if "=" in l
)
cfg = ScyllaSettings(
    contact_points=[IP],
    port=29042,
    keyspace="c2_xhost",
    username=c["APP_USER"],
    password=c["APP_PASSWORD"],
    tls_enabled=True,
    tls_ca_file=ROOT / "secrets/tls/ca.pem",
    tls_server_name=IP,
)
s = ScyllaSession.connect(cfg)
repo = ScyllaNavigationRepository(s)
run = uuid.uuid4().hex[:8]
host = f"xh{run}.example"
NOW = datetime.now(UTC)
res = {}


def check(name, ok, extra=""):
    res[name] = bool(ok)
    print(("PASS " if ok else "FAIL ") + name, extra)


# 1 write + readback, all Phase 3 fields
rec = _record(host, f"{host}#1", link_kind="review_candidate", confidence=0.4)
repo.record(rec, recorded_at=NOW)
row = repo.latest(f"{host}#1")
check(
    "readback_fields",
    row
    and row.link_kind == "review_candidate"
    and row.classification_confidence == 0.4
    and row.chain_id == "c1"
    and row.origin_domain == host
    and row.surface == "browser"
    and row.strict_mode == "external_strict"
    and row.resume_url == f"https://{host}/resume"
    and row.charged_url == "https://cdn.example/f"
    and row.started_at
    and row.finished_at
    and row.started_at.utcoffset() == timedelta(0)
    and row.final_status == "completed"
    and row.steps[0]["disposition"] == "fetched",
    f"status={row and row.final_status}",
)
# 2 idempotent same attempt replay
repo.record(rec, recorded_at=NOW)
repo.record(rec, recorded_at=NOW)
check("replay_idempotent", len(repo.by_link(f"{host}#1")) == 1)
# 3 different attempts preserved (same ms)
a1, a2 = FetchAttemptId.new() if hasattr(FetchAttemptId, "new") else None, None
try:
    from antipiracy_contracts.ids import FetchAttemptId as F

    a1, a2 = F.new(), F.new()
except Exception as e:
    print("attempt id ctor:", e)
r2 = _record(host, f"{host}#2")
repo.record(r2, recorded_at=NOW, fetch_attempt_id=a1)
repo.record(r2, recorded_at=NOW, fetch_attempt_id=a2)
check(
    "two_attempts_kept",
    a1 is not None
    and a2 is not None
    and len({x.fetch_attempt_id for x in repo.by_link(f"{host}#2")}) == 2,
)
# 4 invalid record rejected, no write
bad = (
    replace(_record(host, f"{host}#bad"), status=None)
    if False
    else _record(host, f"{host}#bad", confidence=float("nan"))
)
try:
    repo.record(bad, recorded_at=NOW)
    check("invalid_rejected", False)
except InvalidRecordError:
    check("invalid_rejected", repo.latest(f"{host}#bad") is None)
# 5 blocked query paths
b = _record(host, f"{host}#3", blocked=True)
repo.record(b, recorded_at=NOW)
span = {"newest": NOW + timedelta(days=1), "oldest": NOW - timedelta(days=40)}
check("for_domain", len(repo.for_domain(host, **span)) >= 3)
check(
    "blocked_only",
    [r.blocked_domain for r in repo.for_domain(host, blocked_only=True, **span)] == ["ads.example"],
)
check("for_source_page", len(repo.for_source_page(f"https://{host}/watch/1", **span)) >= 3)
# 6 outage propagates
try:
    ScyllaSession.connect(cfg.model_copy(update={"port": 29099, "connect_timeout_s": 3}))
    check("outage_propagates", False)
except StorageUnavailableError:
    check("outage_propagates", True)
# 7 latency samples (cross-machine)
w, r = [], []
for i in range(30):
    x = _record(host, f"{host}#lat{i}")
    t = time.perf_counter()
    repo.record(x, recorded_at=NOW + timedelta(seconds=i))
    w.append((time.perf_counter() - t) * 1000)
    t = time.perf_counter()
    repo.latest(f"{host}#lat{i}")
    r.append((time.perf_counter() - t) * 1000)


def stat(v):
    v = sorted(v)
    return dict(
        n=len(v),
        median=round(st.median(v), 2),
        p95=round(v[int(len(v) * 0.95) - 1], 2),
        min=round(v[0], 2),
        max=round(v[-1], 2),
    )


res["latency_ms"] = {"write": stat(w), "read_latest": stat(r)}
print("run_id", run, "host", host, "at", NOW.isoformat())
print(json.dumps(res["latency_ms"]))
Path(sys.argv[1] if len(sys.argv) > 1 else "xhost_result.json").write_text(
    json.dumps({"run": run, "host": host, "at": NOW.isoformat(), **res}, default=str)
)
s.close()
