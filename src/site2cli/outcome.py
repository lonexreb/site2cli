"""Execution outcomes shared by every tier.

A tier result is a plain dict. Non-success results carry ``"outcome"`` and
``"error"`` keys; the router uses the outcome to decide whether to record a
success, promote the action, or try another tier.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from site2cli.models import EndpointInfo


class Outcome(str, Enum):
    SUCCESS = "success"
    AUTH_REQUIRED = "auth_required"
    FORBIDDEN = "forbidden"
    RATE_LIMITED = "rate_limited"
    CHALLENGE = "challenge"
    UNEXPECTED_RESPONSE = "unexpected_response"
    FAILED = "failed"
    # The request was dispatched but completion could not be established.
    UNKNOWN = "unknown"


# The server refused the request, so nothing was executed: trying another
# tier cannot duplicate a side effect.
REJECTED = frozenset({Outcome.AUTH_REQUIRED, Outcome.FORBIDDEN, Outcome.CHALLENGE})

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def is_replay_safe(endpoint: EndpointInfo) -> bool:
    """Whether sending this endpoint's request again cannot repeat a side effect.

    The HTTP method decides, except for GraphQL (issue #8), where every
    operation is a POST: a ``query`` is a read, a ``mutation`` is a write.
    A form submission is a write whatever the form's method.
    """
    if endpoint.html_form_submit is not None:
        return False
    if endpoint.graphql is not None:
        return endpoint.graphql.get("operation_type") == "query"
    return endpoint.method.upper() in SAFE_METHODS

# Markup that only appears on interstitial challenge pages. Prose that merely
# mentions "captcha" must not match, so these are widget/script identifiers.
# ponytail: fixed marker list; add per-vendor detectors if this misses real pages.
_CHALLENGE_MARKERS = (
    "/cdn-cgi/challenge-platform/",
    "cf-turnstile",
    'class="g-recaptcha"',
    'class="h-captcha"',
    "captcha-delivery.com",
    "_incapsula_resource",
)


class TierUnavailableError(Exception):
    """A tier cannot run this action. Raised strictly before any dispatch."""


def failure(outcome: Outcome, error: str, **extra: object) -> dict:
    """Build a non-success result dict."""
    return {"outcome": outcome.value, "error": error, **extra}


def outcome_of(result: object) -> Outcome:
    """Classify a tier result dict, whichever tier produced it."""
    if not isinstance(result, dict):
        return Outcome.SUCCESS
    if "outcome" in result:
        return Outcome(result["outcome"])
    # Tiers tag their own outcome. Untagged dicts are only read structurally:
    # a top-level error, never the payload, which may legitimately say "error".
    if result.get("error"):
        return Outcome.FAILED
    # Workflow replay: {"steps_executed", "steps_total", "results": [...]}
    if "steps_total" in result:
        steps = result.get("results") or []
        if result.get("steps_executed") != result["steps_total"] or any(
            s.get("success") is False for s in steps
        ):
            return Outcome.FAILED
    return Outcome.SUCCESS


def is_challenge(headers: httpx.Headers, body: str) -> bool:
    """True only for a recognizable bot-challenge interstitial."""
    if headers.get("cf-mitigated", "").lower() == "challenge":
        return True
    if "html" not in headers.get("content-type", "").lower():
        return False
    lowered = body[:20000].lower()
    return any(marker in lowered for marker in _CHALLENGE_MARKERS)


# ponytail: key-name hints for "you are logged out" bodies served with a 200;
# a per-site session probe would be the upgrade if these miss real sites.
_SESSION_KEY_HINTS = ("expired", "login", "unauth")


def shape_failure(data: object, expected_keys: frozenset[str]) -> dict | None:
    """Failure for a JSON object sharing no top-level field with discovery.

    Sites often answer a logged-out or broken call with HTTP 200 and a small
    stub. Only a total mismatch counts: one shared field, an empty object, a
    list, or an endpoint with nothing recorded all pass.
    """
    if not expected_keys or not isinstance(data, dict) or not data:
        return None
    if expected_keys & data.keys():
        return None
    if any(hint in str(key).lower() for key in data for hint in _SESSION_KEY_HINTS):
        return failure(
            Outcome.AUTH_REQUIRED, "Response says the session is missing or expired"
        )
    return failure(
        Outcome.UNEXPECTED_RESPONSE,
        f"Response has none of the fields seen at discovery; got: {sorted(map(str, data))[:10]}",
        requires_review=True,
    )


def classify_response(
    response: httpx.Response,
    *,
    expects_json: bool,
    expected_keys: frozenset[str] = frozenset(),
) -> dict:
    """Turn an HTTP response into a tier result dict."""
    status = response.status_code
    headers = response.headers
    is_json = "json" in headers.get("content-type", "").lower()
    data: object = None
    parsed = False
    if response.content:
        try:
            data = response.json()
            parsed = True
        except ValueError:
            data = {"text": response.text}

    base = {
        "status_code": status,
        "data": data,
        # Set-Cookie carries session secrets; keep it out of results and logs.
        "headers": {k: v for k, v in headers.items() if k.lower() != "set-cookie"},
    }

    def fail(outcome: Outcome, error: str, **extra: object) -> dict:
        return {**base, **failure(outcome, error, **extra)}

    if status == 429:
        return fail(
            Outcome.RATE_LIMITED,
            "Rate limited (HTTP 429)",
            retry_after=headers.get("retry-after"),
        )
    # A JSON body is the API answering, never an interstitial. HTML that the
    # caller asked for is only a challenge if the server says so in a header.
    if headers.get("cf-mitigated", "").lower() == "challenge" or (
        not is_json
        and (expects_json or not response.is_success)
        and is_challenge(headers, response.text)
    ):
        return fail(Outcome.CHALLENGE, f"Bot challenge page returned (HTTP {status})")
    if status == 401:
        return fail(Outcome.AUTH_REQUIRED, "Authentication required (HTTP 401)")
    if status == 403:
        return fail(Outcome.FORBIDDEN, "Forbidden (HTTP 403)")
    if response.is_redirect:
        # Redirects are not followed. After a POST this is usually
        # post/redirect/get, i.e. the action ran: never auto-retry it.
        return fail(
            Outcome.UNEXPECTED_RESPONSE,
            f"Unfollowed redirect (HTTP {status})",
            location=headers.get("location"),
            requires_review=True,
        )
    if not response.is_success:
        return fail(Outcome.FAILED, f"HTTP {status}")
    if expects_json and response.content and not parsed:
        return fail(
            Outcome.UNEXPECTED_RESPONSE,
            f"Expected JSON but got {headers.get('content-type', 'unknown content')}",
        )
    mismatch = shape_failure(data, expected_keys) if parsed else None
    if mismatch:
        return {**base, **mismatch}
    return {**base, "outcome": Outcome.SUCCESS.value}


def parse_retry_after(value: str | None, now: float) -> tuple[float | None, str | None]:
    """Seconds to wait asked for by a ``Retry-After`` header, or why there is none.

    Accepts delta-seconds or an HTTP-date (``now`` is epoch seconds). A value
    that is absent, unparseable, negative or already in the past yields
    ``(None, reason)``: the caller backs off instead of retrying at once.
    """
    if value is None or not value.strip():
        return None, "no Retry-After header"
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None, f"unparseable Retry-After: {text[:80]!r}"
        seconds = when.timestamp() - now
        if seconds < 0:
            return None, f"Retry-After date is in the past: {text[:80]!r}"
        return seconds, None
    if not math.isfinite(seconds) or seconds < 0:
        return None, f"invalid Retry-After: {text[:80]!r}"
    return seconds, None


_RATE_LIMIT_FAMILIES = ("x-ratelimit", "ratelimit", "x-rate-limit")
# 2001-09-09 as epoch seconds; read as a delta it would be 31 years.
_EPOCH_FROM = 1_000_000_000


def parse_rate_limit_headers(
    headers: Mapping[str, str], now: float
) -> tuple[dict | None, str | None]:
    """What ``X-RateLimit-*`` style response headers say, or why they say nothing.

    Families, first one present wins: ``X-RateLimit-Limit/Remaining/Reset``,
    ``RateLimit-*`` (IETF draft) and the ``X-Rate-Limit-*`` spelling. Returns
    ``{"family", "limit", "remaining", "reset_seconds", "reset_as"}``; a part
    that is absent, negative or not a number is None.

    Servers send the reset as seconds from now or as a point in time, and the
    header name does not say which, so it is decided by magnitude in every
    family: from ``_EPOCH_FROM`` up it is epoch seconds (epoch milliseconds
    from a thousand times that), below it a delta. ``reset_as`` says which was
    assumed. A reset already in the past (``now`` is epoch seconds) is None,
    like a past ``Retry-After`` date: it must not become a retry at once.
    """
    lower = {str(name).lower(): value for name, value in headers.items()}
    for family in _RATE_LIMIT_FAMILIES:
        raw = [lower.get(f"{family}-{part}") for part in ("limit", "remaining", "reset")]
        if any(value is not None for value in raw):
            break
    else:
        return None, "no rate-limit headers"

    def number(text: str | None) -> float | None:
        if text is None:
            return None
        try:
            # "100, 100;w=60" (IETF draft): the first number is the value.
            value = float(str(text).split(",")[0].split(";")[0].strip())
        except ValueError:
            return None
        return value if math.isfinite(value) and value >= 0 else None

    limit, remaining, reset = (number(value) for value in raw)
    reset_as = None
    if reset is not None:
        reset_as = "delta"
        if reset >= _EPOCH_FROM:
            reset_as = "epoch"
            value = reset / 1000 if reset >= _EPOCH_FROM * 1000 else reset
            reset = value - now if value >= now else None
    if limit is None and remaining is None and reset is None:
        return None, f"no usable value in the {family}-* headers"
    return {
        "family": family,
        "limit": None if limit is None else int(limit),
        "remaining": None if remaining is None else int(remaining),
        "reset_seconds": reset,
        "reset_as": reset_as,
    }, None


def classify_exception(exc: Exception) -> dict:
    """Classify an exception raised while a request was in flight."""
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_response(exc.response, expects_json=False)
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        # No connection was established, so nothing reached the server.
        return failure(
            Outcome.FAILED, f"Connection failed: {type(exc).__name__}", dispatched=False
        )
    if isinstance(exc, ValueError):  # includes json.JSONDecodeError
        return failure(
            Outcome.UNEXPECTED_RESPONSE,
            "Response could not be decoded; the request was already sent",
            requires_review=True,
        )
    return failure(
        Outcome.UNKNOWN,
        f"Request was sent but completion is unknown: {type(exc).__name__}",
        requires_review=True,
    )
