"""Click discovery: find media destinations hidden behind JavaScript controls.

Three modes (``BrowserSettings.click_discovery``): ``off`` (never touches the page), ``auto``
(default: only controls whose text or attributes say download / wait / reveal / redirect) and
``on`` (also controls of uncertain purpose). The classifier is pure and unit-tested; the engine
drives one page with hard limits: clicks per page, total time, wait per interaction.

What a click may do, and what it may not:

* ``window.open`` is stubbed (its URL is recorded, nothing opens); form submits are cancelled in
  the page; non-GET sub-requests and every main-frame navigation request are aborted by the
  observer while a click runs, so nothing is posted, followed or downloaded. The aborted
  navigation's URL (immediate or delayed: ``setTimeout``, meta refresh, countdown) is the discovery.
* Controls that look like payment, login, account, deletion or consent actions, POST forms and
  submit buttons are never clicked; each skip is recorded with its reason.
* Every destination is screened with the browser's SSRF check before it is exposed; exposed URLs
  reach the extractor (``data-c2-opened``) and then the normal URL admission, which applies the
  allowlist/strict rules, the redirect-hop ceiling and the per-domain policy when it is fetched.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import urljoin

from crawler2.core.configuration.settings import BrowserSettings, ClickMode
from crawler2.crawlers.model import ClickRecord

KIND_PRIORITY: Final = {"download": 0, "wait": 1, "reveal": 2, "redirect": 3, "unknown": 4}

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_SEPARATORS = re.compile(r"[_./(),'\":=;{}\[\]<>?&#]+")
_UNSAFE = re.compile(
    r"\b(pay|payment|checkout|buy|purchase|order|subscribe|subscription|premium|upgrade|donate|"
    r"card|billing|log[\s-]?in|sign[\s-]?in|sign[\s-]?up|register|create account|password|"
    r"account|profile|settings|delete|remove|unsubscribe|deactivate|cancel|logout|log[\s-]?out|"
    r"report|flag|comment|reply|post|submit|send|vote|like|follow|share|accept|agree|consent|"
    r"cookie|captcha|verify)\b",
    re.I,
)
_DOWNLOAD = re.compile(
    r"\b(download|mirror|server\s*\d*|direct|stream|watch|play|get\s+(?:the\s+)?(?:link|file)|"
    r"720p|1080p|480p|mp4|mkv|hd)\b",
    re.I,
)
_WAIT = re.compile(
    r"\b(wait|please\s+wait|seconds?|countdown|generating|preparing|loading)\b", re.I
)
_REVEAL = re.compile(
    r"\b(show|reveal|unlock|view|get\s+link|click\s+here|link|more|expand|open)\b", re.I
)
_REDIRECT = re.compile(r"\b(continue|proceed|go\s+to|next|skip|visit)\b", re.I)

ENUMERATE_JS: Final = """
(scanMax) => {
  const sel = ['button', 'input[type=button]', 'input[type=submit]', '[onclick]', '[data-open]',
               '[data-href]', '[data-url]', '[data-link]', '[role=button]', 'a[href="#"]',
               'a[href^="javascript:"]', 'a:not([href])'].join(',');
  const out = [];
  const nodes = document.querySelectorAll(sel);
  for (let i = 0; i < nodes.length && out.length < scanMax; i++) {
    const el = nodes[i];
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    const form = el.closest('form');
    el.setAttribute('data-c2-idx', String(out.length));
    out.push({
      idx: out.length,
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      cls: (typeof el.className === 'string' ? el.className : '').slice(0, 80),
      type: (el.getAttribute('type') || '').toLowerCase(),
      role: el.getAttribute('role') || '',
      text: ((el.innerText || el.value || el.getAttribute('aria-label') || el.title || '')
             .replace(/\\s+/g, ' ').trim()).slice(0, 80),
      onclick: (el.getAttribute('onclick') || '').slice(0, 200),
      attrs: Array.from(el.attributes).filter(a => /^(data-|href$|name$)/.test(a.name))
                 .map(a => a.name + '=' + a.value.slice(0, 80)).join(' ').slice(0, 300),
      visible: r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none',
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      form: form ? (form.getAttribute('method') || 'get').toLowerCase() : '',
      formAction: form ? (form.getAttribute('action') || '').slice(0, 120) : '',
      formPassword: form ? !!form.querySelector('input[type=password]') : false,
    });
  }
  return out;
}
"""

CLICK_JS: Final = """
async (idx) => {
  const el = document.querySelector('[data-c2-idx="' + idx + '"]');
  if (!el) return null;
  const seen = (window.__c2Opened = window.__c2Opened || []);
  const before = seen.length;
  const links = new Set(Array.from(document.querySelectorAll('a[href]')).map(a => a.href));
  const stop = (e) => e.preventDefault();
  window.addEventListener('submit', stop, true);
  try { el.click(); } catch (e) {}
  window.removeEventListener('submit', stop, true);
  return { opened: seen.slice(before), before, links: Array.from(links) };
}
"""

LINKS_JS: Final = """
(before) => ({
  links: Array.from(document.querySelectorAll('a[href]')).map(a => a.href),
  opened: (window.__c2Opened || []).slice(before),
})
"""

HOOK_JS: Final = """
() => {
  if (window.__c2OrigOpen !== undefined) return;
  window.__c2OrigOpen = window.open;
  const seen = (window.__c2Opened = window.__c2Opened || []);
  const stub = () => ({ closed: false, close() {}, focus() {}, blur() {}, postMessage() {},
                        location: { href: '' }, document: {} });
  window.open = function (u) {
    try { if (u != null) seen.push(new URL(String(u), document.baseURI).href); } catch (e) {}
    return stub();
  };
}
"""
"""Installed only while clicks run: ``window.open`` records its URL and opens nothing."""

UNHOOK_JS: Final = """
() => {
  if (window.__c2OrigOpen !== undefined) { window.open = window.__c2OrigOpen; }
  delete window.__c2OrigOpen;
}
"""

MARK_JS: Final = """
([idx, urls]) => {
  const el = document.querySelector('[data-c2-idx="' + idx + '"]');
  if (el && urls.length) el.setAttribute('data-c2-opened', urls.join(' '));
}
"""


@dataclass(frozen=True, slots=True)
class Control:
    idx: int
    tag: str
    id: str = ""
    cls: str = ""
    type: str = ""
    role: str = ""
    text: str = ""
    onclick: str = ""
    attrs: str = ""
    visible: bool = True
    disabled: bool = False
    form: str = ""
    formAction: str = ""  # noqa: N815 -- mirrors the DOM enumeration keys
    formPassword: bool = False  # noqa: N815

    @property
    def selector(self) -> str:
        sel = self.tag + (f"#{self.id}" if self.id else "")
        if self.cls:
            sel += "." + ".".join(self.cls.split()[:2])
        return f"{sel}[{self.idx}]"

    @property
    def evidence(self) -> str:
        """Words of text, ids, classes, data attributes and handler code (camelCase split)."""
        raw = " ".join((self.text, self.id, self.cls, self.attrs, self.onclick, self.formAction))
        return _SEPARATORS.sub(" ", _CAMEL.sub(r"\1 \2", raw))


@dataclass(frozen=True, slots=True)
class Candidate:
    control: Control
    kind: str
    eligible: bool
    skip_reason: str | None = None


def classify(control: Control, mode: ClickMode) -> Candidate:
    """Purpose and eligibility of one control. Pure; the only place that decides what is clicked."""
    c = control

    def skip(kind: str, reason: str) -> Candidate:
        return Candidate(c, kind, False, reason)

    if mode is ClickMode.OFF:
        return skip("unknown", "mode_off")
    if not c.visible:
        return skip("unknown", "hidden")
    if c.disabled:
        return skip("unknown", "disabled")
    if c.type == "submit" or (c.tag == "button" and c.form and c.type in ("", "submit")):
        return skip("unsafe", "submit_control")
    if c.form == "post":
        return skip("unsafe", "post_form")
    if c.formPassword:
        return skip("unsafe", "credential_form")
    unsafe = _UNSAFE.search(c.evidence)
    if unsafe:
        return skip("unsafe", f"unsafe_purpose:{unsafe.group(1).lower()}")
    text = c.evidence
    if _DOWNLOAD.search(text):
        kind = "download"
    elif _WAIT.search(text):
        kind = "wait"
    elif _REVEAL.search(text):
        kind = "reveal"
    elif _REDIRECT.search(text):
        kind = "redirect"
    else:
        kind = "unknown"
    if kind == "unknown" and mode is ClickMode.AUTO:
        return skip(kind, "uncertain_purpose")
    return Candidate(c, kind, True)


def plan(controls: list[Control], mode: ClickMode, cap: int) -> list[Candidate]:
    """Classify everything, then order clickable candidates by purpose and enforce the cap."""
    cands = [classify(c, mode) for c in controls]
    clickable = sorted(
        (c for c in cands if c.eligible), key=lambda c: (KIND_PRIORITY[c.kind], c.control.idx)
    )
    chosen = {c.control.idx for c in clickable[:cap]}
    out: list[Candidate] = []
    for c in cands:
        if c.eligible and c.control.idx not in chosen:
            out.append(Candidate(c.control, c.kind, False, "click_cap_reached"))
        else:
            out.append(c)
    return sorted(out, key=lambda c: (not c.eligible, KIND_PRIORITY.get(c.kind, 9), c.control.idx))


@dataclass(slots=True)
class ClickProbe:
    """What the observer saw while one click ran (filled by the page observer)."""

    navigations: list[str] = field(default_factory=list)
    popups: list[str] = field(default_factory=list)
    blocked_posts: int = 0


Screen = Callable[[str], Awaitable[bool]]


def _abs(base: str, url: str) -> str | None:
    try:
        out = urljoin(base, url.strip())
    except ValueError:
        return None
    return out if out.startswith(("http://", "https://")) else None


async def discover(
    page: Any,
    *,
    settings: BrowserSettings,
    source_page: str,
    screen: Screen,
    begin: Callable[[], ClickProbe],
    end: Callable[[], None],
    wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[ClickRecord]:
    """Enumerate, classify and click within the limits; never raises (best effort)."""
    mode = settings.click_discovery
    if mode is ClickMode.OFF:
        return []
    started = time.monotonic()
    budget = settings.click_discovery_budget_s

    def left() -> float:
        return budget - (time.monotonic() - started)

    cap = settings.click_discovery_max_on if mode is ClickMode.ON else settings.click_discovery_max
    try:
        raw = await asyncio.wait_for(
            page.evaluate(ENUMERATE_JS, settings.click_scan_max), max(0.2, left())
        )
    except Exception:  # noqa: BLE001 -- bounded best effort: a failure here never fails the fetch
        return []
    controls = [
        Control(**{k: v for k, v in r.items() if k in Control.__dataclass_fields__}) for r in raw
    ]
    records: list[ClickRecord] = []
    planned = plan(controls, mode, cap)
    hooked = False
    try:
        for cand in planned:
            c = cand.control
            if not cand.eligible:
                records.append(
                    ClickRecord(source_page, c.selector, c.text, cand.kind, False, cand.skip_reason)
                )
                continue
            if left() <= 0.2:
                records.append(
                    ClickRecord(source_page, c.selector, c.text, cand.kind, False, "time_budget")
                )
                continue
            if not hooked:
                try:  # without the stub a click could open a real window: then do not click
                    await asyncio.wait_for(page.evaluate(HOOK_JS), 2.0)
                    hooked = True
                except Exception:  # noqa: BLE001
                    records.append(
                        ClickRecord(
                            source_page, c.selector, c.text, cand.kind, False, "hook_unavailable"
                        )
                    )
                    continue
            records.append(
                await _click(page, cand, settings, source_page, screen, begin, end, wait, left)
            )
    finally:
        if hooked:  # the page's own window.open is restored: popups it opens later stay policed
            with contextlib.suppress(Exception):
                await asyncio.wait_for(page.evaluate(UNHOOK_JS), 2.0)
    return records


async def _click(
    page: Any,
    cand: Candidate,
    settings: BrowserSettings,
    source_page: str,
    screen: Screen,
    begin: Callable[[], ClickProbe],
    end: Callable[[], None],
    wait: Callable[[float], Awaitable[None]],
    left: Callable[[], float],
) -> ClickRecord:
    c = cand.control
    t0 = time.monotonic()
    probe = begin()
    opened: list[str] = []
    new_links: set[str] = set()
    outcome = "no_effect"
    delayed = False
    try:
        try:
            first = await asyncio.wait_for(page.evaluate(CLICK_JS, c.idx), max(0.2, left()))
        except TimeoutError:
            return ClickRecord(
                source_page, c.selector, c.text, cand.kind, True, None, "timeout",
                elapsed_s=round(time.monotonic() - t0, 3),
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001
            return ClickRecord(
                source_page, c.selector, c.text, cand.kind, True, type(exc).__name__[:40], "error",
                elapsed_s=round(time.monotonic() - t0, 3),
            )  # fmt: skip
        if first is None:
            return ClickRecord(
                source_page, c.selector, c.text, cand.kind, True, "element_gone", "error",
                elapsed_s=round(time.monotonic() - t0, 3),
            )  # fmt: skip
        before_links = set(first["links"])
        opened = list(first["opened"])
        # bounded wait for countdowns / setTimeout redirects / meta refresh; leave early once
        # something was found and the page has been quiet for a moment
        window = min(settings.click_wait_s, max(0.0, left()))
        step, waited, quiet_since, seen_count = 0.1, 0.0, 0.0, -1
        initial_burst = 0.3
        while waited < window:
            await wait(step)
            waited += step
            with contextlib.suppress(Exception):
                state = await asyncio.wait_for(page.evaluate(LINKS_JS, first["before"]), 1.0)
                opened = list(state["opened"])
                new_links = set(state["links"]) - before_links
            count = len(probe.navigations) + len(probe.popups) + len(opened) + len(new_links)
            if count and count != seen_count:
                seen_count, quiet_since = count, waited
                if waited > initial_burst and not delayed:
                    delayed = True
            elif count and waited - quiet_since >= 0.4:
                break
    finally:
        end()
    raw = [*opened, *probe.navigations, *probe.popups]
    accepted: list[str] = []
    rejected: list[str] = []
    for url in raw:
        absolute = _abs(source_page, url)
        if absolute is None or absolute == source_page or absolute in accepted:
            continue
        (accepted if await screen(absolute) else rejected).append(absolute)
    if accepted:
        outcome = "destination_found"
        with contextlib.suppress(Exception):
            await page.evaluate(MARK_JS, [c.idx, accepted])
    elif new_links:
        outcome = "destination_found"
    return ClickRecord(
        source_page, c.selector, c.text, cand.kind, True, None, outcome,
        destinations=tuple(accepted), rejected=tuple(rejected),
        navigations=len(probe.navigations), popups=len(probe.popups), new_links=len(new_links),
        delayed=delayed and bool(accepted or new_links),
        elapsed_s=round(time.monotonic() - t0, 3),
    )  # fmt: skip
