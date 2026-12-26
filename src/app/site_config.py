"""Site-wide configurable URLs and HTML template rendering helpers."""
from __future__ import annotations

import os

DEFAULT_GITHUB_URL = "https://github.com/skv-network/Skv.network"
GITHUB_URL_PLACEHOLDER = "__SKV_GITHUB_URL__"


def get_github_url() -> str:
    """Return configured GitHub repository URL (override via SKV_GITHUB_URL)."""
    val = (os.environ.get("SKV_GITHUB_URL") or "").strip()
    return val or DEFAULT_GITHUB_URL


def render_site_html(html: str) -> str:
    """Substitute site-wide placeholders (such as SKV_GITHUB_URL) in HTML templates."""
    if GITHUB_URL_PLACEHOLDER in html:
        return html.replace(GITHUB_URL_PLACEHOLDER, get_github_url())
    return html
