"""Many-to-many association between crawl jobs and URLs (V015).

One row per (job, URL) in ``crawl_job_urls`` plus a reverse row in ``crawl_jobs_by_url``. The
association never touches the URL's canonical identity or its discovery history: it records
only that this job met this URL, when it first did, and how the job's own processing of it stands.

Idempotency: ``first_associated_at`` is written once by ``INSERT ... IF NOT EXISTS``; every repeat
only moves ``last_associated_at``. The reverse row is an upsert whose value is copied from the
authoritative forward row, so repeating or retrying it changes nothing. A failed write between
the two is repaired by the next call for the same pair.
"""

from __future__ import annotations

import random
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from antipiracy_contracts.ids import CrawlJobId, DomainId, UrlId

from crawler2.storage.errors import InvalidRecordError, StorageUnavailableError
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
STRONG = Consistency.STRONG_READ
SERIAL = Consistency.SERIAL

BUCKETS = 16
MAX_JOBS_PER_URL = 200  # bound of ``jobs_for_url`` and of joined-state resolution
_CAS_ATTEMPTS = 5


class JobUrlState(StrEnum):
    QUEUED = "queued"
    """This job's own task is in the frontier (new, or a re-crawl admitted for this job)."""
    JOINED = "joined"
    """An active task of another job already covers the URL; this job rides on it."""
    SKIPPED_RECENT = "skipped_recent"
    """Admitted within this job's revisit window: deliberately not re-crawled."""
    BLOCKED = "blocked"
    REJECTED_FULL = "rejected_full"
    SOURCE_DEFERRED = "source_deferred"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


# States an attempt outcome may set; admission-time states never overwrite them on a repeat.
OUTCOME_STATES = frozenset({JobUrlState.RETRYING, JobUrlState.SUCCEEDED, JobUrlState.FAILED})


def bucket_of(url_id: UrlId) -> int:
    return url_id.uuid.int & (BUCKETS - 1)


@dataclass(frozen=True, slots=True)
class JobUrl:
    crawl_job_id: CrawlJobId
    url_id: UrlId
    url: str
    first_associated_at: datetime
    last_associated_at: datetime
    state: str
    state_at: datetime
    task_id: str | None = None
    fetch_attempt_id: uuid.UUID | None = None
    shared_with_job: CrawlJobId | None = None


_INSERT = (
    "INSERT INTO {ks}.crawl_job_urls (crawl_job_id, bucket, url_id, url, domain_id, "
    "first_associated_at, last_associated_at, state, state_at, task_id, shared_with_job) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) IF NOT EXISTS"
)
_TOUCH = (
    "UPDATE {ks}.crawl_job_urls SET last_associated_at = ? "
    "WHERE crawl_job_id = ? AND bucket = ? AND url_id = ?"
)
_REQUEUE = (
    "UPDATE {ks}.crawl_job_urls SET last_associated_at = ?, state = ?, state_at = ?, task_id = ?, "
    "shared_with_job = null WHERE crawl_job_id = ? AND bucket = ? AND url_id = ?"
)
_REVERSE = (
    "INSERT INTO {ks}.crawl_jobs_by_url (url_id, crawl_job_id, associated_at) VALUES (?, ?, ?)"
)
_OUTCOME_IF_EXISTS = (
    "UPDATE {ks}.crawl_job_urls SET state = ?, state_at = ?, task_id = ?, fetch_attempt_id = ? "
    "WHERE crawl_job_id = ? AND bucket = ? AND url_id = ? IF EXISTS"
)
_RESOLVE_JOINED = (
    "UPDATE {ks}.crawl_job_urls SET state = ?, state_at = ? "
    "WHERE crawl_job_id = ? AND bucket = ? AND url_id = ? "
    "IF state = 'joined' AND shared_with_job = ?"
)
_COLS = (
    "crawl_job_id, url_id, url, first_associated_at, last_associated_at, state, state_at, "
    "task_id, fetch_attempt_id, shared_with_job"
)
_GET = (
    f"SELECT {_COLS} FROM {{ks}}.crawl_job_urls "
    "WHERE crawl_job_id = ? AND bucket = ? AND url_id = ?"
)
_BUCKET = f"SELECT {_COLS} FROM {{ks}}.crawl_job_urls WHERE crawl_job_id = ? AND bucket = ? LIMIT ?"
_JOBS_FOR_URL = (
    "SELECT crawl_job_id, associated_at FROM {ks}.crawl_jobs_by_url WHERE url_id = ? LIMIT ?"
)


class ScyllaCrawlJobUrlRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def _cas(self, statement: Any) -> list[Any]:
        """A conditional write; an unknown (timed out) outcome is safe to repeat."""
        for attempt in range(_CAS_ATTEMPTS):
            try:
                return self._s.execute(statement)
            except StorageUnavailableError:
                if attempt == _CAS_ATTEMPTS - 1:
                    raise
                time.sleep(random.uniform(0.05, 0.2) * 2**attempt)  # noqa: S311 -- jitter
        raise AssertionError("unreachable")  # pragma: no cover

    # -- writes -------------------------------------------------------------

    def associate(
        self,
        crawl_job_id: CrawlJobId,
        *,
        url_id: UrlId,
        url: str,
        domain_id: DomainId,
        state: JobUrlState,
        at: datetime,
        task_id: str | None = None,
        shared_with_job: CrawlJobId | None = None,
    ) -> bool:
        """Idempotent. True when this call created the association, False when it already existed.

        An existing association keeps ``first_associated_at`` and its state, with one exception:
        ``QUEUED`` (this job admitted a new task for the URL: a re-crawl inside the job) resets the
        state to ``queued``. ``JOINED``, ``SKIPPED_RECENT`` and the other admission states never
        overwrite what the job already learned.
        """
        if state in OUTCOME_STATES:
            raise InvalidRecordError("an attempt outcome is recorded with record_outcome")
        b = bucket_of(url_id)
        job = crawl_job_id.uuid
        shared = shared_with_job.uuid if shared_with_job else None
        row = self._cas(
            self._s.bind(
                _INSERT,
                SERIAL,
                (
                    job,
                    b,
                    url_id.uuid,
                    url,
                    domain_id.uuid,
                    at,
                    at,
                    state.value,
                    at,
                    task_id,
                    shared,
                ),
            )
        )[0]
        created = bool(row.applied)
        first = at if created else utc(row.first_associated_at)
        if not created:
            if state is JobUrlState.QUEUED:
                self._s.execute(
                    self._s.bind(
                        _REQUEUE, AUTH, (at, state.value, at, task_id, job, b, url_id.uuid)
                    )
                )
            else:
                self._s.execute(self._s.bind(_TOUCH, AUTH, (at, job, b, url_id.uuid)))
        self._s.execute(self._s.bind(_REVERSE, AUTH, (url_id.uuid, job, first)))
        return created

    def record_outcome(
        self,
        crawl_job_id: CrawlJobId,
        *,
        url_id: UrlId,
        url: str,
        domain_id: DomainId,
        state: JobUrlState,
        at: datetime,
        task_id: str | None,
        fetch_attempt_id: uuid.UUID | None = None,
    ) -> None:
        """The job's processing outcome for the URL (``retrying``, ``succeeded`` or ``failed``).

        Touches only this job's row. If the association is missing (an admission-time write was
        lost), it is created first, so the outcome is never stored on a half-formed row.
        """
        if state not in OUTCOME_STATES:
            raise InvalidRecordError(f"not an attempt outcome state: {state.value}")
        b = bucket_of(url_id)
        args = (state.value, at, task_id, fetch_attempt_id, crawl_job_id.uuid, b, url_id.uuid)
        if not self._cas(self._s.bind(_OUTCOME_IF_EXISTS, SERIAL, args))[0].applied:
            self.associate(
                crawl_job_id,
                url_id=url_id,
                url=url,
                domain_id=domain_id,
                state=JobUrlState.QUEUED,
                at=at,
                task_id=task_id,
            )
            self._cas(self._s.bind(_OUTCOME_IF_EXISTS, SERIAL, args))

    def resolve_joined(
        self, owner_job: CrawlJobId, *, url_id: UrlId, state: JobUrlState, at: datetime
    ) -> int:
        """Give the jobs that joined ``owner_job``'s task the task's outcome; returns how many.

        Only rows still ``joined`` and pointing at this owner change. ``shared_with_job`` is kept,
        so a reader can tell a shared outcome from an attempt the job ran itself. Bounded to
        ``MAX_JOBS_PER_URL`` associated jobs.
        """
        if state not in OUTCOME_STATES:
            raise InvalidRecordError(f"not an attempt outcome state: {state.value}")
        changed = 0
        for job, _ in self.jobs_for_url(url_id, limit=MAX_JOBS_PER_URL):
            if job == owner_job:
                continue
            args = (state.value, at, job.uuid, bucket_of(url_id), url_id.uuid, owner_job.uuid)
            if self._cas(self._s.bind(_RESOLVE_JOINED, SERIAL, args))[0].applied:
                changed += 1
        return changed

    # -- reads --------------------------------------------------------------

    def get(self, crawl_job_id: CrawlJobId, url_id: UrlId) -> JobUrl | None:
        rows = self._s.execute(
            self._s.bind(_GET, STRONG, (crawl_job_id.uuid, bucket_of(url_id), url_id.uuid))
        )
        return _row(rows[0]) if rows and rows[0].state is not None else None

    def urls_for_job(self, crawl_job_id: CrawlJobId, *, limit: int = 1000) -> Iterator[JobUrl]:
        """At most ``limit`` associations of the job (bucket order, then URL id order)."""
        limit = max(1, min(limit, 100_000))
        remaining = limit
        for b in range(BUCKETS):
            if remaining <= 0:
                return
            rows = self._s.execute(self._s.bind(_BUCKET, STRONG, (crawl_job_id.uuid, b, remaining)))
            for r in rows:
                if r.state is None:
                    continue
                yield _row(r)
                remaining -= 1

    def jobs_for_url(
        self, url_id: UrlId, *, limit: int = MAX_JOBS_PER_URL
    ) -> list[tuple[CrawlJobId, datetime]]:
        """The jobs that met the URL, with when each first did."""
        rows = self._s.execute(
            self._s.bind(_JOBS_FOR_URL, STRONG, (url_id.uuid, max(1, min(limit, MAX_JOBS_PER_URL))))
        )
        return [(CrawlJobId.from_uuid(r.crawl_job_id), utc(r.associated_at)) for r in rows]


def _row(r: Any) -> JobUrl:
    return JobUrl(
        crawl_job_id=CrawlJobId.from_uuid(r.crawl_job_id),
        url_id=UrlId.from_uuid(r.url_id),
        url=r.url,
        first_associated_at=utc(r.first_associated_at),
        last_associated_at=utc(r.last_associated_at),
        state=r.state,
        state_at=utc(r.state_at),
        task_id=r.task_id,
        fetch_attempt_id=r.fetch_attempt_id,
        shared_with_job=(
            CrawlJobId.from_uuid(r.shared_with_job) if r.shared_with_job is not None else None
        ),
    )
