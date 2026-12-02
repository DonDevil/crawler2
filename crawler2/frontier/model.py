"""Frontier vocabulary shared by the frontier implementation and its callers.

Workers (P4) and admission producers (P6/P7) depend on these types and on
the ``Frontier`` protocol only, never on Redis structures (ADR-001 rule 4).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from antipiracy_contracts.base import DEFAULT_PRIORITY
from antipiracy_contracts.events.web import CrawlRequested
from antipiracy_contracts.ids import CorrelationId, CrawlJobId, DomainId, UrlId
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.core.configuration import ExecutionQueue

MIN_PRIORITY = 0
MAX_PRIORITY = 100

_QUEUE_FOR_CAPABILITY = {
    FetchCapability.HTTP: ExecutionQueue.HTTP,
    FetchCapability.BROWSER: ExecutionQueue.BROWSER,
    FetchCapability.TOR_HTTP: ExecutionQueue.TOR,
    FetchCapability.TOR_BROWSER: ExecutionQueue.TOR,
}


def queue_for_capability(capability: FetchCapability | None) -> ExecutionQueue:
    """P1 capability (what a fetch can do) -> execution queue (ADR-015)."""
    if capability is None:
        return ExecutionQueue.HTTP
    return _QUEUE_FOR_CAPABILITY[capability]


TASK_ID_SEP = "~"


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Opaque per-task context that survives retries, requeues and worker recovery.

    ``key`` distinguishes traversal contexts of one URL (e.g. two links to the same host
    each keep their own task); ``payload`` is stored verbatim and never interpreted by the
    frontier. A task without context is the plain per-URL task, unchanged.
    """

    key: str
    payload: str

    def __post_init__(self) -> None:
        if not self.key or len(self.key) > 200:
            raise ValueError("context key must be 1..200 characters")
        if len(self.payload) > 8192:
            raise ValueError("context payload is limited to 8 KiB")

    def task_id(self, url_id: str) -> str:
        digest = hashlib.sha256(self.key.encode()).hexdigest()[:16]
        return f"{url_id}{TASK_ID_SEP}{digest}"


@dataclass(frozen=True, slots=True)
class Admission:
    """A request to make one URL executable, now or at ``not_before``."""

    url: UrlRef
    queue: ExecutionQueue = ExecutionQueue.HTTP
    priority: int = DEFAULT_PRIORITY
    """P1 priority: 0 (lowest) .. 100 (highest)."""
    not_before: datetime | None = None
    reason: str = ""
    context: TaskContext | None = None
    """Per-task context; makes the task identity (url, context.key) instead of url."""
    correlation_id: CorrelationId | None = None
    """Lifecycle id of the logical task, kept across retries; ``None`` = a new one is minted when
    the task is created. Ignored when the task already exists (a duplicate never replaces it)."""
    crawl_job_id: CrawlJobId | None = None
    """The crawl job (operator-initiated run) that created the task, its owner; ``None`` = none.
    Like ``correlation_id`` it is written only when the task is created: a later admission by
    another job never re-tags the task (that job is recorded in the V015 job-to-URL association
    instead), and retries keep it."""

    def __post_init__(self) -> None:
        if not MIN_PRIORITY <= self.priority <= MAX_PRIORITY:
            raise ValueError(f"priority must be 0..100, got {self.priority}")
        if self.not_before is not None and self.not_before.tzinfo is None:
            raise ValueError("not_before must be timezone-aware")
        if len(self.reason) > 64:
            raise ValueError("reason is limited to 64 characters")


def admission_from_request(request: CrawlRequested) -> Admission:
    """Map a P1 ``crawl.requested`` payload onto an admission."""
    return Admission(
        url=request.url,
        queue=queue_for_capability(request.capability),
        priority=request.priority,
        not_before=request.not_before,
        reason=request.reason.value,
    )


class AdmitOutcome(StrEnum):
    READY = "ready"
    SCHEDULED = "scheduled"
    MERGED = "merged"
    """An active task existed; its priority was raised or its due time moved earlier."""
    DUPLICATE = "duplicate"
    """An active task existed and nothing needed to change."""
    REJECTED_FULL = "rejected_full"
    """The queue is at ``max_depth``; nothing was stored. The caller keeps the request."""


@dataclass(frozen=True, slots=True)
class AdmitResult:
    outcome: AdmitOutcome
    existing_state: str | None = None
    """For MERGED/DUPLICATE: the state of the task that already existed."""
    existing_job: CrawlJobId | None = None
    """For MERGED/DUPLICATE: the job that owns that task (``None`` = it has none)."""

    @property
    def accepted(self) -> bool:
        return self.outcome is not AdmitOutcome.REJECTED_FULL


@dataclass(frozen=True, slots=True)
class Claim:
    """Sole ownership of one task attempt, proven by ``token``."""

    url_id: UrlId
    url: str
    domain_id: DomainId
    queue: ExecutionQueue
    priority: int
    attempt: int
    """1-based; counts every claim of this task, including ones lost to crashes."""
    token: str
    lease_expires_at: float
    claimed_at: float
    """Redis ``TIME`` of the claim (epoch seconds)."""
    reason: str = ""
    task_id: str = ""
    """Frontier key of the task (``url_id`` or ``url_id~<hash of context key>``)."""
    context: str | None = None
    """The task's stored context payload, as last written (admit / fail / defer)."""
    correlation_id: CorrelationId | None = None
    """The task's lifecycle id, constant across attempts; ``None`` for a task admitted before
    task-level correlation existed (the recorder then mints one per attempt, as before)."""
    crawl_job_id: CrawlJobId | None = None
    """The crawl job that first admitted the task, constant across attempts; ``None`` for a task
    admitted without one (including every task from before jobs existed)."""

    @property
    def key(self) -> str:
        return self.task_id or str(self.url_id)


class CompleteOutcome(StrEnum):
    COMPLETED = "completed"
    STALE = "stale"
    """The token is not current: completed already, or the lease was recovered."""


class FailOutcome(StrEnum):
    RETRY_SCHEDULED = "retry_scheduled"
    EXHAUSTED = "exhausted"
    """No attempts left; the task is gone and the caller records the outcome."""
    STALE = "stale"


class DeferOutcome(StrEnum):
    DEFERRED = "deferred"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class FailResult:
    outcome: FailOutcome
    retry_at: float | None = None


@dataclass(frozen=True, slots=True)
class DeferResult:
    outcome: DeferOutcome
    retry_at: float | None = None


@dataclass(frozen=True, slots=True)
class RecoveryResult:
    recovered: int
    """Expired leases rescheduled for another attempt."""
    dead: int
    """Expired leases whose attempts were exhausted (now dead letters)."""
    promoted: int
    """Due scheduled tasks moved to ready."""


@dataclass(frozen=True, slots=True)
class FrontierStats:
    depth: dict[ExecutionQueue, int]
    eligible_domains: dict[ExecutionQueue, int]
    scheduled: int
    leased: int
    gated_domains: int
    dead_letters: int
    counters: dict[str, int] = field(default_factory=dict)
    saturated_domains: int = 0
    """Domains at their in-flight limit (not claimable until a lease ends)."""
    paused: tuple[str, ...] = ()
    """Queue names an operator has paused, or ``*`` for all (nothing new is claimed there)."""

    @property
    def active_tasks(self) -> int:
        return sum(self.depth.values())


class Frontier(Protocol):
    """Worker- and producer-facing frontier interface (P3)."""

    def admit(self, admission: Admission) -> AdmitResult: ...

    def claim(self, queue: ExecutionQueue) -> Claim | None: ...

    def heartbeat(self, claim: Claim) -> Claim | None: ...

    def complete(self, claim: Claim) -> CompleteOutcome: ...

    def fail(
        self,
        claim: Claim,
        reason: str,
        *,
        next_queue: ExecutionQueue | None = None,
        context: str | None = None,
    ) -> FailResult: ...

    def defer(
        self, claim: Claim, *, delay_s: float | None = None, context: str | None = None
    ) -> DeferResult: ...

    def recover(self) -> RecoveryResult: ...

    def set_domain_interval(self, domain_id: DomainId, interval_s: float | None) -> None: ...

    @property
    def lease_ttl_s(self) -> float: ...
