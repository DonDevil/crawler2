"""Playwright browser pool and browser fetcher (P4 design §12, D14).

One Chromium process per worker process, a few long-lived contexts, a
fresh page per attempt. Contexts are replaced after ``recycle_pages``
pages; the browser is drained and relaunched after
``browser_recycle_pages`` pages, when its process tree exceeds
``browser_rss_limit_mb``, or when it died. A dead browser never takes the
worker down: the attempt in flight ends ``fetcher_crash`` and the next
page gets a new browser. Navigation (goto + settle) has one deadline.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final
from urllib.parse import urljoin, urlsplit

import psutil
from antipiracy_contracts.models.web import FetchCapability, HttpValidators
from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    ProxySettings,
    Request,
    Response,
    Route,
    WebSocketRoute,
    async_playwright,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from crawler2.core.configuration.settings import BrowserSettings, HttpFetchSettings
from crawler2.core.egress_proxy import EgressProxy
from crawler2.core.netguard import (
    Network,
    Resolver,
    UnsafeDestinationError,
    check_url_literal,
    check_url_resolved,
    default_resolver,
    parse_networks,
)
from crawler2.core.observability import get_logger
from crawler2.core.redirects import transition_allowed
from crawler2.crawlers import signals
from crawler2.crawlers.classify import classify_exception, error_info
from crawler2.crawlers.http import HttpFetcher
from crawler2.crawlers.interception import (
    AllowAll,
    InterceptAction,
    InterceptDecision,
    InterceptedRequest,
    RequestInterceptor,
)
from crawler2.crawlers.model import (
    MAX_BLOCKED_DETAIL,
    BodyKind,
    ErrorInfo,
    Expectation,
    FetcherHealth,
    FetcherState,
    FetcherUnavailableError,
    FetchRequest,
    FetchResult,
    Hop,
    Outcome,
    RenderMetrics,
    Timings,
)
from crawler2.crawlers.policy import NavigationPolicy, NavigationTracker, Provenance, Verdict
from crawler2.extraction.linkclass import LinkKind, classify_link

_log = get_logger("crawlers.browser")

_LOCAL_SCHEMES = frozenset({"data", "blob", "about"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

"""Never leave the browser process; every other scheme is validated (or refused)."""
_RSS_CHECK_EVERY = 10
_CRASH_MARKERS = ("target page, context or browser has been closed", "browser has been closed")


def process_tree_rss_mb() -> float:
    """RSS of every descendant of this process (Playwright driver + Chromium)."""
    total = 0
    for child in psutil.Process().children(recursive=True):
        with contextlib.suppress(psutil.Error):
            total += child.memory_info().rss
    return total / 2**20


@dataclass
class _Context:
    context: BrowserContext
    generation: int
    served: int = 0
    in_flight: int = 0
    retired: bool = False


@dataclass
class PoolStats:
    browser_launches: int = 0
    browser_restarts: int = 0
    """Relaunches after a crash (recycles are counted separately)."""
    browser_recycles: int = 0
    contexts_created: int = 0
    contexts_closed: int = 0
    pages_opened: int = 0
    pages_closed: int = 0
    last_rss_mb: float = 0.0
    rss_samples: list[tuple[int, float]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class PageLease:
    page: Page
    context_pages: int
    browser_pages: int
    acquire_s: float


class BrowserPool:
    def __init__(self, settings: BrowserSettings, egress: EgressProxy | None = None) -> None:
        self._s = settings
        self._egress = egress
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._generation = 0
        self._contexts: list[_Context] = []
        self._lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(settings.contexts * settings.pages_per_context)
        self._in_flight = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._browser_pages = 0
        self._dead = False
        self._recycle_due = False
        self._unavailable: str | None = None
        self.context_guard: Callable[[Route], Awaitable[None]] | None = None
        self.stats = PoolStats()

    @property
    def capacity(self) -> int:
        return self._s.contexts * self._s.pages_per_context

    def health(self) -> FetcherHealth:
        if self._unavailable is not None:
            return FetcherHealth(FetcherState.UNAVAILABLE, self._unavailable)
        if self._playwright is None:
            return FetcherHealth(FetcherState.UNAVAILABLE, "not started")
        if self._dead:
            return FetcherHealth(FetcherState.DEGRADED, "browser died; relaunch pending")
        return FetcherHealth(FetcherState.READY)

    def browser_pid(self) -> int | None:
        """PID of the Chromium main process (for chaos tests and diagnostics)."""
        for child in psutil.Process().children(recursive=True):
            with contextlib.suppress(psutil.Error):
                cmd = child.cmdline()
                if cmd and "--type=" not in " ".join(cmd) and "chrom" in child.name().lower():
                    return int(child.pid)
        return None

    async def start(self) -> None:
        if self._egress is not None:
            await self._egress.start()
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        async with self._lock:
            await self._launch()

    def _proxy_option(self) -> ProxySettings | None:
        if self._egress is not None:
            user, password = self._egress.credentials
            # An explicit proxy for every scheme; "<-loopback>" removes Chromium's implicit
            # bypass for localhost/127.0.0.0/8/[::1], so loopback goes through the guard too.
            return {
                "server": self._egress.server_url,
                "username": user,
                "password": password,
                "bypass": "<-loopback>",
            }
        return {"server": self._s.proxy} if self._s.proxy else None

    def _egress_args(self) -> list[str]:
        if self._egress is None:
            return []
        return [
            "--disable-quic",  # UDP/QUIC would bypass an HTTP proxy
            "--dns-prefetch-disable",
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ]

    async def _launch(self) -> None:
        assert self._playwright is not None  # noqa: S101
        last: BaseException | None = None
        for attempt in range(self._s.relaunch_attempts):
            try:
                browser = await self._playwright.chromium.launch(
                    headless=self._s.headless,
                    timeout=self._s.launch_timeout_s * 1000,
                    proxy=self._proxy_option(),
                    args=[
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--mute-audio",
                        *self._egress_args(),
                    ],
                )
            except PlaywrightError as exc:
                last = exc
                _log.warning("browser_launch_failed", attempt=attempt + 1, error=str(exc)[:200])
                await asyncio.sleep(0.5 * 2**attempt)
                continue
            self._generation += 1
            generation = self._generation
            browser.on("disconnected", self._disconnect_handler(generation))
            self._browser = browser
            self._dead = False
            self._recycle_due = False
            self._browser_pages = 0
            self._unavailable = None
            self.stats.browser_launches += 1
            return
        self._unavailable = f"browser cannot be launched: {last}"[:200]
        raise FetcherUnavailableError(self._unavailable)

    def _disconnect_handler(self, generation: int) -> Callable[[Browser], None]:
        return lambda _browser: self._on_disconnected(generation)

    def _on_disconnected(self, generation: int) -> None:
        if generation == self._generation and not self._recycle_due:
            self._dead = True
            _log.warning("browser_disconnected", generation=generation)

    async def _close_browser(self) -> None:
        for ctx in self._contexts:
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(ctx.context.close(), self._s.operation_timeout_s)
            self.stats.contexts_closed += 1
        self._contexts = []
        if self._browser is not None:
            browser, self._browser = self._browser, None
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(browser.close(), self._s.operation_timeout_s)

    async def _ensure_browser(self) -> None:
        """Called under the lock: relaunch when dead or due for recycling (after draining)."""
        if self._browser is not None and not self._dead and not self._recycle_due:
            return
        crashed = self._dead or self._browser is None
        if not crashed:
            # Drain: no new page starts while we hold the lock; wait for the running ones.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._idle.wait(), self._s.navigation_timeout_s)
        await self._close_browser()
        if crashed and self.stats.browser_launches:
            self.stats.browser_restarts += 1
        elif not crashed:
            self.stats.browser_recycles += 1
        self._dead = True  # a disconnect from the closing browser must not re-flag the new one
        await self._launch()

    async def _context_for_page(self) -> _Context:
        await self._ensure_browser()
        assert self._browser is not None  # noqa: S101
        for ctx in self._contexts:
            if not ctx.retired and ctx.in_flight < self._s.pages_per_context:
                return ctx
        live = [c for c in self._contexts if not c.retired]
        if len(live) >= self._s.contexts:  # all busy (cannot happen with the slot semaphore)
            return min(live, key=lambda c: c.in_flight)
        context = await asyncio.wait_for(
            self._browser.new_context(
                java_script_enabled=True, accept_downloads=False, service_workers="block"
            ),
            self._s.operation_timeout_s,
        )
        if self.context_guard is not None:
            # page.route() handlers take precedence, so this only sees pages without one
            # (popups / new tabs): their requests get the SSRF screen and redirect handling
            await context.route("**/*", self.context_guard)
        ctx = _Context(context=context, generation=self._generation)
        self._contexts.append(ctx)
        self.stats.contexts_created += 1
        return ctx

    async def _dedicated_context(
        self, setup: Callable[[BrowserContext], Awaitable[None]]
    ) -> _Context:
        """A one-fetch context (strict navigation): hooks installed BEFORE any page exists,
        so popups and new tabs are covered from their first request; service workers blocked;
        closed with the page (``retired``)."""
        await self._ensure_browser()
        assert self._browser is not None  # noqa: S101
        context = await asyncio.wait_for(
            self._browser.new_context(
                java_script_enabled=True, accept_downloads=False, service_workers="block"
            ),
            self._s.operation_timeout_s,
        )
        try:
            await setup(context)
        except BaseException:
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await context.close()
            raise
        ctx = _Context(context=context, generation=self._generation, retired=True)
        self._contexts.append(ctx)
        self.stats.contexts_created += 1
        return ctx

    @contextlib.asynccontextmanager
    async def page(
        self, setup: Callable[[BrowserContext], Awaitable[None]] | None = None
    ) -> AsyncIterator[PageLease]:
        started = time.monotonic()
        try:
            await asyncio.wait_for(self._slots.acquire(), self._s.acquire_timeout_s)
        except TimeoutError as exc:
            raise FetcherUnavailableError("no browser page slot within acquire timeout") from exc
        ctx: _Context | None = None
        page: Page | None = None
        try:
            async with self._lock:
                ctx = (
                    await self._dedicated_context(setup)
                    if setup is not None
                    else await self._context_for_page()
                )
                page = await asyncio.wait_for(ctx.context.new_page(), self._s.operation_timeout_s)
                ctx.in_flight += 1
                ctx.served += 1
                self._in_flight += 1
                self._idle.clear()
                self._browser_pages += 1
                self.stats.pages_opened += 1
                if ctx.served >= self._s.recycle_pages:
                    ctx.retired = True
            yield PageLease(page, ctx.served, self._browser_pages, time.monotonic() - started)
        finally:
            if page is not None and ctx is not None:
                await self._release(ctx, page)
            self._slots.release()

    async def _release(self, ctx: _Context, page: Page) -> None:
        with contextlib.suppress(PlaywrightError, TimeoutError):
            await asyncio.wait_for(page.close(), self._s.operation_timeout_s)
        self.stats.pages_closed += 1
        ctx.in_flight -= 1
        self._in_flight -= 1
        if ctx.retired and ctx.in_flight == 0 and ctx in self._contexts:
            self._contexts.remove(ctx)
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(ctx.context.close(), self._s.operation_timeout_s)
            self.stats.contexts_closed += 1
        if self._in_flight == 0:
            self._idle.set()
        if self._browser_pages >= self._s.browser_recycle_pages:
            self._recycle_due = True
        if self.stats.pages_closed % _RSS_CHECK_EVERY == 0:
            rss = await asyncio.to_thread(process_tree_rss_mb)
            self.stats.last_rss_mb = rss
            self.stats.rss_samples.append((self.stats.pages_closed, round(rss, 1)))
            if rss > self._s.browser_rss_limit_mb:
                _log.info(
                    "browser_rss_recycle", rss_mb=round(rss), limit=self._s.browser_rss_limit_mb
                )
                self._recycle_due = True

    def mark_dead(self) -> None:
        self._dead = True

    async def close(self) -> None:
        async with self._lock:
            self._recycle_due = True
            await self._close_browser()
        if self._playwright is not None:
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(self._playwright.stop(), self._s.operation_timeout_s)
            self._playwright = None
        if self._egress is not None:
            await self._egress.stop()


def _ad_like(url: str, source: str, policy: NavigationPolicy) -> bool:
    kind = classify_link(url, source_url=source or url, internal=policy.allowed_domains).kind
    return kind in (LinkKind.ADVERTISEMENT, LinkKind.TRACKER, LinkKind.SHORTENER)


CLICK_HOOK_JS: Final = """
(() => {
  const seen = (window.__c2Opened = window.__c2Opened || []);
  const stub = () => ({ closed: false, close() {}, focus() {}, blur() {}, postMessage() {},
                        location: { href: '' }, document: {} });
  window.open = function (u) {
    try { if (u != null) seen.push(new URL(String(u), document.baseURI).href); } catch (e) {}
    return stub();
  };
})();
"""
"""Init script (``click_discovery`` only): ``window.open`` records its URL, opens nothing."""

CLICK_RUN_JS: Final = """
(max) => {
  const seen = (window.__c2Opened = window.__c2Opened || []);
  const stop = (e) => e.preventDefault();
  window.addEventListener('submit', stop, true);
  let clicked = 0, found = 0;
  const sel = '[onclick], [data-open], button[type=button], [role=button]';
  for (const el of document.querySelectorAll(sel)) {
    if (el.matches('a[href], input[type=submit], button[type=submit]')) continue;
    // navigates the page itself (the extractor reads the literal URL); do not fire it
    if (/location|\\.href\\s*=/i.test(el.getAttribute('onclick') || '')) continue;
    if (clicked >= max) break;
    const before = seen.length;
    clicked++;
    try { el.click(); } catch (e) {}
    const urls = seen.slice(before);
    if (urls.length) { el.setAttribute('data-c2-opened', urls.join(' ')); found += urls.length; }
  }
  window.removeEventListener('submit', stop, true);
  return [clicked, found];
}
"""
"""Clicks candidate controls; submits are cancelled; a control's captured URLs go on it as
``data-c2-opened`` (the extractor reads them as ``onclick`` links)."""


class _PageObserver:
    """Per-page request accounting and interception."""

    def __init__(
        self,
        settings: BrowserSettings,
        interceptor: RequestInterceptor,
        page_url: str = "",
        *,
        ssrf_allowed: Sequence[Network] = (),
        resolver: Resolver = default_resolver,
        tracker: NavigationTracker | None = None,
    ) -> None:
        self.tracker = tracker
        self._max_redirects = settings.max_redirects
        self.main_page: Page | None = None
        self.policy_blocked = 0
        self.hops: list[Hop] = []
        """Redirects observed in strict mode (the browser does not follow them itself)."""
        self.followups: set[asyncio.Task[None]] = set()
        self.last_response: Response | None = None
        self.main_blocked = False
        self.main_ok = False
        self.clicking = False
        """While click discovery runs every navigation request is aborted (nothing may leave)."""
        self.click_aborted = 0
        self._approved_follow: set[str] = set()
        self._deadline = time.monotonic() + settings.navigation_timeout_s
        self._ssrf_allowed = tuple(ssrf_allowed)
        self._resolver = resolver
        self._proxied = bool(settings.proxy)  # the proxy resolves names: literals only
        self.unsafe = 0
        self.unsafe_navigation = False
        self.redirect_error = False  # main-frame redirect loop / hop budget exhausted
        self.timed_out = False  # a main-frame fetch inside the route hit the deadline
        self._blocked_types = frozenset(settings.blocked_resource_types)
        self._interceptor = interceptor
        self.page_url = page_url
        self.requests = 0
        self.aborted = 0
        self.media = 0
        self.transferred = 0
        self.crashed = False
        self.decisions: Counter[str] = Counter()
        self.blocked: dict[tuple[str, str], None] = {}
        self.ruleset: str | None = None
        self._sizes: list[asyncio.Task[None]] = []

    async def destination_ok(self, url: str) -> bool:
        """SSRF check of one request URL (every redirect hop is a new route event).

        Chromium resolves the name again when it connects, so this is a check, not a
        pin (residual TOCTOU, docs/phases/p14-production-hardening/security.md).
        """
        if urlsplit(url).scheme in _LOCAL_SCHEMES:
            return True
        try:
            if self._proxied:
                check_url_literal(url, allowed=self._ssrf_allowed)
            else:
                await asyncio.to_thread(
                    check_url_resolved, url, self._resolver, allowed=self._ssrf_allowed
                )
        except UnsafeDestinationError as exc:
            self.unsafe += 1
            _log.warning(
                "browser_unsafe_request_blocked", host=urlsplit(url).hostname, error=str(exc)[:160]
            )
            return False
        except socket.gaierror:
            return True  # unresolvable: the browser reports it as an ordinary DNS error
        return True

    async def route_web_socket(self, ws: WebSocketRoute) -> None:
        # page.route() does not see WebSockets; without this a page script could open
        # ws://127.0.0.1:<port> and probe internal services.
        if await self.destination_ok(ws.url) and (
            self.tracker is None or self.tracker.screen(ws.url, self.page_url or None).allowed
        ):
            ws.connect_to_server()
        else:
            await ws.close(code=1008, reason="blocked")

    async def install(self, context: BrowserContext) -> None:
        """Context-level hooks (strict navigation): cover every page of the context, popups
        and new tabs included, from their very first request."""
        await context.route("**/*", self.route)
        await context.route_web_socket("**/*", self.route_web_socket)
        context.on("response", self.on_response)

    def _policy_allows(self, request: Request) -> bool:
        """Strict navigation gate, evaluated BEFORE the request leaves the browser.

        Main-frame navigations (the page, its redirects, JS/meta-refresh navigations and every
        popup/new-tab) are charged against the link's budget; everything else (scripts, XHR,
        images, sub-frames) is screened read-only: in-scope hosts and, during a candidate
        traversal, the destination's own host.
        """
        tracker = self.tracker
        assert tracker is not None  # noqa: S101
        url = request.url
        if urlsplit(url).scheme in _LOCAL_SCHEMES:
            return True
        try:
            frame = request.frame
            page = frame.page
            main_frame = request.is_navigation_request() and frame.parent_frame is None
        except PlaywrightError:
            # A popup's FIRST request is issued before its frame exists: still a navigation
            # of a new page's main frame, so it is gated like one (and never a sub-resource).
            main_frame, page = request.is_navigation_request(), None
        source = self.page_url or None
        if main_frame and url in self._approved_follow:  # redirect target already charged
            self._approved_follow.discard(url)
            return True
        if not main_frame:
            return tracker.screen(url, source).allowed
        popup = self.main_page is not None and (page is None or page is not self.main_page)
        if popup and _ad_like(url, source or "", tracker.policy):
            # an advertisement/tracker/shortener popup never qualifies, even in a traversal
            tracker.block_popup(url, source)
            return False
        return tracker.check(url, source).allowed

    def _frame_page(self, request: Request) -> Page | None:
        """The page of the request's frame; None when it does not exist yet (popup's first
        request)."""
        try:
            return request.frame.page
        except PlaywrightError:
            return None

    def _is_main_frame_nav(self, request: Request) -> bool:
        if not request.is_navigation_request():
            return False
        try:
            return request.frame.parent_frame is None
        except PlaywrightError:
            return True  # frame not created yet: the first request of a new page

    def _is_popup(self, request: Request) -> bool:
        page = self._frame_page(request)
        return self.main_page is not None and (page is None or page is not self.main_page)

    def _note_main_block(self, request: Request) -> None:
        if self._is_main_frame_nav(request) and not self._is_popup(request):
            self.main_blocked = True

    @staticmethod
    def _next_hop(status: int, method: str) -> dict[str, Any]:
        """``route.fetch`` overrides for the next hop (RFC 9110 15.4): 303, and 301/302 after a
        POST, become a body-less GET; 307/308 keep the method and body."""
        if status == 303 and method not in ("GET", "HEAD"):
            return {"method": "GET", "post_data": b""}
        if status in (301, 302) and method == "POST":
            return {"method": "GET", "post_data": b""}
        return {}

    async def _forward(self, route: Route, request: Request) -> None:
        """Send an approved request WITHOUT letting Chromium follow redirects on its own.

        Chromium follows redirects after ``route.continue_()`` (and after a fulfilled 3xx)
        without consulting the route again, which would let a browser redirect reach any
        host. So the redirect response is fetched with ``max_redirects=0`` and handled here
        (strict and non-strict alike): a sub-resource's chain is followed hop by hop with
        every hop screened; a main-frame navigation is aborted and re-issued as a fresh,
        policy-checked ``goto`` of the target (``_follow``). A rejected hop is never requested.
        """
        url = request.url
        method = request.method
        main = self._is_main_frame_nav(request)
        try:
            response = await route.fetch(max_redirects=0, timeout=self._fetch_timeout_ms())
            followed = 0
            while True:
                location = response.headers.get("location")
                if response.status not in _REDIRECT_STATUSES or not location:
                    break
                if not transition_allowed(followed, self._max_redirects):
                    self.redirect_error = self.redirect_error or main
                    await route.abort("failed")  # too many redirect transitions
                    return
                target = urljoin(url, location.strip())
                # a main-frame navigation is re-issued as a GET; a 307/308 of a non-GET one
                # must keep its method and body, so it is followed in place instead
                if main and not (response.status in (307, 308) and method not in ("GET", "HEAD")):
                    await self._redirect_main(route, request, response.status, target)
                    return
                if not await self._hop_allowed(target, url, main, request):
                    await route.abort("blockedbyclient")
                    return
                overrides = self._next_hop(response.status, method)
                method = overrides.get("method", method)
                response = await route.fetch(url=target, max_redirects=0, **overrides)
                url = target
                followed += 1
            if main and not self._is_popup(request):
                self.main_ok = True
            await route.fulfill(response=response)
        except PlaywrightError as exc:
            if main and isinstance(exc, PlaywrightTimeoutError):
                self.timed_out = True
            with contextlib.suppress(PlaywrightError):
                await route.abort("failed")

    async def _hop_allowed(self, target: str, source: str, main: bool, request: Request) -> bool:
        """Screen one in-place redirect hop; records why a rejected one was refused."""
        if not await self.destination_ok(target):
            self.unsafe_navigation = self.unsafe_navigation or main
            ok = False
        else:
            ok = self.tracker is None or self.tracker.screen(target, source).allowed
        if not ok:
            self.aborted += 1
            if self.tracker is not None:
                self.policy_blocked += 1
            if main:
                self._note_main_block(request)
        return ok

    async def _redirect_main(
        self, route: Route, request: Request, status: int, target: str
    ) -> None:
        tracker = self.tracker
        self.hops.append(Hop(status, target))
        if tracker is not None:
            tracker.fetched(request.url, status)
        loop = any(h.location == target for h in self.hops[:-1])
        too_long = not transition_allowed(len(self.hops) - 1, self._max_redirects)
        popup = self._is_popup(request)
        safe = not loop and not too_long and await self.destination_ok(target)
        if not loop and not too_long and not safe and not popup:
            self.unsafe_navigation = True
        if (loop or too_long) and not popup:
            self.redirect_error = True
        allowed = safe
        if tracker is None:
            pass
        elif allowed and popup and _ad_like(target, request.url, tracker.policy):
            tracker.block_popup(target, request.url)
            allowed = False
        elif allowed:
            allowed = tracker.check(target, request.url).allowed
        elif too_long and not loop:
            # a policy refusal keeps its own reason (recorded, nothing charged); otherwise the
            # hop ceiling is the stop reason and the external budget is not charged
            if not tracker.policy.decide(target, tracker.prov, source_url=request.url).allowed:
                tracker.check(target, request.url)
            else:
                tracker.stop = tracker.stop or "redirect_limit_exceeded"
        elif loop:
            tracker.stop = tracker.stop or "redirect_loop"
        if not allowed:
            self.aborted += 1
            if tracker is not None:
                self.policy_blocked += 1
            self._note_main_block(request)
            await route.abort("blockedbyclient")
            return
        page = self._frame_page(request)
        if page is None:  # a popup's first request: its redirect cannot be re-issued; stop here
            await route.abort("aborted")
            return
        self._approved_follow.add(target)
        task = asyncio.ensure_future(self._follow(page, target))
        self.followups.add(task)
        task.add_done_callback(self.followups.discard)
        await route.abort("aborted")

    async def _follow(self, page: Page, target: str) -> None:
        remaining = max(0.5, self._deadline - time.monotonic())
        with contextlib.suppress(PlaywrightError, TimeoutError):
            response = await page.goto(
                target, wait_until="domcontentloaded", timeout=remaining * 1000
            )
            if response is not None and (self.main_page is None or page is self.main_page):
                self.last_response = response

    async def drain_followups(self) -> None:
        """Wait for redirect re-navigations (bounded by the navigation deadline)."""
        while self.followups:
            pending = list(self.followups)
            remaining = max(0.5, self._deadline - time.monotonic())
            _, not_done = await asyncio.wait(pending, timeout=remaining)
            if not_done:
                for task in not_done:
                    task.cancel()
                break

    def _fetch_timeout_ms(self) -> float:
        return max(1.0, self._deadline - time.monotonic()) * 1000

    def on_response(self, response: Response) -> None:
        tracker = self.tracker
        if tracker is None:
            return
        with contextlib.suppress(PlaywrightError):
            request = response.request
            if request.is_navigation_request() and request.frame.parent_frame is None:
                tracker.fetched(request.url, response.status)

    async def route(self, route: Route) -> None:
        request = route.request
        self.requests += 1
        if self.clicking and request.is_navigation_request():
            self.click_aborted += 1
            await route.abort("blockedbyclient")
            return
        if not await self.destination_ok(request.url):
            self.aborted += 1
            if request.is_navigation_request():
                self.unsafe_navigation = True
                self._note_main_block(request)
            await route.abort("blockedbyclient")
            return
        if self.tracker is not None and not self._policy_allows(request):
            self.aborted += 1
            self.policy_blocked += 1
            self._note_main_block(request)
            await route.abort("blockedbyclient")
            return
        kind = request.resource_type
        if kind == "media":
            self.media += 1
        navigation = request.is_navigation_request()
        if kind in self._blocked_types and not navigation:
            self.aborted += 1
            await route.abort()
            return
        main_frame = False
        frame_url = ""
        with contextlib.suppress(PlaywrightError):
            frame = request.frame
            main_frame = navigation and frame.parent_frame is None
            frame_url = frame.url if not navigation else ""
        if main_frame:
            self.page_url = request.url
        decision = self._interceptor.decide(
            InterceptedRequest(
                url=request.url,
                resource_type=kind,
                is_navigation=navigation,
                frame_url=frame_url,
                method=request.method,
                page_url=self.page_url,
                is_main_frame=main_frame,
            )
        )
        self._count(request.url, decision)
        if decision.action is InterceptAction.BLOCK:
            self.aborted += 1
            await route.abort()
            return
        await self._forward(route, request)

    def _count(self, url: str, decision: InterceptDecision) -> None:
        if decision.classification is None:
            return
        self.decisions[f"{decision.classification}:{decision.action.value}"] += 1
        self.ruleset = decision.ruleset
        if (
            decision.action is InterceptAction.BLOCK
            and decision.rule_id
            and len(self.blocked) < MAX_BLOCKED_DETAIL
        ):
            host = urlsplit(url).hostname or ""
            self.blocked[(host, decision.rule_id)] = None

    def on_finished(self, request: Request) -> None:
        self._sizes.append(asyncio.ensure_future(self._size(request)))

    async def _size(self, request: Request) -> None:
        with contextlib.suppress(PlaywrightError):
            sizes = await request.sizes()
            self.transferred += sizes["responseBodySize"] + sizes["responseHeadersSize"]

    async def settle(self, timeout: float) -> None:
        if self._sizes:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(*self._sizes), timeout)
            for task in self._sizes:
                task.cancel()


async def _redirects(response: Response) -> tuple[Hop, ...]:
    chain: list[Hop] = []
    request = response.request
    previous = request.redirected_from
    while previous is not None:
        prior = await previous.response()
        if prior is not None:
            chain.append(Hop(prior.status, request.url))
        request = previous
        previous = request.redirected_from
    return tuple(reversed(chain))


class BrowserFetcher:
    """Renders a page in the pool; media URLs are probed over HTTP, never loaded (D2)."""

    def __init__(
        self,
        settings: BrowserSettings,
        http_settings: HttpFetchSettings,
        *,
        interceptor: RequestInterceptor | None = None,
        resolver: Resolver = default_resolver,
        policy: NavigationPolicy | None = None,
        egress_resolver: Resolver = default_resolver,
    ) -> None:
        self._policy = policy
        self._resolver = resolver
        self._ssrf_allowed = parse_networks(http_settings.ssrf_allowed_networks)
        self._s = settings
        self._http_settings = http_settings
        self._interceptor = interceptor or AllowAll()
        # The egress proxy resolves with its OWN resolver (the system one by default): the app-side
        # ``resolver`` above only feeds the route-time check, so the two cannot be the same lookup.
        self.egress = (
            EgressProxy(allowed=self._ssrf_allowed, resolver=egress_resolver)
            if settings.egress_guard_enabled
            else None
        )
        self.pool = BrowserPool(settings, self.egress)
        self.pool.context_guard = self._guard_route
        self._prober = HttpFetcher(http_settings, max_connections=4, resolver=resolver)

    @property
    def capability(self) -> FetchCapability:
        return FetchCapability.BROWSER

    @property
    def total_timeout_s(self) -> float:
        return (
            self._s.acquire_timeout_s + self._s.navigation_timeout_s + self._s.operation_timeout_s
        )

    async def _guard_route(self, route: Route) -> None:
        """SSRF screen for requests no page-level route covers (popups, new tabs)."""
        observer = _PageObserver(
            self._s,
            self._interceptor,
            route.request.url,
            ssrf_allowed=self._ssrf_allowed,
            resolver=self._resolver,
            tracker=None,
        )
        await observer.route(route)

    async def start(self) -> None:
        await self.pool.start()
        await self._prober.start()

    def health(self) -> FetcherHealth:
        return self.pool.health()

    async def close(self) -> None:
        await self.pool.close()
        await self._prober.close()

    async def fetch(self, request: FetchRequest) -> FetchResult:
        if request.expect is Expectation.MEDIA_PROBE or signals.has_media_extension(request.url):
            return await self._prober.fetch(request)
        started = time.monotonic()
        tracker = (
            NavigationTracker(
                self._policy,
                request.provenance or Provenance.for_seed(request.url),
                surface="browser",
            )
            if self._policy is not None
            else None
        )
        observer = _PageObserver(
            self._s,
            self._interceptor,
            request.url,
            ssrf_allowed=self._ssrf_allowed,
            resolver=self._resolver,
            tracker=tracker,
        )
        lease: PageLease | None = None
        try:
            async with self.pool.page(setup=observer.install if tracker else None) as lease:
                observer.main_page = lease.page
                result = await self._render(request, lease, observer, started)
                await observer.settle(1.0)
        except FetcherUnavailableError:
            raise
        except (PlaywrightError, TimeoutError) as exc:
            result = self._failure(request, exc, observer)
        if tracker is not None:
            result = self._policed(result, tracker)
        render = RenderMetrics(
            requests=observer.requests,
            requests_aborted=observer.aborted,
            media_requests=observer.media,
            transferred_bytes=observer.transferred,
            context_pages=lease.context_pages if lease else 0,
            browser_pages=lease.browser_pages if lease else 0,
            browser_restarts=self.pool.stats.browser_restarts,
            interceptions=tuple(sorted(observer.decisions.items())),
            blocked=tuple(observer.blocked),
            ruleset=observer.ruleset,
        )
        timings = Timings(
            total_s=round(time.monotonic() - started, 4),
            acquire_s=round(lease.acquire_s, 4) if lease else None,
            navigation_s=result.timings.navigation_s,
            dom_ready_s=result.timings.dom_ready_s,
        )
        return replace(result, render=render, timings=timings, bytes_read=observer.transferred)

    @staticmethod
    def _policed(result: FetchResult, tracker: NavigationTracker) -> FetchResult:
        """Attach the navigation record; a refused/exhausted main navigation is its own outcome."""
        blocked = tracker.blocked
        if blocked is not None and result.outcome is not Outcome.OK and result.status is None:
            exhausted = blocked[0].verdict is Verdict.BLOCK_BUDGET_EXHAUSTED
            result = replace(
                result,
                outcome=Outcome.REDIRECT_BUDGET_EXHAUSTED if exhausted else Outcome.POLICY_BLOCKED,
                final_url=tracker.last_fetched,
                error=ErrorInfo(kind="NavigationPolicy", message=blocked[0].reason),
            )
        return replace(result, navigation=tracker.finish(result.outcome))

    def _failure(
        self, request: FetchRequest, exc: BaseException, observer: _PageObserver
    ) -> FetchResult:
        text = str(exc).lower()
        if observer.unsafe_navigation:
            outcome = Outcome.UNSAFE_DESTINATION
        elif observer.crashed or any(marker in text for marker in _CRASH_MARKERS):
            if "browser has been closed" in text:
                self.pool.mark_dead()
            outcome = Outcome.FETCHER_CRASH
        elif isinstance(exc, PlaywrightTimeoutError | TimeoutError) or observer.timed_out:
            outcome = Outcome.TIMEOUT
        elif observer.redirect_error:
            outcome = Outcome.REDIRECT_ERROR
        else:
            outcome = classify_exception(exc)
        return FetchResult(
            outcome=outcome,
            capability=FetchCapability.BROWSER,
            requested_url=request.url,
            error=error_info(exc),
        )

    async def _click_discovery(self, page: Page, observer: _PageObserver) -> None:
        """Best effort and bounded: a failure here never fails the fetch."""
        observer.clicking = True
        try:
            with contextlib.suppress(PlaywrightError, TimeoutError):
                await asyncio.wait_for(
                    page.evaluate(CLICK_RUN_JS, self._s.click_discovery_max),
                    self._s.click_discovery_budget_s,
                )
            await asyncio.sleep(0)  # let aborted navigations settle before clearing the flag
        finally:
            observer.clicking = False

    async def _render(
        self, request: FetchRequest, lease: PageLease, observer: _PageObserver, started: float
    ) -> FetchResult:
        page = lease.page
        page.on("crash", lambda _p: setattr(observer, "crashed", True))
        page.on("requestfinished", observer.on_finished)
        page.on("popup", lambda popup: asyncio.ensure_future(popup.close()))
        if self._s.click_discovery:
            await page.add_init_script(CLICK_HOOK_JS)
        if observer.tracker is None:  # strict mode installed these on the context already
            await page.route("**/*", observer.route)
            await page.route_web_socket("**/*", observer.route_web_socket)
        deadline = time.monotonic() + self._s.navigation_timeout_s
        nav_started = time.monotonic()
        try:
            response = await page.goto(
                request.url,
                wait_until="domcontentloaded",
                timeout=self._s.navigation_timeout_s * 1000,
            )
        except PlaywrightError:
            if not (observer.followups or observer.main_ok):
                raise
            response = None  # the redirect was aborted and re-issued by us
        await observer.drain_followups()
        response = observer.last_response or response
        if observer.main_blocked and not observer.main_ok:
            raise PlaywrightError("net::ERR_BLOCKED_BY_CLIENT (navigation policy)")
        dom_ready = time.monotonic() - nav_started
        settle = min(self._s.settle_s, max(0.0, deadline - time.monotonic()))
        if settle > 0:
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=settle * 1000)
        if self._s.click_discovery:
            await self._click_discovery(page, observer)
        navigation = time.monotonic() - nav_started
        content = await asyncio.wait_for(page.content(), self._s.operation_timeout_s)
        body = content.encode("utf-8", errors="replace")
        final_url = page.url
        status = response.status if response is not None else 200
        headers: dict[str, str] = {}
        redirects: tuple[Hop, ...] = ()
        if response is not None:
            raw = await asyncio.wait_for(response.all_headers(), self._s.operation_timeout_s)
            headers = {k: v[:500] for k, v in raw.items() if k not in ("set-cookie",)}
            redirects = tuple(observer.hops) or await _redirects(response)
        timings = Timings(navigation_s=round(navigation, 4), dom_ready_s=round(dom_ready, 4))
        if len(body) > self._s.max_body_bytes:
            return FetchResult(
                outcome=Outcome.TOO_LARGE,
                capability=FetchCapability.BROWSER,
                requested_url=request.url,
                final_url=final_url,
                redirects=redirects,
                status=status,
                headers=headers,
                timings=timings,
            )
        outcome, found = signals.inspect_page(
            status, final_url, body[: self._http_settings.sniff_bytes]
        )
        if outcome is Outcome.NEEDS_JS:  # it was rendered: a script-built page is content here
            outcome = Outcome.OK
        etag, modified = headers.get("etag"), headers.get("last-modified")
        return FetchResult(
            outcome=outcome,
            capability=FetchCapability.BROWSER,
            requested_url=request.url,
            final_url=final_url,
            redirects=redirects,
            status=status,
            headers=headers,
            content_type=headers.get("content-type"),
            body=body,
            body_kind=BodyKind.HTML,
            validators=(
                HttpValidators(etag=etag[:500] if etag else None, last_modified=modified)
                if etag or modified
                else None
            ),
            timings=timings,
            signals=found,
        )
