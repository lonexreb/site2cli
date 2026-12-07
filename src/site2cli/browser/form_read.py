"""Read what a form would post now, in a headless browser, without posting it.

`run --submit --read-with-browser` (issue #127, opt-in): a form that a script
builds has none of the record's values in the page's HTML, so the HTTP path
cannot know them. Here the record's form page is opened in Chromium, the page's
own scripts build the form, and ``new FormData(form)`` says what a submit would
carry. Nothing is clicked and nothing is submitted: the POST itself stays with
the HTTP path.

Imported only when the flag is given; nothing else in a run loads a browser.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from urllib.parse import urlsplit

from site2cli.browser.context import create_browser_context
from site2cli.browser.wait import wait_for_condition
from site2cli.har import _SECRET_NAME
from site2cli.registry import site_key

# ponytail: fixed bounds, and "network idle" as the sign that the script is done
# drawing. A form drawn later, or on a page that never goes idle (polling), is
# read as it is when the time is up. Upgrade: a per-action wait selector.
NAVIGATION_TIMEOUT_MS = 20000
IDLE_TIMEOUT_MS = 10000

MISSING_BROWSER = (
    "--read-with-browser needs Playwright and Chromium, which are not installed."
    " Install them with: pip install 'site2cli[browser]' && playwright install chromium."
    " Nothing was sent."
)

# What the browser would post for the one form whose action is the target, read
# with the page's own FormData (which fires a `formdata` event, and nothing
# else). When no form element posts there, the named controls outside any form
# are read by the same rules (a script that posts by fetch/XHR reads those).
_READ = """(wanted) => {
  const path = (a) => {
    try { return new URL(a, document.baseURI).pathname.replace(/\\/+$/, ''); }
    catch (e) { return null; }
  };
  const forms = [...document.forms].filter((f) =>
    (f.getAttribute('method') || '').toLowerCase() === 'post'
    && path(f.getAttribute('action') || '') === wanted);
  const out = {forms: forms.length, entries: [], files: false, passwords: []};
  if (forms.length === 1) {
    const controls = [...forms[0].elements];
    out.files = controls.some((e) => e.type === 'file');
    out.passwords = controls.filter((e) => e.type === 'password').map((e) => e.name);
    for (const [name, value] of new FormData(forms[0])) {
      if (typeof value === 'string') out.entries.push([name, value]); else out.files = true;
    }
  } else if (forms.length === 0) {
    for (const e of document.querySelectorAll('input[name], select[name], textarea[name]')) {
      const type = (e.type || '').toLowerCase();
      if (e.form || e.matches(':disabled')) continue;
      if (['submit', 'button', 'image', 'reset'].includes(type)) continue;
      if (type === 'file') { out.files = true; continue; }
      if (type === 'password') out.passwords.push(e.name);
      if ((type === 'checkbox' || type === 'radio') && !e.checked) continue;
      if (e.tagName === 'SELECT') {
        for (const o of e.selectedOptions) out.entries.push([e.name, o.value]);
      } else out.entries.push([e.name, e.value]);
    }
  }
  return out;
}"""


async def _read_only(page: Any, site: str) -> None:
    """Let the page send GET requests to its own site, and nothing else.

    Every request the page makes is paused (CDP Fetch, as the stored-header
    scoping does, so each redirect hop passes here too). One that is not a GET,
    or goes to another host or port than ``site``, is failed in the browser and
    never reaches the network: the read cannot write, and neither cookies nor
    `--header` values leave the site. The context-wide route is the same rule
    for a window the page opens.
    """
    # ponytail: assets on another host (a CDN) are blocked too, so a form whose
    # script lives there is not built and the run is refused. Workers are not
    # covered. Upgrade: an allow-list of asset hosts per site.
    def allowed(method: str, url: str) -> bool:
        return method.upper() == "GET" and site_key(url) == site

    async def on_route(route: Any) -> None:
        if allowed(route.request.method, route.request.url):
            await route.fallback()
        else:
            await route.abort("blockedbyclient")

    await page.context.route("**/*", on_route)
    client = await page.context.new_cdp_session(page)
    pending: set[asyncio.Task[None]] = set()

    async def on_paused(event: dict[str, Any]) -> None:
        request = event["request"]
        with contextlib.suppress(Exception):  # the page may already be closed
            if allowed(request["method"], request["url"]):
                await client.send("Fetch.continueRequest", {"requestId": event["requestId"]})
            else:
                await client.send(
                    "Fetch.failRequest",
                    {"requestId": event["requestId"], "errorReason": "BlockedByClient"},
                )

    def schedule(event: dict[str, Any]) -> None:
        task = asyncio.ensure_future(on_paused(event))
        pending.add(task)
        task.add_done_callback(pending.discard)

    client.on("Fetch.requestPaused", schedule)
    await client.send("Fetch.enable", {"patterns": [{"urlPattern": "*"}]})


async def read_form_values(
    url: str, target: str, domain: str
) -> tuple[dict[str, list[str]], str]:
    """``(values, error)``: per field name, what the form on ``url`` that posts to
    ``target`` would send now. ``domain`` is the site's key: its stored cookies
    and headers are used, as on the HTTP path, and only it is contacted.

    Password and secret-named fields are left out of ``values``: a captured
    step never takes them from here (a per-session key is re-read over HTTP).
    With ``error`` set nothing may be sent.
    """
    wanted = urlsplit(target).path.rstrip("/")
    try:
        async with create_browser_context(inject_cookies_for=domain) as (_, _context, page):
            await _read_only(page, site_key(url))
            await page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
            await wait_for_condition(page, "network-idle", IDLE_TIMEOUT_MS)
            landed = page.url
            read = await page.evaluate(_READ, wanted)
    except ImportError:
        return {}, MISSING_BROWSER
    except Exception as exc:
        text = str(exc)
        if "Executable doesn't exist" in text or "playwright install" in text:
            return {}, MISSING_BROWSER
        first = text.splitlines()[0][:200] if text else type(exc).__name__
        return {}, f"The browser could not read the form's page ({first}). Nothing was sent."
    here = urlsplit(url).path
    if site_key(landed) != site_key(url) or urlsplit(landed).path.rstrip("/") != here.rstrip("/"):
        return {}, (
            f"The browser ended on {urlsplit(landed).path}, not the form's page {here}"
            " (a login page?). Nothing was sent."
        )
    if read["files"]:
        return {}, (
            "The form has a file input, which is not supported (a browser posts a file part"
            " even when no file is chosen). Nothing was sent."
        )
    if read["forms"] > 1:
        return {}, (
            f"{read['forms']} forms in the browser post to {wanted}: which one is meant is"
            " not known. Nothing was sent."
        )
    hide = set(read["passwords"])
    values: dict[str, list[str]] = {}
    for name, value in read["entries"]:
        if name not in hide and not _SECRET_NAME.search(name):
            values.setdefault(name, []).append(value)
    if not read["entries"]:
        return {}, (
            f"The browser found no form posting to {wanted} on {here}, and no named control"
            " outside a form. Nothing was sent."
        )
    if not read["forms"]:
        # As for the HTML read of loose controls: a name held with different
        # values is there but not known, which is not the same as absent.
        values = {n: v[:1] if len(set(v)) == 1 else [] for n, v in values.items()}
    return values, ""
