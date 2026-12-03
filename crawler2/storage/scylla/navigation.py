"""Durable NavigationRecord storage (V008-V010, N1-N4). See docs/phases/p02-storage/navigation.md.

Input is the crawler's own ``NavigationRecord`` (``crawler2.crawlers.policy``); this module adds
no competing model. ``record`` is an idempotent upsert keyed by
(``link_id``, ``recorded_at``, ``attempt_id``) (V010): replaying the same record converges to the
same rows and different attempts never share one. Reads also return legacy V008/V009 rows.
The caller supplies ``recorded_at`` (the traversal's completion time), never "now" inside the
repository, so a retried write cannot create a second row.
"""

from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from antipiracy_contracts.ids import CorrelationId, CrawlJobId, FetchAttemptId, UrlId
from antipiracy_contracts.urls import CanonicalUrl, InvalidUrlError, canonicalize_url
from cassandra.query import BoundStatement

from crawler2.crawlers.policy import NavigationRecord, TraversalStatus
from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.layout import NAVIGATION_SHARDS, month_bucket, months_back, shard_of_text
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
EC = Consistency.EVENTUAL_READ
STRONG = Consistency.STRONG_READ

_COLS_LINK = (
    "link_id, recorded_at, attempt_id, chain_id, origin_domain, origin_page_url, link_url, "
    "link_class, mode, max_external_hops, external_hops_consumed, last_fetched_url, final_status, "
    "status, stop_reason, blocked_source_url, blocked_url, blocked_domain, blocked_verdict, "
    "pending_url, steps_json, fetch_attempt_id, started_at, finished_at, surface, link_kind, "
    "classification_confidence, strict_mode, resume_url, charged_url, correlation_id, crawl_job_id"
)
_COLS_SOURCE = (
    "source_url_id, month, recorded_at, link_id, attempt_id, chain_id, origin_domain, link_url, "
    "link_class, final_status, status, surface, stop_reason, last_fetched_url, "
    "external_hops_consumed"
)
_COLS_DOMAIN = (
    "origin_domain, month, shard, recorded_at, link_id, attempt_id, chain_id, origin_page_url, "
    "link_url, link_class, final_status, status, surface, stop_reason, last_fetched_url, "
    "external_hops_consumed"
)
_COLS_BLOCKED = (
    "origin_domain, month, shard, recorded_at, link_id, attempt_id, chain_id, origin_page_url, "
    "blocked_source_url, blocked_url, blocked_domain, blocked_verdict, stop_reason, status, surface"
)


def _insert(table: str, cols: str) -> str:
    marks = ", ".join("?" * len(cols.split(",")))
    return f"INSERT INTO {{ks}}.{table} ({cols}) VALUES ({marks})"


_BY_LINK = _insert("navigation_by_link_v2", _COLS_LINK)
_BY_SOURCE = _insert("navigation_by_source_page_v2", _COLS_SOURCE)
_BY_DOMAIN = _insert("navigation_by_domain_v2", _COLS_DOMAIN)
_BLOCKED = _insert("navigation_blocked_by_domain_v2", _COLS_BLOCKED)

# Reads cover both generations: V10 (`_v2`, written now) and V8/V9 (legacy, no longer written).
_LINK_TABLES = ("navigation_by_link_v2", "navigation_by_link")
_SOURCE_TABLES = ("navigation_by_source_page_v2", "navigation_by_source_page")
_DOMAIN_TABLES = ("navigation_by_domain_v2", "navigation_by_domain")
_BLOCKED_TABLES = ("navigation_blocked_by_domain_v2", "navigation_blocked_by_domain")
_GET_LINK = "SELECT * FROM {{ks}}.{t} WHERE link_id = ? LIMIT ?"
_GET_SOURCE = "SELECT * FROM {{ks}}.{t} WHERE source_url_id = ? AND month = ? LIMIT ?"
_GET_DOMAIN = "SELECT * FROM {{ks}}.{t} WHERE origin_domain = ? AND month = ? AND shard = ? LIMIT ?"

_ATTEMPT_NS = uuid.UUID("7f1d8c40-5a52-4c37-9b0e-3c6f2f6b1a11")


def attempt_identity(
    record: NavigationRecord, recorded_at: datetime, fetch_attempt_id: FetchAttemptId | None
) -> uuid.UUID:
    """Key component that separates attempts. Deterministic: a replay maps to the same row.

    The crawler's ``fetch_attempt_id`` wins. Without one, a UUIDv5 of the record's identity and
    content is used (never random), so replaying the same record stays idempotent while two
    different records of one link/chain/millisecond stay distinct.
    """
    if fetch_attempt_id is not None:
        return fetch_attempt_id.uuid
    p = record.provenance
    material = "\x1f".join(
        (
            p.link_id,
            p.chain_id,
            recorded_at.astimezone(UTC).isoformat(timespec="milliseconds"),
            record.started_at,
            record.finished_at,
            TraversalStatus(record.status).value,
            record.pending_url or "",
            _steps_json(record),
        )
    )
    return uuid.uuid5(_ATTEMPT_NS, material)


_COARSE = {
    TraversalStatus.SUCCESS: "completed",
    TraversalStatus.POLICY_BLOCKED: "blocked",
    TraversalStatus.BUDGET_EXHAUSTED: "blocked",
    TraversalStatus.FETCH_FAILED: "failed",
    TraversalStatus.TIMEOUT: "failed",
    TraversalStatus.REDIRECT_LOOP: "stopped",
    TraversalStatus.REDIRECT_LIMIT: "stopped",
    TraversalStatus.SSRF_BLOCKED: "stopped",
}


def final_status(record: NavigationRecord) -> str:
    """Coarse bucket (completed | blocked | failed | stopped) derived from the exact status.

    Lossy by design; the exact value is stored separately as ``status``.
    """
    return _COARSE[TraversalStatus(record.status)]


def parse_instant(value: str, field: str) -> datetime | None:
    """ISO-8601 string from the crawler -> aware UTC datetime. '' -> None; naive -> error.

    A naive time is refused rather than guessed: the producer always emits an offset.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidRecordError(f"{field} is not ISO-8601: {value!r}") from exc
    if parsed.tzinfo is None:
        raise InvalidRecordError(f"{field} has no timezone offset: {value!r}")
    return parsed.astimezone(UTC)


def validate(record: NavigationRecord) -> None:
    """Identity required to store the record; raises ``InvalidRecordError`` before any write."""
    p = record.provenance
    for name, value in (
        ("link_id", p.link_id),
        ("origin_domain", p.origin_domain),
        ("origin_page_url", p.origin_page_url),
    ):
        if not value or not value.strip():
            raise InvalidRecordError(f"navigation record has an empty {name}")
    # Anything the write path would otherwise reject with a bare ValueError is a permanent,
    # non-retryable record defect: surface it as InvalidRecordError, before any write.
    try:
        TraversalStatus(record.status)
    except ValueError as exc:
        raise InvalidRecordError(
            f"navigation record has an invalid status: {record.status!r}"
        ) from exc
    try:
        source_page_id(p.origin_page_url)
    except InvalidUrlError as exc:
        raise InvalidRecordError(
            f"origin_page_url is not a valid URL: {p.origin_page_url!r}"
        ) from exc
    conf = p.classification_confidence
    if conf is not None and not math.isfinite(conf):
        raise InvalidRecordError("classification_confidence is not finite")


@dataclass(frozen=True, slots=True)
class NavigationRow:
    """One stored traversal (any of N1-N4; columns a table lacks are None)."""

    link_id: str
    recorded_at: datetime
    chain_id: str
    origin_domain: str | None
    origin_page_url: str | None
    link_url: str | None
    link_class: str | None
    final_status: str | None
    status: str | None
    stop_reason: str | None
    last_fetched_url: str | None
    external_hops_consumed: int | None
    blocked_url: str | None
    blocked_domain: str | None
    blocked_verdict: str | None
    steps: tuple[dict[str, Any], ...]
    surface: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    link_kind: str | None = None
    classification_confidence: float | None = None
    strict_mode: str | None = None
    resume_url: str | None = None
    charged_url: str | None = None
    pending_url: str | None = None
    mode: str | None = None
    max_external_hops: int | None = None
    fetch_attempt_id: str | None = None
    attempt_id: str | None = None
    correlation_id: str | None = None
    crawl_job_id: str | None = None


def _instant(value: datetime | None) -> datetime | None:
    return None if value is None else utc(value)


def _row(r: Any) -> NavigationRow:
    def get(name: str) -> Any:
        return getattr(r, name, None)  # tables N1-N4 share only a subset of columns

    steps = get("steps_json")
    return NavigationRow(
        link_id=r.link_id,
        recorded_at=utc(r.recorded_at),
        chain_id=r.chain_id,
        origin_domain=get("origin_domain"),
        origin_page_url=get("origin_page_url"),
        link_url=get("link_url"),
        link_class=get("link_class"),
        final_status=get("final_status"),
        status=get("status"),
        stop_reason=get("stop_reason"),
        last_fetched_url=get("last_fetched_url"),
        external_hops_consumed=get("external_hops_consumed"),
        blocked_url=get("blocked_url"),
        blocked_domain=get("blocked_domain"),
        blocked_verdict=get("blocked_verdict"),
        steps=tuple(json.loads(steps)) if steps else (),
        surface=get("surface"),
        started_at=_instant(get("started_at")),
        finished_at=_instant(get("finished_at")),
        link_kind=get("link_kind"),
        classification_confidence=get("classification_confidence"),
        strict_mode=get("strict_mode"),
        resume_url=get("resume_url"),
        charged_url=get("charged_url"),
        pending_url=get("pending_url"),
        mode=get("mode"),
        max_external_hops=get("max_external_hops"),
        fetch_attempt_id=str(get("fetch_attempt_id")) if get("fetch_attempt_id") else None,
        attempt_id=str(get("attempt_id")) if get("attempt_id") else None,
        correlation_id=str(get("correlation_id")) if get("correlation_id") else None,
        crawl_job_id=str(get("crawl_job_id")) if get("crawl_job_id") else None,
    )


def _newest_first(rows: list[NavigationRow]) -> None:
    """Order newest first; ties follow the tables' clustering order (link_id, attempt_id ASC).

    Matching the clustering order matters: a per-partition ``LIMIT`` returns the smallest keys
    among rows sharing a millisecond, so a different tie order would make page 1 disagree with
    the head of the full list.
    """
    rows.sort(key=lambda r: (r.link_id, r.attempt_id or ""))
    rows.sort(key=lambda r: r.recorded_at, reverse=True)


def _steps_json(record: NavigationRecord) -> str:
    return json.dumps(
        [
            {
                "url": s.url,
                "disposition": s.disposition.value,
                "verdict": s.verdict.value,
                "reason": s.reason,
                "status": s.status,
                "external": s.external,
                "hops_consumed": s.hops_consumed,
                "at": s.at,
            }
            for s in record.steps
        ],
        separators=(",", ":"),
        sort_keys=True,
    )


def source_page_id(url: str) -> UrlId:
    """Identity of the originating page. Raises ``InvalidUrlError`` for a non-URL (never silent)."""
    return UrlId.of(CanonicalUrl(canonicalize_url(url)))


class ScyllaNavigationRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def record(
        self,
        record: NavigationRecord,
        *,
        recorded_at: datetime,
        fetch_attempt_id: FetchAttemptId | None = None,
        correlation_id: CorrelationId | None = None,
        crawl_job_id: CrawlJobId | None = None,
    ) -> None:
        """Persist one finished (or stopped) traversal. Idempotent; raises on any failure.

        Row identity is ``(link_id, recorded_at, attempt_id)`` (see ``attempt_identity``): the same
        attempt replayed with the same ``recorded_at`` rewrites identical rows; different attempts
        never share a row, even within one millisecond.
        """
        validate(record)
        if recorded_at.tzinfo is None:
            raise InvalidRecordError("recorded_at must be timezone-aware")
        s, p = self._s, record.provenance
        started = parse_instant(record.started_at, "started_at")
        finished = parse_instant(record.finished_at, "finished_at")
        exact = TraversalStatus(record.status).value
        coarse = final_status(record)
        recorded_at = recorded_at.astimezone(UTC)
        attempt = attempt_identity(record, recorded_at, fetch_attempt_id)
        month = month_bucket(recorded_at)
        shard = shard_of_text(p.link_id, NAVIGATION_SHARDS)
        source_id = source_page_id(p.origin_page_url).uuid
        verdict = record.blocked_verdict.value if record.blocked_verdict else None
        common = {
            "link_id": p.link_id,
            "recorded_at": recorded_at,
            "attempt_id": attempt,
            "chain_id": p.chain_id,
            "origin_domain": p.origin_domain,
            "origin_page_url": p.origin_page_url,
            "link_url": p.link_url,
            "link_class": p.link_class.value,
            "final_status": coarse,
            "status": exact,
            "surface": record.surface,
            "stop_reason": record.stop_reason,
            "last_fetched_url": record.last_fetched_url,
            "external_hops_consumed": record.external_hops_consumed,
            "month": month,
            "shard": shard,
            "source_url_id": source_id,
        }
        link_only = {
            "mode": record.mode.value,
            "max_external_hops": record.max_external_hops,
            "blocked_source_url": record.blocked_source_url,
            "blocked_url": record.blocked_url,
            "blocked_domain": record.blocked_domain,
            "blocked_verdict": verdict,
            "pending_url": record.pending_url,
            "steps_json": _steps_json(record),
            "fetch_attempt_id": fetch_attempt_id.uuid if fetch_attempt_id else None,
            "started_at": started,
            "finished_at": finished,
            "link_kind": p.link_kind,
            "classification_confidence": p.classification_confidence,
            "strict_mode": p.strict_mode,
            "resume_url": p.resume_url,
            "charged_url": p.charged_url,
            "correlation_id": correlation_id.uuid if correlation_id is not None else None,
            "crawl_job_id": crawl_job_id.uuid if crawl_job_id is not None else None,
        }
        values = {**common, **link_only}

        def row(cql: str, cols: str) -> BoundStatement:
            return s.bind(cql, AUTH, tuple(values[c.strip()] for c in cols.split(",")))

        statements = [
            row(_BY_LINK, _COLS_LINK),
            row(_BY_SOURCE, _COLS_SOURCE),
            row(_BY_DOMAIN, _COLS_DOMAIN),
        ]
        if record.blocked_url is not None:
            statements.append(row(_BLOCKED, _COLS_BLOCKED))
        # Up to four rows in four partitions: a small logged batch, applied all-or-nothing.
        s.execute(s.logged_batch(statements, AUTH))

    # --- reads (V10 tables first, then legacy V8/V9 rows) --------------------------------------

    def _read(
        self, cql: str, tables: tuple[str, ...], consistency: Consistency, args: tuple[Any, ...]
    ) -> list[NavigationRow]:
        rows: list[NavigationRow] = []
        for table in tables:
            rows.extend(
                _row(r)
                for r in self._s.execute(self._s.bind(cql.format(t=table), consistency, args))
            )
        return rows

    def by_link(self, link_id: str, *, limit: int = 20) -> list[NavigationRow]:
        """Attempts of one link, newest first (N1), both generations. Read-after-write."""
        rows = self._read(_GET_LINK, _LINK_TABLES, STRONG, (link_id, limit))
        _newest_first(rows)
        return rows[:limit]

    def latest(self, link_id: str) -> NavigationRow | None:
        rows = self.by_link(link_id, limit=1)
        return rows[0] if rows else None

    def for_source_page(
        self, page_url: str, *, newest: datetime, oldest: datetime, limit: int = 200
    ) -> list[NavigationRow]:
        source_id = source_page_id(page_url).uuid
        out: list[NavigationRow] = []
        for month in months_back(newest, oldest):
            if len(out) >= limit:
                break
            out.extend(self._read(_GET_SOURCE, _SOURCE_TABLES, EC, (source_id, month, limit)))
        _newest_first(out)
        return out[:limit]

    def for_domain(
        self,
        domain: str,
        *,
        newest: datetime,
        oldest: datetime,
        limit: int = 200,
        blocked_only: bool = False,
    ) -> list[NavigationRow]:
        """Attempts (or only blocked ones, N4) of a domain, newest first, merged across shards."""
        tables = _BLOCKED_TABLES if blocked_only else _DOMAIN_TABLES
        merged: list[NavigationRow] = []
        for month in months_back(newest, oldest):
            statements = [
                self._s.bind(_GET_DOMAIN.format(t=table), EC, (domain, month, shard, limit))
                for table in tables
                for shard in range(NAVIGATION_SHARDS)
            ]
            for result in self._s.execute_many(statements):
                merged.extend(_row(r) for r in result)
            if len(merged) >= limit:
                break
        _newest_first(merged)
        return merged[:limit]
