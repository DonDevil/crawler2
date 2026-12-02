"""Click-discovery classifier and planner: what may be clicked in each mode, and why not."""

from __future__ import annotations

import pytest

from crawler2.core.configuration.settings import BrowserSettings, ClickMode
from crawler2.crawlers.clickdiscovery import Control, classify, plan

AUTO, ON, OFF = ClickMode.AUTO, ClickMode.ON, ClickMode.OFF


def ctl(text: str = "", idx: int = 0, **kw: object) -> Control:
    return Control(idx=idx, tag=str(kw.pop("tag", "button")), text=text, **kw)  # type: ignore[arg-type]


def test_default_mode_is_auto_and_legacy_booleans_map() -> None:
    assert BrowserSettings().click_discovery is ClickMode.AUTO
    assert BrowserSettings(click_discovery=True).click_discovery is ClickMode.ON  # type: ignore[arg-type]
    assert BrowserSettings(click_discovery=False).click_discovery is ClickMode.OFF  # type: ignore[arg-type]
    assert BrowserSettings(click_discovery="On").click_discovery is ClickMode.ON  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Download 720p", "download"),
        ("Server 2", "download"),
        ("Please wait 5 seconds", "wait"),
        ("Show link", "reveal"),
        ("Click here", "reveal"),
        ("Continue", "redirect"),
        ("Proceed to site", "redirect"),
    ],
)
def test_auto_classifies_and_allows_known_purposes(text: str, kind: str) -> None:
    c = classify(ctl(text), AUTO)
    assert (c.kind, c.eligible, c.skip_reason) == (kind, True, None)


def test_auto_skips_uncertain_controls_on_clicks_them() -> None:
    c = classify(ctl("Listener"), AUTO)
    assert (c.eligible, c.skip_reason) == (False, "uncertain_purpose")
    c = classify(ctl("Listener"), ON)
    assert (c.kind, c.eligible) == ("unknown", True)


@pytest.mark.parametrize("mode", [AUTO, ON])
@pytest.mark.parametrize(
    "text",
    [
        "Log in",
        "Sign up",
        "Buy premium",
        "Pay now",
        "Delete account",
        "Subscribe",
        "Add comment",
        "I accept cookies",
        "Verify captcha",
        "Download and subscribe",  # a download word never outvotes an unsafe word
    ],
)
def test_unsafe_purposes_are_never_clicked_in_any_mode(mode: ClickMode, text: str) -> None:
    c = classify(ctl(text), mode)
    assert c.eligible is False
    assert c.kind == "unsafe"
    assert (c.skip_reason or "").startswith("unsafe_purpose:")


@pytest.mark.parametrize("mode", [AUTO, ON])
def test_forms_submits_and_credentials_are_never_clicked(mode: ClickMode) -> None:
    assert (
        classify(ctl("Download", type="submit", tag="input"), mode).skip_reason == "submit_control"
    )
    assert (
        classify(ctl("Download", form="get"), mode).skip_reason == "submit_control"
    )  # default type
    assert classify(ctl("Download", type="button", form="post"), mode).skip_reason == "post_form"
    assert (
        classify(ctl("Download", type="button", form="get", formPassword=True), mode).skip_reason
        == "credential_form"
    )
    assert classify(ctl("Download", type="button", form="", id="x-delete"), mode).eligible is False


def test_hidden_and_disabled_are_skipped_with_a_reason() -> None:
    assert classify(ctl("Download", visible=False), ON).skip_reason == "hidden"
    assert classify(ctl("Download", disabled=True), ON).skip_reason == "disabled"


def test_off_mode_classifies_nothing_as_clickable() -> None:
    assert classify(ctl("Download"), OFF).skip_reason == "mode_off"


def test_onclick_attribute_text_counts_as_evidence() -> None:
    c = classify(ctl("", tag="div", onclick="openMirror('direct')"), AUTO)
    assert (c.kind, c.eligible) == ("download", True)
    assert classify(ctl("Go", onclick="doLogin()"), ON).eligible is False


def test_plan_orders_by_purpose_and_enforces_the_cap() -> None:
    controls = [
        ctl("Continue", 0),
        ctl("Show link", 1),
        ctl("Download", 2),
        ctl("Please wait", 3),
        ctl("Log in", 4),
        ctl("Download again", 5),
    ]
    planned = plan(controls, AUTO, cap=3)
    clickable = [c.control.text for c in planned if c.eligible]
    assert clickable == ["Download", "Download again", "Please wait"]
    reasons = {c.control.text: c.skip_reason for c in planned if not c.eligible}
    assert reasons == {
        "Show link": "click_cap_reached",
        "Continue": "click_cap_reached",
        "Log in": "unsafe_purpose:log in",
    }
