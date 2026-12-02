"""Durable review candidates (V011, R1/R2). See docs/phases/p02-storage/review-candidates.md.

A review candidate is a *lead* produced by strict-mode admission: an external ``nofollow`` link with
download evidence. It is never queued, followed or charged. This module owns the persisted shape
(``ReviewCandidate``); the crawler maps its own lead onto it.

``record`` is an idempotent, retry-safe upsert. The caller supplies ``observed_at`` (the discovering
event's time, never "now"), and every cell is written with a timestamp derived from that fact
(ADR-012), so duplicated, retried and out-of-order deliveries converge without LWT:

* the state row always describes the latest sighting (``latest_wins``);
* ``first_seen`` keeps the earliest sighting (``earliest_wins``);
* ``review_status`` is initialised to ``new`` at write timestamp 1, so a later reviewer decision
  wins and a re-crawl never resets it.

Delivery guarantee: at-least-once with idempotent writes. There is no outbox; the caller must
retry on ``StorageUnavailableError`` and must not discard the lead.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from antipiracy_contracts.urls import InvalidUrlError, canonicalize_url

from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.layout import (
    REVIEW_CANDIDATE_SHARDS,
    earliest_wins,
    latest_wins,
    shard_of_text,
    version_wins,
)
from crawler2.storage.scylla.navigation import source_page_id
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
EC = Consistency.EVENTUAL_READ
STRONG = Consistency.STRONG_READ

LINK_KIND = "review_candidate"
STRICT_MODES = frozenset({"internal_strict", "external_strict"})
MAX_CONFIDENCE = 0.4
"""Review candidates are leads: confidence is capped here (see extraction.linkclass)."""
MAX_ANCHOR_CHARS = 512
MAX_REASONS = 16
MAX_REASON_CHARS = 200
INITIAL_STATUS = "new"
REVIEW_STATUSES = frozenset({"new", "confirmed", "rejected", "ignored"})

_CANDIDATE_NS = uuid.UUID("3b0f5c92-6d7e-4a41-8f55-1c2a9d7e4b66")
_SIGHTING_NS = uuid.UUID("c4a2e8d1-0b93-4f6a-a7d5-52e1f3b9c077")

_STATE_KEY = "origin_domain, shard, candidate_id"
_LATEST_COLS = (
    "link_id, candidate_url, origin_page_url, candidate_domain, link_kind, strict_mode, "
    "classification_confidence, classification_reasons, anchor_text, source_url_id, "
    "page_observation_id, page_version_id, correlation_id, causation_id, last_seen, "
    "attempt_id, attempt_number, crawl_job_id"
)
_PUT_LATEST = (
    f"INSERT INTO {{ks}}.review_candidates ({_STATE_KEY}, {_LATEST_COLS}) "
    f"VALUES (?, ?, ?, {', '.join('?' * len(_LATEST_COLS.split(',')))}) USING TIMESTAMP ?"
)
_PUT_FIRST_SEEN = (
    "UPDATE {ks}.review_candidates USING TIMESTAMP ? SET first_seen = ? "
    "WHERE origin_domain = ? AND shard = ? AND candidate_id = ?"
)
_PUT_STATUS = (
    "UPDATE {ks}.review_candidates USING TIMESTAMP ? SET review_status = ? "
    "WHERE origin_domain = ? AND shard = ? AND candidate_id = ?"
)
_SIGHTING_COLS = (
    "candidate_id, seen_at, sighting_id, origin_domain, link_id, strict_mode, "
    "classification_confidence, classification_reasons, source_url_id, page_observation_id, "
    "page_version_id, correlation_id, causation_id, attempt_id, attempt_number, crawl_job_id"
)
_PUT_SIGHTING = (
    f"INSERT INTO {{ks}}.review_candidate_sightings ({_SIGHTING_COLS}) "
    f"VALUES ({', '.join('?' * len(_SIGHTING_COLS.split(',')))})"
)
_GET = (
    "SELECT * FROM {ks}.review_candidates "
    "WHERE origin_domain = ? AND shard = ? AND candidate_id = ?"
)
_LIST_SHARD = "SELECT * FROM {ks}.review_candidates WHERE origin_domain = ? AND shard = ? LIMIT ?"
_SIGHTINGS = "SELECT * FROM {ks}.review_candidate_sightings WHERE candidate_id = ? LIMIT ?"


@dataclass(frozen=True, slots=True)
class ReviewCandidate:
    """What the crawler hands over for one sighting of a lead."""

    link_id: str
    origin_page_url: str
    candidate_url: str
    origin_domain: str
    candidate_domain: str
    strict_mode: str
    classification_confidence: float
    classification_reasons: tuple[str, ...]
    anchor_text: str | None = None
    page_observation_id: uuid.UUID | None = None
    page_version_id: uuid.UUID | None = None
    correlation_id: str | None = None
    causation_id: str | None = None
    attempt_id: uuid.UUID | None = None
    attempt_number: int | None = None
    crawl_job_id: uuid.UUID | None = None

    @property
    def candidate_id(self) -> uuid.UUID:
        return candidate_id_for(self.link_id)


def candidate_id_for(link_id: str) -> uuid.UUID:
    """Deterministic identity of a lead: the crawler's own stable ``link_id``."""
    return uuid.uuid5(_CANDIDATE_NS, link_id)


def shard_for(candidate_id: uuid.UUID) -> int:
    return shard_of_text(str(candidate_id), REVIEW_CANDIDATE_SHARDS)


def sighting_id_for(
    candidate_id: uuid.UUID, correlation_id: str | None, seen_at: datetime
) -> uuid.UUID:
    """Same sighting retried -> same row. ``None`` correlation counts as empty."""
    material = "\x1f".join(
        (
            str(candidate_id),
            correlation_id or "",
            seen_at.astimezone(UTC).isoformat(timespec="milliseconds"),
        )
    )
    return uuid.uuid5(_SIGHTING_NS, material)


def _ms(at: datetime) -> datetime:
    """Scylla stores milliseconds; truncate up front so identity and storage agree."""
    at = at.astimezone(UTC)
    return at.replace(microsecond=(at.microsecond // 1000) * 1000)


def validate(candidate: ReviewCandidate, observed_at: datetime) -> None:
    """Required identity and bounds; raises ``InvalidRecordError`` before any write."""
    for name, value in (
        ("link_id", candidate.link_id),
        ("origin_domain", candidate.origin_domain),
        ("candidate_domain", candidate.candidate_domain),
        ("origin_page_url", candidate.origin_page_url),
        ("candidate_url", candidate.candidate_url),
    ):
        if not value or not value.strip():
            raise InvalidRecordError(f"review candidate has an empty {name}")
    for name, url in (
        ("origin_page_url", candidate.origin_page_url),
        ("candidate_url", candidate.candidate_url),
    ):
        try:
            canonicalize_url(url)
        except InvalidUrlError as exc:
            raise InvalidRecordError(f"{name} is not a valid URL: {url!r}") from exc
    if candidate.strict_mode not in STRICT_MODES:
        raise InvalidRecordError(f"strict_mode must be one of {sorted(STRICT_MODES)}")
    conf = candidate.classification_confidence
    if not math.isfinite(conf) or not 0.0 < conf <= MAX_CONFIDENCE:
        raise InvalidRecordError(
            f"classification_confidence must be finite and in (0, {MAX_CONFIDENCE}]: {conf!r}"
        )
    reasons = candidate.classification_reasons
    if not reasons or len(reasons) > MAX_REASONS:
        raise InvalidRecordError(f"classification_reasons needs 1..{MAX_REASONS} entries")
    for reason in reasons:
        if not reason or not reason.strip() or len(reason) > MAX_REASON_CHARS:
            raise InvalidRecordError("classification_reasons has an empty or oversized entry")
    if candidate.attempt_number is not None and candidate.attempt_number < 1:
        raise InvalidRecordError(f"attempt_number must be >= 1: {candidate.attempt_number}")
    if observed_at.tzinfo is None:
        raise InvalidRecordError("observed_at must be timezone-aware")
    try:
        earliest_wins(observed_at)
    except ValueError as exc:
        raise InvalidRecordError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class ReviewCandidateRow:
    origin_domain: str
    candidate_id: uuid.UUID
    link_id: str
    candidate_url: str
    origin_page_url: str
    candidate_domain: str
    link_kind: str
    strict_mode: str
    classification_confidence: float
    classification_reasons: tuple[str, ...]
    anchor_text: str | None
    source_url_id: uuid.UUID | None
    page_observation_id: uuid.UUID | None
    page_version_id: uuid.UUID | None
    correlation_id: str | None
    causation_id: str | None
    review_status: str | None
    first_seen: datetime | None
    last_seen: datetime | None
    attempt_id: uuid.UUID | None = None
    attempt_number: int | None = None
    crawl_job_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class SightingRow:
    candidate_id: uuid.UUID
    seen_at: datetime
    sighting_id: uuid.UUID
    origin_domain: str
    link_id: str
    strict_mode: str
    classification_confidence: float
    classification_reasons: tuple[str, ...]
    page_observation_id: uuid.UUID | None
    page_version_id: uuid.UUID | None
    correlation_id: str | None
    causation_id: str | None
    attempt_id: uuid.UUID | None = None
    attempt_number: int | None = None
    crawl_job_id: uuid.UUID | None = None


def _state_row(r: Any) -> ReviewCandidateRow:
    return ReviewCandidateRow(
        origin_domain=r.origin_domain,
        candidate_id=r.candidate_id,
        link_id=r.link_id,
        candidate_url=r.candidate_url,
        origin_page_url=r.origin_page_url,
        candidate_domain=r.candidate_domain,
        link_kind=r.link_kind,
        strict_mode=r.strict_mode,
        classification_confidence=r.classification_confidence,
        classification_reasons=tuple(r.classification_reasons or ()),
        anchor_text=r.anchor_text,
        source_url_id=r.source_url_id,
        page_observation_id=r.page_observation_id,
        page_version_id=r.page_version_id,
        correlation_id=r.correlation_id,
        causation_id=r.causation_id,
        review_status=r.review_status,
        first_seen=utc(r.first_seen) if r.first_seen else None,
        last_seen=utc(r.last_seen) if r.last_seen else None,
        attempt_id=r.attempt_id,
        attempt_number=r.attempt_number,
        crawl_job_id=r.crawl_job_id,
    )


def _sighting_row(r: Any) -> SightingRow:
    return SightingRow(
        candidate_id=r.candidate_id,
        seen_at=utc(r.seen_at),
        sighting_id=r.sighting_id,
        origin_domain=r.origin_domain,
        link_id=r.link_id,
        strict_mode=r.strict_mode,
        classification_confidence=r.classification_confidence,
        classification_reasons=tuple(r.classification_reasons or ()),
        page_observation_id=r.page_observation_id,
        page_version_id=r.page_version_id,
        correlation_id=r.correlation_id,
        causation_id=r.causation_id,
        attempt_id=r.attempt_id,
        attempt_number=r.attempt_number,
        crawl_job_id=r.crawl_job_id,
    )


class ScyllaReviewCandidateRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def record(self, candidate: ReviewCandidate, *, observed_at: datetime) -> None:
        """Persist one sighting of a lead. Idempotent; raises on any failure, never drops silently.

        ``InvalidRecordError`` is permanent (the record is malformed); ``StorageUnavailableError``
        is retryable and the caller must keep the lead and retry. Replaying the same sighting
        rewrites the same cells with the same timestamps.
        """
        validate(candidate, observed_at)
        s = self._s
        seen = _ms(observed_at)
        cid = candidate.candidate_id
        shard = shard_for(cid)
        domain = candidate.origin_domain
        anchor = candidate.anchor_text[:MAX_ANCHOR_CHARS] if candidate.anchor_text else None
        source_id = source_page_id(candidate.origin_page_url).uuid
        reasons = list(candidate.classification_reasons)
        sighting = sighting_id_for(cid, candidate.correlation_id, seen)
        key = (domain, shard, cid)
        latest = (
            candidate.link_id,
            candidate.candidate_url,
            candidate.origin_page_url,
            candidate.candidate_domain,
            LINK_KIND,
            candidate.strict_mode,
            candidate.classification_confidence,
            reasons,
            anchor,
            source_id,
            candidate.page_observation_id,
            candidate.page_version_id,
            candidate.correlation_id,
            candidate.causation_id,
            seen,
            candidate.attempt_id,
            candidate.attempt_number,
            candidate.crawl_job_id,
        )
        statements = [
            s.bind(_PUT_LATEST, AUTH, (*key, *latest, latest_wins(seen))),
            s.bind(_PUT_FIRST_SEEN, AUTH, (earliest_wins(seen), seen, *key)),
            s.bind(_PUT_STATUS, AUTH, (version_wins(1), INITIAL_STATUS, *key)),
            s.bind(
                _PUT_SIGHTING,
                AUTH,
                (
                    cid,
                    seen,
                    sighting,
                    domain,
                    candidate.link_id,
                    candidate.strict_mode,
                    candidate.classification_confidence,
                    reasons,
                    source_id,
                    candidate.page_observation_id,
                    candidate.page_version_id,
                    candidate.correlation_id,
                    candidate.causation_id,
                    candidate.attempt_id,
                    candidate.attempt_number,
                    candidate.crawl_job_id,
                ),
            ),
        ]
        # Two partitions (state row, sighting history): a small logged batch, all-or-nothing.
        s.execute(s.logged_batch(statements, AUTH))

    # --- reads ---------------------------------------------------------------------------------

    def set_review_status(
        self, origin_domain: str, candidate_id: uuid.UUID, status: str, *, decided_at: datetime
    ) -> bool:
        """Record a reviewer decision on an EXISTING lead; ``False`` if the lead does not exist.

        The write timestamp is ``decided_at`` in microseconds, so it supersedes the initial ``new``
        (timestamp 1) and a later decision supersedes an earlier one; replaying the same decision is
        idempotent. ``InvalidRecordError`` for a status outside ``REVIEW_STATUSES``.
        """
        if status not in REVIEW_STATUSES:
            raise InvalidRecordError(f"review status must be one of {sorted(REVIEW_STATUSES)}")
        if self.get(origin_domain, candidate_id) is None:
            return False
        shard = shard_for(candidate_id)
        self._s.execute(
            self._s.bind(
                _PUT_STATUS,
                AUTH,
                (latest_wins(decided_at), status, origin_domain, shard, candidate_id),
            )
        )
        return True

    def get(self, origin_domain: str, candidate_id: uuid.UUID) -> ReviewCandidateRow | None:
        """One lead by id. Read-after-write."""
        rows = self._s.execute(
            self._s.bind(_GET, STRONG, (origin_domain, shard_for(candidate_id), candidate_id))
        )
        return _state_row(rows[0]) if rows else None

    def by_domain(
        self, origin_domain: str, *, limit: int = 200, scan_per_shard: int = 2000
    ) -> list[ReviewCandidateRow]:
        """Leads of one origin domain, most recently seen first, merged across all shards.

        Rows inside a shard are ordered by ``candidate_id``, not recency, so at most
        ``scan_per_shard`` rows are read from each of the 16 shards. The result is exact while every
        shard holds fewer than ``scan_per_shard`` leads (about 32 000 for the whole domain).
        """
        statements = [
            self._s.bind(_LIST_SHARD, EC, (origin_domain, shard, scan_per_shard))
            for shard in range(REVIEW_CANDIDATE_SHARDS)
        ]
        merged = [_state_row(r) for result in self._s.execute_many(statements) for r in result]
        floor = datetime.min.replace(tzinfo=UTC)
        merged.sort(key=lambda r: (r.last_seen or floor, str(r.candidate_id)), reverse=True)
        return merged[:limit]

    def sightings(self, candidate_id: uuid.UUID, *, limit: int = 50) -> list[SightingRow]:
        """Sighting history of one lead, newest first (within the 180-day retention)."""
        rows = self._s.execute(self._s.bind(_SIGHTINGS, STRONG, (candidate_id, limit)))
        return [_sighting_row(r) for r in rows]
