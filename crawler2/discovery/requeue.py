"""Re-queue URLs that crawl policy refused (``policy_blocked`` / ``redirect_budget_exhausted``).

A policy refusal completes the task (retrying cannot change the outcome), and the admission
revisit gate (``discovery.revisit_after_s``, ``url_admission.last_admitted_at``) then answers
``recent`` for 24 h. After an operator fixes the policy (for example an allowed-domain list) those
pages would stay unfetched for a day, and their links would never be discovered. This module finds
them from the recorded attempts and re-admits them past the gate, the way the seeds loader already
does (``revisit_after_s=0``).

Only ordinary tasks (no traversal context) are restored. A candidate-download link keeps its own
task per link and provenance; it is found again when its source page is fetched and extracted, so
re-queueing the source pages covers it.

``find_blocked`` only reads, so the CLI's dry run is safe.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from antipiracy_contracts.ids import CrawlJobId, FetchAttemptId, UrlId
from antipiracy_contracts.models.web import FetchOutcome, UrlRef
from antipiracy_contracts.urls import InvalidUrlError

from crawler2.discovery.admission import Admitter, Candidate, Origin

# The fine-grained attempt codes (``FetchAttempt.detail``) that a policy change can undo. Both are
# stored under the coarse outcome ``connection_failure`` (crawlers/recorder.py ``_P1_OUTCOME``).
REQUEUE_DETAILS = frozenset({"policy_blocked", "redirect_budget_exhausted"})


def detail_code(detail: str | None) -> str | None:
    """The fine outcome code of a recorded attempt.

    ``FetchAttempt.detail`` is ``outcome=<code>;error=<kind>`` as the recorder writes it for the
    attempts it projects (a bare code is accepted too).
    """
    if not detail:
        return None
    for part in detail.split(";"):
        key, sep, value = part.partition("=")
        if sep and key.strip() == "outcome":
            return value.strip()
    return detail.strip()


class AttemptSource(Protocol):
    """The part of ``ScyllaFetchAttemptRepository`` the search uses."""

    def recent_for_url(self, url_id: UrlId, *, limit: int = 20) -> Sequence[Any]: ...

    def get(self, fetch_attempt_id: FetchAttemptId) -> Any | None: ...


@dataclass(frozen=True, slots=True)
class BlockedUrl:
    url: str
    url_id: UrlId
    detail: str
    finished_at: datetime


@dataclass(slots=True)
class RequeueReport:
    scanned: int = 0
    blocked: int = 0
    skipped_invalid: int = 0
    by_detail: Counter[str] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    sample: list[str] = field(default_factory=list)
    applied: bool = False
    crawl_job_id: str | None = None

    def to_doc(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "blocked": self.blocked,
            "skipped_invalid": self.skipped_invalid,
            "by_detail": dict(sorted(self.by_detail.items())),
            "admission_outcomes": dict(sorted(self.outcomes.items())),
            "sample": self.sample,
            "applied": self.applied,
            "crawl_job_id": self.crawl_job_id,
        }


def find_blocked(
    urls: Iterable[tuple[str, UrlId]],
    attempts: AttemptSource,
    *,
    since: datetime | None = None,
    limit: int | None = None,
    report: RequeueReport | None = None,
) -> Iterator[BlockedUrl]:
    """The URLs whose NEWEST attempt was refused by policy.

    Only the newest attempt counts: a URL that was blocked once and fetched fine afterwards is not
    re-queued. ``since`` keeps attempts finished at or after that instant, so an earlier,
    unrelated refusal is left alone.
    """
    rep = report if report is not None else RequeueReport()
    for url, url_id in urls:
        if limit is not None and rep.blocked >= limit:
            return
        rep.scanned += 1
        recent = attempts.recent_for_url(url_id, limit=1)
        if not recent:
            continue
        last = recent[0]
        if last.outcome is not FetchOutcome.CONNECTION_FAILURE:  # refusals use the coarse outcome
            continue
        if since is not None and last.finished_at < since:
            continue
        detail = detail_code(getattr(attempts.get(last.fetch_attempt_id), "detail", None))
        if detail not in REQUEUE_DETAILS:
            continue
        rep.blocked += 1
        rep.by_detail[detail] += 1
        if len(rep.sample) < 5:
            rep.sample.append(url)
        yield BlockedUrl(url, url_id, detail, last.finished_at)


def requeue(
    blocked: Iterable[BlockedUrl],
    admitter: Admitter,
    *,
    crawl_job_id: CrawlJobId | None,
    batch: int = 500,
    report: RequeueReport | None = None,
    on_batch: Callable[[int], None] | None = None,
) -> RequeueReport:
    """Admit the URLs past the revisit gate (``revisit_after_s=0``).

    The filter rules and the frontier's one-active-task-per-URL rule still apply, so a URL that is
    already queued is merged, not duplicated.
    """
    rep = report if report is not None else RequeueReport()
    rep.applied = True
    rep.crawl_job_id = str(crawl_job_id) if crawl_job_id else None
    pending: list[Candidate] = []

    def flush() -> None:
        if not pending:
            return
        outcomes = admitter.admit(list(pending), revisit_after_s=0.0, crawl_job_id=crawl_job_id)
        rep.outcomes.update(o.value for o in outcomes.values())
        if on_batch is not None:
            on_batch(len(pending))
        pending.clear()

    for item in blocked:
        try:
            ref = UrlRef.of(item.url)
        except (InvalidUrlError, ValueError):
            rep.skipped_invalid += 1
            continue
        pending.append(Candidate(ref, Origin.LINK))
        if len(pending) >= batch:
            flush()
    flush()
    return rep


__all__ = [
    "REQUEUE_DETAILS",
    "AttemptSource",
    "BlockedUrl",
    "RequeueReport",
    "detail_code",
    "find_blocked",
    "requeue",
]
