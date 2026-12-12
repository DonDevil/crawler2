"""Re-admit what crawl policy refused, when the policy changes.

A policy refusal completes its task without a request, so the pages it refused stay unfetched
until an operator notices. This module fingerprints the policy that decides refusals (strict mode,
allowed domains, external hops, review leads, redirect limit) and, when the fingerprint differs
from the one recorded at the last start, re-admits those pages (``discovery.requeue``).

The fingerprint is kept in Redis next to the frontier. It is a marker, not a fact: if it is lost
the next start finds no baseline, records the current policy and re-admits nothing (an operator
can still run ``crawler2-discover requeue``). It is written only after the re-admit succeeded, so
a failed pass is retried at the next start.

Nothing is deleted or rewritten: re-admission only enqueues tasks the frontier does not already
hold, behind the same filters as any admission.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from antipiracy_contracts.ids import CrawlJobId, UrlId

from crawler2.core.configuration import Settings
from crawler2.core.observability import get_logger
from crawler2.discovery.admission import Admitter
from crawler2.discovery.requeue import AttemptSource, RequeueReport, find_blocked, requeue

_log = get_logger(__name__)


class Marker(Protocol):
    def get(self) -> str | None: ...

    def set(self, fingerprint: str) -> None: ...


class RedisMarker:
    """``{namespace}:discovery:policy`` (a plain string key; AOF keeps it across restarts)."""

    def __init__(self, client: Any, *, namespace: str) -> None:
        self._r = client
        self._key = f"{namespace}:discovery:policy"

    def get(self) -> str | None:
        value = self._r.get(self._key)
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    def set(self, fingerprint: str) -> None:
        self._r.set(self._key, fingerprint)


def policy_document(settings: Settings) -> dict[str, Any]:
    fetch = settings.workers.fetch
    strict = fetch.strict
    return {
        "mode": strict.mode.value if strict.mode else None,
        "allowed_domains": sorted({d.strip().lower() for d in strict.allowed_domains if d.strip()}),
        "max_external_redirect_hops": strict.max_external_redirect_hops,
        "follow_review_leads": strict.follow_review_leads,
        "max_redirects": fetch.max_redirects,
    }


def policy_fingerprint(settings: Settings) -> str:
    doc = json.dumps(policy_document(settings), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(doc.encode()).hexdigest()[:32]


@dataclass(slots=True)
class SyncReport:
    state: str
    """``unchanged`` | ``baseline`` (first start, nothing re-admitted) | ``requeued``."""
    fingerprint: str
    previous: str | None
    requeue: RequeueReport | None = None


def sync(
    settings: Settings,
    marker: Marker,
    urls_of_host: Callable[[str], Iterable[tuple[str, UrlId]]],
    attempts: AttemptSource,
    admitter: Admitter,
    *,
    crawl_job_id: CrawlJobId | None,
    apply: bool = True,
) -> SyncReport:
    """Compare the policy with the recorded one and re-admit refused pages when it changed."""
    current = policy_fingerprint(settings)
    previous = marker.get()
    if previous == current:
        return SyncReport("unchanged", current, previous)
    if previous is None:
        if apply:
            marker.set(current)
        _log.info("policy_baseline_recorded", fingerprint=current)
        return SyncReport("baseline", current, previous)
    report = RequeueReport()
    hosts = policy_document(settings)["allowed_domains"]

    def blocked() -> Iterable[Any]:
        for host in hosts:
            yield from find_blocked(urls_of_host(host), attempts, report=report)

    found = blocked()
    if apply:
        requeue(found, admitter, crawl_job_id=crawl_job_id, report=report)
        marker.set(current)  # only after the re-admit went through
    else:
        for _ in found:  # dry run: count only
            pass
    _log.info(
        "policy_changed",
        previous=previous,
        fingerprint=current,
        blocked=report.blocked,
        applied=apply,
    )
    return SyncReport("requeued", current, previous, report)
