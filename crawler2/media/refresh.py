"""Get a fresh link for a media whose address carries short-lived values.

The link a media was discovered under (``download.php?dl=..&exp=..``) stops working minutes
later, but the page that listed it keeps listing the same file under a new link. Before a probe
or a hash the worker therefore re-reads that page and takes the link whose stable locator equals
the media's. The page is read through the same guarded fetcher as every other request.

No refresh when the link has no volatile part (its stable form is itself): it cannot expire.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Protocol

from antipiracy_contracts.models.web import UrlRef

from crawler2.core.observability import get_logger
from crawler2.crawlers.model import Expectation, FetchRequest, FetchResult, Outcome
from crawler2.extraction.extract import extract
from crawler2.media.identity import stable_locator

_log = get_logger(__name__)


class PageFetcher(Protocol):
    async def fetch(self, request: FetchRequest) -> FetchResult: ...


def is_volatile(url: str, ignore_params: Collection[str]) -> bool:
    """True when ``url`` carries values that make it expire (its stable form differs)."""
    return bool(ignore_params) and stable_locator(url, ignore_params) != url


def pick_link(
    candidates: Collection[str], want_stable: str, ignore_params: Collection[str]
) -> str | None:
    """The candidate that names the same file as ``want_stable``; the first in sorted order."""
    for url in sorted(candidates):
        if stable_locator(url, ignore_params) == want_stable:
            return url
    return None


class LinkRefresher:
    def __init__(self, fetcher: PageFetcher, *, ignore_params: Collection[str]) -> None:
        self._fetcher = fetcher
        self._ignore = tuple(ignore_params)

    def needed(self, url: str) -> bool:
        return is_volatile(url, self._ignore)

    async def refresh(self, locator_url: str, referer: str | None) -> str | None:
        """A working link for the media, or None when the page no longer lists it."""
        if not referer:
            return None
        page = UrlRef.of(referer)
        result = await self._fetcher.fetch(
            FetchRequest(url=page.url, url_id=page.url_id, expect=Expectation.PAGE)
        )
        if result.outcome is not Outcome.OK or not result.body:
            _log.info("media_refresh_page_failed", page=page.url, outcome=result.outcome.value)
            return None
        found = extract(result.body, page=page, content_type=result.content_type)
        candidates = {m.locator.url for m in found.media} | {
            link.target.url for link in found.links
        }
        fresh = pick_link(candidates, stable_locator(locator_url, self._ignore), self._ignore)
        if fresh is None:
            _log.info("media_refresh_not_listed", page=page.url, locator=locator_url[:200])
        return fresh
