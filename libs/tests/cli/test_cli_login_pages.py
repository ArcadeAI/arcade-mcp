"""Branding checks for the pages the local `arcade login` callback server renders."""

import re

import pytest
from arcade_cli.authn import _render_template

LIME = "#C3FF00"
OLD_PINK = "#ED155D"

PAGES = [
    pytest.param("cli_login_success.jinja", {}, id="success"),
    pytest.param(
        "cli_login_failed.jinja",
        {"message": "nope", "error": "access_denied", "error_description": "denied"},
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


@pytest.mark.parametrize(("template", "context"), PAGES)
def test_login_page_favicon_is_embedded_not_cdn(template: str, context: dict) -> None:
    html = _render_template(template, **context).decode("utf-8")

    assert "cdn.arcade.dev/favicons" not in html
    icon_hrefs = re.findall(r'<link\s+rel="icon"[^>]*href="([^"]+)"', html)
    assert icon_hrefs, "page should declare a favicon"
    assert all(href.startswith("data:image/") for href in icon_hrefs)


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


def test_failed_page_offers_copyable_developer_prompt_with_escaped_details() -> None:
    html = _render_template(
        "cli_login_failed.jinja",
        message="Login was cancelled.",
        error="access_denied",
        error_description="<script>alert(1)</script>",
        state="abc",
    ).decode("utf-8")

    assert "Authorization failed" in html
    assert "Login was cancelled." in html
    assert 'class="developer-prompt"' in html
    assert "Error: access_denied" in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_failed_page_hides_developer_prompt_without_details() -> None:
    html = _render_template("cli_login_failed.jinja", message="No code.").decode("utf-8")

    assert "No code." in html
    assert 'class="developer-prompt"' not in html
