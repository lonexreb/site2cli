"""A plain HTML page as an action result: title, final URL, main text, links (issue #110)."""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse

import httpx

from site2cli.content.converter import extract_main_content, html_to_text
from site2cli.content.tables import _PASSWORD_FIELD
from site2cli.outcome import Outcome, failure, is_challenge

# ponytail: fixed bounds, so one run of a large page cannot flood an agent's
# context; a cut is always reported. Upgrade: config values or run arguments
# (offset / limit) to read past the bound.
MAX_TEXT_CHARS = 20_000
MAX_LINKS = 100

_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)


class _Links(HTMLParser):
    """Collects (href, text) of every ``<a href>``."""

    def __init__(self) -> None:
        super().__init__()
        self.found: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.found.append((self._href, " ".join("".join(self._text).split())))
            self._href = None


def page_title(html: str) -> str:
    match = _TITLE.search(html)
    return " ".join(html_lib.unescape(match.group(1)).split()) if match else ""


def _same_site_links(html: str, page_url: str) -> tuple[list[dict[str, str]], bool]:
    """Links to the page's own host, absolute, one per target; and whether some were cut."""
    parser = _Links()
    parser.feed(html)
    host = urlparse(page_url).netloc
    links: dict[str, str] = {}
    for href, text in parser.found:
        target = urldefrag(urljoin(page_url, href.strip())).url
        parts = urlparse(target)
        if parts.scheme in ("http", "https") and parts.netloc == host and target != page_url:
            links[target] = links.get(target) or text  # an icon link may repeat with a label
    items = [{"text": text, "href": href} for href, text in links.items()]
    return items[:MAX_LINKS], len(items) > MAX_LINKS


def page_result(result: dict, spec: dict) -> dict:
    """Turn a successful HTML fetch (a tier result dict) into title, text and links.

    A 200 is not evidence of the page: a login form is ``auth_required``, a
    challenge page ``challenge`` and an empty body ``unexpected_response``. A
    title other than the one seen at discovery is reported, not failed: titles
    carry counters and names that legitimately change.
    """
    data = result.get("data")
    html = data.get("text", "") if isinstance(data, dict) else ""
    url = str(result.get("url") or "")
    base = {k: v for k, v in result.items() if k != "url"}
    base["data"] = None  # do not hand the caller the whole page on failure
    if not html.strip():
        return {
            **base,
            **failure(Outcome.UNEXPECTED_RESPONSE, "Page body is empty", requires_review=True),
        }
    if is_challenge(httpx.Headers(result.get("headers") or {}), html):
        return {**base, **failure(Outcome.CHALLENGE, "Bot challenge page returned")}
    # ponytail: any password field means "login page", as for table actions, so a
    # page that legitimately has one (change password) cannot be a page action.
    # Upgrade: compare against whether the page had one at discovery.
    if _PASSWORD_FIELD.search(html):
        return {**base, **failure(Outcome.AUTH_REQUIRED, "Got a login page instead of the page")}

    title = page_title(html)
    main = html_to_text(extract_main_content(html))
    text = "\n".join(line for line in (" ".join(raw.split()) for raw in main.split("\n")) if line)
    links, links_cut = _same_site_links(html, url)
    payload: dict = {"title": title, "url": url, "text": text[:MAX_TEXT_CHARS], "links": links}
    if len(text) > MAX_TEXT_CHARS or links_cut:
        payload["truncated"] = True
    if spec.get("title") and title != spec["title"]:
        payload["title_changed"] = True
    return {**base, "data": payload}
