# ruff: noqa: E501
"""Read-only evidence / provenance view for ``GET /v1/evidence/...``. No second evidence database: it re-presents rows the
P12 evidence store already holds (candidate dossier, finalized versions, audit trail) and the V001 per-target index.

The provenance chain is derived from the dossier and every link says whether its data is *present*:
target -> match -> media -> source (page URL) -> page observation -> snapshot blob -> fetch attempt -> evidence record/versions.
Absent links are reported as such (``present: false`` + the dossier's declared gaps); nothing is filled in.
Manifest contents and snapshot bytes are never returned - only their URIs/digests, which are what the evidence record pins.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from antipiracy_contracts.ids import EvidenceId, InvalidIdError, TargetId

from crawler2.ops_api.server import OpsError
from crawler2.storage.errors import StorageUnavailableError


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


def _unavailable() -> OpsError:
    return OpsError(503, "storage_unavailable", "evidence storage is currently unavailable")


class EvidenceOpsBackend:
    def __init__(self, store: Any, repo: Any) -> None:
        self._store, self._repo = (
            store,
            repo,
        )  # P12 store (candidate/versions/audit) and the E1-E4 repository

    @staticmethod
    def _eid(raw: str) -> EvidenceId:
        try:
            return EvidenceId(raw)
        except InvalidIdError:
            raise OpsError(
                400, "bad_request", "evidence id is not a valid evd_ identifier"
            ) from None

    def evidence_get(self, evidence_id: str) -> dict[str, Any]:
        eid = self._eid(evidence_id)
        try:
            cand = self._store.candidate(eid)
            versions = self._store.versions(eid) if cand else []
        except StorageUnavailableError:
            raise _unavailable() from None
        if cand is None:
            raise OpsError(404, "not_found", "no such evidence item")
        d = cand.dossier
        sources = [
            {
                "page_observation_id": s.page_observation_id,
                "media_id": s.media_id,
                "basis": s.basis.value,
                "page_url": s.page_url,
                "requested_url": s.requested_url,
                "final_url": s.final_url,
                "redirects": [{"url": r.url, "status": r.status} for r in s.redirects],
                "http_status": s.http_status,
                "capability": s.capability,
                "observed_at": _iso(s.observed_at),
                "observation_present": s.observation_present,
                "snapshot": None
                if s.snapshot is None
                else {
                    "uri": s.snapshot.uri,
                    "digest": str(s.snapshot.digest),
                    "size_bytes": s.snapshot.size_bytes,
                },
                "fetch_attempt_id": s.fetch_attempt_id,
                "worker": s.worker,
                "fetch_started_at": _iso(s.fetch_started_at),
                "fetch_finished_at": _iso(s.fetch_finished_at),
                "probe_status": s.probe_status,
            }
            for s in d.sources
        ]
        chain = {
            "target": {
                "present": d.target is not None,
                "id": None if d.target is None else d.target.target_id,
            },
            "match": {
                "present": True,
                "match_id": str(d.match.match_id),
                "verdict": d.match.verdict.value,
            },
            "media": {"present": bool(d.media), "count": len(d.media)},
            "sources": {
                "present": bool(d.sources),
                "returned": len(d.sources),
                "total": d.sources_total,
            },
            "page_observations": {
                "present": any(s.observation_present for s in d.sources),
                "count": sum(s.observation_present for s in d.sources),
            },
            "snapshots": {
                "present": any(s.snapshot for s in d.sources),
                "count": sum(s.snapshot is not None for s in d.sources),
            },
            "fetch_attempts": {
                "present": any(s.fetch_attempt_id for s in d.sources),
                "count": sum(bool(s.fetch_attempt_id) for s in d.sources),
            },
            "finalized_versions": {"present": bool(versions), "count": len(versions)},
        }
        return {
            "evidence_id": d.evidence_id,
            "status": cand.status.value,
            "revision": cand.revision,
            "collected_at": _iso(d.collected_at),
            "updated_at": _iso(cand.updated_at),
            "target": None
            if d.target is None
            else {
                "target_id": d.target.target_id,
                "title": d.target.title,
                "kind": d.target.kind,
                "retired": d.target.retired,
            },
            "match": d.match.model_dump(mode="json"),
            "media": [
                {"media_id": m.media_id, "locator": m.locator, "kind": m.kind} for m in d.media
            ],
            "sources": sources,
            "provenance_chain": chain,
            "gaps": [{"code": g.code.value, "detail": getattr(g, "detail", None)} for g in d.gaps],
            "validation": None
            if cand.validation is None
            else {
                "outcome": cand.validation.outcome.value,
                "validated_at": _iso(cand.validated_at),
            },
            "versions": [
                {
                    "version": v.version,
                    "status": v.status,
                    "manifest_uri": v.manifest_uri,
                    "manifest_digest": str(v.manifest_digest),
                    "manifest_size": v.manifest_size,
                    "finalized_at": _iso(v.finalized_at),
                    "finalized_by": v.finalized_by,
                    "supersedes": v.supersedes,
                    "reason": v.reason,
                }
                for v in versions
            ],
        }

    def evidence_audit(self, evidence_id: str, limit: int) -> dict[str, Any]:
        eid = self._eid(evidence_id)
        try:
            if self._store.candidate(eid) is None:
                raise OpsError(404, "not_found", "no such evidence item")
            rows = self._store.audit_log(eid)
        except StorageUnavailableError:
            raise _unavailable() from None
        items = [
            {"at": _iso(a.at), "action": a.action, "actor": a.actor, "detail": a.detail[:500]}
            for a in rows[-limit:]
        ]
        return {
            "evidence_id": evidence_id,
            "items": items,
            "returned": len(items),
            "total": len(rows),
        }

    def evidence_for_target(self, target_id: str, month: str) -> dict[str, Any]:
        try:
            tid = TargetId(target_id)
            when = datetime.strptime(month, "%Y-%m").replace(tzinfo=UTC)
        except (InvalidIdError, ValueError):
            raise OpsError(
                400, "bad_request", "target_id must be a tgt_ identifier and month YYYY-MM"
            ) from None
        try:
            rows = self._repo.for_target(tid, when)
        except StorageUnavailableError:
            raise _unavailable() from None
        return {
            "target_id": target_id,
            "month": month,
            "items": [
                {
                    "evidence_id": str(r.evidence_id),
                    "match_id": str(r.match_id),
                    "collected_at": _iso(r.collected_at),
                    "finalized_at": _iso(r.finalized_at),
                }
                for r in rows
            ],
            "returned": len(rows),
        }
