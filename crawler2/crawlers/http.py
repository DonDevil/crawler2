"""HTTP fetcher (httpx): one attempt, manual redirects, bounded reads, media probe.

Design §11, §15, §17, §18. Guarantees:

- Redirects are followed hop by hop (≤ ``max_redirects``, loop detection,
  http/https only) and every hop is recorded.
- The whole attempt runs under ``total_timeout_s``; ``read_timeout_s``
  bounds inactivity, so a trickling (slowloris) server hits the total.
- Bodies are read raw and decoded here with an output bound, so neither a
  large body nor a compression bomb can exceed ``max_body_bytes``.
- A media response is recognised from its headers and at most
  ``media_probe_bytes`` of its body are read; URLs with a media extension
  are requested with ``Range: bytes=0-(N-1)`` (D2).
- No cookies survive an attempt unless ``cookie_persist_s`` is set (never for Tor); no
  browser-impersonation headers.
- SSRF (P14, ``core/netguard.py``): direct fetching connects only to validated
  public addresses (pinned at connect time, so DNS rebinding cannot swap the
  destination); every redirect hop is re-checked. With a proxy the name is
  resolved by the proxy, so each hop is checked as a literal/internal name only.
  A refused destination is ``Outcome.UNSAFE_DESTINATION``, never a retry.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import time
import zlib
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from urllib.parse import urljoin, urlsplit

import brotli
import httpx
from antipiracy_contracts.models.web import FetchCapability, HttpValidators

from crawler2.core.configuration.settings import HttpFetchSettings
from crawler2.core.netguard import (
    GuardedTransport,
    Resolver,
    UnsafeDestinationError,
    check_url_literal,
    default_resolver,
    parse_networks,
)
from crawler2.core.redirects import transition_allowed
from crawler2.crawlers import signals
from crawler2.crawlers.classify import classify_exception, error_info
from crawler2.crawlers.model import (
    BodyKind,
    Conditional,
    ErrorInfo,
    Expectation,
    FetcherHealth,
    FetcherState,
    FetchRequest,
    FetchResult,
    Hop,
    MediaProbe,
    Outcome,
    Timings,
)
from crawler2.crawlers.policy import (
    NavigationDecision,
    NavigationPolicy,
    NavigationTracker,
    Provenance,
    Verdict,
)

_REDIRECTS = frozenset({301, 302, 303, 307, 308})
_DROPPED_HEADERS = frozenset({"set-cookie", "set-cookie2", "authorization", "proxy-authenticate"})
_MAX_HEADERS = 64
_MAX_HEADER_VALUE = 500
_SNIFF = 4096


class _TooLargeError(Exception):
    pass


class _BadEncodingError(Exception):
    pass


class _BoundedDecoder:
    """Content-Encoding decoder whose output can never exceed ``limit`` (+1 to detect it)."""

    def __init__(self, encoding: str, limit: int) -> None:
        self._limit = limit
        self._size = 0
        self._zlib: zlib._Decompress | None = None
        self._brotli: brotli.Decompressor | None = None
        self._deflate_probe = False
        codings = [c.strip() for c in encoding.lower().split(",") if c.strip()]
        codings = [c for c in codings if c != "identity"]
        if len(codings) > 1:
            raise _BadEncodingError(f"stacked content-encoding {encoding!r}")
        coding = codings[0] if codings else ""
        if coding in ("gzip", "x-gzip"):
            self._zlib = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif coding == "deflate":
            self._zlib = zlib.decompressobj(zlib.MAX_WBITS)
            self._deflate_probe = True
        elif coding == "br":
            self._brotli = brotli.Decompressor()
        elif coding:
            raise _BadEncodingError(f"unsupported content-encoding {coding!r}")

    def _room(self) -> int:
        return self._limit - self._size + 1

    def _emit(self, out: bytes) -> bytes:
        self._size += len(out)
        if self._size > self._limit:
            raise _TooLargeError
        return out

    def feed(self, data: bytes) -> bytes:
        try:
            if self._zlib is not None:
                return self._feed_zlib(data)
            if self._brotli is not None:
                return self._feed_brotli(data)
        except (zlib.error, brotli.error) as exc:
            raise _BadEncodingError(str(exc)) from exc
        return self._emit(data)

    def _feed_zlib(self, data: bytes) -> bytes:
        assert self._zlib is not None  # noqa: S101 -- guarded by feed()
        if self._deflate_probe:
            self._deflate_probe = False
            try:
                return self._drain_zlib(data)
            except zlib.error:  # raw deflate without zlib header (common server bug)
                self._zlib = zlib.decompressobj(-zlib.MAX_WBITS)
        return self._drain_zlib(data)

    def _drain_zlib(self, data: bytes) -> bytes:
        assert self._zlib is not None  # noqa: S101
        parts = [self._emit(self._zlib.decompress(data, self._room()))]
        while self._zlib.unconsumed_tail:
            parts.append(
                self._emit(self._zlib.decompress(self._zlib.unconsumed_tail, self._room()))
            )
        return b"".join(parts)

    def _feed_brotli(self, data: bytes) -> bytes:
        assert self._brotli is not None  # noqa: S101
        parts = [self._emit(self._brotli.process(data, output_buffer_limit=self._room()))]
        while not self._brotli.can_accept_more_data():
            parts.append(self._emit(self._brotli.process(b"", output_buffer_limit=self._room())))
        return b"".join(parts)


_MAX_JAR_COOKIES = 2000


def referer_for(origin_page: str, target: str) -> str | None:
    """Browser referrer policy: full URL same-origin, origin cross-origin, none on downgrade."""
    try:
        o, t = urlsplit(origin_page), urlsplit(target)
    except ValueError:
        return None
    if (
        o.scheme not in ("http", "https")
        or not o.hostname
        or (o.scheme == "https" and t.scheme == "http")
    ):
        return None
    port = f":{o.port}" if o.port else ""
    origin = f"{o.scheme}://{o.hostname}{port}"
    if (o.scheme, o.hostname, o.port) == (t.scheme, t.hostname, t.port):
        return origin + (o.path or "/") + (f"?{o.query}" if o.query else "")
    return origin + "/"


class _RejectAllCookies(http.cookiejar.DefaultCookiePolicy):
    """The shared client never stores cookies; each attempt keeps its own jar."""

    def set_ok(self, cookie: http.cookiejar.Cookie, request: object) -> bool:
        return False


def _safe_headers(headers: httpx.Headers) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in headers.multi_items():
        key = name.lower()
        if key in _DROPPED_HEADERS or key in kept or len(kept) >= _MAX_HEADERS:
            continue
        kept[key] = value[:_MAX_HEADER_VALUE]
    return kept


def _int_header(headers: Mapping[str, str], name: str) -> int | None:
    value = headers.get(name)
    if value is None or not value.strip().isdigit():
        return None
    return int(value.strip())


def _content_range_total(value: str | None) -> int | None:
    if not value or "/" not in value:
        return None
    total = value.rsplit("/", 1)[1].strip()
    return int(total) if total.isdigit() else None


def _validators(headers: Mapping[str, str]) -> HttpValidators | None:
    etag = headers.get("etag")
    last_modified = headers.get("last-modified")
    if not etag and not last_modified:
        return None
    return HttpValidators(
        etag=etag[:500] if etag else None,
        last_modified=last_modified[:100] if last_modified else None,
    )


class HttpFetcher:
    """Plain HTTP(S). With ``proxy`` set to a SOCKS URL it is the Tor transport."""

    def __init__(
        self,
        settings: HttpFetchSettings,
        *,
        capability: FetchCapability = FetchCapability.HTTP,
        proxy: str | None = None,
        max_connections: int = 64,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = default_resolver,
        policy: NavigationPolicy | None = None,
    ) -> None:
        self._policy = policy
        self._settings = settings
        self._resolver = resolver
        self._allowed = parse_networks(settings.ssrf_allowed_networks)
        self._capability = capability
        self._proxy = proxy if proxy is not None else settings.proxy
        self._max_connections = max_connections
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._jar = httpx.Cookies()
        self._jar_since = 0.0

    _may_persist_cookies = True
    """The Tor fetcher overrides this: cookies must never link requests across circuits."""

    def _attempt_cookies(self) -> httpx.Cookies:
        ttl = self._settings.cookie_persist_s
        if ttl <= 0 or not self._may_persist_cookies:
            return httpx.Cookies()
        now = time.monotonic()
        if now - self._jar_since > ttl or len(self._jar.jar) > _MAX_JAR_COOKIES:
            self._jar, self._jar_since = httpx.Cookies(), now
        return self._jar

    @property
    def capability(self) -> FetchCapability:
        return self._capability

    @property
    def total_timeout_s(self) -> float:
        return self._settings.total_timeout_s

    async def start(self) -> None:
        if self._client is not None:
            return
        s = self._settings
        limits = httpx.Limits(
            max_connections=self._max_connections,
            max_keepalive_connections=self._max_connections,
        )
        transport = self._transport
        if transport is None and self._proxy is None:
            transport = GuardedTransport(
                resolver=self._resolver, allowed=self._allowed, limits=limits
            )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=s.connect_timeout_s,
                read=s.read_timeout_s,
                write=s.read_timeout_s,
                pool=s.connect_timeout_s,
            ),
            limits=limits,
            follow_redirects=False,
            trust_env=False,
            proxy=self._proxy,
            transport=transport,
            cookies=http.cookiejar.CookieJar(policy=_RejectAllCookies()),
            headers={
                "User-Agent": s.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en;q=0.9,*;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
            },
        )

    def health(self) -> FetcherHealth:
        if self._client is None:
            return FetcherHealth(FetcherState.UNAVAILABLE, "not started")
        return FetcherHealth(FetcherState.READY)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch(self, request: FetchRequest) -> FetchResult:
        if self._client is None:
            await self.start()
        started = time.monotonic()
        state = _Attempt(request)
        if self._policy is not None:
            state.nav = NavigationTracker(
                self._policy, request.provenance or Provenance.for_seed(request.url)
            )
        try:
            async with asyncio.timeout(self._settings.total_timeout_s):
                result = await self._run(request, state, started)
        except TimeoutError as exc:
            result = state.failure(self, Outcome.TIMEOUT, exc)
        except _TooLargeError:
            result = state.failure(self, Outcome.TOO_LARGE, None)
        except _BadEncodingError as exc:
            result = state.failure(self, Outcome.INVALID_RESPONSE, exc)
        except UnsafeDestinationError as exc:
            if state.nav is not None:
                state.nav.stop = "ssrf_blocked"
            result = state.failure(self, Outcome.UNSAFE_DESTINATION, exc)
        except httpx.InvalidURL as exc:
            result = state.failure(self, Outcome.REDIRECT_ERROR, exc)
        except httpx.UnsupportedProtocol as exc:
            result = state.failure(self, Outcome.REDIRECT_ERROR, exc)
        except (httpx.HTTPError, OSError) as exc:
            outcome = classify_exception(exc)
            if outcome is Outcome.NETWORK_ERROR and await self.proxy_unavailable():
                outcome = Outcome.PROXY_UNAVAILABLE
            result = state.failure(self, outcome, exc)
        timings = replace(result.timings, total_s=round(time.monotonic() - started, 4))
        if state.nav is not None:
            result = replace(result, navigation=state.nav.finish(result.outcome))
        return replace(result, timings=timings, bytes_read=state.bytes_read)

    async def proxy_unavailable(self) -> bool:
        """Whether a failure was the local proxy's (overridden by the Tor fetcher)."""
        return False

    async def _run(self, request: FetchRequest, state: _Attempt, started: float) -> FetchResult:
        assert self._client is not None  # noqa: S101
        s = self._settings
        url = request.url
        cookies = self._attempt_cookies()
        seen = {url}
        conditional = Conditional.NONE
        nav = state.nav
        source: str | None = None
        while True:
            if nav is not None:  # strict policy: decided before ANY request is sent
                over_ceiling = bool(state.hops) and not transition_allowed(
                    len(state.hops) - 1, s.max_redirects
                )
                # A policy refusal keeps its own reason and is recorded as before; the ceiling only
                # stops a destination the policy would allow, and never charges its external hop.
                if over_ceiling and nav.policy.decide(url, nav.prov, source_url=source).allowed:
                    nav.stop = "redirect_limit_exceeded"
                    return self._limit_blocked(state, nav)
                decision = nav.check(url, source)
                if not decision.allowed:
                    return self._policy_blocked(state, nav, decision)
            headers: dict[str, str] = {}
            ranged = request.expect is Expectation.MEDIA_PROBE or signals.has_media_extension(url)
            if ranged:
                headers["Range"] = f"bytes=0-{s.media_probe_bytes - 1}"
            if s.send_referer and request.provenance is not None:
                referer = referer_for(request.provenance.origin_page_url, url)
                if referer is not None:
                    headers["Referer"] = referer
            if not state.hops and request.validators is not None:
                if request.validators.etag:
                    headers["If-None-Match"] = request.validators.etag
                if request.validators.last_modified:
                    headers["If-Modified-Since"] = request.validators.last_modified
                conditional = Conditional.SENT if headers.keys() - {"Range"} else Conditional.NONE
            if self._proxy is not None and self._transport is None:
                check_url_literal(url, allowed=self._allowed)  # the proxy resolves the name
            outgoing = self._client.build_request("GET", url, headers=headers)
            cookies.set_cookie_header(outgoing)
            response = await self._client.send(outgoing, stream=True)
            try:
                ttfb = time.monotonic() - started
                cookies.extract_cookies(response)
                status = response.status_code
                location = response.headers.get("location")
                if nav is not None:
                    nav.fetched(url, status)
                if nav is not None and status in _REDIRECTS and location:
                    # The hop ceiling (initial request = hop 0) applies in strict mode too, plus the
                    # external budget; loops are fatal.
                    try:
                        target = urljoin(url, location.strip())
                    except ValueError:
                        target = location.strip()
                    state.hops.append(Hop(status, target))  # evidence, even when not followed
                    if target in seen:
                        nav.stop = "redirect_loop"
                        return state.result(self, Outcome.REDIRECT_ERROR, response, url, ttfb)
                    seen.add(target)
                    source, url = url, target
                    continue
                if status in _REDIRECTS and location:
                    target = urljoin(url, location.strip())
                    if urlsplit(target).scheme not in ("http", "https"):
                        return state.result(self, Outcome.REDIRECT_ERROR, response, url, ttfb)
                    if target in seen or not transition_allowed(len(state.hops), s.max_redirects):
                        state.hops.append(Hop(status, target))
                        return state.result(self, Outcome.REDIRECT_ERROR, response, url, ttfb)
                    state.hops.append(Hop(status, target))
                    seen.add(target)
                    url = target
                    continue
                return await self._final(request, state, response, url, ttfb, conditional, ranged)
            finally:
                state.bytes_read += response.num_bytes_downloaded
                await response.aclose()

    def _limit_blocked(self, state: _Attempt, nav: NavigationTracker) -> FetchResult:
        return FetchResult(
            outcome=Outcome.REDIRECT_ERROR,
            capability=self.capability,
            requested_url=state.request.url,
            final_url=nav.last_fetched,
            redirects=tuple(state.hops),
            status=nav.last_status,
            error=ErrorInfo(kind="RedirectLimit", message="redirect_limit_exceeded"),
        )

    def _policy_blocked(
        self, state: _Attempt, nav: NavigationTracker, decision: NavigationDecision
    ) -> FetchResult:
        exhausted = decision.verdict is Verdict.BLOCK_BUDGET_EXHAUSTED
        return FetchResult(
            outcome=Outcome.REDIRECT_BUDGET_EXHAUSTED if exhausted else Outcome.POLICY_BLOCKED,
            capability=self.capability,
            requested_url=state.request.url,
            final_url=nav.last_fetched,
            redirects=tuple(state.hops),
            status=nav.last_status,
            error=ErrorInfo(kind="NavigationPolicy", message=decision.reason),
        )

    async def _final(
        self,
        request: FetchRequest,
        state: _Attempt,
        response: httpx.Response,
        url: str,
        ttfb: float,
        conditional: Conditional,
        ranged: bool,
    ) -> FetchResult:
        s = self._settings
        status = response.status_code
        content_type = response.headers.get("content-type")
        if status == 304 and conditional is Conditional.SENT:
            result = state.result(self, Outcome.NOT_MODIFIED, response, url, ttfb)
            return replace(result, conditional=Conditional.NOT_MODIFIED)
        disposition = response.headers.get("content-disposition")
        labelled = status < 400 and signals.is_media(url, content_type, disposition)
        unlabelled = status < 400 and signals.is_unlabelled_binary(url, content_type, disposition)
        head: list[bytes] = []
        rest: AsyncIterator[bytes] | None = None
        prefix = b""
        container: str | None = None
        if labelled:
            prefix = await self._read_raw(response, s.media_probe_bytes, state)
            container = signals.sniff_container(prefix[:_SNIFF])
        elif unlabelled:
            # ``application/octet-stream`` from ``download.php?id=7``: the header says "bytes", so
            # only the first bytes can say whether it is a movie. Peek at them; if they are not
            # a media container the stream carries on through the ordinary path below.
            rest = response.aiter_raw().__aiter__()
            size = 0
            async for raw in rest:
                head.append(raw)
                size += len(raw)
                if size >= s.media_probe_bytes:
                    break
            if not response.headers.get("content-encoding"):
                prefix = b"".join(head)[: s.media_probe_bytes]
                container = signals.sniff_container(prefix[:_SNIFF])
        if labelled or container is not None:
            headers = response.headers
            probe = MediaProbe(
                content_type=content_type,
                declared_length=_int_header(_safe_headers(headers), "content-length"),
                total_length=_content_range_total(headers.get("content-range")),
                accept_ranges=headers.get("accept-ranges"),
                range_requested=f"bytes=0-{s.media_probe_bytes - 1}" if ranged else None,
                range_honoured=status == 206,
                etag=headers.get("etag"),
                last_modified=headers.get("last-modified"),
                bytes_read=len(prefix),
                container=container,
            )
            result = state.result(self, Outcome.MEDIA, response, url, ttfb)
            return replace(result, media=probe)
        kind = signals.body_kind(url, content_type)
        limit = s.max_manifest_bytes if kind is BodyKind.MANIFEST else s.max_body_bytes
        declared = _int_header(_safe_headers(response.headers), "content-length")
        if (
            not unlabelled
            and declared is not None
            and declared > limit
            and not response.headers.get("content-encoding")
        ):
            # X-15: a bulk file announces its size; do not stream it up to the limit to find out.
            return state.result(self, Outcome.TOO_LARGE, response, url, ttfb)
        if unlabelled and declared is not None and declared > limit:
            # A bulk binary that is not media (archive, installer): recorded, never read in full.
            return replace(
                state.result(self, Outcome.TOO_LARGE, response, url, ttfb),
                signals=("binary_not_media",),
            )
        decoder = _BoundedDecoder(response.headers.get("content-encoding", ""), limit)
        chunks: list[bytes] = []
        for raw in head:
            chunks.append(decoder.feed(raw))
        async for raw in rest if rest is not None else response.aiter_raw():
            chunks.append(decoder.feed(raw))
        body = b"".join(chunks)
        if kind is BodyKind.HTML:
            outcome, found = signals.inspect_page(
                status, url, body[: s.sniff_bytes], script_controls=s.script_controls_need_js
            )
        else:
            outcome, found = (Outcome.HTTP_ERROR if status >= 400 else Outcome.OK), ()
        result = state.result(self, outcome, response, url, ttfb)
        return replace(
            result,
            body=body,
            body_kind=kind,
            signals=found,
            conditional=conditional,
        )

    @staticmethod
    async def _read_raw(response: httpx.Response, limit: int, state: _Attempt) -> bytes:
        """Read at most ``limit`` body bytes, then stop (the caller closes the stream)."""
        parts: list[bytes] = []
        size = 0
        async for raw in response.aiter_raw():
            take = raw[: limit - size]
            parts.append(take)
            size += len(take)
            if size >= limit:
                break
        return b"".join(parts)


class _Attempt:
    """Mutable bookkeeping of one attempt (hops, bytes) shared with error paths."""

    def __init__(self, request: FetchRequest) -> None:
        self.request = request
        self.hops: list[Hop] = []
        self.bytes_read = 0
        self.nav: NavigationTracker | None = None

    def result(
        self,
        fetcher: HttpFetcher,
        outcome: Outcome,
        response: httpx.Response,
        url: str,
        ttfb: float,
    ) -> FetchResult:
        headers = _safe_headers(response.headers)
        return FetchResult(
            outcome=outcome,
            capability=fetcher.capability,
            requested_url=self.request.url,
            final_url=url,
            redirects=tuple(self.hops),
            status=response.status_code,
            headers=headers,
            content_type=headers.get("content-type"),
            content_length=_int_header(headers, "content-length"),
            validators=_validators(headers),
            timings=Timings(ttfb_s=round(ttfb, 4)),
        )

    def failure(
        self, fetcher: HttpFetcher, outcome: Outcome, exc: BaseException | None
    ) -> FetchResult:
        return FetchResult(
            outcome=outcome,
            capability=fetcher.capability,
            requested_url=self.request.url,
            final_url=self.hops[-1].location if self.hops else None,
            redirects=tuple(self.hops),
            error=error_info(exc) if exc is not None else None,
        )
