"""Redirect-hop counting, one definition for every fetcher.

The initial request is hop 0 and is not a redirect. Each redirect *transition* (a 3xx the fetcher
follows to a new URL) is one hop, whether it stays on the origin or leaves it. ``limit`` transitions
are allowed; the next one is blocked before its request is sent. The same rule serves the HTTP, Tor,
browser and media-hash paths so a chain is judged identically wherever it is fetched.
"""

from __future__ import annotations

DEFAULT_MAX_REDIRECT_HOPS = 3


def transition_allowed(followed: int, limit: int) -> bool:
    """May one more redirect transition be followed after ``followed`` have been?"""
    return followed < limit
