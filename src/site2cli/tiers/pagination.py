"""`run --all-pages`: repeat a safe direct-API call until the collection ends (issue #7).

The loop is bounded (``PaginationConfig``) and every result carries
``"pagination": {"pages", "items", "complete", "stopped"}``: a list cut short
by a bound, a failed page or a server that ignores the page parameter says
``complete: false`` and why.

Cursor-in-body pagination is not supported.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from urllib.parse import parse_qsl, urljoin, urlparse

from site2cli.config import PaginationConfig
from site2cli.models import EndpointInfo
from site2cli.outcome import Outcome, failure

_TOTAL_KEYS = ("totalRecords", "total", "count", "total_count", "totalCount")
_LINK = re.compile(r"<([^>]*)>([^<]*)")
_REL_NEXT = re.compile(r"""rel\s*=\s*(?:"[^"]*\bnext\b[^"]*"|next\b)""", re.IGNORECASE)


def next_link(value: str | None) -> str | None:
    """Target of the ``rel="next"`` entry of an RFC 8288 ``Link`` header, if any."""
    for target, attrs in _LINK.findall(value or ""):
        if _REL_NEXT.search(attrs):
            return target
    return None


def _rejected(error: str) -> dict:
    """A caller error found before any request was built."""
    return failure(Outcome.FAILED, error, dispatched=False, invalid_arguments=True)


def _locate_items(data: object) -> tuple[str | None, list] | str:
    """Where the list is in a page: ``(key, items)``, or why it cannot be told."""
    if isinstance(data, list):
        return None, data
    if not isinstance(data, dict):
        return "the response is neither a list nor an object"
    keys = [
        k for k, v in data.items()
        if isinstance(v, list) and all(isinstance(i, dict) for i in v)
    ]
    if len(keys) == 1:
        return keys[0], data[keys[0]]
    if not keys:
        return f"no top-level list of objects among: {sorted(map(str, data))[:10]}"
    return f"several top-level lists of objects ({', '.join(sorted(keys))}); not guessing"


def _reported_total(data: object, first_count: int) -> int | None:
    """A collection total the first page states, if one can be trusted.

    A number equal to the first page's length may be a per-page count, so it
    is ignored: the loop then ends on an empty page, one request later.
    """
    if not isinstance(data, dict):
        return None
    for name in _TOTAL_KEYS:
        value = data.get(name)
        if isinstance(value, int) and not isinstance(value, bool) and value > first_count:
            return value
    return None


def _next_query(link: str, page_url: str) -> dict[str, str] | None:
    """Query of a next link, or None when it points at another endpoint."""
    # ponytail: a repeated query key (a=1&a=2) keeps its last value only.
    target = urlparse(urljoin(page_url, link))
    here = urlparse(page_url)
    path = re.sub(r"\\{[^/]+?\\}", "[^/]+", re.escape(here.path))
    if (target.scheme, target.netloc) != (here.scheme, here.netloc):
        return None
    if not re.fullmatch(path, target.path):
        return None
    return dict(parse_qsl(target.query, keep_blank_values=True))


async def fetch_all_pages(
    fetch: Callable[[dict], Awaitable[dict]],
    endpoint: EndpointInfo,
    params: dict,
    limits: PaginationConfig,
    page_url: str,
) -> dict:
    """Call ``fetch`` page after page and return the first page with all items.

    ``fetch`` is the normal single-call execution path, so auth, headers,
    rate-limit retry (its budget applies to each page separately), the shape
    check and HAR recording apply to every page. Non-list top-level fields are
    those of the first page. When a page's rate-limit headers say no request
    is left, the walk stops as incomplete instead of running into a 429.
    """
    hint = endpoint.pagination or {}
    style, param = hint.get("style"), hint.get("param")
    if endpoint.method.upper() != "GET":
        return _rejected(f"--all-pages only repeats GET requests, not {endpoint.method.upper()}")
    if style not in ("page", "offset", "link") or (style != "link" and not param):
        return _rejected(
            "No pagination was detected for this action at discovery (page number,"
            " offset/limit or a Link rel=\"next\" header); --all-pages cannot guess."
            " Pass the page parameter yourself, or re-run discover on a paginated page."
        )

    position = 0
    if style != "link":
        recorded = next((p.example for p in endpoint.parameters if p.name == param), None)
        start = params.get(param, 0 if style == "offset" or recorded == "0" else 1)
        try:
            position = int(start)
        except (TypeError, ValueError):
            return _rejected(f"{param} must be an integer for --all-pages, got {start!r}")

    current = dict(params)
    first: dict = {}
    rate: dict = {}  # what the latest page's headers say, if anything
    key: str | None = None
    collected: list = []
    previous: list | None = None
    total: int | None = None
    pages = 0

    def report(complete: bool, stopped: str) -> dict:
        return {"pages": pages, "items": len(collected), "complete": complete, "stopped": stopped}

    def done(complete: bool, stopped: str, base: dict | None = None) -> dict:
        data = collected if key is None else {**first["data"], key: collected}
        latest = {"rate_limit": rate} if rate and base is None else {}
        return {**(base or first), **latest, "data": data, "pagination": report(complete, stopped)}

    while True:
        number = pages + 1
        if style != "link":
            current = {**current, param: position}
        result = await fetch(current)
        if result.get("outcome") != Outcome.SUCCESS.value:
            stopped = f"page {number}: {result.get('outcome')}: {result.get('error')}"
            if not first:
                return {**result, "pagination": report(False, stopped)}
            # The failed page decides the outcome; what was fetched is kept.
            return {**done(False, stopped, base=result), "failed_page_data": result.get("data")}

        data = result.get("data")
        rate = result.get("rate_limit") or {}
        if not first:
            located = _locate_items(data)
            if isinstance(located, str):
                # Stop before a second request. A limit of this tool, not
                # evidence about the action: no failure is counted for it.
                error = f"--all-pages cannot tell where the items are: {located}"
                pages = 1
                return {
                    **result,
                    **failure(Outcome.FAILED, error, invalid_arguments=True),
                    "pagination": report(False, error),
                }
            key, items = located
            first = result
            total = _reported_total(data, len(items))
        else:
            items = data if key is None else (data.get(key) if isinstance(data, dict) else None)
            if not isinstance(items, list):
                where = f"'{key}'" if key else "the top level"
                return done(False, f"page {number} has no list at {where}")
        pages = number

        if not items:
            return done(True, "empty page")
        if items == previous:
            return done(
                False,
                f"page {number} repeats page {number - 1}:"
                f" the server appears to ignore {param or 'the next link'}",
            )
        collected.extend(items)
        previous = items
        if len(collected) > limits.max_items:
            del collected[limits.max_items:]
            return done(False, f"max_items ({limits.max_items}) reached")
        if total is not None and len(collected) >= total:
            return done(True, f"reported total reached ({total})")

        if style == "link":
            headers = {k.lower(): v for k, v in (result.get("headers") or {}).items()}
            link = next_link(headers.get("link"))
            if link is None:
                return done(True, "no next link")
            query = _next_query(link, page_url)
            if query is None:
                return done(False, f"next link points to another endpoint: {link[:200]}")
            path_args = {
                p.name: params[p.name]
                for p in endpoint.parameters
                if p.location == "path" and p.name in params
            }
            current = {**path_args, **query}

        if len(collected) >= limits.max_items:
            return done(False, f"max_items ({limits.max_items}) reached")
        if rate.get("remaining") == 0:
            reset = rate.get("reset_seconds")
            when = f", resets in {reset:g}s" if reset is not None else ""
            return done(
                False,
                f"rate limit used up after page {number} (remaining 0{when});"
                " more pages may remain",
            )
        if pages >= limits.max_pages:
            return done(False, f"max_pages ({limits.max_pages}) reached")
        # By what the server returned, not what was asked for: a server that
        # caps the page size must not make the loop skip items.
        position += len(items) if style == "offset" else 1
