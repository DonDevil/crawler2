"""A script URL (``download.php?id=7``) that answers with a movie is media.

The 18.6 h FilmHub run visited ~100k pages and found 15 media: the crawler judged media by the
extension of the link, so a ``.php`` download endpoint was never recognised, and even when it was
fetched and answered ``video/mp4`` the response was probed and then forgotten.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from antipiracy_contracts.events.media import MediaDiscovered
from antipiracy_contracts.models.media import DiscoveryMethod, MediaKind
from antipiracy_contracts.models.web import FetchCapability, UrlRef

from crawler2.core.configuration.settings import HttpFetchSettings
from crawler2.core.netguard import GuardedTransport
from crawler2.crawlers import signals
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.model import FetchRequest, FetchResult, MediaProbe, Outcome
from crawler2.crawlers.recorder import StorageRecorder
from crawler2.extraction.linkclass import LinkKind, classify_link
from crawler2.extraction.urls import media_kind
from tests.fixtures.mediaweb import public_resolver

MP4_HEAD = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 4096


def _fetch(url: str, headers: dict[str, str], body: bytes | httpx.AsyncByteStream) -> FetchResult:
    stream = httpx.ByteStream(body) if isinstance(body, bytes) else body
    transport = GuardedTransport(
        httpx.MockTransport(lambda r: httpx.Response(200, headers=headers, stream=stream)),
        resolver=public_resolver(),
    )
    fetcher = HttpFetcher(HttpFetchSettings(max_body_bytes=1000), transport=transport)

    async def go() -> FetchResult:
        try:
            return await fetcher.fetch(FetchRequest(url=url, url_id=UrlRef.of(url).url_id))
        finally:
            await fetcher.close()

    return asyncio.run(go())


PHP = "http://site.example/download.php?id=7"


def test_php_answering_video_mp4_is_media() -> None:
    r = _fetch(PHP, {"content-type": "video/mp4"}, MP4_HEAD)
    assert r.outcome is Outcome.MEDIA


def test_php_answering_octet_stream_with_a_movie_inside_is_media() -> None:
    r = _fetch(PHP, {"content-type": "application/octet-stream"}, MP4_HEAD)
    assert r.outcome is Outcome.MEDIA
    assert r.media is not None
    assert r.media.container == "mp4"


def test_php_answering_octet_stream_with_a_media_filename_is_media() -> None:
    headers = {
        "content-type": "application/force-download",
        "content-disposition": 'attachment; filename="Movie.2020.1080p.mkv"',
    }
    assert _fetch(PHP, headers, b"\x1a\x45\xdf\xa3" + b"\x00" * 100).outcome is Outcome.MEDIA


def test_php_answering_a_bulk_non_media_binary_is_not_media_and_not_streamed() -> None:
    class Bulk(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"PK\x03\x04" + b"z" * 70_000
            raise AssertionError("streamed past the probe")

    headers = {"content-type": "application/octet-stream", "content-length": "900000000"}
    r = _fetch(PHP, headers, Bulk())
    assert r.outcome is Outcome.TOO_LARGE
    assert r.signals == ("binary_not_media",)


def test_php_answering_a_small_html_page_as_octet_stream_is_still_a_page() -> None:
    page = b"<html><a href='/x'>a</a></html>"
    r = _fetch(PHP, {"content-type": "application/octet-stream"}, page)
    assert r.outcome is Outcome.OK
    assert r.body == page


def test_php_answering_a_normal_html_page_is_unchanged() -> None:
    r = _fetch(PHP, {"content-type": "text/html"}, b"<html><a href='/x'>a</a></html>")
    assert r.outcome is Outcome.OK


@pytest.mark.parametrize(
    "url",
    [
        "http://s.example/get.php?file=movie.mkv",
        "http://s.example/dl.aspx?name=Movie.2020.WEB-DL.mp4&x=1",
        "http://s.example/stream?src=clip.m3u8",
        "http://s.example/a/b.mpg",
        "http://s.example/x.flv",
        "http://s.example/x.wmv",
    ],
)
def test_media_by_name_in_query_or_extra_extension(url: str) -> None:
    assert media_kind(url) is not None


@pytest.mark.parametrize(
    "url",
    [
        "http://s.example/download.php?id=7",
        "http://s.example/page.html?share=movie.mp4",
        "http://s.example/search?q=movie",
    ],
)
def test_not_media_without_evidence(url: str) -> None:
    assert media_kind(url) is None


def test_is_media_header_rules() -> None:
    assert signals.is_media(PHP, "video/x-matroska")
    assert not signals.is_media(PHP, "application/octet-stream")
    assert signals.is_unlabelled_binary(PHP, "application/octet-stream", None)
    assert signals.is_media(PHP, "application/octet-stream", "attachment; filename=a.avi")
    assert signals.is_media(
        PHP, "application/octet-stream", "attachment; filename*=UTF-8''a%20b.mp4"
    )
    assert not signals.is_media(PHP, "text/html", "attachment; filename=a.mp4")


def test_download_php_with_download_text_is_a_candidate() -> None:
    c = classify_link(
        "http://mirror.example/download.php?id=3",
        source_url="http://site.example/movie",
        anchor_text="Download Now",
        internal=frozenset({"site.example"}),
    )
    assert c.kind is LinkKind.CANDIDATE_DOWNLOAD
    assert "download_path_segment" in c.reasons


def test_php_with_a_media_query_is_classified_media() -> None:
    c = classify_link(
        "http://site.example/get.php?file=movie.mkv", source_url="http://site.example/movie"
    )
    assert c.kind is LinkKind.MEDIA


class _Sink:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def record(self, row: Any, *, event: Any = None, **kw: Any) -> None:
        self.events.append(event)


class _Objects:
    def put(self, data: bytes, *, media_type: str | None = None) -> Any:  # pragma: no cover
        raise AssertionError("a media response has no stored body")


def test_media_response_is_recorded_as_discovered_media() -> None:
    url = UrlRef.of(PHP)
    got: list[Any] = []
    recorder = StorageRecorder(
        _Sink(),
        _Sink(),
        _Objects(),
        worker="dev-1:http:1:" + "0" * 32,  # type: ignore[arg-type]
        media_events=got.append,
    )
    probe = MediaProbe(
        content_type="application/octet-stream",
        declared_length=10**9,
        total_length=None,
        accept_ranges="bytes",
        range_requested=None,
        range_honoured=False,
        etag='"e1"',
        last_modified=None,
        bytes_read=65536,
        container="mp4",
    )
    result = FetchResult(
        outcome=Outcome.MEDIA,
        capability=FetchCapability.HTTP,
        requested_url=url.url,
        final_url=url.url,
        status=200,
        content_type="application/octet-stream",
        media=probe,
    )
    now = datetime.now(UTC)
    recorder.record(url, result, started_at=now, finished_at=now)
    assert len(got) == 1
    payload = got[0].payload
    assert isinstance(payload, MediaDiscovered)
    ref = payload.references[0]
    assert ref.locator.url == url.url
    assert ref.kind is MediaKind.VIDEO_FILE
    assert ref.method is DiscoveryMethod.NETWORK_CAPTURE


def test_ordinary_pages_emit_no_media_event() -> None:
    url = UrlRef.of("http://site.example/")
    got: list[Any] = []
    attempts = _Sink()
    recorder = StorageRecorder(
        attempts,
        _Sink(),
        _Objects(),
        worker="dev-1:http:1:" + "0" * 32,
        media_events=got.append,  # type: ignore[arg-type]
    )
    result = FetchResult(
        outcome=Outcome.TIMEOUT, capability=FetchCapability.HTTP, requested_url=url.url
    )
    now = datetime.now(UTC)
    recorder.record(url, result, started_at=now, finished_at=now)
    assert got == []
