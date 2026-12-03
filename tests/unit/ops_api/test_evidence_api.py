# ruff: noqa: PT018, E501, RUF059  (compound asserts and unused fixture parts read better inline)
"""Read-only evidence/provenance API: real dossiers from the P12 collector fixtures, HTTP layer, auth, errors, gaps."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from antipiracy_contracts.ids import EvidenceId

from crawler2.ops_api.auth import TokenStore, issue_token
from crawler2.ops_api.evidence_backend import EvidenceOpsBackend
from crawler2.ops_api.server import OpsError, build_server
from crawler2.storage.errors import StorageUnavailableError
from tests.unit.evidence.fakes import World

DATA = b"matched-content-sample"


def _collected() -> tuple[World, EvidenceOpsBackend, str]:
    w = World()
    t = w.register("alpha")
    w.page(
        "https://site-a.example/watch/1", "v/1.mp4", DATA, redirect_from="http://site-a.example/w1"
    )
    m = w.match(DATA, t)
    _, dossier = w.collector().collect(m)
    return w, EvidenceOpsBackend(w.store, w.repo), dossier.evidence_id


def test_full_provenance_chain_from_a_real_dossier() -> None:
    w, b, eid = _collected()
    out = b.evidence_get(eid)
    assert out["status"] == "complete" and out["target"]["title"]
    chain = out["provenance_chain"]
    for link in (
        "target",
        "match",
        "media",
        "sources",
        "page_observations",
        "snapshots",
        "fetch_attempts",
    ):
        assert chain[link]["present"] is True, link
    assert (
        chain["finalized_versions"]["present"] is False
    )  # nothing finalized yet: reported, not invented
    (src,) = out["sources"]
    assert (
        src["requested_url"] == "http://site-a.example/w1"
        and src["final_url"] == "https://site-a.example/watch/1"
    )
    assert src["redirects"][0]["status"] == 301
    assert (
        src["snapshot"]["digest"]
        and src["snapshot"]["uri"]
        and "bytes" not in json.dumps(src["snapshot"]).replace("size_bytes", "")
    )
    assert {g["code"] for g in out["gaps"]} == {
        "screenshot_not_collected",
        "media_sample_not_retained",
        "response_headers_not_retained",
    }
    assert out["versions"] == []


def test_missing_links_are_reported_as_absent_not_filled_in() -> None:
    w = World()
    t = w.register("alpha")
    m = w.match(DATA, t)  # no page was ever crawled for this content
    _, dossier = w.collector().collect(m)
    out = EvidenceOpsBackend(w.store, w.repo).evidence_get(dossier.evidence_id)
    assert out["status"] != "complete" and out["sources"] == []
    assert out["provenance_chain"]["page_observations"]["present"] is False
    assert out["provenance_chain"]["snapshots"]["present"] is False
    assert out["gaps"]


def test_audit_trail_and_listing_by_target() -> None:
    w, b, eid = _collected()
    audit = b.evidence_audit(eid, 10)
    assert [a["action"] for a in audit["items"]] == ["candidate_created"] and audit["total"] == 1
    cand = w.store.candidate(EvidenceId(eid))
    assert cand is not None and cand.dossier.target is not None
    month = cand.dossier.collected_at.strftime("%Y-%m")
    listed = b.evidence_for_target(cand.dossier.target.target_id, month)
    assert [r["evidence_id"] for r in listed["items"]] == [eid]
    assert b.evidence_for_target(cand.dossier.target.target_id, "1999-01")["items"] == []


def test_errors_are_typed_and_nonleaky() -> None:
    w, b, eid = _collected()
    with pytest.raises(OpsError) as e1:
        b.evidence_get("../etc/passwd")
    assert e1.value.status == 400
    with pytest.raises(OpsError) as e2:
        b.evidence_get("evd_" + "0" * 12 + "7" + "0" * 3 + "8" + "0" * 15)
    assert e2.value.status == 404
    with pytest.raises(OpsError) as e3:
        b.evidence_for_target("tgt_x", "2026-13")
    assert e3.value.status == 400

    def boom(*a: Any) -> None:
        raise StorageUnavailableError("cassandra://user:hunter2@10.0.0.9 down")

    w.store.candidate = boom  # type: ignore[method-assign,assignment]
    with pytest.raises(OpsError) as e4:
        b.evidence_get(eid)
    assert e4.value.status == 503 and "hunter2" not in e4.value.message


# --- HTTP + auth -------------------------------------------------------------------------------------------------
@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[str, str, str, str]]:
    w, b, eid = _collected()

    class Back:
        def __getattr__(self, name: str) -> Any:
            return getattr(b, name)

    store = tmp_path / "t.json"
    read, admin = issue_token(store, "r", {"ops:read"}), issue_token(store, "a", {"ops:admin"})
    srv = build_server(Back(), TokenStore.load(store), host="127.0.0.1", port=0)  # type: ignore[arg-type]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", read, admin, eid
    srv.shutdown()
    srv.server_close()


def test_http_routes_auth_and_validation(served: tuple[str, str, str, str]) -> None:
    url, read, admin, eid = served
    h = {"Authorization": f"Bearer {read}"}
    assert httpx.get(f"{url}/v1/evidence/{eid}").status_code == 401
    assert (
        httpx.get(
            f"{url}/v1/evidence/{eid}", headers={"Authorization": f"Bearer {admin}"}
        ).status_code
        == 403
    )
    r = httpx.get(f"{url}/v1/evidence/{eid}", headers=h)
    assert r.status_code == 200 and r.json()["data"]["evidence_id"] == eid
    assert (
        httpx.get(f"{url}/v1/evidence/{eid}/audit?limit=5", headers=h).json()["data"]["returned"]
        == 1
    )
    assert httpx.get(f"{url}/v1/evidence/{eid}/audit?limit=0", headers=h).status_code == 400
    assert (
        httpx.get(f"{url}/v1/evidence", headers=h).status_code == 400
    )  # target_id + month required
    assert httpx.get(f"{url}/v1/evidence/not-an-id", headers=h).status_code == 400
    assert (
        httpx.post(f"{url}/v1/evidence/{eid}", json={}, headers=h).status_code == 405
    )  # read-only
    assert httpx.delete(f"{url}/v1/evidence/{eid}", headers=h).status_code == 405
