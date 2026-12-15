"""Branding checks for the pages the local `arcade login` callback server renders."""

import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

import pytest
from arcade_cli.authn import _render_template, oauth_callback_server

LIME = "#C3FF00"
OLD_PINK = "#ED155D"

PAGES = [
    pytest.param("cli_login_success.jinja", {}, id="success"),
    pytest.param(
        "cli_login_failed.jinja",
        {"message": "nope", "error": "access_denied"},
        id="failed",
    ),
]


@pytest.mark.parametrize(("template", "context"), PAGES)
def test_login_page_uses_lime_brand_color(template: str, context: dict) -> None:
    html = _render_template(template, **context).decode("utf-8")

    assert LIME.lower() in html.lower()
    assert OLD_PINK.lower() not in html.lower()
    # rgb()/rgba() forms of the old pink (237, 21, 93) must not linger either.
    assert not re.search(r"rgba?\(\s*237\s*,\s*21\s*,\s*93", html)


DASHBOARD_FAVICONS = {
    "https://app.arcade.dev/assets/favicon.svg",
    "https://app.arcade.dev/assets/favicon.png",
    "https://app.arcade.dev/assets/webclip.png",
}


@pytest.mark.parametrize(("template", "context"), PAGES)
def test_login_page_uses_dashboard_favicons(template: str, context: dict) -> None:
    html = _render_template(template, **context).decode("utf-8")

    assert "cdn.arcade.dev/favicons" not in html
    icon_hrefs = re.findall(r'<link\s+rel="(?:icon|apple-touch-icon)"[^>]*href="([^"]+)"', html)
    assert set(icon_hrefs) == DASHBOARD_FAVICONS


DESIGN_SYSTEM_CSS = (
    "https://cdn.jsdelivr.net/npm/@arcadeai/design-system@3.41.1/dist/assets/index.min.css"
)


@pytest.mark.parametrize(("template", "context"), PAGES)
def test_login_page_loads_pinned_design_system_like_product_pages(
    template: str, context: dict
) -> None:
    """The product auth pages load the design system with Subresource Integrity; so do we."""
    html = _render_template(template, **context).decode("utf-8")

    link = re.search(r"<link[^>]*" + re.escape(DESIGN_SYSTEM_CSS) + r"[^>]*>", html, re.S)
    assert link, "design-system stylesheet should be linked"
    assert 'integrity="sha384-' in link.group(0)
    assert 'crossorigin="anonymous"' in link.group(0)


def test_failed_page_offers_copyable_developer_prompt() -> None:
    html = _render_template(
        "cli_login_failed.jinja", message="Login was cancelled.", error="access_denied"
    ).decode("utf-8")

    assert "Authorization failed" in html
    assert "Login was cancelled." in html
    assert 'class="developer-prompt"' in html
    assert "Error: access_denied" in html


CRAFTED_TEXT = "Your Arcade account is locked. Call +1-555-0100 to restore it."


def _failed_page_for_callback(server_state: str, **query: str) -> str:
    """Hit the real callback server the way a browser would and return the failure page."""
    with oauth_callback_server(server_state, port=0) as server:
        url = f"{server.get_redirect_uri()}?{urlencode(query)}"
        with pytest.raises(HTTPError) as exc_info:
            urlopen(url)  # noqa: S310 - loopback test server
        assert exc_info.value.code == 400
        html = exc_info.value.read().decode("utf-8")
        server.wait_for_result(timeout=1.0)
    return html


@pytest.mark.parametrize(
    "state", [pytest.param("expected", id="valid-state"), pytest.param("guess", id="bad-state")]
)
def test_failed_page_never_shows_callback_free_text(state: str) -> None:
    """A crafted callback link must not put its own words on an Arcade-branded page."""
    html = _failed_page_for_callback(
        "expected",
        state=state,
        error="access_denied",
        error_description=CRAFTED_TEXT,
    )

    assert "Authorization failed" in html
    assert CRAFTED_TEXT not in html
    assert "Call +1-555-0100" not in html
    if state == "guess":
        assert "guess" not in html
        assert 'class="developer-prompt"' not in html
    else:
        assert "Error: access_denied" in html


def test_failed_page_replaces_nonstandard_error_code() -> None:
    html = _failed_page_for_callback("expected", state="expected", error=CRAFTED_TEXT)

    assert CRAFTED_TEXT not in html
    assert "Error: unrecognized_error" in html


def test_failed_page_hides_developer_prompt_without_details() -> None:
    html = _render_template("cli_login_failed.jinja", message="No code.").decode("utf-8")

    assert "No code." in html
    assert 'class="developer-prompt"' not in html
