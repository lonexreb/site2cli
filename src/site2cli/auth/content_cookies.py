"""Apply stored cookies to content requests without widening host-only scope."""

from __future__ import annotations

from http.cookiejar import Cookie, DefaultCookiePolicy
from urllib.parse import urlsplit
from urllib.request import Request

import httpx

from site2cli.auth.manager import AuthManager


class _HostOnlyPolicy(DefaultCookiePolicy):
    def set_ok(self, cookie: Cookie, request: Request) -> bool:
        if not super().set_ok(cookie, request):
            return False
        if not cookie.domain_specified:
            host = urlsplit(request.get_full_url()).hostname
            if host is not None:
                cookie.set_nonstandard_attr("site2cli_host_only", host)
        return True

    def return_ok_domain(self, cookie: Cookie, request: Request) -> bool:
        if not cookie.domain_specified:
            expected = cookie.get_nonstandard_attr("site2cli_host_only") or cookie.domain
            host = urlsplit(request.get_full_url()).hostname
            if host is None or host.lower() != expected.lower():
                return False
        return super().return_ok_domain(cookie, request)


def _scope_request(client: httpx.Client | httpx.AsyncClient, request: httpx.Request) -> None:
    # HTTPX copies cookie jars without their policy when building redirects.
    request.headers.pop("cookie", None)
    client.cookies.set_cookie_header(request)


def configure_stored_cookies(client: httpx.Client | httpx.AsyncClient, *domains: str) -> None:
    """Load stored cookies and enforce their scope on every request and redirect."""
    cookie_jar = getattr(client, "cookies", None)
    if not isinstance(cookie_jar, httpx.Cookies):
        return

    auth = AuthManager()
    for domain in dict.fromkeys(domains):
        if domain:
            cookie_jar.update(auth.get_httpx_cookies(domain))
    if not cookie_jar:
        return

    cookie_jar.jar.set_policy(_HostOnlyPolicy())
    if isinstance(client, httpx.AsyncClient):

        async def async_scope_request(request: httpx.Request) -> None:
            _scope_request(client, request)

        client.event_hooks["request"].append(async_scope_request)
    else:

        def sync_scope_request(request: httpx.Request) -> None:
            _scope_request(client, request)

        client.event_hooks["request"].append(sync_scope_request)
