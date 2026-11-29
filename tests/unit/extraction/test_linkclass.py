"""Conservative link classification (Phase 3A): who may start an external traversal."""

from __future__ import annotations

import pytest
from antipiracy_contracts.models.web import LinkRelation

from crawler2.extraction.linkclass import (
    MIN_CANDIDATE_CONFIDENCE,
    LinkClassification,
    LinkKind,
    classify_link,
)

PAGE = "https://isaidub.com/movie/abc"
DOMAINS = frozenset({"isaidub.com"})
K = LinkKind


def kind(
    url: str,
    text: str | None = None,
    *,
    rel: LinkRelation = LinkRelation.ANCHOR,
    source: str = PAGE,
    nofollow: bool = False,
) -> LinkKind:
    return classify_link(
        url, source_url=source, relation=rel, anchor_text=text, nofollow=nofollow, internal=DOMAINS
    ).kind


@pytest.mark.parametrize(
    ("url", "text", "expected"),
    [
        ("https://isaidub.com/category/tamil", "Tamil movies", K.INTERNAL_NAVIGATION),
        ("https://www.isaidub.com/page/2", "Next", K.INTERNAL_NAVIGATION),
        ("https://isaidub.com/dl/abc", "Download", K.CANDIDATE_DOWNLOAD),
        ("https://isaidub.com/x/abc", "Download 720p", K.CANDIDATE_DOWNLOAD),
        ("https://host.example/f/abc", "Direct Link", K.CANDIDATE_DOWNLOAD),
        ("https://mirror.example/get/1", "\u2b07 Download Mirror 1", K.CANDIDATE_DOWNLOAD),
        ("https://mirror.example/get/1", "[ Download Server 2 ]", K.CANDIDATE_DOWNLOAD),
        ("https://host.example/f/abc", "Download the free antivirus now", K.EXTERNAL_NAVIGATION),
        ("https://isaidub.com/download/abc", None, K.INTERNAL_NAVIGATION),  # path alone: 0.4
        ("https://host.example/download/abc", None, K.EXTERNAL_NAVIGATION),  # external + path alone
        ("https://host.example/whatever", "Click here", K.EXTERNAL_NAVIGATION),
        ("https://host.example/file/stream", "Watch stream", K.EXTERNAL_NAVIGATION),
        ("https://host.example/downloads-are-great", "read more", K.EXTERNAL_NAVIGATION),
        ("https://isaidub.com/files/m.mp4", "Download", K.MEDIA),
        ("https://cdn.example/master.m3u8", None, K.MEDIA),
        ("https://ads-one.example/r/1", "Download", K.ADVERTISEMENT),
        ("https://host.example/ads/click?id=1", "Download now", K.ADVERTISEMENT),
        ("https://popunder3.example/x", "Download", K.ADVERTISEMENT),
        ("https://tracker-two.example/p", "Download", K.TRACKER),
        ("https://host.example/pixel/1.gif", None, K.TRACKER),
        ("https://bit.ly/abc", "Download", K.SHORTENER),
        ("https://shortlink-one.example/s/1", "Download", K.SHORTENER),
        ("https://isaidub.com.evil.example/dl", "Download", K.CANDIDATE_DOWNLOAD),  # external host
        ("ftp://isaidub.com/x", "Download", K.UNKNOWN),
    ],
)
def test_classification_table(url: str, text: str | None, expected: LinkKind) -> None:
    assert kind(url, text) is expected


def test_external_is_never_a_download_for_being_external() -> None:
    for url in ("https://other.example/", "https://other.example/download", "https://x.example/f"):
        assert kind(url, None) is K.EXTERNAL_NAVIGATION


def test_links_on_an_external_page_are_never_candidates() -> None:
    assert kind("https://host.example/f", "Download", source="https://host.example/page") in (
        K.EXTERNAL_NAVIGATION,
    )


def test_only_real_anchors_can_be_candidates() -> None:
    for rel in (LinkRelation.SCRIPT_LITERAL, LinkRelation.CANONICAL, LinkRelation.OTHER):
        assert kind("https://host.example/f", "Download", rel=rel) is K.UNKNOWN
    assert kind("https://host.example/f", "Download", rel=LinkRelation.IFRAME) is not (
        K.CANDIDATE_DOWNLOAD
    )


def test_external_nofollow_is_not_a_candidate_but_internal_is() -> None:
    assert kind("https://host.example/f", "Download", nofollow=True) is K.REVIEW_CANDIDATE
    assert kind("https://isaidub.com/dl/x", "Download", nofollow=True) is K.CANDIDATE_DOWNLOAD


def test_long_or_unrelated_anchor_text_does_not_qualify() -> None:
    assert kind("https://host.example/f", "Download " + "x" * 100) is K.EXTERNAL_NAVIGATION
    assert kind("https://host.example/f", "download the free software now!!") is (
        K.EXTERNAL_NAVIGATION
    )


def test_classification_is_deterministic_and_confidence_gated() -> None:
    a = classify_link("https://isaidub.com/dl/a", source_url=PAGE, anchor_text="Download")
    b = classify_link("https://isaidub.com/dl/a", source_url=PAGE, anchor_text="Download")
    assert a == b
    assert a.is_candidate
    assert a.confidence >= 0.5
    weak = classify_link("https://isaidub.com/download/a", source_url=PAGE, internal=DOMAINS)
    assert not weak.is_candidate


def classified(url: str, text: str | None, *, nofollow: bool) -> LinkClassification:
    return classify_link(
        url, source_url=PAGE, anchor_text=text, nofollow=nofollow, internal=DOMAINS
    )


def test_external_nofollow_mirror_with_download_intent_is_a_low_confidence_review_lead() -> None:
    c = classified("https://mirror-one.test/get/1", "Download Mirror 1", nofollow=True)
    assert c.kind is K.REVIEW_CANDIDATE
    assert c.is_review_candidate
    assert not c.is_candidate  # never a confirmed candidate
    assert c.confidence < MIN_CANDIDATE_CONFIDENCE
    assert c.reasons[0] == "external_nofollow"
    assert "anchor_download_intent" in c.reasons
    assert "mirror_host_label" in c.reasons


def test_external_nofollow_without_download_intent_stays_external_navigation() -> None:
    assert kind("https://mirror-one.test/page", "Related movies", nofollow=True) is (
        K.EXTERNAL_NAVIGATION
    )
    assert kind("https://other.example/x", None, nofollow=True) is K.EXTERNAL_NAVIGATION
    # a non-mirror host with only a path segment (0.4) is not evidence enough
    assert kind("https://other.example/download/x", None, nofollow=True) is K.EXTERNAL_NAVIGATION


def test_external_nofollow_mirror_host_with_path_evidence_is_a_review_lead() -> None:
    assert kind("https://mirror-two.test/download/x", None, nofollow=True) is K.REVIEW_CANDIDATE


def test_internal_nofollow_is_unaffected() -> None:
    c = classified("https://isaidub.com/dl/x", "Download", nofollow=True)
    assert c.kind is K.CANDIDATE_DOWNLOAD
    assert c.is_candidate
    assert kind("https://isaidub.com/page/2", "Next", nofollow=True) is K.INTERNAL_NAVIGATION


def test_external_ordinary_mirror_link_remains_a_confirmed_candidate() -> None:
    c = classified("https://mirror-one.test/get/1", "Download Mirror 1", nofollow=False)
    assert c.kind is K.CANDIDATE_DOWNLOAD
    assert c.is_candidate


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://ads-one.test/r/1", K.ADVERTISEMENT),
        ("https://tracker-one.test/p", K.TRACKER),
        ("https://shortlink-one.test/s", K.SHORTENER),
        ("https://bit.ly/abc", K.SHORTENER),
    ],
)
def test_nofollow_cannot_bypass_ad_tracker_shortener(url: str, expected: LinkKind) -> None:
    assert kind(url, "Download Mirror 1", nofollow=True) is expected
    assert kind(url, "Download Mirror 1", nofollow=False) is expected


def test_review_classification_is_deterministic() -> None:
    a = classified("https://mirror-one.test/get/1", "Download Mirror 1", nofollow=True)
    b = classified("https://mirror-one.test/get/1", "Download Mirror 1", nofollow=True)
    assert a == b
