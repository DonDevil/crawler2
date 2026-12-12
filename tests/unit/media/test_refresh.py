"""A time-limited media link is renewed from the page that listed it, before it is used."""

from __future__ import annotations

import asyncio
import base64

from crawler2.crawlers.model import (
    BodyKind,
    FetchCapability,
    FetchRequest,
    FetchResult,
    Outcome,
)
from crawler2.media.identity import DEFAULT_IGNORE_PARAMS, stable_locator
from crawler2.media.probe import ProbeMetrics, fresh_link
from crawler2.media.refresh import LinkRefresher, is_volatile

PAGE = "https://site.example/download/movie/"


def link(path: str, exp: int) -> str:
    payload = base64.urlsafe_b64encode(f"path={path}&exp={exp}&hash=h{exp}".encode()).decode()
    return f"https://cdn.example.net/download.php?dl={payload}&hash=h{exp}&exp={exp}"


class Pages:
    def __init__(self, html: str | None, outcome: Outcome = Outcome.OK) -> None:
        self.html, self.outcome, self.requests = html, outcome, []

    async def fetch(self, request: FetchRequest) -> FetchResult:
        self.requests.append(request.url)
        return FetchResult(
            outcome=self.outcome,
            capability=FetchCapability.HTTP,
            requested_url=request.url,
            status=200,
            content_type="text/html",
            body=self.html.encode() if self.html is not None else None,
            body_kind=BodyKind.HTML,
        )


def page_with(*urls: str) -> str:
    return "<html><body>" + "".join(f'<a href="{u}">download</a>' for u in urls) + "</body></html>"


def run(coro):
    return asyncio.run(coro)


def refresher(pages: Pages) -> LinkRefresher:
    return LinkRefresher(pages, ignore_params=DEFAULT_IGNORE_PARAMS)


def test_an_expired_link_is_replaced_by_the_one_the_page_lists_now() -> None:
    old = link("/files/one.mp4", exp=1)
    new = link("/files/one.mp4", exp=999)
    other = link("/files/two.mp4", exp=999)
    pages = Pages(page_with(other, new))
    assert run(refresher(pages).refresh(old, PAGE)) == new
    assert pages.requests == [PAGE]


def test_a_page_that_no_longer_lists_the_file_gives_nothing() -> None:
    old = link("/files/one.mp4", exp=1)
    assert (
        run(refresher(Pages(page_with(link("/files/two.mp4", exp=9)))).refresh(old, PAGE)) is None
    )
    assert run(refresher(Pages(None, Outcome.HTTP_ERROR)).refresh(old, PAGE)) is None
    assert run(refresher(Pages(page_with(old))).refresh(old, None)) is None


def test_a_plain_link_is_never_refreshed() -> None:
    plain = "https://cdn.example.net/v/movie.mp4"
    assert not is_volatile(plain, DEFAULT_IGNORE_PARAMS)
    pages = Pages(page_with(plain))
    assert run(fresh_link(refresher(pages), plain, PAGE, ProbeMetrics(None), "probe")) == plain
    assert pages.requests == []


def test_when_no_fresh_link_is_found_the_old_one_stays_in_use() -> None:
    old = link("/files/one.mp4", exp=1)
    got = run(fresh_link(refresher(Pages(page_with())), old, PAGE, ProbeMetrics(None), "probe"))
    assert got == old
    assert stable_locator(old, DEFAULT_IGNORE_PARAMS) == stable_locator(
        link("/files/one.mp4", exp=50), DEFAULT_IGNORE_PARAMS
    )
