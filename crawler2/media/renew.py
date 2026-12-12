"""Renew an expired source link and ask the fingerprinter again.

The fingerprinter reports ``encode.failed`` / ``source_expired`` when the link in an
``encode.requested`` ran out before it could download (the request waited in its queue). The
registry then re-reads the origin page for the current link and replaces the claim's request with
one that carries it (``EncodeRequester.reissue``). Bounded: a content is renewed at most
``max_renewals`` times in 24 h, and a page that no longer lists the file ends the renewal with a
log line, not a loop.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Protocol

from antipiracy_contracts.events import decode_event_as
from antipiracy_contracts.events.fingerprinting import EncodeRequested
from antipiracy_contracts.ids import ContentId, EventId, MediaId

from crawler2.core.observability import get_logger
from crawler2.media.encode import EncodeRequester
from crawler2.media.model import EncodeClaim, MediaLatest
from crawler2.media.probe import ProbeMetrics, fresh_link
from crawler2.media.refresh import LinkRefresher
from crawler2.media.work import Job, RedisWork
from crawler2.storage.scylla.projections import DEFAULT_SPEC_KEY

_log = get_logger(__name__)
_WINDOW_S = 24 * 3600


class RenewStore(Protocol):
    def encode_claim(self, content_id: ContentId, spec_key: str) -> EncodeClaim | None: ...

    def latest(self, media_id: MediaId) -> MediaLatest | None: ...


class RenewScheduler:
    """Called when ``encode.failed`` says ``source_expired``: queue a renewal of that request."""

    def __init__(self, store: RenewStore, work: RedisWork) -> None:
        self._store = store
        self._work = work

    def __call__(self, content_id: ContentId, request_id: EventId) -> None:
        claim = self._store.encode_claim(content_id, DEFAULT_SPEC_KEY)
        if claim is None or claim.source_media_id is None:
            _log.warning("media_renew_no_claim", content_id=str(content_id))
            return
        if claim.event_id != str(request_id):
            # the failure answers an older request; the claim was already renewed since
            _log.info("media_renew_stale_failure", content_id=str(content_id))
            return
        latest = self._store.latest(MediaId(claim.source_media_id))
        probe = latest.probe if latest is not None else None
        if probe is None:
            _log.warning("media_renew_no_probe", content_id=str(content_id))
            return
        referer = decode_event_as(claim.envelope, EncodeRequested).payload.referer
        self._work.want(
            "renew",
            Job(
                media_id=claim.source_media_id,
                locator_url=probe.locator_url,
                kind=probe.kind.value,
                referer=referer.url if referer else None,
                content_id=str(content_id),
            ),
        )


class RenewWorker:
    def __init__(
        self,
        store: RenewStore,
        work: RedisWork,
        requester: EncodeRequester,
        refresher: LinkRefresher,
        *,
        worker: str,
        max_renewals: int = 3,
        metrics: ProbeMetrics | None = None,
    ) -> None:
        self._store = store
        self._work = work
        self._requester = requester
        self._refresher = refresher
        self._worker = worker
        self._max = max_renewals
        self._m = metrics or ProbeMetrics(None)

    async def handle(self, job: Job) -> str:
        """Returns what happened: renewed | exhausted | not_listed | no_claim | unchanged."""
        if job.content_id is None:
            return "no_claim"
        content_id = ContentId(job.content_id)
        work = self._work
        if not await asyncio.to_thread(work.lease, "renew", job.media_id, self._worker, ttl_s=300):
            return "leased"
        try:
            count = await asyncio.to_thread(work.bump, f"renew:{job.content_id}", ttl_s=_WINDOW_S)
            if count > self._max:
                _log.warning("media_renew_exhausted", content_id=job.content_id, renewals=count - 1)
                self._m.refreshed("renew", "exhausted")
                return "exhausted"
            claim = await asyncio.to_thread(self._store.encode_claim, content_id, DEFAULT_SPEC_KEY)
            latest = await asyncio.to_thread(self._store.latest, MediaId(job.media_id))
            probe = latest.probe if latest is not None else None
            if claim is None or probe is None:
                return "no_claim"
            link = await fresh_link(
                self._refresher, probe.locator_url, job.referer, self._m, "renew"
            )
            if link == probe.locator_url:
                _log.warning("media_renew_not_listed", content_id=job.content_id)
                return "not_listed"
            source = self._requester.source_of(replace(probe, locator_url=link))
            result = await asyncio.to_thread(self._requester.reissue, content_id, source)
            _log.info("media_renewed", content_id=job.content_id, result=result.value)
            return "renewed"
        finally:
            await asyncio.to_thread(work.release, "renew", job.media_id, self._worker)
