"""Cross-machine review-lead persistence over verified TLS (Phase 5, B.2/B.3).

Runs the real ``LinkAdmissionService`` against a remote isolated Scylla node as the least-privilege
``crawler2_app`` role. Opt-in (needs the LAN node and ``secrets/xhost/creds.env``)::

    CRAWLER2_XHOST_IP=192.168.29.226 pytest -s \
        tests/integration/crawlers/test_review_persistence_xhost.py

Each run uses a unique origin page, so a second machine can read the printed ids back.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr

from crawler2.core.configuration.settings import ScyllaSettings, StrictMode
from crawler2.crawlers.policy import link_id_for
from crawler2.discovery.admission import LinkAdmissionService
from crawler2.storage.errors import StorageUnavailableError
from crawler2.storage.scylla import ScyllaSession, ScyllaStorage
from crawler2.storage.scylla.review_candidates import candidate_id_for
from tests.unit.discovery.test_strict_admission import nofollow_event, service

IP = os.environ.get("CRAWLER2_XHOST_IP")
ROOT = Path(__file__).resolve().parents[3]
CREDS = ROOT / "secrets/xhost/creds.env"
pytestmark = pytest.mark.skipif(
    not IP or not CREDS.exists(), reason="set CRAWLER2_XHOST_IP and provide secrets/xhost/creds.env"
)


def _settings(port: int = 29042) -> ScyllaSettings:
    assert IP is not None  # the module is skipped unless CRAWLER2_XHOST_IP is set
    kv = dict(line.split("=", 1) for line in CREDS.read_text().splitlines() if "=" in line)
    return ScyllaSettings(
        contact_points=[IP],
        port=port,
        keyspace="c2_xhost",
        username=kv["APP_USER"],
        password=SecretStr(kv["APP_PASSWORD"]),
        tls_enabled=True,
        tls_ca_file=ROOT / "secrets/tls/ca.pem",
        tls_server_name=IP,
        connect_timeout_s=3,
    )


def _open() -> ScyllaStorage:
    return ScyllaStorage.over(ScyllaSession.connect(_settings()))


@pytest.fixture
def storage() -> Iterator[ScyllaStorage]:
    st = _open()
    yield st
    st.session.close()


def _svc(storage: ScyllaStorage) -> LinkAdmissionService:
    svc, _ = service(StrictMode.EXTERNAL_STRICT)
    svc._review_store = storage.review_candidates
    return svc


def test_lead_persists_replays_idempotently_survives_restart_and_outage(
    storage: ScyllaStorage,
) -> None:
    # Unique origin page per run, on the allowed domain, so rows never collide.
    page = f"https://isaidub.com/movie/xhost-{uuid.uuid4().hex[:10]}"
    link = ("https://mirror-one.test/get/1", "Download Mirror 1")
    env = nofollow_event(page, [link])
    lid = link_id_for(page, link[0])
    cid = candidate_id_for(lid)
    print(f"\nXHOST page={page}\nXHOST link_id={lid}\nXHOST candidate_id={cid}")
    print(f"XHOST occurred_at={env.occurred_at.isoformat()} event_id={env.event_id}")

    # 1. write + readback over TLS
    _svc(storage).handle(env)
    row = storage.review_candidates.get("isaidub.com", cid)
    assert row is not None
    assert row.candidate_url == link[0]
    assert row.strict_mode == "external_strict"
    assert row.classification_confidence == 0.4
    assert row.review_status == "new"
    assert row.causation_id == str(env.event_id)
    assert row.first_seen == row.last_seen

    # 2. replay (redelivery) is idempotent: one state row, one sighting
    _svc(storage).handle(env)
    assert len(storage.review_candidates.sightings(cid)) == 1

    # 3. "worker restart": a brand-new session and service read the same durable lead
    other = _open()
    try:
        again = other.review_candidates.get("isaidub.com", cid)
        assert again is not None
        assert again.first_seen == row.first_seen
        assert [r.candidate_id for r in other.review_candidates.by_domain("isaidub.com")].count(
            cid
        ) == 1
    finally:
        other.session.close()

    # 4. outage: a node that is unreachable raises StorageUnavailableError (never swallowed) ...
    with pytest.raises(StorageUnavailableError):
        ScyllaSession.connect(_settings(port=29099))
    # ... and a transient failure mid-delivery keeps the lead: the redelivered event stores it.
    page2 = f"https://isaidub.com/movie/xhost-{uuid.uuid4().hex[:10]}"
    env2 = nofollow_event(page2, [link])
    cid2 = candidate_id_for(link_id_for(page2, link[0]))
    print(f"XHOST outage page={page2}\nXHOST outage candidate_id={cid2}")
    svc = _svc(storage)
    real = storage.review_candidates.record
    calls = {"n": 0}

    def flaky(candidate, *, observed_at):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise StorageUnavailableError("simulated outage mid-delivery")
        real(candidate, observed_at=observed_at)

    svc._review_store.record = flaky  # type: ignore[union-attr,method-assign]
    with pytest.raises(StorageUnavailableError):
        svc.handle(env2)
    assert storage.review_candidates.get("isaidub.com", cid2) is None  # nothing half-written
    svc.handle(env2)  # redelivery after recovery
    stored = storage.review_candidates.get("isaidub.com", cid2)
    assert stored is not None
    assert len(storage.review_candidates.sightings(cid2)) == 1
