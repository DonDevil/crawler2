"""Registry of crawl jobs (V014 ``crawl_jobs``): one small row per operator-initiated run.

A crawl job groups tasks; it is not a task, correlation or attempt identifier. The row holds only
what the registry needs (kind, source name, optional label, start, finish): no secrets, no URL
lists, no run parameters. ``finished_at`` is written only by a command that knows the run finished;
NULL means "unknown", never "running".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

from antipiracy_contracts.ids import CrawlJobId

from crawler2.storage.errors import InvalidRecordError
from crawler2.storage.repositories import CrawlJob
from crawler2.storage.scylla.session import Consistency, ScyllaSession, utc

AUTH = Consistency.AUTHORITATIVE_WRITE
STRONG = Consistency.STRONG_READ

KINDS = frozenset({"seeds", "search", "api"})
_SOURCE = re.compile(r"^[A-Za-z0-9_.:@/-]{1,128}$")  # a source *name*, not a URL or a query
MAX_LABEL_CHARS = 200

_REGISTER = (
    "INSERT INTO {ks}.crawl_jobs (crawl_job_id, kind, source, label, started_at) "
    "VALUES (?, ?, ?, ?, ?)"
)
_FINISH = "UPDATE {ks}.crawl_jobs SET finished_at = ? WHERE crawl_job_id = ?"
_GET = (
    "SELECT crawl_job_id, kind, source, label, started_at, finished_at "
    "FROM {ks}.crawl_jobs WHERE crawl_job_id = ?"
)
MAX_GET_MANY = 100
MAX_SCAN = 1000
_SCAN = (
    "SELECT crawl_job_id, kind, source, label, started_at, finished_at FROM {ks}.crawl_jobs LIMIT ?"
)


class ScyllaCrawlJobRepository:
    def __init__(self, session: ScyllaSession) -> None:
        self._s = session

    def register(
        self,
        crawl_job_id: CrawlJobId,
        *,
        kind: str,
        source: str,
        label: str | None,
        started_at: datetime,
    ) -> None:
        """Idempotent; never touches ``finished_at``. ``InvalidRecordError`` is permanent."""
        if kind not in KINDS:
            raise InvalidRecordError(f"crawl job kind must be one of {sorted(KINDS)}: {kind!r}")
        if not _SOURCE.match(source):
            raise InvalidRecordError(
                "crawl job source must be a short name, not a URL or free text"
            )
        if label is not None and len(label) > MAX_LABEL_CHARS:
            raise InvalidRecordError(f"crawl job label longer than {MAX_LABEL_CHARS} characters")
        self._s.execute(
            self._s.bind(_REGISTER, AUTH, (crawl_job_id.uuid, kind, source, label, started_at))
        )

    def finish(self, crawl_job_id: CrawlJobId, *, finished_at: datetime) -> None:
        self._s.execute(self._s.bind(_FINISH, AUTH, (finished_at, crawl_job_id.uuid)))

    def get(self, crawl_job_id: CrawlJobId) -> CrawlJob | None:
        rows = list(self._s.execute(self._s.bind(_GET, STRONG, (crawl_job_id.uuid,))))
        if not rows:
            return None
        r = rows[0]
        if r.kind is None:  # an UPDATE (finish) alone creates a row with no registration
            return None
        return CrawlJob(
            crawl_job_id=CrawlJobId.from_uuid(r.crawl_job_id),
            kind=r.kind,
            source=r.source,
            label=r.label,
            started_at=utc(r.started_at),
            finished_at=utc(r.finished_at) if r.finished_at is not None else None,
        )

    def get_many(self, crawl_job_ids: Sequence[CrawlJobId]) -> list[CrawlJob]:
        if len(crawl_job_ids) > MAX_GET_MANY:
            raise InvalidRecordError(f"at most {MAX_GET_MANY} job ids per call")
        found = (self.get(j) for j in crawl_job_ids)
        return [j for j in found if j is not None]

    def recent(self, *, limit: int = 50) -> list[CrawlJob]:
        """Most recently started jobs, newest first.

        The registry is tiny by design (one row per operator run): at most ``MAX_SCAN``
        rows are read and sorted client-side. Beyond that many jobs the answer is the newest of
        the first ``MAX_SCAN`` read; the bound is explicit and no unbounded scan exists.
        """
        rows = self._s.execute(self._s.bind(_SCAN, STRONG, (MAX_SCAN,)))
        jobs = [
            CrawlJob(
                crawl_job_id=CrawlJobId.from_uuid(r.crawl_job_id),
                kind=r.kind,
                source=r.source,
                label=r.label,
                started_at=utc(r.started_at),
                finished_at=utc(r.finished_at) if r.finished_at is not None else None,
            )
            for r in rows
            if r.kind is not None
        ]
        jobs.sort(key=lambda j: j.started_at, reverse=True)
        return jobs[: max(1, min(limit, 200))]
