"""Conservative link classification: why would we visit this URL? (Phase 3A)

Pure and deterministic: the same evidence always gives the same answer. It uses only what the
``urls.discovered`` contract already carries (target URL, relation, anchor text, source page)
plus whether the target/source are inside the configured piracy-site domains. Richer evidence
(element attributes, surrounding text) needs a contract bump and is deferred.

Only ``CANDIDATE_DOWNLOAD`` may start an external-strict traversal. The rules err towards
*not* qualifying: an external URL is never a candidate merely for being external or for
containing "download"/"file"/"stream" somewhere; an ad, tracker or shortener signal always
wins; a link found on a page outside the allowed domains is never a candidate; anything
doubtful is ``UNKNOWN`` or ``EXTERNAL_NAVIGATION``.

No site-specific host lists: ad/tracker/shortener detection uses generic hostname-label and
path patterns plus a short list of well-known public shorteners.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qsl, urlsplit

from antipiracy_contracts.models.web import LinkRelation

from crawler2.crawlers.policy import host_in_domains, normalize_host
from crawler2.extraction.urls import media_kind, path_extension


class LinkKind(StrEnum):
    INTERNAL_NAVIGATION = "internal_navigation"
    CANDIDATE_DOWNLOAD = "candidate_download"
    REVIEW_CANDIDATE = "review_candidate"
    MEDIA = "media"
    ADVERTISEMENT = "advertisement"
    TRACKER = "tracker"
    SHORTENER = "shortener"
    EXTERNAL_NAVIGATION = "external_navigation"
    UNKNOWN = "unknown"


MIN_CANDIDATE_CONFIDENCE = 0.5
"""Below this a download-looking link stays ordinary navigation."""

REVIEW_CONFIDENCE_CAP = 0.4
"""Review candidates are leads, never confirmed candidates: their confidence stays strictly
below ``MIN_CANDIDATE_CONFIDENCE`` whatever the evidence score."""

_MIRROR_LABEL = re.compile(r"^(mirror\w*|dl\d*|download\w*)(\d*|-.*)$")

_AD_LABEL = re.compile(
    r"^(ads?|adserv\w*|adsrv\w*|adtech\w*|banner\w*|popads?|popunder\w*|sponsor\w*)(\d*|-.*)$"
)
_AD_WORDS = ("doubleclick", "googlesyndication", "adsterra", "popcash", "propeller", "exoclick")
_TRACKER_LABEL = re.compile(
    r"^(track\w*|analytics?|pixel\w*|beacon\w*|metrics?|telemetry|stats?|counter\w*)(\d*|-.*)$"
)
_SHORT_LABEL = re.compile(r"^(short\w*|shrt\w*|lnk|links?)(\d*|-.*)$")
_SHORTENERS = frozenset(
    {
        "bit.ly",
        "tinyurl.com",
        "t.co",
        "goo.gl",
        "ow.ly",
        "is.gd",
        "cutt.ly",
        "rb.gy",
        "shorte.st",
        "ouo.io",
        "adf.ly",
        "bc.vc",
        "t.ly",
    }
)
_AD_PATH = re.compile(r"/(ads?|adserver|banners?|popunder|sponsor(ed)?)(/|$)")
_TRACKER_PATH = re.compile(r"/(track(ing|er)?|pixel|beacon|analytics|collect)(/|$)")
_DOWNLOAD_TEXT = re.compile(
    r"^(?:(?:free |direct |fast |hd )?download"
    r"(?: (?:now|here|link|file|movie|mirror|server|button))*"
    r"(?: \d{1,2})?|direct link|dl link|mirror(?: \d+)?|"
    r"download (?:\d{3,4}p|hd|sd)\b.*)$"
)
_EDGE_SYMBOLS = re.compile(r"^[\W_]+|[\W_]+$")
"""Arrows/emoji/punctuation around a button label ("⬇ Download Mirror 1") are not evidence."""
_STEM = re.compile(r"\.(?:php\d?|phtml|aspx?|ashx|jspx?|cgi|pl|do|action|cfm|html?)$")
_DOWNLOAD_SEGMENT = frozenset(
    {"download", "downloads", "dl", "mirror", "getfile", "get_file", "getlink", "get-link"}
    | {"dlfile", "download_file", "download-file", "downloadfile"}
)
_DOWNLOAD_PARAMS = frozenset({"download", "dl", "file", "fid"})


@dataclass(frozen=True, slots=True)
class LinkClassification:
    kind: LinkKind
    confidence: float
    reasons: tuple[str, ...]

    @property
    def is_review_candidate(self) -> bool:
        """A lower-confidence investigation lead (external ``nofollow`` mirror); never followed."""
        return self.kind is LinkKind.REVIEW_CANDIDATE

    @property
    def is_candidate(self) -> bool:
        return (
            self.kind is LinkKind.CANDIDATE_DOWNLOAD and self.confidence >= MIN_CANDIDATE_CONFIDENCE
        )


def _labels(host: str) -> list[str]:
    return host.split(".")


def _host_signal(host: str) -> LinkKind | None:
    if host in _SHORTENERS:
        return LinkKind.SHORTENER
    labels = _labels(host)[:-1] or _labels(host)  # drop the TLD
    if any(w in host for w in _AD_WORDS) or any(_AD_LABEL.match(x) for x in labels):
        return LinkKind.ADVERTISEMENT
    if any(_TRACKER_LABEL.match(x) for x in labels):
        return LinkKind.TRACKER
    if any(_SHORT_LABEL.match(x) for x in labels):
        return LinkKind.SHORTENER
    return None


def _path_signal(path: str) -> LinkKind | None:
    lowered = path.lower()
    if _AD_PATH.search(lowered):
        return LinkKind.ADVERTISEMENT
    if _TRACKER_PATH.search(lowered):
        return LinkKind.TRACKER
    return None


_DOWNLOAD_RELATIONS = (LinkRelation.ANCHOR, LinkRelation.ONCLICK, LinkRelation.FORM_ACTION)
"""Relations that are visible, user-clickable controls, scored like anchors."""


def classify_link(
    target_url: str,
    *,
    source_url: str,
    relation: LinkRelation = LinkRelation.ANCHOR,
    anchor_text: str | None = None,
    nofollow: bool = False,
    internal: frozenset[str] | None = None,
) -> LinkClassification:
    """Classify one extracted link. ``internal`` = allowed piracy-site domains (policy)."""
    host = normalize_host(target_url)
    if host is None:
        return LinkClassification(LinkKind.UNKNOWN, 0.0, ("invalid_target",))
    src_host = normalize_host(source_url)
    domains = internal or frozenset()
    target_internal = host_in_domains(host, domains) if domains else (host == src_host)
    source_internal = src_host is not None and (
        host_in_domains(src_host, domains) if domains else True
    )
    parts = urlsplit(target_url)
    reasons: list[str] = []

    # 1. Ads / trackers / shorteners win over every download signal.
    signal = _host_signal(host) or _path_signal(parts.path)
    if signal is not None and not (target_internal and signal is LinkKind.SHORTENER):
        return LinkClassification(signal, 0.9, (f"{signal.value}_pattern",))

    # 2. Media by extension / manifest.
    if media_kind(target_url) is not None or path_extension(target_url) in (".m3u8", ".mpd"):
        return LinkClassification(LinkKind.MEDIA, 0.9, ("media_extension",))

    # 3. Candidate download: needs a link on an allowed-domain page, a real anchor, and
    #    explicit download intent (anchor text) and/or a structural download segment.
    text = _EDGE_SYMBOLS.sub("", " ".join((anchor_text or "").lower().split()))
    score = 0.0
    if relation in _DOWNLOAD_RELATIONS and source_internal:
        if text and len(text) <= 80 and _DOWNLOAD_TEXT.match(text):
            score += 0.5
            reasons.append("anchor_download_intent")
        # ``/download.php``, ``/getfile.aspx`` and ``/dl.php`` name the action in the file stem.
        segments = {_STEM.sub("", s) for s in parts.path.lower().split("/") if s}
        if segments & _DOWNLOAD_SEGMENT:
            score += 0.4
            reasons.append("download_path_segment")
        if score and any(k.lower() in _DOWNLOAD_PARAMS for k, _ in parse_qsl(parts.query)):
            score += 0.1
            reasons.append("download_query_param")
    blocked_by_nofollow = nofollow_blocks(nofollow, target_internal)
    if score >= MIN_CANDIDATE_CONFIDENCE and not blocked_by_nofollow:
        return LinkClassification(LinkKind.CANDIDATE_DOWNLOAD, min(score, 1.0), tuple(reasons))
    if blocked_by_nofollow and score > 0:
        # External rel=nofollow with download evidence: an investigation lead, not a candidate.
        # (Ads/trackers/shorteners and media were already returned above.)
        mirror_host = any(_MIRROR_LABEL.match(x) for x in _labels(host)[:-1])
        if score >= MIN_CANDIDATE_CONFIDENCE or mirror_host:
            if mirror_host:
                reasons.append("mirror_host_label")
            return LinkClassification(
                LinkKind.REVIEW_CANDIDATE,
                min(score, REVIEW_CONFIDENCE_CAP),
                ("external_nofollow", *reasons),
            )

    # 4. Everything else is ordinary navigation by scope; odd relations stay unknown.
    if relation not in (*_DOWNLOAD_RELATIONS, LinkRelation.IFRAME, LinkRelation.META_REFRESH):
        return LinkClassification(LinkKind.UNKNOWN, 0.3, (f"relation_{relation.value}",))
    if target_internal:
        return LinkClassification(LinkKind.INTERNAL_NAVIGATION, 0.8, ("in_scope",))
    return LinkClassification(LinkKind.EXTERNAL_NAVIGATION, 0.7, ("out_of_scope", *reasons))


def nofollow_blocks(nofollow: bool, target_internal: bool) -> bool:
    """``rel=nofollow`` on an *external* link is typical of ads/UGC: not a candidate."""
    return nofollow and not target_internal
