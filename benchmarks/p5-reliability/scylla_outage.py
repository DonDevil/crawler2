# ruff: noqa: E402, E501, BLE001, S101, S603, S607, S608
"""Scylla outage qualification (Phase 5): writers keep persisting while the isolated TLS node is stopped or killed.

Each logical item = one fetch attempt (+ V012 correlation index), one navigation row and one review-candidate sighting,
all with deterministic identities. A writer retries an item until every write returns (at-least-once replay).
After recovery we verify: every item readable, no duplicate rows, replay of already-accepted items changes no count.
Target: ONLY the isolated node (container scylla-tls-xhost) and a throwaway keyspace; the live node is never touched.
Usage: python -I benchmarks/p5-reliability/scylla_outage.py {stop|kill} OUT.json [outage_s] [writers]
Env: CRAWLER2_SCYLLA__* (TLS + an admin-capable role: the test creates and drops its own keyspace).
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from antipiracy_contracts.ids import CorrelationId

from crawler2.core.configuration import Settings
from crawler2.storage.errors import StorageError
from crawler2.storage.scylla import Migrator, ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.review_candidates import ReviewCandidate
from tests.fixtures.contracts import fetch_attempt, url
from tests.integration.storage.test_navigation import NOW, _record

CONTAINER = "scylla-tls-xhost"  # the isolated node; the live node is crawler2-scylla-1 and is never referenced
T0 = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
ITEM_DEADLINE_S = 180.0


class Item:
    def __init__(self, ks_host: str, n: int) -> None:
        self.n = n
        self.host = ks_host
        self.corr = CorrelationId.new()
        self.target = url(f"/o/{n}", host=ks_host)
        self.attempt = fetch_attempt(
            self.target, at=T0 + timedelta(seconds=n), seed=f"out-{ks_host}-{n}"
        )
        self.link_id = f"{ks_host}#{n}"
        self.cand = ReviewCandidate(
            link_id=self.link_id,
            origin_page_url=f"https://{ks_host}/w/{n}",
            candidate_url="https://mirror.example/g",
            origin_domain=ks_host,
            candidate_domain="mirror.example",
            strict_mode="external_strict",
            classification_confidence=0.4,
            classification_reasons=("external_nofollow",),
            correlation_id=str(self.corr),
            attempt_id=self.attempt.fetch_attempt_id.uuid,
            attempt_number=1,
        )

    def write(self, st: ScyllaStorage) -> None:
        st.fetch_attempts.record(self.attempt, correlation_id=self.corr, attempt_number=1)
        st.navigation.record(
            _record(self.host, self.link_id), recorded_at=NOW, correlation_id=self.corr
        )
        st.review_candidates.record(self.cand, observed_at=T0)


def main() -> None:
    mode, out = sys.argv[1], Path(sys.argv[2])
    outage_s = float(sys.argv[3]) if len(sys.argv) > 3 else 20.0
    writers = int(sys.argv[4]) if len(sys.argv) > 4 else 4
    assert mode in ("stop", "kill")
    settings = Settings()
    ks = f"crawler2_outage_{uuid.uuid4().hex[:8]}"
    host = f"{ks.replace('_', '-')}.example"
    session = ScyllaSession.connect(settings.scylla, keyspace=ks)
    Migrator(session, settings.scylla, applied_by="p5:outage").migrate()
    st = ScyllaStorage.over(session)

    lock = threading.Lock()
    stop = threading.Event()
    accepted: dict[int, float] = {}  # item -> monotonic time accepted
    attempts_per_item: Counter[int] = Counter()
    errors: Counter[str] = Counter()
    samples: dict[str, str] = {}
    lost: list[int] = []
    items: dict[int, Item] = {}
    counter = iter(range(1, 10_000_000))
    t_start = time.monotonic()

    def writer() -> None:
        while not stop.is_set():
            with lock:
                n = next(counter)
                item = Item(host, n)
                items[n] = item
            first = time.monotonic()
            while True:
                attempts_per_item[n] += 1
                try:
                    item.write(st)
                    with lock:
                        accepted[n] = time.monotonic()
                    break
                except StorageError as exc:
                    name = type(exc).__name__
                    with lock:
                        errors[name] += 1
                        samples.setdefault(name, str(exc)[:160])
                    if time.monotonic() - first > ITEM_DEADLINE_S:
                        with lock:
                            lost.append(n)
                        break
                    time.sleep(0.5)
                except Exception as exc:  # anything not a StorageError is an unclassified error
                    name = "UNCLASSIFIED:" + type(exc).__name__
                    with lock:
                        errors[name] += 1
                        samples.setdefault(name, str(exc)[:160])
                    time.sleep(0.5)
            time.sleep(0.05)

    threads = [threading.Thread(target=writer, daemon=True) for _ in range(writers)]
    for t in threads:
        t.start()

    time.sleep(10)
    pre = len(accepted)
    t_cmd = time.monotonic()
    subprocess.run(["docker", mode, CONTAINER], check=True, capture_output=True)
    t_down = (
        time.monotonic()
    )  # the container is down from here (docker blocks until it has stopped)
    cmd_s = t_down - t_cmd
    time.sleep(outage_s)
    with lock:
        in_shutdown = sum(1 for t in accepted.values() if t_cmd <= t < t_down)
        while_down = sum(1 for t in accepted.values() if t >= t_down)
    subprocess.run(["docker", "start", CONTAINER], check=True, capture_output=True)
    t_up = time.monotonic()
    time.sleep(1)
    first_after: float | None = None
    deadline = t_up + 180
    while time.monotonic() < deadline:
        with lock:
            later = [t for t in accepted.values() if t > t_up]
        if later:
            first_after = min(later) - t_up
            break
        time.sleep(0.5)
    time.sleep(15)
    stop.set()
    for t in threads:
        t.join(timeout=ITEM_DEADLINE_S + 10)
    wall = time.monotonic() - t_start

    # --- verification on a FRESH session -------------------------------------------------------
    verify_s = ScyllaSession.connect(settings.scylla, keyspace=ks)
    vs = ScyllaStorage.over(verify_s)
    missing: list[str] = []
    for n in sorted(accepted):
        it = items[n]
        if vs.fetch_attempts.get(it.attempt.fetch_attempt_id) is None:
            missing.append(f"{n}:fetch_attempt")
        rows = vs.fetch_attempts.for_correlation(it.corr)
        if len(rows) != 1 or rows[0].attempt_number != 1:
            missing.append(f"{n}:attempts_by_correlation({len(rows)})")
        nav = vs.navigation.latest(it.link_id)
        if nav is None or nav.correlation_id != str(it.corr.uuid):
            missing.append(f"{n}:navigation")
        cand = vs.review_candidates.get(host, it.cand.candidate_id)
        if cand is None:
            missing.append(f"{n}:candidate")
        elif len(vs.review_candidates.sightings(it.cand.candidate_id)) != 1:
            missing.append(f"{n}:sightings")

    lost_ack = sorted({int(m.split(":")[0]) for m in missing})
    lost_ack_age_s = [
        round(t_cmd - accepted[n], 2) for n in lost_ack
    ]  # acknowledged this long before the kill

    def count(table: str) -> int:
        return int(verify_s.execute_raw(f"SELECT count(*) AS n FROM {ks}.{table}")[0].n)

    tables = (
        "fetch_attempts",
        "attempts_by_correlation",
        "navigation_by_link_v2",
        "review_candidates",
        "review_candidate_sightings",
    )
    before = {t: count(t) for t in tables}
    replayed = sorted(accepted)[:: max(1, len(accepted) // 25)]
    for n in replayed:  # redelivery of already-accepted items
        items[n].write(vs)
    after = {t: count(t) for t in tables}

    result = {
        "mode": mode,
        "container": CONTAINER,
        "outage_s_configured": outage_s,
        "writers": writers,
        "wall_s": round(wall, 1),
        "items_started": len(items),
        "items_accepted": len(accepted),
        "accepted_before_outage": pre,
        "docker_cmd_s": round(cmd_s, 1),
        "accepted_during_shutdown_window": in_shutdown,
        "accepted_while_container_down": while_down,
        "items_lost": lost,
        "missing_after_recovery": missing,
        "acknowledged_items_lost": lost_ack,
        "acknowledged_lost_age_before_stop_cmd_s": [
            min(lost_ack_age_s, default=None),
            max(lost_ack_age_s, default=None),
        ],
        "first_accepted_write_after_start_s": None
        if first_after is None
        else round(first_after, 1),
        "errors_by_class": dict(errors),
        "error_samples": samples,
        "max_attempts_for_one_item": max(attempts_per_item.values(), default=0),
        "row_counts": before,
        "replayed_items": len(replayed),
        "row_counts_after_replay": after,
        "replay_changed_counts": before != after,
        "expected_rows_each_table": len(accepted),
        "unexpected_extra_rows": {
            t: before[t] - len(accepted) for t in tables if before[t] != len(accepted)
        },
        "manual_repair": False,
    }
    result["replay_changed_counts_note"] = (
        "replay re-wrote items whose acknowledged rows were lost; +rows = restoration, not duplication"
        if lost_ack
        else ""
    )
    result["pass"] = (
        not lost
        and not missing
        and (not result["replay_changed_counts"] or bool(lost_ack))
        and not result["unexpected_extra_rows"]
        and not any(k.startswith("UNCLASSIFIED") for k in errors)
        and len(accepted) == len(items)
    )
    out.write_text(json.dumps(result, indent=2))
    print(json.dumps({k: v for k, v in result.items() if k != "error_samples"}, indent=1))
    verify_s.execute_raw(f"DROP KEYSPACE IF EXISTS {ks}")
    verify_s.close()
    session.close()


if __name__ == "__main__":
    main()
