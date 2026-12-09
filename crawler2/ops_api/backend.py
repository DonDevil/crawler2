# ruff: noqa: E501  (long prose lines in module docstrings and comments)
"""Scylla-backed implementation of the operational API. Reads use a reader identity; the only write is the review
status, through a separate writer identity. ``ready`` lives on ``CombinedBackend`` (all dependencies). Not implemented here (owned by the Redis side): frontier, workers,
pause/resume, failure statistics, strict-config view."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from functools import wraps
from typing import Any

from antipiracy_contracts.ids import CrawlJobId, FetchAttemptId

from crawler2.ops_api import readiness
from crawler2.ops_api.sandbox import SandboxResetter
from crawler2.ops_api.server import NotImplementedOpError, OpsError, bad_request
from crawler2.storage.correlation import correlation_uuid
from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError
from crawler2.storage.repositories import CrawlJob
from crawler2.storage.scylla import ScyllaStorage
from crawler2.storage.scylla.migrations import Migrator


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _job(j: CrawlJob) -> dict[str, Any]:
    return {
        "crawl_job_id": str(j.crawl_job_id),
        "kind": j.kind,
        "source": j.source,
        "label": j.label,
        "started_at": _iso(j.started_at),
        "finished_at": _iso(j.finished_at),
        "status": "finished" if j.finished_at else "unknown",
    }  # never "running": not stored


def _guard[**P, R](fn: Callable[P, R]) -> Callable[P, R]:
    """Map storage failures to API errors that are safe to show: unavailable -> 503, malformed -> 400."""

    @wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return fn(*args, **kwargs)
        except StorageUnavailableError:
            raise OpsError(
                503, "storage_unavailable", "the database is currently unavailable"
            ) from None
        except InvalidRecordError as exc:
            raise bad_request(str(exc)) from None

    return wrapper


class CombinedBackend:
    """The Scylla-backed and Redis-backed halves behind one ``Backend``: each call is routed to exactly one of them."""

    def __init__(
        self,
        scylla: ScyllaOpsBackend,
        redis: Any,
        *,
        minio_check: Callable[[], Any] | None = None,
        evidence: Any = None,
        crawldata: Any = None,
    ) -> None:
        self._s, self._r, self._e, self._c = scylla, redis, evidence, crawldata
        self._minio_check = minio_check

    def ready(self) -> dict[str, Any]:
        """Per-dependency readiness (Scylla, Redis, MinIO) under bounded time; see ``readiness``."""
        checks: dict[str, Any] = {
            "scylla": self._s.ready_check,
            "redis": self._r.ready_check,
        }
        if self._minio_check is not None:
            checks["minio"] = self._minio_check
        return readiness.evaluate(checks)

    def __getattr__(self, name: str) -> Any:
        if name in {
            "frontier_status",
            "dead_letters",
            "pause",
            "resume",
            "run_status",
            "run_start",
            "run_clear",
            "config_strict",
            "workers",
            "failures_stats",
        }:
            return getattr(self._r, name)
        if name in {
            "domains",
            "domain_get",
            "domain_urls",
            "domain_stats",
            "url_body",
            "url_get",
            "url_versions",
            "url_changes",
            "url_links",
            "url_attempts",
        }:
            if self._c is None:
                raise not_implemented("crawl data API")
            return getattr(self._c, name)
        if name in {"evidence_get", "evidence_audit", "evidence_for_target"}:
            if self._e is None:
                raise not_implemented("evidence API")
            return getattr(self._e, name)
        return getattr(self._s, name)


class ScyllaOpsBackend:
    def __init__(
        self,
        reader: ScyllaStorage,
        *,
        writer: ScyllaStorage | None,
        migrator_settings: Any,
        sandbox: SandboxResetter | None = None,
    ) -> None:
        self._r, self._w = reader, writer
        self._settings = migrator_settings
        self._sandbox = sandbox

    def ready_check(self) -> dict[str, Any]:
        """Scylla readiness: authenticated query on the reader session plus the schema version."""
        self._r.session.execute_raw("SELECT now() FROM system.local")
        status = Migrator(self._r.session, self._settings, applied_by="ops-api").status()
        out: dict[str, Any] = {
            "schema_version": status.current_version,
            "schema_up_to_date": status.up_to_date,
        }
        if not status.up_to_date:
            out["status"] = "schema_outdated"
        return out

    @_guard
    def jobs_recent(self, limit: int) -> dict[str, Any]:
        return {"jobs": [_job(j) for j in self._r.crawl_jobs.recent(limit=limit)]}

    @_guard
    def job_get(self, crawl_job_id: str) -> dict[str, Any]:
        try:
            jid = CrawlJobId(crawl_job_id)
        except Exception:  # noqa: BLE001
            raise bad_request("not a crawl job id (expected job_<32 hex>)") from None
        job = self._r.crawl_jobs.get(jid)
        if job is None:
            raise OpsError(404, "not_found", "no such crawl job")
        return _job(job)

    @_guard
    def trace_correlation(self, correlation_id: str, limit: int) -> dict[str, Any]:
        from antipiracy_contracts.ids import CorrelationId

        cid = CorrelationId.from_uuid(correlation_uuid(correlation_id))
        rows = self._r.fetch_attempts.for_correlation(cid, limit=limit)
        return {
            "correlation_id": str(cid),
            "attempts": [
                {
                    "attempt_id": str(r.fetch_attempt_id),
                    "attempt_number": r.attempt_number,
                    "outcome": r.outcome.value,
                    "started_at": _iso(r.started_at),
                    "finished_at": _iso(r.finished_at),
                }
                for r in rows
            ],
            "note": "attempts are indexed for 30 days (V012)",
        }

    @_guard
    def trace_attempt(self, attempt_id: str) -> dict[str, Any]:
        try:
            aid = FetchAttemptId(attempt_id)
        except Exception:  # noqa: BLE001
            raise bad_request("not an attempt id (expected fat_<32 hex>)") from None
        a = self._r.fetch_attempts.get(aid)
        if a is None:
            raise OpsError(404, "not_found", "no such attempt")
        return {
            "attempt_id": str(a.fetch_attempt_id),
            "url": a.requested.url,
            "capability": a.capability.value,
            "outcome": a.outcome.value,
            "http_status": a.http_status,
            "bytes_received": a.bytes_received,
            "started_at": _iso(a.started_at),
            "finished_at": _iso(a.finished_at),
            "worker": str(a.worker),
        }

    @_guard
    def review_list(self, domain: str, status: str | None, limit: int) -> dict[str, Any]:
        rows = self._r.review_candidates.by_domain(domain, limit=200 if status else limit)
        if status:
            rows = [r for r in rows if (r.review_status or "new") == status][:limit]
        return {
            "domain": domain,
            "candidates": [
                {
                    "candidate_id": str(r.candidate_id),
                    "candidate_url": r.candidate_url,
                    "origin_page_url": r.origin_page_url,
                    "link_kind": r.link_kind,
                    "strict_mode": r.strict_mode,
                    "confidence": r.classification_confidence,
                    "review_status": r.review_status or "new",
                    "first_seen": _iso(r.first_seen),
                    "last_seen": _iso(r.last_seen),
                    "correlation_id": r.correlation_id,
                    "crawl_job_id": str(r.crawl_job_id) if r.crawl_job_id else None,
                }
                for r in rows
            ],
        }

    @_guard
    def review_set_status(
        self, domain: str, candidate_id: str, status: str, actor: str
    ) -> dict[str, Any]:
        if self._w is None:
            raise OpsError(
                503, "writer_not_configured", "no writer identity is configured for this service"
            )
        try:
            cid = uuid.UUID(candidate_id)
        except ValueError:
            raise bad_request("candidate id must be a UUID") from None
        if not self._w.review_candidates.set_review_status(
            domain, cid, status, decided_at=datetime.now(UTC)
        ):
            raise OpsError(404, "not_found", "no such review candidate")
        return {
            "candidate_id": str(cid),
            "domain": domain,
            "review_status": status,
            "decided_by": actor,
        }

    def sandbox_reset(self, confirm: str, actor: str) -> dict[str, Any]:
        if self._sandbox is None:
            raise OpsError(
                403, "sandbox_reset_disabled", "sandbox reset is not enabled on this service"
            )
        return self._sandbox.reset(confirm, actor)


def not_implemented(what: str) -> NotImplementedOpError:
    return NotImplementedOpError(what)
