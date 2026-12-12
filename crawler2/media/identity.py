"""Stable media identity for links that carry short-lived values.

A CDN link such as ``download.php?dl=<base64>&hash=..&exp=..`` is minted per page visit and
expires minutes later. Keyed by the whole URL the same file becomes a new media id on every
visit, and the id can never be probed or encoded after the link has died. The registry therefore
keys media by a *stable locator*: the same URL without the volatile values. The real, current link
is kept next to it (``Media.fetch``) for downloading.

Only values that cannot name a different file are dropped (``media.locator_ignore_params``), and
nothing is dropped unless it is listed: with an empty list the stable locator is the URL itself,
which is exactly the identity used before this module existed (so stored ids stay valid).
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Collection
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

DEFAULT_IGNORE_PARAMS: tuple[str, ...] = ("exp", "expires", "hash", "sig", "signature", "token")
"""Parameters that authorise or time-limit a link; none of them chooses the file."""

_PAYLOAD_PARAM = "dl"
"""Base64 payload parameter of the download-script links seen on moviesda*."""


def _decode_payload(value: str) -> dict[str, str] | None:
    """The query-style payload of a base64 ``dl`` value, or None when it is not one."""
    padded = value + "=" * (-len(value) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeError, ValueError):
        return None
    if "=" not in raw:
        return None
    pairs = parse_qsl(raw, keep_blank_values=True)
    return dict(pairs) if pairs else None


def payload_path(url: str) -> str | None:
    """The file path carried inside a ``dl`` payload, when the link has one."""
    for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if key == _PAYLOAD_PARAM:
            payload = _decode_payload(value)
            return payload.get("path") if payload else None
    return None


def stable_locator(url: str, ignore_params: Collection[str]) -> str:
    """``url`` without the volatile values. Identity of ``url`` when nothing applies."""
    if not ignore_params:
        return url
    ignored = {p.lower() for p in ignore_params}
    parts = urlsplit(url)
    original = parse_qsl(parts.query, keep_blank_values=True)
    kept: list[tuple[str, str]] = []
    for key, value in original:
        if key.lower() in ignored:
            continue
        if key == _PAYLOAD_PARAM:
            payload = _decode_payload(value)
            if payload is not None:
                path = payload.get("path")
                if path is None:
                    kept.append((key, value))  # no stable part to key on: keep it whole
                else:
                    kept.append(("path", path))  # the file; the rest of the payload is per-visit
                continue
        kept.append((key, value))
    if kept == original:
        return url
    query = urlencode(kept, quote_via=quote)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
