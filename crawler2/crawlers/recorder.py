"""Durable record of an attempt through the P2 repositories (design §2, §17).

``crawler_worker`` owns ``fetch.completed`` (W1) and ``page.observed``
(W4) in the P1 catalog, and reads W5 for conditional-request validators.
The raw body goes to the object store first, so a ``PageObservation``
never points at a missing snapshot; the rows and their events are written
together through the outbox (ADR-013). Deferred attempts are not recorded:
nothing was tried against the target.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

from antipiracy_contracts.digests import ContentDigest
from antipiracy_contracts.events import new_event
from antipiracy_contracts.events.envelope import EventEnvelope
from antipiracy_contracts.events.media import MediaDiscovered
from antipiracy_contracts.events.web import FetchCompleted, PageObserved
from antipiracy_contracts.ids import (
    CorrelationId,
    CrawlJobId,
    FetchAttemptId,
    ObservationId,
    PageVersionId,
    UrlId,
)
from antipiracy_contracts.models.media import DiscoveryMethod, MediaKind, MediaReference
from antipiracy_contracts.models.web import (
    FetchAttempt,
    FetchOutcome,
    HttpValidators,
    PageObservation,
    RedirectHop,
    UrlRef,
)
from antipiracy_contracts.ownership import Component, Producer

from crawler2.core.observability import get_logger
from crawler2.crawlers.model import FetchResult, Outcome
from crawler2.crawlers.policy import NavigationRecord
from crawler2.extraction.urls import media_kind
from crawler2.storage.errors import InvalidRecordError, StorageError
from crawler2.storage.objectstore.base import ObjectStore
from crawler2.storage.repositories import (
    DiscoveryRepository,
    FetchAttemptRepository,
    InterceptionSummary,
    PageObservationRepository,
)

_log = get_logger("crawlers.recorder")

_REFUSED = frozenset({Outcome.POLICY_BLOCKED, Outcome.REDIRECT_BUDGET_EXHAUSTED})
"""Attempts that crawl policy refused before any request: nothing was fetched."""

_P1_OUTCOME = {
    Outcome.OK: FetchOutcome.RESPONSE,
    Outcome.NOT_MODIFIED: FetchOutcome.RESPONSE,
    Outcome.HTTP_ERROR: FetchOutcome.RESPONSE,
    Outcome.NEEDS_JS: FetchOutcome.RESPONSE,
    Outcome.MEDIA: FetchOutcome.RESPONSE,
    Outcome.BLOCKED: FetchOutcome.BLOCKED,
    Outcome.CAPTCHA: FetchOutcome.BLOCKED,
    Outcome.TIMEOUT: FetchOutcome.TIMEOUT,
    Outcome.DNS_ERROR: FetchOutcome.DNS_FAILURE,
    Outcome.NETWORK_ERROR: FetchOutcome.CONNECTION_FAILURE,
    Outcome.REDIRECT_ERROR: FetchOutcome.CONNECTION_FAILURE,
    Outcome.POLICY_BLOCKED: FetchOutcome.CONNECTION_FAILURE,
    Outcome.REDIRECT_BUDGET_EXHAUSTED: FetchOutcome.CONNECTION_FAILURE,
    Outcome.INVALID_RESPONSE: FetchOutcome.CONNECTION_FAILURE,
    Outcome.UNSAFE_DESTINATION: FetchOutcome.CONNECTION_FAILURE,
    Outcome.TLS_ERROR: FetchOutcome.TLS_FAILURE,
    Outcome.TOO_LARGE: FetchOutcome.TOO_LARGE,
    Outcome.FETCHER_CRASH: FetchOutcome.CANCELLED,
}
"""P4 outcome → P1 ``FetchOutcome``; the fine-grained code travels in ``detail`` (ADR-017)."""


def p1_outcome(outcome: Outcome) -> FetchOutcome | None:
    """None: not an attempt against the target (deferred), so not recorded."""
    return _P1_OUTCOME.get(outcome)


def _ref(url: str | None) -> UrlRef | None:
    if not url:
        return None
    with contextlib.suppress(ValueError):
        return UrlRef.of(url)
    return None


def _kind_of_container(container: str | None) -> MediaKind | None:
    if container in ("mp4", "webm", "flv", "mpegts"):
        return MediaKind.VIDEO_FILE
    if container == "mp3":
        return MediaKind.AUDIO_FILE
    return None


class Recorder(Protocol):
    def latest_validators(self, url_id: UrlId) -> HttpValidators | None: ...

    def record(
        self,
        requested: UrlRef,
        result: FetchResult,
        *,
        started_at: datetime,
        finished_at: datetime,
        correlation_id: CorrelationId | None = None,
        attempt_number: int | None = None,
        crawl_job_id: CrawlJobId | None = None,
    ) -> FetchAttempt | None: ...


def project_attempt(
    requested: UrlRef,
    result: FetchResult,
    *,
    worker: str,
    started_at: datetime,
    finished_at: datetime,
) -> FetchAttempt | None:
    outcome = p1_outcome(result.outcome)
    if outcome is None:
        return None
    hops = tuple(
        RedirectHop(location=ref, status=hop.status)
        for hop in result.redirects
        if (ref := _ref(hop.location)) is not None
    )
    response = outcome is FetchOutcome.RESPONSE
    final = _ref(result.final_url) or requested if response else None
    return FetchAttempt(
        fetch_attempt_id=FetchAttemptId.new(),
        requested=requested,
        capability=result.capability,
        worker=worker,
        started_at=started_at,
        finished_at=max(finished_at, started_at),
        outcome=outcome,
        http_status=result.status
        if outcome in (FetchOutcome.RESPONSE, FetchOutcome.BLOCKED)
        else None,
        final=final,
        redirects=hops,
        bytes_received=result.bytes_read,
        detail=result.detail,
    )


class NavigationSink(Protocol):
    """The durable navigation store (``ScyllaStorage.navigation``); idempotent per record.

    Raises ``StorageError`` on failure. ``recorded_at`` is the traversal's completion time,
    never "now", so repeating a call with the same arguments converges to the same row.
    """

    def record(
        self,
        record: NavigationRecord,
        *,
        recorded_at: datetime,
        fetch_attempt_id: FetchAttemptId | None = None,
        correlation_id: CorrelationId | None = None,
        crawl_job_id: CrawlJobId | None = None,
    ) -> None: ...


def completed_at(record: NavigationRecord, fallback: datetime) -> datetime:
    """The traversal's own completion time (tz-aware UTC), else ``fallback`` (logged)."""
    raw = record.finished_at
    if raw:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return parsed
    _log.warning("navigation_finished_at_unusable", link_id=record.provenance.link_id)
    return fallback


class StorageRecorder:
    def __init__(
        self,
        attempts: FetchAttemptRepository,
        pages: PageObservationRepository,
        objects: ObjectStore,
        *,
        worker: str,
        interceptions: DiscoveryRepository | None = None,
        navigation: NavigationSink | None = None,
        media_events: Callable[[EventEnvelope[MediaDiscovered]], None] | None = None,
        revisit_after_s: float = 0.0,
        blocked_retry_s: float = 0.0,
    ) -> None:
        self._revisit_after_s = revisit_after_s
        self._blocked_retry_s = blocked_retry_s
        self._media_events = media_events
        self._navigation = navigation
        self._attempts = attempts
        self._pages = pages
        self._objects = objects
        self._worker = worker
        self._interceptions = interceptions
        self._producer = Producer(
            service=Component.CRAWLER_WORKER.service,
            component=Component.CRAWLER_WORKER,
            instance=worker,
        )

    def latest_validators(self, url_id: UrlId) -> HttpValidators | None:
        """W5; an unavailable store means an unconditional request, never a failed attempt."""
        try:
            latest = self._pages.latest(url_id)
        except StorageError:
            return None
        return latest.validators if latest is not None else None

    def record(
        self,
        requested: UrlRef,
        result: FetchResult,
        *,
        started_at: datetime,
        finished_at: datetime,
        correlation_id: CorrelationId | None = None,
        attempt_number: int | None = None,
        crawl_job_id: CrawlJobId | None = None,
    ) -> FetchAttempt | None:
        attempt = project_attempt(
            requested, result, worker=self._worker, started_at=started_at, finished_at=finished_at
        )
        if attempt is None:
            return None
        # The task's correlation id (constant across its retries) when the claim carries one: every
        # event the attempt causes, here and downstream, shares it - the trace key of TC-055.
        # A task admitted before task-level correlation has none: one id per attempt, as before.
        correlation = correlation_id or CorrelationId.new()
        if (
            result.body is not None
            and result.status is not None
            and attempt.http_status is not None
            and result.outcome is not Outcome.NOT_MODIFIED
        ):
            observation_id = self._observe(attempt, result, correlation, crawl_job_id)
            self._record_interceptions(observation_id, result, finished_at)
        self._attempts.record(
            attempt,
            event=new_event(
                FetchCompleted(attempt=attempt),
                producer=self._producer,
                occurred_at=finished_at,
                correlation_id=correlation,
                crawl_job_id=crawl_job_id,
            ),
            correlation_id=correlation,
            attempt_number=attempt_number,
            crawl_job_id=crawl_job_id,
        )
        if result.outcome in _REFUSED:
            self._give_back_revisit_window(requested, finished_at)
        if result.outcome is Outcome.MEDIA and result.media is not None:
            self._record_media_response(requested, attempt, result, correlation, crawl_job_id)
        if self._navigation is not None and result.navigation is not None:
            self._persist_navigation(
                result.navigation, attempt, finished_at, correlation, crawl_job_id
            )
        return attempt

    def _give_back_revisit_window(self, requested: UrlRef, at: datetime) -> None:
        """A policy refusal fetched nothing, so it must not use up the URL's revisit window.

        The gate lets a URL in again ``revisit_after_s`` after its last admission; moving that
        instant back makes it admissible ``blocked_retry_s`` after the refusal. Best effort: a
        failure leaves the full window (the operator's ``requeue`` still works).
        """
        if self._interceptions is None or self._blocked_retry_s <= 0 or self._revisit_after_s <= 0:
            return
        reference = at - timedelta(seconds=max(self._revisit_after_s - self._blocked_retry_s, 0.0))
        try:
            state = self._interceptions.admission_states([requested.url_id]).get(requested.url_id)
            if state is None or state.last_admitted_at is None:
                return  # never admitted through the gate: there is no window to give back
            if state.last_admitted_at <= reference:
                return  # already admissible by then
            self._interceptions.set_last_admitted(requested.url_id, reference)
        except StorageError:
            _log.warning("revisit_window_not_released", url=requested.url)

    def _record_media_response(
        self,
        requested: UrlRef,
        attempt: FetchAttempt,
        result: FetchResult,
        correlation: CorrelationId,
        crawl_job_id: CrawlJobId | None,
    ) -> None:
        """A fetched URL that *answered* with media (``download.php?id=7`` -> ``video/mp4``).

        Extraction only sees media a page links with a media-looking address. A script URL that
        returns a movie has no page body to extract, so without this the file is fetched, probed
        and then forgotten: no ``media.discovered``, nothing for the registry or the fingerprinter.
        The reference is the *requested* address (the stable, linkable one; a redirect target is
        often a short-lived token URL). The page is the page that linked it when the strict
        navigation knows it, else the URL itself."""
        if self._media_events is None or result.media is None:
            return
        probe = result.media
        kind = (
            media_kind(requested.url, probe.content_type)
            or media_kind(result.final_url or "", probe.content_type)
            or _kind_of_container(probe.container)
            or MediaKind.UNKNOWN
        )
        origin = result.navigation.provenance.origin_page_url if result.navigation else None
        page = _ref(origin) or requested
        seen = f"{requested.url}|{probe.etag}|{probe.total_length or probe.declared_length}"
        discovered = MediaDiscovered(
            page_observation_id=ObservationId.new(),
            page=page,
            page_version_id=PageVersionId.of(page.url_id, ContentDigest.of_bytes(seen.encode())),
            references=(
                MediaReference.model_construct(
                    locator=requested,
                    kind=kind,
                    method=DiscoveryMethod.NETWORK_CAPTURE,
                    declared_type=(probe.content_type or "")[:200] or None,
                ),
            ),
        )
        self._media_events(
            new_event(
                discovered,
                # ``media.discovered`` belongs to extraction; this is its one other source (a
                # fetched URL that is itself the media), so it is stamped as extraction's event.
                producer=Producer(
                    service=Component.EXTRACTION.service,
                    component=Component.EXTRACTION,
                    instance=self._producer.instance,
                ),
                occurred_at=attempt.finished_at,
                correlation_id=correlation,
                crawl_job_id=crawl_job_id,
            )
        )

    def _persist_navigation(
        self,
        record: NavigationRecord,
        attempt: FetchAttempt,
        finished_at: datetime,
        correlation: CorrelationId,
        crawl_job_id: CrawlJobId | None = None,
    ) -> None:
        """After the attempt is durable. A ``StorageError`` propagates (the runtime defers the
        task without charging the target; the re-fetch is a new attempt with its own time and
        id, and the stored attempt may briefly lack its navigation row). An
        ``InvalidRecordError`` can never succeed on retry (deferring would re-fetch forever), so
        it is logged as an error and dropped: the attempt itself stays recorded."""
        assert self._navigation is not None  # noqa: S101
        try:
            self._navigation.record(
                record,
                recorded_at=completed_at(record, finished_at),
                fetch_attempt_id=attempt.fetch_attempt_id,
                correlation_id=correlation,
                crawl_job_id=crawl_job_id,
            )
        except InvalidRecordError as exc:
            _log.error(
                "navigation_record_invalid",
                link_id=record.provenance.link_id,
                attempt_id=str(attempt.fetch_attempt_id),
                error=str(exc)[:200],
            )

    def _record_interceptions(
        self, observation_id: ObservationId, result: FetchResult, at: datetime
    ) -> None:
        """P6 F8 summary: derived debugging data, so a storage failure is logged, not raised."""
        render = result.render
        if self._interceptions is None or render is None or not render.interceptions:
            return
        summary = InterceptionSummary(
            observation_id=observation_id,
            counts=dict(render.interceptions),
            blocked=json.dumps([{"host": h, "rule_id": r} for h, r in render.blocked]),
            ruleset=render.ruleset or "none",
            recorded_at=at,
        )
        try:
            self._interceptions.record_interceptions(summary)
        except StorageError:
            _log.warning("interception_summary_not_recorded", observation=str(observation_id))

    def _observe(
        self,
        attempt: FetchAttempt,
        result: FetchResult,
        correlation: CorrelationId,
        crawl_job_id: CrawlJobId | None = None,
    ) -> ObservationId:
        assert result.body is not None  # noqa: S101 -- guarded by record()
        assert result.status is not None  # noqa: S101
        final = attempt.final or _ref(result.final_url) or attempt.requested
        media_type = (result.content_type or "").split(";", 1)[0].strip() or None
        snapshot = self._objects.put(result.body, media_type=media_type)
        digest = ContentDigest.of_bytes(result.body)
        observation = PageObservation(
            observation_id=ObservationId.new(),
            fetch_attempt_id=attempt.fetch_attempt_id,
            requested=attempt.requested,
            final=final,
            redirects=attempt.redirects,
            capability=attempt.capability,
            observed_at=attempt.finished_at,
            http_status=result.status,
            content_type=result.content_type[:200] if result.content_type else None,
            body_digest=digest,
            body_size=len(result.body),
            page_version_id=PageVersionId.of(final.url_id, digest),
            validators=result.validators,
            snapshot=snapshot,
        )
        self._pages.record(
            observation,
            event=new_event(
                PageObserved(observation=observation),
                producer=self._producer,
                occurred_at=attempt.finished_at,
                correlation_id=correlation,
                crawl_job_id=crawl_job_id,
            ),
        )
        return observation.observation_id


def utcnow() -> datetime:
    return datetime.now(UTC)
