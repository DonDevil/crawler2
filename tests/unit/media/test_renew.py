"""An expired source link is renewed and the encode request re-issued, once, and boundedly."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from antipiracy_contracts.events import decode_event_as, encode_event, new_event
from antipiracy_contracts.events.fingerprinting import (
    EncodeFailed,
    EncodeFailure,
    EncodeRequested,
)
from antipiracy_contracts.ids import ContentId, EventId, MediaId
from antipiracy_contracts.models.media import ContentKey, MediaKind, ProbeStatus
from antipiracy_contracts.models.web import UrlRef
from antipiracy_contracts.ownership import Component, Producer

from crawler2.crawlers.model import FetchCapability, FetchResult, Outcome
from crawler2.media.encode import EncodeRequester, RepresentationProjection, RequestResult
from crawler2.media.identity import DEFAULT_IGNORE_PARAMS, stable_locator
from crawler2.media.model import EncodeClaim, MediaLatest, ProbeRecord
from crawler2.media.refresh import LinkRefresher
from crawler2.media.renew import RenewScheduler, RenewWorker
from crawler2.media.work import Job
from crawler2.storage.scylla.projections import DEFAULT_SPEC_KEY

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
PAGE = "https://site.example/download/movie/"
PRODUCER = Producer(
    service=Component.MEDIA_REGISTRY.service,
    component=Component.MEDIA_REGISTRY,
    instance="host:media:1:abcdef0123456789abcdef0123456789",
)


def link(exp: int) -> str:
    payload = base64.urlsafe_b64encode(f"path=/f/one.mp4&exp={exp}".encode()).decode()
    return f"https://cdn.example.net/download.php?dl={payload}&exp={exp}"


STABLE = stable_locator(link(1), DEFAULT_IGNORE_PARAMS)
MEDIA_ID = MediaId.of_locator(UrlRef.of(STABLE).url)
CONTENT = ContentKey.of("sampled-bytes/v1", "sha256:" + "ab" * 32)  # type: ignore[arg-type]


class Store:
    """In-memory encode claims + probe latest, enough for reissue and renewal."""

    def __init__(self, probe: ProbeRecord) -> None:
        self.claims: dict[tuple[str, str], EncodeClaim] = {}
        self.probe = probe

    def encode_claim(self, content_id: ContentId, spec_key: str) -> EncodeClaim | None:
        return self.claims.get((str(content_id), spec_key))

    def latest(self, media_id: MediaId) -> MediaLatest:
        return MediaLatest(media_id=media_id, probe=self.probe)

    def reissue_encode(self, content_id, spec_key, *, old_event_id, event_id, envelope, at, by):  # type: ignore[no-untyped-def]
        claim = self.claims[(str(content_id), spec_key)]
        if claim.event_id != str(old_event_id):
            return False
        self.claims[(str(content_id), spec_key)] = EncodeClaim(
            str(content_id), spec_key, str(event_id), envelope, at, by, claim.source_media_id, False
        )
        return True

    def mark_emitted(self, content_id, spec_key, *, at):  # type: ignore[no-untyped-def]
        claim = self.claims[(str(content_id), spec_key)]
        self.claims[(str(content_id), spec_key)] = EncodeClaim(
            claim.content_id,
            claim.spec_key,
            claim.event_id,
            claim.envelope,
            claim.claimed_at,
            claim.claimed_by,
            claim.source_media_id,
            True,
        )


@dataclass
class Outbox:
    sent: list[Any] = field(default_factory=list)

    def enqueue(self, envelope: Any) -> None:
        self.sent.append(envelope)


class Projections:
    def __init__(self) -> None:
        self.failed: list[Any] = []

    def apply_encode_failed(self, event: Any) -> None:
        self.failed.append(event)

    def mark_encode_requested(self, event: Any) -> None:
        pass

    def representation_status(self, content_id: Any) -> list[Any]:
        return []


class Work:
    def __init__(self) -> None:
        self.wanted: list[tuple[str, Job]] = []
        self.counts: dict[str, int] = {}

    def want(self, stage: str, job: Job) -> bool:
        self.wanted.append((stage, job))
        return True

    def bump(self, name: str, *, ttl_s: float) -> int:
        self.counts[name] = self.counts.get(name, 0) + 1
        return self.counts[name]

    def lease(self, stage: str, media_id: str, worker: str, *, ttl_s: float) -> bool:
        return True

    def release(self, stage: str, media_id: str, worker: str) -> None:
        pass


class Pages:
    def __init__(self, *urls: str) -> None:
        self.html = "".join(f'<a href="{u}">d</a>' for u in urls)

    async def fetch(self, request: Any) -> FetchResult:
        return FetchResult(
            outcome=Outcome.OK,
            capability=FetchCapability.HTTP,
            requested_url=request.url,
            status=200,
            content_type="text/html",
            body=self.html.encode(),
        )


def probe(url: str) -> ProbeRecord:
    return ProbeRecord(
        probe_id="p1",
        media_id=str(MEDIA_ID),
        locator_url=url,
        kind=MediaKind.VIDEO_FILE,
        probed_at=NOW,
        probe_status=ProbeStatus.PROBED,
        worker="w",
        fetch_outcome="media",
    )


def world(page_links: list[str]) -> tuple[Store, Outbox, EncodeRequester, RenewWorker, Work]:
    store = Store(probe(link(1)))
    outbox = Outbox()
    requester = EncodeRequester(
        store,  # type: ignore[arg-type]
        Projections(),  # type: ignore[arg-type]
        outbox,  # type: ignore[arg-type]
        producer=PRODUCER,
        clock=lambda: NOW,
        ignore_params=DEFAULT_IGNORE_PARAMS,
    )
    first = requester.source_of(store.probe)
    envelope = new_event(
        EncodeRequested(content=CONTENT, source=first, referer=UrlRef.of(PAGE)),
        producer=PRODUCER,
        occurred_at=NOW,
        event_id=EventId.new(),
    )
    store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)] = EncodeClaim(
        str(CONTENT.content_id),
        DEFAULT_SPEC_KEY,
        str(envelope.event_id),
        encode_event(envelope).decode(),
        NOW,
        "x",
        str(MEDIA_ID),
        True,
    )
    work = Work()
    worker = RenewWorker(
        store,  # type: ignore[arg-type]
        work,  # type: ignore[arg-type]
        requester,
        LinkRefresher(Pages(*page_links), ignore_params=DEFAULT_IGNORE_PARAMS),
        worker="w",
        max_renewals=2,
    )
    return store, outbox, requester, worker, work


def expired_failure(request_id: EventId) -> Any:
    return new_event(
        EncodeFailed(
            request_id=request_id,
            content_id=CONTENT.content_id,
            spec=None,
            failure=EncodeFailure.SOURCE_EXPIRED,
            retryable=False,
            attempt=1,
            detail="http 403",
        ),
        producer=Producer(
            service=Component.ENCODER.service,
            component=Component.ENCODER,
            instance="fp:encoder:1:abcdef0123456789abcdef0123456789",
        ),
        occurred_at=NOW,
    )


def test_the_source_keeps_the_stable_identity_and_carries_the_link() -> None:
    store, *_ = world([])
    source = EncodeRequester.source_of(world([])[2], store.probe)
    assert source.media_id == MEDIA_ID
    assert source.locator.url == UrlRef.of(STABLE).url
    assert source.fetch_url == UrlRef.of(link(1)).url


def test_expired_failure_queues_a_renewal_and_the_worker_reissues_with_the_fresh_link() -> None:
    fresh = link(99999)
    store, outbox, _requester, worker, work = world([fresh])
    # the failure arrives: projected as before, plus a renewal job
    projection = RepresentationProjection(
        Projections(),
        on_expired=RenewScheduler(store, work),  # type: ignore[arg-type]
    )
    claim = store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)]
    old_event_id = claim.event_id
    projection.failed(expired_failure(EventId(claim.event_id)))
    ((stage, job),) = work.wanted
    assert stage == "renew"
    assert job.content_id == str(CONTENT.content_id)
    assert job.referer == UrlRef.of(PAGE).url

    assert asyncio.run(worker.handle(job)) == "renewed"
    claim = store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)]
    sent = decode_event_as(claim.envelope, EncodeRequested).payload
    assert sent.source.fetch_url == UrlRef.of(fresh).url
    assert sent.source.media_id == MEDIA_ID  # same media, only the link changed
    assert sent.content == CONTENT
    assert sent.referer == UrlRef.of(PAGE)
    assert claim.emitted  # emitted through the outbox again
    assert len(outbox.sent) == 1
    assert str(outbox.sent[0].event_id) == claim.event_id  # the emitted one is the stored one
    assert claim.event_id != old_event_id  # a new request, not a replay


def test_a_second_reissue_from_the_same_claim_loses() -> None:
    store, _outbox, requester, _worker, _work = world([link(5)])
    claim = store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)]
    source = requester.source_of(probe(link(5)))
    assert requester.reissue(CONTENT.content_id, source) is RequestResult.EMITTED
    assert claim.event_id != store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)].event_id
    # the same link again offers nothing new
    assert requester.reissue(CONTENT.content_id, source) is RequestResult.SUPPRESSED


def test_renewal_is_bounded_and_stops_when_the_page_no_longer_lists_the_file() -> None:
    _store, outbox, _requester, worker, _work = world([])
    job = Job(
        media_id=str(MEDIA_ID),
        locator_url=link(1),
        kind="video_file",
        referer=PAGE,
        content_id=str(CONTENT.content_id),
    )
    assert asyncio.run(worker.handle(job)) == "not_listed"
    assert outbox.sent == []
    assert asyncio.run(worker.handle(job)) == "not_listed"
    assert asyncio.run(worker.handle(job)) == "exhausted"  # max_renewals=2 in 24 h
    assert asyncio.run(worker.handle(job)) == "exhausted"
    assert timedelta(0) < timedelta(hours=24)


def test_a_failure_for_an_older_request_does_not_queue_another_renewal() -> None:
    store, _outbox, _requester, _worker, work = world([link(5)])
    scheduler = RenewScheduler(store, work)  # type: ignore[arg-type]
    scheduler(CONTENT.content_id, EventId.new())  # not the claim's current request
    assert work.wanted == []
    claim = store.claims[(str(CONTENT.content_id), DEFAULT_SPEC_KEY)]
    scheduler(CONTENT.content_id, EventId(claim.event_id))
    assert [stage for stage, _ in work.wanted] == ["renew"]
