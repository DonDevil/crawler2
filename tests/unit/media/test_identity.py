"""Stable media identity: per-visit values do not change which media a link is."""

from __future__ import annotations

import base64

from antipiracy_contracts.models.media import Media, MediaKind
from antipiracy_contracts.models.web import UrlRef

from crawler2.media.identity import DEFAULT_IGNORE_PARAMS, payload_path, stable_locator


def link(path: str, *, exp: int, hash_: str, extra: str = "") -> str:
    payload = base64.urlsafe_b64encode(
        f"path={path}&exp={exp}&hash={hash_}{extra}".encode()
    ).decode()
    return f"https://cdn.example.net/download.php?dl={payload}&hash={hash_}&exp={exp}"


def test_the_same_file_keeps_its_identity_across_visits() -> None:
    a = link("/files/Movie (2024)/movie.mp4", exp=1000, hash_="aaa")
    b = link("/files/Movie (2024)/movie.mp4", exp=2000, hash_="bbb", extra="&ip=1.2.3.4")
    assert a != b
    sa = stable_locator(a, DEFAULT_IGNORE_PARAMS)
    sb = stable_locator(b, DEFAULT_IGNORE_PARAMS)
    assert sa == sb
    assert "exp=" not in sa
    assert "hash=" not in sa
    assert payload_path(a) == "/files/Movie (2024)/movie.mp4"


def test_another_file_is_another_identity() -> None:
    a = link("/files/one.mp4", exp=1, hash_="x")
    b = link("/files/two.mp4", exp=1, hash_="x")
    assert stable_locator(a, DEFAULT_IGNORE_PARAMS) != stable_locator(b, DEFAULT_IGNORE_PARAMS)


def test_without_ignored_params_the_identity_is_the_url_itself() -> None:
    url = link("/files/one.mp4", exp=1, hash_="x")
    assert stable_locator(url, ()) == url
    assert stable_locator("https://a.example/v/x.mp4", DEFAULT_IGNORE_PARAMS) == (
        "https://a.example/v/x.mp4"
    )


def test_an_undecodable_payload_is_kept_not_guessed() -> None:
    url = "https://cdn.example.net/download.php?dl=not*base64&exp=5"
    assert stable_locator(url, DEFAULT_IGNORE_PARAMS) == (
        "https://cdn.example.net/download.php?dl=not%2Abase64"
    )


def test_media_keyed_by_the_stable_locator_downloads_from_the_link() -> None:
    url = link("/files/one.mp4", exp=1, hash_="x")
    stable = stable_locator(url, DEFAULT_IGNORE_PARAMS)
    media = Media.of(UrlRef.of(stable), MediaKind.VIDEO_FILE, fetch=UrlRef.of(url))
    other = Media.of(
        UrlRef.of(stable_locator(link("/files/one.mp4", exp=9, hash_="y"), DEFAULT_IGNORE_PARAMS)),
        MediaKind.VIDEO_FILE,
    )
    assert media.media_id == other.media_id
    assert media.fetch_url == UrlRef.of(url).url
    assert other.fetch_url == other.locator.url
    assert "fetch" not in other.model_dump(mode="json")
