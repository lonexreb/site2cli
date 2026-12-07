"""Interactive discovery (issue #12): a person drives the page, no LLM.

`discover URL --interactive` runs `InteractiveSession.run` as the capture's
interaction callback. Each prompt lists the page's interactive elements from
the accessibility tree; each performed command reports the API calls it caused.

Commands are read one line at a time through ``InteractiveSession.read`` — the
terminal, or the lines of ``--commands FILE`` (confirmations and the workflow
name are lines of the same file, in the order they are asked).

Steps are collected with the step cache's ``StepTrace``, so the write and
secret rules and the selectors are the ones a Tier 2 replay already relies on.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urljoin, urlsplit

from rich.markup import escape

from site2cli.browser.a11y import (
    A11yNode,
    A11yUnavailableError,
    Revealed,
    ask_nodes,
    extract_a11y_tree,
    locator_for_node,
)
from site2cli.config import get_config
from site2cli.content.captured_forms import (
    _SLASH,
    CSRF_HEADER,
    FormPost,
    _relative,
    _short,
    build,
    cleared_fields,
    group_posts,
    hidden_inputs,
    id_name,
    literal_ids,
    meta_sources,
    multi_select_edits,
    parse_multipart,
    prechecks,
    step_changes,
)
from site2cli.content.tables import _PASSWORD_FIELD
from site2cli.discovery.analyzer import _normalize_path
from site2cli.discovery.spec_generator import make_unique_operation_ids
from site2cli.har import _SECRET_NAME
from site2cli.models import (
    CaptureStats,
    EndpointInfo,
    ParameterInfo,
    SiteAction,
    SiteEntry,
    Tier,
    WorkflowStep,
)
from site2cli.outcome import Outcome
from site2cli.registry import site_key
from site2cli.tiers.cached_workflow import WorkflowRecorder, fill_exactly, save_workflow
from site2cli.tiers.step_cache import STABLE_ID_JS, StepTrace, _click_may_write

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page
    from rich.console import Console

    from site2cli.discovery.capture import TrafficCapture
    from site2cli.registry import SiteRegistry

# ponytail: a per-session key in a path is recognised as 16+ hex digits (a form
# key, a URL secret); one in another alphabet stays literal in `expect`.
_SESSION_KEY = re.compile(r"[0-9A-Fa-f]{16,}")
_MAY_LOAD = "it may only load data: register it only if this step saved something"
PAGE_SIZE = 20
# Issue #133: a bulk-edit page lists 42 checkboxes all named "Change", each next to
# an input that is disabled until its box is ticked.
# A disabled control of these roles is listed, marked "(disabled)"; a disabled
# button or link still is not.
_FORM_ROLES = frozenset({
    "textbox", "searchbox", "spinbutton", "combobox", "listbox", "checkbox", "radio",
    "switch", "slider",
})
MAX_HINTS = 300
# What tells apart elements that share a role and a name: the control's `name`,
# else its id unless it looks generated, else the text of the nearest label,
# legend, heading or row header before it.
# ponytail: that text is looked for in at most 5 ancestors, stopping at the row,
# fieldset or form; in a row without one, the row's first cell is taken. A label
# laid out after the control, or in another row (a column header), is not found,
# and two elements may still get the same hint. Asked for at most MAX_HINTS
# elements per read. Upgrade: aria-describedby, column headers.
_HINT_JS = "function(own) {" + STABLE_ID_JS + r"""
  const el = this;
  const name = el.getAttribute('name');
  if (name) return name;
  if (stableId(el.id)) return el.id;
  const text = (e) => (e.innerText ?? e.textContent ?? '').replace(/\s+/g, ' ').trim();
  const mine = new Set(el.labels || []);
  let scope = el.parentElement;
  for (let up = 0; scope && up < 5; up++, scope = scope.parentElement) {
    const before = [...scope.querySelectorAll(
      'label, legend, h1, h2, h3, h4, h5, h6, th, [role=rowheader], [role=heading]'
    )].filter((c) => !c.contains(el) && (c.compareDocumentPosition(el) & 4) && text(c)
      && text(c) !== own && !(mine.has(c) && own.includes(text(c))));
    if (before.length) return text(before[before.length - 1]);
    if (scope.matches('tr')) {
      const cell = scope.cells[0];
      return cell && !cell.contains(el) ? text(cell) : '';
    }
    if (scope.matches('fieldset, [role=row], form, body')) break;
  }
  return '';
}"""
# The one enabled checkbox, radio or switch nearest a disabled control: in its
# row, fieldset or one of 5 ancestors.
# ponytail: a guess from position, said as "likely"; nothing is named when the
# nearest ancestor holding one holds several, or when the enabler is a select, a
# button or outside the row or fieldset.
_ENABLER_JS = """function() {
  let scope = this.parentElement;
  for (let up = 0; scope && up < 5; up++, scope = scope.parentElement) {
    const found = [...scope.querySelectorAll(
      'input[type=checkbox], input[type=radio], [role=checkbox], [role=switch]'
    )].filter((c) => c !== this && !c.disabled && c.getAttribute('aria-disabled') !== 'true');
    if (found.length) return found.length === 1 ? found[0] : null;
    if (scope.matches('tr, fieldset, [role=row], form, body')) break;
  }
  return null;
}"""
# Issue #133: the list shows what a control holds. Boxes whose value is shown, and
# what is asked of each one that has a value, to apply the rule `fill` hides by.
_VALUE_ROLES = frozenset({"textbox", "searchbox", "spinbutton", "combobox"})
# A <select> holds one of its own options, never typed text: it has no secret.
# The value comes back with the type and names, so the value listed is the one
# the secret check was made for (a page may rename and empty a box in between).
_SECRET_JS = """function() {
  if (this.tagName === 'SELECT')
    return '\\n\\n' + [...this.selectedOptions].map((o) => o.label).join(', ');
  return (this.getAttribute('type') || '').toLowerCase() + '\\n'
    + [this.getAttribute('name'), this.id, this.getAttribute('autocomplete')]
      .filter(Boolean).join(' ') + '\\n' + (this.value ?? this.innerText ?? '');
}"""
MAX_VALUE = 40
MASK = "********"
HELP = (
    "Commands: N (click element N) | fill N TEXT | select N VALUE[,VALUE...] | go URL | back |"
    " more | find TEXT | list | done (save what was discovered) | quit (save nothing)"
)


class QuitSession(Exception):  # noqa: N818 - a way out, not an error
    """The user left the session: nothing is to be saved."""


@dataclass
class InteractiveSession:
    capture: TrafficCapture
    start_url: str
    read: Callable[[str], str | None]  # one line per call; None at the end of input
    console: Console
    scripted: bool = False  # lines come from a file: show them in the transcript
    read_secret: Callable[[str], str | None] | None = None  # hidden prompt on a terminal
    trace: StepTrace = field(default_factory=StepTrace)
    typed_secrets: set[str] = field(default_factory=set)
    # Of those, values typed into a box that could not be inspected (issue #148):
    # hidden and never stored like a secret, but no proof that any field is one.
    uninspected: set[str] = field(default_factory=set)
    final_path: str | None = None
    form_posts: list[FormPost] = field(default_factory=list)  # form POSTs of text fields seen
    _multipart: list[str] = field(default_factory=list)  # paths of those with a file part
    _notices: list[str] = field(default_factory=list)  # POSTs seen but not offered, and why
    _confirmed_write: bool = False  # a click the user confirmed as a write is in progress
    _navigated: bool = False  # the current step has requested a new document
    _options: dict[int, list[A11yNode]] = field(default_factory=dict)  # listbox index -> options
    _posts_reported: int = 0
    _steps: int = 0  # clicks confirmed as writes so far: a form POST belongs to the last one
    _write_clicks: dict[int, WorkflowStep] = field(default_factory=dict)  # ... -> its saved step
    _landed: dict[int, str] = field(default_factory=dict)  # ... -> the path it navigated to
    _sent: dict[int, str] = field(default_factory=dict)  # ... -> its last non-GET request
    _click_doc: dict[int, int] = field(default_factory=dict)  # ... -> the document it was made in
    _doc: int = 0  # documents the page has asked for so far
    _moving: bool = False  # the step in progress is a `go`, a `back` or a click
    _before: str = ""  # the page the current step was performed on
    _page_html: str | None = None  # ... as read over HTTP before a confirmed click
    _metas: list[tuple[str, str]] | None = None  # ... its meta tags in the browser then (#133)
    _edited: set[str] = field(default_factory=set)  # control names set in this document (#127)
    _unnamed: list[str] = field(default_factory=list)  # ... controls set that have no name
    _clicks: list[str] = field(default_factory=list)  # ... confirmed clicks made in it
    _password_names: set[str] = field(default_factory=set)
    _items: list[A11yNode] = field(default_factory=list)
    _hints: dict[int, str] = field(default_factory=dict)  # DOM node -> what tells it apart
    _shown: dict[int, str] = field(default_factory=dict)  # DOM node -> the value it may list
    _revealed: Revealed = field(default_factory=Revealed)  # what each page showed at first
    _offset: int = 0
    _reported: int = 0
    _kept_reported: int = 0  # responses counted in a step line so far
    _unread: int = 0  # ... of which the body had not been read at the last report

    def _say(self, text: str) -> None:
        text = self._clean(text)
        self.console.print(text, soft_wrap=True, highlight=False)

    def read_answer(self, prompt: str, *, secret: bool = False, show: bool = True) -> str | None:
        reader = self.read_secret if secret and self.read_secret else self.read
        answer = reader(prompt)
        if self.scripted and show and answer is not None:
            self._say(escape(f"{prompt}{MASK if secret else answer}"))
        return answer

    async def _ask(self, prompt: str, *, secret: bool = False, show: bool = True) -> str | None:
        # In a thread: the capture's CDP handlers keep running while the user thinks.
        # A daemon thread, not the loop's executor: Ctrl-C cannot unblock input(),
        # and an executor thread would be joined at exit, waiting for Enter.
        loop = asyncio.get_running_loop()
        answered: asyncio.Future[str | None] = loop.create_future()

        def settle(error: BaseException | None, answer: str | None) -> None:
            if answered.done():
                return
            if error:
                answered.set_exception(error)
            else:
                answered.set_result(answer)

        def work() -> None:
            try:
                answer = self.read_answer(prompt, secret=secret, show=show)
            except BaseException as exc:
                loop.call_soon_threadsafe(settle, exc, None)
            else:
                loop.call_soon_threadsafe(settle, None, answer)

        threading.Thread(target=work, daemon=True, name="site2cli-prompt").start()
        return await answered

    async def _confirm(self, question: str) -> bool:
        answer = await self._ask(f"{question} [y/N] ")
        return (answer or "").strip().lower() in ("y", "yes")

    async def run(self, page: Page) -> None:
        """The capture's interaction callback: prompt until `done` (or raise QuitSession)."""
        # The capture loaded the start page, so this step has succeeded. The
        # router replays from the site's base URL, hence the explicit step.
        self.trace.add("navigate", value=self.start_url)
        self._before = page.url
        page.on("request", self._note_form_post)
        self._say(HELP)
        await self._report(page, "Loading the page")
        await self._list(page)
        while True:
            line = await self._ask("site2cli> ", show=False)
            if line is None:
                self._say("[yellow]Input ended without 'done': leaving without saving.[/yellow]")
                raise QuitSession
            verb, _, rest = line.strip().partition(" ")
            verb, rest = verb.lower(), rest.strip()
            if self.scripted and verb != "fill":  # a fill is shown once its field is known
                self._say(escape(f"site2cli> {line.strip()}"))
            if verb in ("quit", "q", "exit"):
                raise QuitSession
            if verb == "done":
                # A slow page sends its form after the step's wait is over (a save
                # that navigates once a validation call has answered): one more
                # look, so that POST is named, and judged with the step's others.
                # A save may start later still (issue #127): when the last confirmed
                # click has shown no effect yet, the page is given time to go quiet.
                # ponytail: only the last confirmed click is looked at, and a
                # fetch/XHR sent during this wait is still not credited to it (it
                # is outside the click's step); a form POST or navigation is.
                # So may the save a fetch/XHR form POST only checked for (issue #146):
                # a click whose form POSTs so far were all sent by fetch/XHR, and
                # which has not left its page, is waited for the same way.
                # ponytail: this costs a click that saved by fetch/XHR the minimum
                # wait (3 s) at `done`; nothing tells its POST from a pre-check.
                last = self._steps
                mine = [post for post in self.form_posts if post.owner == last]
                if last and last not in self._landed and (
                    all(post.xhr for post in mine) if mine else last not in self._sent
                ):
                    wait = get_config().capture_wait
                    # The bounds of a plain discover: its minimum, and 15 s at most.
                    await self.capture.wait_quiet(page, wait.min_seconds, 15)
                    self._say(
                        "The last confirmed click had shown "
                        + ("only fetch/XHR form POSTs" if mine else "no request of its own")
                        + ": waited for the page to become quiet before the final look."
                    )
                await self._report(page, "Since the last step, the page", final=True)
                self.final_path = unquote(urlsplit(page.url).path)
                return  # the caller scrubs once the capture has finished reading
            if verb == "more":
                self._offset += PAGE_SIZE
                self._show(self._items[self._offset : self._offset + PAGE_SIZE])
            elif verb == "find" and rest:
                # A fresh read (issue #133): a page may add controls later than a
                # step waits (a wizard's next panel), and the list was read then.
                listed = [(n.role, n.name, n.backend_node_id) for n in self._items]
                await self._read(page)
                if listed != [(n.role, n.name, n.backend_node_id) for n in self._items]:
                    self._say(
                        "[yellow]The page has changed since it was listed: these numbers are"
                        " new ('list' shows all).[/yellow]"
                    )
                found = [n for n in self._items if rest.lower() in self._describe(n).lower()]
                self._show(found[:PAGE_SIZE], total=len(found))
            elif verb == "list":
                await self._list(page)
            elif verb == "back":
                if await self._perform(
                    page, lambda: page.go_back(wait_until="domcontentloaded"), moving=True
                ):
                    self.trace.unsupported("back")
                    await self._after(page, "Going back")
            elif verb == "go" and rest:
                await self._go(page, rest)
            elif verb.isdigit() and not rest:
                await self._click(page, verb)
            elif verb in ("fill", "select") and rest:
                await self._type(page, verb, rest)
            else:
                self._say(HELP)

    def _note_form_post(self, request: object) -> None:
        """Keep a form POST the page sends (issue #122): the request itself, since
        a form built by script cannot be rebuilt from the page's HTML."""
        # A form sent by fetch/XHR (issue #127) usually answers with an HTML
        # fragment, which the capture drops as "not an API call": it is kept here.
        # ponytail: an XHR form is kept only during a click the user confirmed as a
        # write, so a page's background POSTs are not offered. A JSON body is an API
        # call, not a form: said, not offered. Upgrade: a JSON write action.
        # What the user edited in the document that sends this request: read before
        # it is forgotten, when the request is that document's way out.
        edited, unclear = set(self._edited), [*self._unnamed, *self._clicks[:-1]]
        leaving_before = self._navigated  # the step had left its page before this request
        try:
            # What a request is evidence of belongs to the last confirmed click made
            # in the document that sent it (issue #138), not to the last click of
            # the session: the page a click opened sends requests of its own.
            owner = max((n for n, doc in self._click_doc.items() if doc == self._doc), default=0)
            if request.is_navigation_request() and request.frame.parent_frame is None:
                self._navigated = True  # the page asked for another document
                # Also when the page leaves long after the click's step was reported
                # (a script on a timer), unless another step is doing the moving.
                if (
                    request.method == "GET"
                    and owner
                    and (self._confirmed_write or not self._moving)
                    and site_key(request.url) == site_key(self.start_url)
                ):
                    self._landed.setdefault(owner, unquote(urlsplit(request.url).path))
                self._doc += 1
                self._edited, self._unnamed, self._clicks = set(), [], []
            xhr = request.resource_type in ("fetch", "xhr")
            leaving = request.is_navigation_request()
            if site_key(request.url) != site_key(self.start_url):
                return
            if (
                owner
                and request.method not in ("GET", "HEAD", "OPTIONS")
                and (leaving or (xhr and self._confirmed_write and not leaving_before))
            ):
                # What a replay waits for when the click caused no form POST and no
                # navigation (issue #127): a save sent as JSON, a file upload. The
                # body is not kept.
                # ponytail: the last such request of the click wins; a page that
                # saves first and then logs or refreshes by another write is
                # expected by the wrong request. Upgrade: ask which one saved.
                self._sent[owner] = f"{request.method} {unquote(urlsplit(request.url).path)}"
            if request.method != "POST" or not (xhr or leaving):
                return
            kind = request.headers.get("content-type") or ""
            path = urlsplit(request.url).path
            if xhr and "json" in kind.lower():
                self._notices.append(
                    f"POST {path} was sent by fetch/XHR with a JSON body: it is not offered as"
                    " a write action (only urlencoded and text-only multipart forms are)."
                )
                return
            if xhr and not self._confirmed_write:
                if "x-www-form-urlencoded" in kind.lower() or "multipart" in kind.lower():
                    self._notices.append(
                        f"POST {path} was sent by fetch/XHR outside a confirmed click:"
                        " it is not offered as a write action."
                    )
                return
            if xhr and self._navigated:
                # Sent by the page the confirmed click opened, while it loaded,
                # not by the click (issue #133): a page's own loading call. A
                # script that only changes the address (pushState) requests no
                # document, so its POST is still the click's.
                # ponytail: a POST the old page sends after it has started to leave
                # (in an unload handler) is refused too. Upgrade: the initiator.
                if "x-www-form-urlencoded" in kind.lower() or "multipart" in kind.lower():
                    self._notices.append(
                        f"POST {path} was sent by fetch/XHR by the page the click opened,"
                        " not by the click: it is not offered as a write action."
                    )
                return
            multipart = "multipart" in kind.lower()
            if multipart:
                try:
                    body = request.post_data
                except Exception:  # a binary body is not text
                    body = None
                parsed = parse_multipart(kind, body)
                if parsed is None:
                    self._multipart.append(urlsplit(request.url).path)
                    return
                pairs, empty_files = parsed
            elif "x-www-form-urlencoded" in kind.lower():
                pairs = parse_qsl(request.post_data or "", keep_blank_values=True)
            else:
                return
            if not multipart:
                empty_files = []
            self.form_posts.append(
                FormPost(
                    page=self._before,
                    url=request.url,
                    pairs=pairs,
                    password_names=set(self._password_names),
                    multipart=multipart,
                    empty_files=empty_files,
                    xhr=xhr,
                    requested_with=xhr and "x-requested-with" in request.headers,
                    step=self._steps,
                    owner=owner,
                    page_html=self._page_html,
                    edited=edited,
                    unclear=unclear,
                    metas=self._metas,
                    headers={
                        k.lower(): v
                        for k, v in request.headers.items()
                        if xhr and CSRF_HEADER.search(k)
                    },
                )
            )
        except Exception:
            self.trace.problems.append("a form POST could not be read")

    async def _go(self, page: Page, where: str) -> None:
        target = urljoin(page.url, where)
        if urlsplit(target).scheme not in ("http", "https") or site_key(target) != site_key(
            self.start_url
        ):
            self._say(
                f"[red]Not opened:[/red] {escape(target)} is not on {site_key(self.start_url)};"
                " this session captures one site."
            )
            return
        timeout = get_config().browser.timeout_ms
        if await self._perform(
            page,
            lambda: page.goto(target, wait_until="domcontentloaded", timeout=timeout),
            moving=True,
        ):
            self.trace.add("navigate", value=target)
            await self._after(page, f"Opening {target}")
        else:
            self.trace.problems.append("a navigation failed")

    async def _target(self, page: Page, number: str) -> tuple | None:
        if not number.isdigit() or not 1 <= int(number) <= len(self._items):
            self._say(f"[red]No element {escape(number)}.[/red] {HELP}")
            return None
        node = self._items[int(number) - 1]
        try:
            locator = await locator_for_node(page, node)
            # "clickable" is this tool's word for a role-less element: no role selector.
            role = None if node.role == "clickable" else (node.role, node.name)
            info = await self.trace.inspect(locator, role=role)
        except Exception:
            self._say("[yellow]The page changed since it was listed; listing it again.[/yellow]")
            await self._list(page)
            return None
        return node, locator, info

    async def _disabled(self, page: Page, node: A11yNode, locator: Locator) -> bool:
        """Refuse a step on a control that is disabled now, naming what likely enables it."""
        try:
            if not await locator.is_disabled(timeout=1000):
                return False
        except Exception:
            return False  # not readable: the step itself reports what is wrong
        try:
            enabler = (await ask_nodes(page, [node], _ENABLER_JS, element=True))[0]
        except Exception:
            enabler = None  # refused all the same, without the suggestion
        text = f"[red]Not performed:[/red] {escape(self._named(node, mark=False))} is disabled."
        for at, item in enumerate(self._items, 1):
            if enabler is not None and item.backend_node_id == enabler:
                text += (
                    f" [{at}] {escape(self._named(item))} in the same row or group is likely"
                    " what enables it: click that first."
                )
        self._say(text)
        return True

    async def _click(self, page: Page, number: str) -> None:
        target = await self._target(page, number)
        if not target:
            return
        node, locator, info = target
        if await self._disabled(page, node, locator):
            return
        # An element that could not be inspected is no evidence of a read.
        may_write = info is None or _click_may_write(info)
        if may_write and not await self._confirm(
            f"Clicking {_label(node)} may submit or change something. Click it?"
        ):
            self._say("Not clicked.")
            return
        # Read before the step: a form that can be submitted once (ship an order)
        # is gone from its page afterwards, and registration needs that page (#127).
        self._page_html = await _read_before(page.url) if may_write else None
        self._metas = None
        if may_write:
            try:
                # A token the page keeps in a meta tag, as its script will read it.
                found = await page.evaluate(
                    "() => [...document.querySelectorAll('meta[name]')]"
                    ".map(e => [e.name, e.content])"
                )
                self._metas = [(str(name), str(content)) for name, content in found]
            except Exception:
                pass  # judged by the page as read over HTTP instead
        self._confirmed_write = may_write
        self._steps += may_write
        if may_write:
            self._click_doc[self._steps] = self._doc
            # All but the last of a document's confirmed clicks may have been an
            # edit through a control that is no form field (a drawn switch, #127).
            self._clicks.append(_label(node))
        said: list[str] = []

        async def act() -> None:
            said.append(await _click(locator, info))

        switch = bool(info and info["tag"] == "input" and info["type"] in ("checkbox", "radio"))
        try:
            # Noted before the click: a switch that saves on change sends its form
            # POST before the click returns, and that POST must know of the edit.
            done = await self._edit(page, act, info, node, moving=True) if switch else (
                await self._perform(page, act, moving=True)
            )
            if done:
                if switch and may_write and self._clicks:
                    self._clicks.pop()  # an edit that is known, not an unclear click
                recorded = len(self.trace.steps)
                if said[0]:
                    self._say(said[0])
                if info and info["tag"] == "input" and info["type"] in ("checkbox", "radio"):
                    # Saved as the state the switch was left in, not as a click: a
                    # replay on a record already in that state must not flip it.
                    try:
                        state = await locator.is_checked(timeout=1000)
                    except Exception:
                        state = None
                    if state is None:
                        self.trace.problems.append(
                            "the state a switch was left in could not be read"
                        )
                    else:
                        self.trace.add(
                            "check",
                            info=info,
                            value=str(state).lower(),
                            description=_label(node),
                            resolve=True,
                        )
                else:
                    self.trace.add("click", info=info, description=_label(node), resolve=True)
                if may_write and len(self.trace.steps) > recorded:
                    self._write_clicks[self._steps] = self.trace.steps[-1]
                await self._after(page, f"Clicking {_label(node)}")
        finally:
            self._confirmed_write = False

    async def _type(self, page: Page, verb: str, rest: str) -> None:
        number, _, text = rest.partition(" ")
        target = await self._target(page, number)
        if not target:
            return
        node, locator, info = target
        if await self._disabled(page, node, locator):
            return
        secret = info is None or info["type"] == "password" or bool(
            _SECRET_NAME.search(info["names"])
        )
        if not text and secret and verb == "fill":
            text = await self._ask(f"Value for {_label(node)} (hidden): ", secret=True) or ""
        if not text:
            self._say(HELP)
            return
        if info is None and text not in self.typed_secrets:
            self.uninspected.add(text)
        elif info is not None and secret:
            self.uninspected.discard(text)  # typed into a known password box as well
        if secret:
            self.typed_secrets.add(text)
        if self.scripted and verb == "fill":
            self._say(escape(f"site2cli> fill {number} {MASK if secret else text}"))
        if info is None:
            self._say(
                f"[yellow]{escape(_label(node))} could not be inspected because the page was"
                " changing, so it is not known whether it is a password box: what was typed is"
                " not shown and not saved.[/yellow]"
            )
        told: list[str] = []

        async def fill(value: str, timeout: int) -> None:
            retyped, held = await fill_exactly(page, locator, value, timeout)
            if retyped and held == value:
                told.append(
                    "The page's script changed the box while it was filled; its text was"
                    " selected and typed again, and it now holds exactly the given text."
                )
            elif retyped:
                told.append(
                    "The box does not hold the given text: the page's script rewrites what is"
                    " typed." + ("" if secret else f" It now holds {held!r}.")
                )

        act = fill if verb == "fill" else locator.select_option
        chosen: object = text
        several = False
        if verb == "select" and node.role == "listbox":
            # ponytail: on a list, a comma separates options, so an option whose
            # own text has a comma cannot be named. Upgrade: quoting.
            chosen = [part.strip() for part in text.split(",") if part.strip()]
            native = info is not None and info["tag"] == "select"
            several = len(chosen) != 1 or not native
            if not native:
                options = self._options.get(node.index, [])
                unknown = [c for c in chosen if c not in {o.name for o in options}]
                if unknown:
                    self._say(
                        f"[red]No option {escape(', '.join(unknown))}[/red]"
                        f" in {escape(_label(node))}."
                    )
                    return

                # ponytail: a role=listbox has no select_option: each option whose
                # state must change is clicked, which is how most toggle. One driven
                # by the keyboard only is not handled.
                async def act(names: list[str], timeout: int) -> None:
                    for option in options:
                        if (option.name in names) != bool(option.selected):
                            await (await locator_for_node(page, option)).click(timeout=timeout)

        if await self._edit(page, lambda: act(chosen, timeout=5000), info, node):
            if several:
                # ponytail: a replayed 'select' step takes one value of a <select>.
                self.trace.unsupported("select of several options")
            else:
                # For a password or credential field this records no value, only
                # the reason the steps cannot be saved.
                self.trace.add(verb, info=info, value=text, description=_label(node), resolve=True)
            if told:
                self._say(escape(told[0]))
            await self._after(page, f"{verb.capitalize()} on {_label(node)}")

    async def _edit(
        self,
        page: Page,
        act: Callable[[], Awaitable[object]],
        info: dict | None,
        node: A11yNode,
        *,
        moving: bool = False,
    ) -> bool:
        """Perform a step that sets a control, remembering which: what it posts is
        the session's edit, not the record's value (issue #127). Remembered before
        the step, since the page may post the form while it runs, and forgotten
        again when the step fails."""
        kept = set(self._edited), list(self._unnamed)
        name = (info or {}).get("name")
        if name:
            self._edited.add(name)
        else:
            self._unnamed.append(_label(node))
        done = await self._perform(page, act, moving=moving)
        if not done:
            self._edited, self._unnamed = kept
        return done

    async def _perform(
        self, page: Page, act: Callable[[], Awaitable[object]], *, moving: bool = False
    ) -> bool:
        self._before = page.url
        self._navigated = False
        self._moving = moving
        try:
            await act()
        except Exception as exc:
            first = (str(exc).splitlines() or [""])[0][:200]  # the call log may quote the value
            self._say(f"[red]Not performed:[/red] {escape(f'{type(exc).__name__}: {first}')}")
            await self._list(page)
            return False
        return True

    async def _after(self, page: Page, what: str) -> None:
        await self._report(page, what)
        await self._list(page)
        self._moving = False

    async def _report(self, page: Page, what: str, *, final: bool = False) -> None:
        """Say which API-like exchanges were captured since the previous report
        (``final``: only when there is something to say)."""
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass  # a page that never goes idle still gets the bounded wait below
        # ponytail: a call the page makes later than this (about 3 s) is reported
        # with the next step; per-request initiator tracking would attribute it exactly.
        for _ in range(20):
            before = (self.capture.stats.seen, len(self.capture.exchanges))
            await page.wait_for_timeout(150)
            now = (self.capture.stats.seen, len(self.capture.exchanges))
            # A kept response is appended only once its body has been read.
            if now == before and now[1] >= self.capture.stats.kept:
                break
        new = self.capture.exchanges[self._reported :]
        self._reported = len(self.capture.exchanges)
        # A call is counted when its response arrives, not when its body has been
        # read: a page that navigates right after a fetch answers can leave that
        # read unfinished past the wait above, and the line then said 0 (PR #130).
        count = self.capture.stats.kept - self._kept_reported
        self._kept_reported = self.capture.stats.kept
        late = min(len(new), self._unread)  # read only now: counted with an earlier step
        self._unread = max(self.capture.stats.kept - len(self.capture.exchanges), 0)
        calls: dict[str, int] = {}
        for ex in new:
            key = f"{ex.request.method} {urlsplit(ex.request.url).path}"  # no query: may be secret
            calls[key] = calls.get(key, 0) + 1
        # A post that only checked what a later one of the same confirmed click
        # saves is not offered (issue #127). The later one may arrive after that
        # step's report, so the whole session's posts are looked at each time, and
        # a pre-check found only now is said now.
        found = prechecks(self.form_posts)
        start = self._posts_reported
        step = self.form_posts[start:]
        checks = [found.get(start + i) for i in range(len(step))]
        earlier = [(self.form_posts[i], real) for i, real in found.items() if i < start]
        self.form_posts[:] = [p for i, p in enumerate(self.form_posts) if i not in found]
        offered = checks.count(None)
        if final and not (count or new or step or self._multipart or self._notices):
            return
        self._say(
            f"{escape(what)} caused {count} API call(s)"
            + (f" and {offered} form POST" if offered else "")
            + (":" if new or step or self._unread else ".")
        )
        for key, times in calls.items():
            self._say(f"  [bold]{escape(key)}[/bold]" + (f" x{times}" if times > 1 else ""))
        if late:
            self._say(f"  [dim]({late} of these answered an earlier step)[/dim]")
        if self._unread:
            self._say(
                f"  [dim]{self._unread} response(s) not read yet: named with a later step[/dim]"
            )
        for post, real in [*earlier, *zip(step, checks)]:
            self._say(
                f"  [bold]Form POST {escape(urlsplit(post.url).path)}[/bold]"
                f" ({len(post.pairs)} fields{', multipart' * post.multipart}"
                + (f", {len(post.empty_files)} empty file field" if post.empty_files else "")
                + f"{', sent by fetch/XHR' * post.xhr})"
                + (
                    " was seen and skipped: a pre-check of the form POST to"
                    f" {escape(urlsplit(real.url).path)}"
                    if real
                    else ": offered as a write action at 'done'" + f" ({_MAY_LOAD})" * post.xhr
                )
                + (
                    " (it was sent in an earlier step; the POST it checked for came later)"
                    if (post, real) in earlier
                    else ""
                )
            )
        self._posts_reported = len(self.form_posts)
        for path in self._multipart:
            self._say(
                f"  [yellow]Form POST {escape(path)} carries a file upload:[/yellow]"
                " it cannot be registered as a write action; only text fields are replayed"
                " (uploading a file is not supported; a file field left empty is)."
            )
        self._multipart.clear()
        for notice in self._notices:
            self._say(f"  [yellow]{escape(notice)}[/yellow]")
        self._notices.clear()
        if site_key(page.url) != site_key(self.start_url):
            self._say(
                f"[yellow]Now on {escape(site_key(page.url))}: only {site_key(self.start_url)}"
                " is captured. Use 'back'.[/yellow]"
            )

    async def _list(self, page: Page) -> None:
        await self._read(page)
        try:
            title = await page.title()
        except Exception:
            title = ""
        self._say(f"\n[bold]{escape(_clean(title))}[/bold]  {escape(page.url)}")
        self._show(self._items[:PAGE_SIZE])

    async def _read(self, page: Page) -> None:
        """Read the page's elements now: what `N` and `find` refer to from here on."""
        try:
            nodes = await extract_a11y_tree(page, max_depth=50, revealed=self._revealed)
        except A11yUnavailableError as exc:
            nodes = []
            self._say(f"[red]The page's elements could not be read:[/red] {escape(str(exc))}")
        # In page order, so a row's disabled input sits next to the box that enables
        # it and keeps its number once enabled.
        self._items = [
            n
            for n in nodes
            if n.index is not None
            and n.role != "option"
            and (not n.disabled or n.role in _FORM_ROLES)
        ]
        shared = Counter((n.role, n.name) for n in self._items)
        same = [
            n
            for n in self._items
            if shared[(n.role, n.name)] > 1 and n.backend_node_id is not None
        ][:MAX_HINTS]
        self._hints = {}
        if same:
            try:
                hints = await ask_nodes(page, same, _HINT_JS)
            except Exception:
                hints = []  # the page is moving on: listed without hints
            self._hints = {n.backend_node_id: _clean(h) for n, h in zip(same, hints) if h}
        # ponytail: checked and expanded come from the tree just read, and it says
        # which controls hold a value. The
        # tree does not say a box is a password or what it is named, so the boxes
        # that hold a value are asked for type, names and value in one batch (one CDP
        # session, at most MAX_HINTS boxes); one not asked or not answered is
        # listed as "(hidden)". A dropdown is asked too: one that takes typed text
        # (an input with a list) is a box like any other.
        filled = [
            n
            for n in self._items
            if n.role in _VALUE_ROLES and n.value and n.backend_node_id is not None
        ][:MAX_HINTS]
        self._shown = {}
        if filled:
            try:
                kinds = await ask_nodes(page, filled, _SECRET_JS)
            except Exception:
                kinds = []  # the page is moving on: values stay hidden
            for node, kind in zip(filled, kinds):
                if isinstance(kind, str):
                    kind, _, rest = kind.partition("\n")
                    names, _, value = rest.partition("\n")
                    if kind != "password" and not _SECRET_NAME.search(names):
                        self._shown[node.backend_node_id] = value
        self._offset = 0
        self._options = {}
        for at, node in enumerate(nodes):
            if node.role == "listbox" and node.index is not None:
                inside = []
                for later in nodes[at + 1 :]:
                    if later.level <= node.level:
                        break
                    inside.append(later)
                self._options[node.index] = [n for n in inside if n.role == "option"]
        try:
            # The names of this page's password inputs, for a form POST made from it.
            self._password_names = set(
                await page.evaluate(
                    "() => [...document.querySelectorAll('input[type=password]')].map(e => e.name)"
                )
            )
        except Exception:
            self._password_names = set()

    def _show(self, items: list[A11yNode], total: int | None = None) -> None:
        for node in items:
            self._say(f"  [{self._items.index(node) + 1}] {escape(self._describe(node))}")
        total = len(self._items) if total is None else total
        if not items:
            self._say("  (no elements)" if not total else "  (no more elements)")
        if total > len(items):
            self._say(
                f"  {len(items)} of {total} shown: 'more' for the next, 'find TEXT' to filter"
            )

    def _named(self, node: A11yNode, *, mark: bool = True) -> str:
        """The element's label, with its hint when others share its role and name."""
        hint = self._hints.get(node.backend_node_id or 0)
        return (
            _label(node)
            + (f" ({hint})" if hint else "")
            + (" (disabled)" if mark and node.disabled else "")
        )

    def _describe(self, node: A11yNode) -> str:
        """The element as listed, with its state: a list of options also names
        them (* = chosen)."""
        if node.role != "listbox":
            return self._named(node) + self._state(node)
        # ponytail: the first 30 options; a longer list is cut with "...".
        options = self._options.get(node.index, [])
        names = [("*" if o.selected else "") + _clean(o.name) for o in options[:30]]
        return (
            f"{self._named(node)} (options: {', '.join(names)}{', ...' * (len(options) > 30)};"
            " 'select N A,B' chooses exactly A and B)"
        )

    def _state(self, node: A11yNode) -> str:
        """What the control holds now, where it holds anything (issue #133)."""
        state = ""
        if node.role in ("checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"):
            if node.mixed or node.checked is not None:
                state += " [-]" if node.mixed else " [x]" if node.checked else " [ ]"
        elif node.role in _VALUE_ROLES and node.value:
            value = self._shown.get(node.backend_node_id or 0)
            if value is None:
                state += " = (hidden)"
            elif value:
                # A typed secret is masked whole, before the value is cut.
                value = "".join(ch for ch in str(self._clean(value)) if ch.isprintable())
                cut = "\u2026" if len(value) > MAX_VALUE else ""
                state += f' = "{value[:MAX_VALUE]}{cut}"'
        # ponytail: a closed dropdown is the usual case and says nothing.
        if node.expanded or (node.expanded is False and node.role != "combobox"):
            state += " (expanded)" if node.expanded else " (collapsed)"
        return state

    def _clean(self, text: object) -> object:
        # ponytail: finds the value as typed, URL-encoded or JSON-escaped; one the
        # page hashed or base64-ed before sending is not recognised.
        if isinstance(text, str):
            for secret in sorted(self.typed_secrets, key=len, reverse=True):
                for form in (
                    secret,
                    quote(secret, safe=""),
                    quote_plus(secret),
                    json.dumps(secret)[1:-1],
                ):
                    text = text.replace(form, MASK)
        return text

    def scrub_capture(self) -> None:
        """Remove what was typed into a password field from everything that gets saved.

        Call it after ``capture_page_traffic`` has returned: an exchange whose body
        was still being read at `done` is only appended then. The statistics are
        scrubbed too (dropped-request example URLs, page, WebSocket and WebMCP URLs).
        """
        clean = self._clean
        self.capture.stats = CaptureStats.model_validate_json(
            clean(self.capture.stats.model_dump_json())
        )
        for ex in self.capture.exchanges:
            ex.request.url = clean(ex.request.url)
            ex.request.body = clean(ex.request.body)
            ex.response.body = clean(ex.response.body)
            for header in [*ex.request.headers, *ex.response.headers]:
                header.value = clean(header.value)


def _clean(text: str) -> str:
    return "".join(ch for ch in text if ch.isprintable())[:80]


async def _click(locator: Locator, info: dict | None) -> str:
    """Click the element. Returns ``""``, or what was done in place of the click.

    A switch is often a checkbox the page hides (clipped, transparent or moved
    off-screen) under a styled label (issue #127): a click on the checkbox never
    lands, because the label takes it or the box cannot be scrolled into view.
    A person clicks the label, so that is done; only a checkbox or radio with
    no label that can be clicked gets its own click action from script. No
    other element is ever clicked this way.
    """
    if not info or info["tag"] != "input" or info["type"] not in ("checkbox", "radio"):
        await locator.click(timeout=5000)
        return ""
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    async def checked() -> bool | None:
        """The box's state, or ``None`` when the page is moving on and it cannot be read."""
        try:
            return await locator.is_checked(timeout=1000)
        except PlaywrightError:
            return None

    def told(done: str, now: bool | None) -> str:
        if now is None:
            return f"{done} The page moved on before its state could be read."
        state = "on" if now else "off"
        return f"{done} Now {state}." if now != before else f"{done} Its state did not change."

    before = await locator.is_checked()
    # no_wait_after: a click then returns once it is dispatched, so a timeout means
    # it never landed. Waiting for a navigation the click starts would time out
    # after the click, and a second try would switch the box back.
    try:
        # ponytail: 2 s, not 5: a slow but clickable box then takes the label path,
        # which does the same thing.
        await locator.click(timeout=2000, no_wait_after=True)
        return ""
    except PlaywrightTimeout:
        now = await checked()
        if now != before:  # it landed after all, or the page is leaving: no second try
            return told("Clicked.", now)
    labels = await locator.evaluate_handle("el => [...(el.labels || [])]")
    for handle in (await labels.get_properties()).values():
        try:
            await handle.as_element().click(timeout=2000, no_wait_after=True)
        except PlaywrightTimeout:
            now = await checked()
            if now == before:
                continue
        else:
            now = await checked()
        return told("Clicked its label: the box itself is hidden or covered.", now)
    await locator.evaluate("el => el.click()", timeout=2000)
    return told(
        "Set directly: the box is hidden or covered and has no label to click.", await checked()
    )


def _label(node: A11yNode) -> str:
    return f'{node.role} "{_clean(node.name)}"'


def offer_workflow(session: InteractiveSession, registry: SiteRegistry, domain: str) -> None:
    """After `done`: save the performed steps for an action the user names, or say why not."""
    trace, say = session.trace, session._say
    if len(trace.steps) <= 1 and not trace.problems:
        return  # only the opening navigation: nothing to replay
    if trace.problems:
        say(f"Steps not saved as a workflow: {escape(trace.problems[0])}.")
        return
    ask = "Save the performed steps as a workflow? Action name (empty to skip): "
    name = (session.read_answer(ask) or "").strip()
    site = registry.get_site(domain)
    existing = next((a for a in site.actions if a.name == name), None) if site else None
    reason = ""
    if not name:
        reason = "no action name was given"
    elif not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        reason = "an action name may only contain letters, digits, '_', '-' and '.'"
    elif site is None or site.domain != domain:
        reason = f"site {domain} is not registered"
    elif existing and existing.workflow_id:
        reason = f"action '{name}' already has a workflow"
    elif any(step.may_write for step in trace.steps) and (
        session.read_answer(
            "A replay has nobody watching, and these steps may submit or change something"
            " every time. Save the workflow anyway? [y/N] "
        )
        or ""
    ).strip().lower() not in ("y", "yes"):
        reason = "a step may submit or change something and saving was not confirmed"
    if reason:
        say(f"Steps not saved as a workflow: {escape(reason)}.")
        return
    recorder = WorkflowRecorder()
    for step in trace.steps:
        recorder.add_step(step)
    workflow = recorder.build(domain, name)
    workflow.may_write = any(step.may_write for step in workflow.steps)
    try:
        workflow.parameters, path = _parameterize(session)
    except ValueError as unclear:
        say(f"Steps not saved as a workflow: {escape(str(unclear))}.")
        return
    for parameter in workflow.parameters:
        # A write must be told every value: none is taken from this session.
        parameter.required = workflow.may_write
    workflow.expect_path = session.final_path and path(session.final_path)
    save_workflow(workflow, get_config().workflows_dir)
    registry.save_workflow(workflow)
    if existing:
        # An API action keeps its tier; the workflow becomes its fallback.
        registry.set_action_workflow(domain, name, workflow.id, existing.tier)
    else:
        added = SiteAction(
            name=name,
            description="Steps recorded with discover --interactive",
            tier=Tier.WORKFLOW,
            workflow_id=workflow.id,
        )
        registry.add_site(site.model_copy(update={"actions": [added]}))
    say(
        f"Saved {len(workflow.steps)} steps as workflow {workflow.id}"
        + (" [yellow](may write: runs only with --submit)[/yellow]" if workflow.may_write else "")
        + f"  [dim]run: site2cli run {escape(domain)} {escape(name)}"
        + escape("".join(f" {p.name}=<value>" for p in workflow.parameters))
        + f"{' --submit' * workflow.may_write}[/dim]"
    )
    if workflow.parameters:
        say(
            (
                "  Arguments, each required (this session's values, as examples): "
                if workflow.may_write
                else "  Arguments, each optional, with the value of this session as its default: "
            )
            + escape(", ".join(f"{p.name}={p.example}" for p in workflow.parameters))
        )
    waits = [step.expect for step in workflow.steps if step.expect]
    if waits:
        say(f"  A replay fails unless it sees: {escape('; '.join(waits))}")
    elif workflow.may_write:
        say(
            "  [yellow]No form POST, navigation or other write request was seen after a"
            " confirmed click: a replay"
            " cannot tell whether such a click saved anything.[/yellow]"
        )


def _parameterize(
    session: InteractiveSession,
) -> tuple[list[ParameterInfo], Callable[[str], str]]:
    """Turn what the session typed and the record it opened into arguments (issue #138).

    Changes the trace's steps in place and returns the parameters, each with
    the session's value as its default (``example``), and the function that
    templates a path the same way.

    * An id segment of a navigated URL's path (a number, a UUID) is named after
      the word before it, as a captured form action names it (``id_name``):
      ``/edit/id/237/`` -> ``id``, ``/page_id/3/`` -> ``page_id``.
    * The value of a ``fill``, and the state a switch was left in (``check``, a
      true/false argument), is named after its field: the last non-numeric
      bracketed part of the name attribute, else the name, else a stable id
      (``product[price]`` -> ``price``); ``value`` when the field has neither.
    * Names are made unique with ``_2``, ``_3``.
    * A confirmed click gets the form POST it caused (the last one, a pre-check
      left out), else the path it navigated to, else the last non-GET request
      it sent (a JSON save, an upload), as ``expect``; in it a known id is
      ``{name}`` and any other id segment ``{}``.
    """
    # ponytail: an id in a query string stays literal, and so does the value of
    # a `select`. The same id value after the same word is one argument, so two
    # records of one kind opened in one session need different ids to be told
    # apart.
    ids: dict[tuple[str, str], str] = {}
    parameters: list[ParameterInfo] = []

    def add(base: str, default: str) -> str:
        name, n = base, 1
        while any(p.name == name for p in parameters):
            n += 1
            name = f"{base}_{n}"
        parameters.append(ParameterInfo(name=name, location="body", example=default))
        return name

    def path(text: str, new: bool = False) -> str:
        parts = _SLASH.split(text)
        out = list(parts)
        for i, part in enumerate(parts):
            if _normalize_path(f"/{part}") != "/{id}":
                if not new and _SESSION_KEY.fullmatch(part):
                    out[i] = "{}"  # new on every load: a replay posts to another one
                continue
            key = (id_name("".join(parts[:i])), part)
            if key not in ids and new:
                ids[key] = add(key[0], part)
            out[i] = "{" + ids.get(key, "") + "}"
        return "".join(out)

    trace = session.trace
    for step in trace.steps:
        if step.action == "navigate" and step.value:
            url = urlsplit(step.value)
            step.value = url._replace(path=path(url.path, new=True)).geturl()
        elif step.action in ("fill", "check") and step.value is not None:
            field_name = trace.fields.get(id(step), "")
            inner = [p for p in re.findall(r"\[([^\]]*)\]", field_name) if p and not p.isdigit()]
            base = re.sub(r"\W+", "_", inner[-1] if inner else field_name.split("[")[0])
            step.value = "{" + add(base.strip("_") or "value", step.value) + "}"
            step.parameterized = True
            if step.action == "check":
                parameters[-1].param_type = "boolean"
    checks = prechecks(session.form_posts)
    posts = [p for i, p in enumerate(session.form_posts) if i not in checks]
    docs = session._click_doc
    for number, step in session._write_clicks.items():
        mine = [p for p in posts if p.owner == number]
        if mine:
            seen = "POST " + unquote(urlsplit(mine[-1].url).path)
        elif number in session._landed:
            seen = "GET " + session._landed[number]
        elif number in session._sent:
            seen = session._sent[number]
        else:
            continue
        # A script may send its request long after its click. An earlier confirmed
        # click in the same document that showed no effect of its own may be the
        # sender, unless this one submitted the form natively. Nothing on the page
        # tells the two apart, so the person is asked, and "no" saves nothing.
        quiet = [
            session._write_clicks[n].description
            for n in docs
            if n < number
            and docs[n] == docs[number]
            and n in session._write_clicks
            and n not in session._landed
            and n not in session._sent
            and not any(p.owner == n for p in session.form_posts)
        ]
        native = any(step is s for s in trace.certain_writes) and any(not p.xhr for p in mine)
        if quiet and not native:
            answer = session.read_answer(
                f"{seen} followed both {', '.join(quiet)} and {step.description} on the same"
                f" page. Was it sent by {step.description}? [y/N] "
            )
            if (answer or "").strip().lower() not in ("y", "yes"):
                raise ValueError(
                    f"{seen} could have been sent by {' or '.join([*quiet, step.description])},"
                    " clicked on the same page, so a replay could not tell which click saved"
                )
        method, _, where = seen.partition(" ")
        step.expect = f"{method} {path(where)}"
    return parameters, path


async def _read_page(site: SiteEntry, url: str) -> dict:
    """The page at ``url`` as a run will read it: one GET over HTTP, nothing submitted."""
    from site2cli.tiers.direct_api import DirectAPIExecutor

    reads = EndpointInfo(
        method="GET",
        path_pattern=_relative(url),
        response_content_type="text/html",
        html_page={},
    )
    return await DirectAPIExecutor()._execute_http(site, reads, {})


async def _read_before(url: str) -> str | None:
    """The page a confirmed click is about to act on, read over HTTP, or ``None``."""
    # ponytail: not the browser's DOM, although it is at hand: a run reads the page
    # over HTTP, so registration judges page-held fields by what HTTP returns. This
    # costs one extra GET of the page per confirmed click, at most 10 s; a page
    # whose GET itself changes something is not expected. Upgrade: reuse the
    # browser's own document response when it was a plain GET of this URL.
    from site2cli.registry import SiteRegistry

    domain = site_key(url)
    try:
        site = SiteRegistry(get_config().db_path).get_site(domain)
        if site is None or site.domain != domain:
            parts = urlsplit(url)
            site = SiteEntry(domain=domain, base_url=f"{parts.scheme}://{parts.netloc}")
        got = await asyncio.wait_for(_read_page(site, url), timeout=10)
    except Exception:
        return None  # registration then reads the page afterwards, as before
    html = got["data"].get("text") if isinstance(got.get("data"), dict) else None
    if got.get("outcome") != Outcome.SUCCESS.value or not isinstance(html, str):
        return None
    return None if _PASSWORD_FIELD.search(html) else html


async def register_form_post(
    registry: SiteRegistry,
    domain: str,
    base_url: str,
    posts: list[FormPost],
    secrets: set[str],
    *,
    confirm: Callable[[str], bool] | None = None,
    uninspected: set[str] | frozenset[str] = frozenset(),
) -> tuple[SiteAction | None, str]:
    """Register one captured step (one or more posts of it) as a write action.

    The action is named after the POST's target path, so two buttons of one
    page (save, delete) are two actions. An action that already submits to a
    different target under the same path (another query string) is replaced
    only when ``confirm`` says so.

    The form's page is fetched once over HTTP, the way a run will read it (a
    GET; nothing is submitted), to learn which posted fields it holds as hidden
    inputs. The copy read before the step (``FormPost.page_html``) is preferred
    for that, being what the submitted form held, and is all there is when the
    page no longer serves the form after the step (issue #127). Returns the
    action and a note, or ``None`` and why not.

    ``uninspected`` are values typed into a box that could not be inspected
    (issue #148). A field is refused for its own name or type, never for
    posting one: it becomes a required argument and the value is not kept.
    """
    from site2cli.tiers.direct_api import _origin

    uninspected = {s for s in uninspected if s} - secrets  # a known secret stays one

    for post in posts:
        for url in (post.page, post.url):
            # site_key drops the scheme: a form captured on https would be replayed
            # from a relative path on an http base URL, credentials in cleartext.
            if (urlsplit(url).scheme, site_key(url)) != (urlsplit(base_url).scheme, domain):
                return None, (
                    f"Not registered: the form was captured on {_origin(url)}, but the site is"
                    f" registered as {_origin(base_url)}. Run discover on the URL the form is on."
                )
    site = registry.get_site(domain)
    if site is None or site.domain != domain:  # a bare host may resolve to another port's site
        site = SiteEntry(
            domain=domain, base_url=base_url, description=f"Auto-discovered API for {domain}"
        )
    before = posts[0].page_html
    got = await _read_page(site, posts[0].page)
    if got.get("outcome") != Outcome.SUCCESS.value and before is None:
        return None, (
            "Not registered: the form's page could not be read over HTTP"
            f" ({got.get('outcome')}: {got.get('error')})"
        )
    html = got["data"].get("text") if isinstance(got.get("data"), dict) else None
    if got.get("outcome") != Outcome.SUCCESS.value:
        html = before  # the page is gone since the step ran: judged by the copy before it
    if not isinstance(html, str):
        return None, "Not registered: over HTTP the form's page came back without a page."
    if _PASSWORD_FIELD.search(html):
        # ponytail: a form page that itself has a password input is refused too.
        return None, (
            "Not registered: over HTTP the form's page has a password field, so it looks like"
            " a login page (are this site's cookies stored? see: site2cli auth)"
        )
    held = hidden_inputs(html if before is None else before, posts[0].url, posts[0].page)
    meta_fields, meta_headers = meta_sources(posts, html)
    captured, parameters, error = build(posts, held, secrets, meta_fields, uninspected)
    if error:
        return None, f"Not registered: {error}."
    if meta_headers:
        # The one request header a captured action replays from the page (#133).
        captured["meta_headers"] = meta_headers
    if posts[0].requested_with:
        captured["xhr"] = True  # sent with X-Requested-With, and so it is at run time
    path = captured["target"].split("?")[0]
    spec = {
        "select": "",
        "fields": [f["name"] for f in captured["fields"] if f.get("from") != "page"],
        "captured": captured,
    }
    endpoint = EndpointInfo(
        method="POST",
        path_pattern=path,
        parameters=parameters,
        description=f"submit {path}",
        response_content_type="text/html",
        html_form_submit=spec,
    )
    if any(secret and secret in endpoint.model_dump_json() for secret in secrets):
        return None, "Not registered: the request carries a value typed or stored as a secret."
    if any(value in endpoint.model_dump_json() for value in uninspected):
        # ponytail: a plain substring test, so a short value ("9") also matches an
        # id in the path. Upgrade: compare path segments and field names whole.
        return None, (
            "Not registered: a value typed while the page was changing could not be inspected,"
            " and the request carries it where it cannot be left out (its path, a field name"
            " or a field posted more than once)."
        )
    here = [
        a
        for a in site.actions
        if a.endpoint and (a.endpoint.method.upper(), a.endpoint.path_pattern) == ("POST", path)
    ]
    existing = next((a for a in here if (a.endpoint.html_form_submit or {}).get("captured")), None)
    if existing is None and here:
        # ponytail: one write action per page; a static --form-submit action or an
        # API endpoint on the same path is not replaced. Upgrade: a kind suffix.
        return None, f"Not registered: POST {path} is already registered as '{here[0].name}'"
    replaced = ""
    if existing is not None:
        old = existing.endpoint.html_form_submit["captured"]["target"]
        if old != captured["target"]:
            if confirm is None or not confirm(
                f"Action '{existing.name}' already submits to {old}. Replace it with the form"
                f" POST to {captured['target']}? [y/N] "
            ):
                return None, (
                    f"Not registered: action '{existing.name}', which submits to {old}, was kept."
                )
            replaced = f"; it replaced the action that submitted to {old}"
        action = existing.model_copy(update={"endpoint": endpoint})
    else:
        known = [a.endpoint for a in site.actions if a.endpoint]
        name = make_unique_operation_ids([*known, endpoint])[-1]
        if any(a.name == name for a in site.actions):
            return None, f"Not registered: action name '{name}' is already taken on {domain}"
        action = SiteAction(
            name=name,
            description=(
                f"Submits the form captured on {captured['page']} to {path}"
                " (POST; a write: runs only with --submit)"
            ),
            tier=Tier.API,
            endpoint=endpoint,
        )
    others = [a for a in site.actions if a is not existing]
    registry.add_site(site.model_copy(update={"actions": [*others, action]}))
    # ponytail: ids become arguments only from captures of one session; a
    # capture in a later session replaces the action instead of merging into it.
    if captured.get("defaults") or not captured["params"]:
        # A delete or cancel captured once has already happened: say so plainly.
        note = (
            "captured once: the step already ran on this record during the capture, and the"
            " action repeats it for the same record only, which may no longer exist."
            f" Literal ids: {literal_ids(captured)}. Perform the same step on a second record"
            " in one session to turn every id into an argument"
        )
    else:
        records = len({(post.page, post.url) for post in posts})
        note = (
            f"captured for {records} records: {', '.join(captured['params'])} differed and"
            " became required arguments"
        )
    edited = {f["name"] for f in captured["fields"] if f.get("edited")}  # said by _edits_note
    varied = [
        p.name
        for p in parameters
        if p.required and p.name not in captured["params"] and p.name not in edited
    ]
    if varied:
        note += (
            ". Field(s) whose values differed between the captures are required arguments"
            f" too, and no value is kept for them: {', '.join(varied)}"
        )
    partial = [f["name"] for f in captured["fields"] if f.get("optional")]
    if partial:
        note += (
            ". Field(s) not posted in every capture are optional, with no captured value:"
            " sent only when passed, or when the record's own page form holds them: "
            f"{', '.join(partial)}"
        )
    if captured.get("empty_files"):
        note += (
            ". The form has file field(s) left empty in the capture; no file can be given,"
            " and each is sent empty on every run: "
            + ", ".join(name for _, name in captured["empty_files"])
        )
    note += _meta_note(posts, captured, meta_fields)
    unseen = {
        name for post in posts for name, value in post.pairs if any(s in value for s in uninspected)
    }
    return action, (
        note + _edits_note(posts, captured) + _changes_note(posts, html, unseen) + replaced
    )


def _meta_note(posts: list[FormPost], captured: dict, matched: dict[str, str]) -> str:
    """Which field or request header is re-read from which meta tag (issue #133).
    ``matched``: the posted names :func:`meta_sources` found a meta tag for."""
    sources = captured.get("meta_headers") or {}
    read = [
        f'field {f["name"]} from <meta name="{f["meta"]}">'
        for f in captured["fields"]
        if f.get("meta")
    ] + [f'request header {name} from <meta name="{meta}">' for name, meta in sources.items()]
    note = ""
    if read:
        note = f". Re-read from the form's page on every run, never stored: {'; '.join(read)}"
    # A name as the captures line fields up: any number or {parameter} alike.
    held = {
        re.sub(r"\d+|\{[^{}]+\}", "0", f["name"]) for f in captured["fields"] if f.get("meta")
    }
    skipped = sorted(name for name in matched if re.sub(r"\d+", "0", name) not in held)
    if skipped:
        note += (
            f". {', '.join(skipped)} held a meta tag's content, but is not re-read from the"
            " page: not the same meta tag in every capture, or the field is posted more than"
            " once or not in every capture"
        )
    unsent = sorted({name for post in posts for name in post.headers} - set(sources))
    if unsent:
        # ponytail: a CSRF header filled from a script variable, a cookie or a
        # hidden input is not replayed. Upgrade: those sources, one at a time.
        note += (
            f". The POST carried request header(s) {', '.join(unsent)}, whose value is not the"
            " content of one meta tag of the page: a run does not send it"
        )
    return note


def _edits_note(posts: list[FormPost], captured: dict) -> str:
    """Which posted values were the capture session's own edits (issue #127):
    they are no defaults of the action. Also what could not be told."""
    posted = {name: value for post in reversed(posts) for name, value in post.pairs}
    unseen = [f["name"] for f in captured["fields"] if f.get("uninspected")]
    required = [
        f["name"] for f in captured["fields"] if f.get("edited") and f["name"] not in unseen
    ]
    kept = sorted(multi_select_edits(posts))
    note = ""
    if unseen:
        note += (
            ". Field(s) that carried a value typed while the page was changing:"
            f" {', '.join(unseen)}. The box it was typed into could not be inspected, so the"
            " value is not kept: they are required arguments and must be passed on every run"
        )
    if required:
        shown = [
            f"{name} (captured: {_short(posted[name])})" if name in posted else name
            for name in required
        ]
        note += (
            f". Field(s) edited during the capture: {', '.join(shown)}. What the session"
            " chose is not kept as a default: they are required arguments and must be passed"
            " on every run"
        )
    if kept:
        note += (
            f". {', '.join(kept)} was edited, but a multi-select is sent as captured: a field"
            " posted once per chosen option cannot be given as an argument (see"
            " captured_values_sent in the run result)"
        )
    names = {name for post in posts for name, _ in post.pairs}
    lost = sorted(
        {name for post in posts for name in post.edited}
        - names
        - {re.sub(r"\[\d*\]$", "", name) for name in kept}
    )
    unclear = list(dict.fromkeys(label for post in posts for label in post.unclear))
    if lost or unclear:
        said = []
        if unclear:
            said.append(
                f"{', '.join(unclear)} was set or clicked before the save and is no form"
                " control with a name"
            )
        if lost:
            said.append(f"no posted field is named like the edited control {', '.join(lost)}")
        note += (
            ". The session could not tell which fields these steps edited: "
            + "; ".join(said)
            + ". A value they set is sent as captured on every run (see captured_values_sent"
            " in the run result); pass the field to choose another"
        )
    return note


def _changes_note(posts: list[FormPost], html: str, unseen: Iterable[str] = ()) -> str:
    """What the captured step changed on its record, as far as it can be told
    (issue #133): a note only, never a reason not to register."""
    try:
        found, why = step_changes(posts)
    except Exception:
        found, why = {}, "the form's page from before the step could not be read as a form"
    # A "changed" entry is "name (old -> new)": an uninspected value is not repeated.
    found["changed"] = [
        entry.split(" (")[0] if entry.split(" (")[0] in unseen else entry
        for entry in found.get("changed", [])
    ]
    cleared = found.get("cleared", [])
    cleared += [name for name in cleared_fields(posts, html) if name not in cleared]
    said = []
    if cleared:
        said.append(
            f"posted an empty value for {', '.join(cleared)}, which held a value before (on the"
            " form's page, or in an earlier capture of the same record): the captured step"
            " itself may have cleared it on that record"
        )
    if found.get("endings"):
        said.append(
            f"posted {', '.join(found['endings'])} with other line endings only than the form's"
            " page held (a browser sends LF as CRLF, so even an unedited save rewrites the text)"
        )
    if found.get("changed"):
        said.append(
            "posted another value than the form's page held for "
            + ", ".join(found["changed"])
        )
    note = ". Note: the captured step " + "; ".join(said) if said else ""
    if why:
        note += (
            ". What" + " else" * bool(said) + " the captured step changed on the record could"
            f" not be compared: {why}"
        )
    return note


async def offer_form_actions(
    session: InteractiveSession, registry: SiteRegistry, domain: str, base_url: str
) -> list[str]:
    """After `done`: offer each captured form POST as a write action. Returns the names."""
    names: list[str] = []
    secrets = (session.typed_secrets - session.uninspected) | session.trace.secrets
    # Once more over the whole session: a POST may have arrived after the last report.
    checks = prechecks(session.form_posts)
    session.form_posts[:] = [p for i, p in enumerate(session.form_posts) if i not in checks]
    for posts in group_posts(session.form_posts):
        # Masked before it reaches a prompt: a terminal prints the prompt as it is.
        target = session._clean(urlsplit(posts[0].url).path)
        for secret in session.trace.secrets:
            target = target.replace(secret, MASK).replace(quote(secret, safe=""), MASK)
        # Nothing tells a fetch/XHR POST that saves from one that loads data (#133).
        doubt = f" Sent by fetch/XHR, {_MAY_LOAD}." if all(post.xhr for post in posts) else ""
        answer = session.read_answer(
            f"Register the captured form POST {target} as a write action"
            f" (it runs only with --submit)?{doubt} [y/N] "
        )
        if (answer or "").strip().lower() not in ("y", "yes"):
            session._say("Not registered.")
            continue
        action, note = await register_form_post(
            registry,
            domain,
            base_url,
            posts,
            secrets,
            uninspected=session.uninspected,
            confirm=lambda question: (session.read_answer(question) or "").strip().lower()
            in ("y", "yes"),
        )
        if action is None:
            session._say(f"[yellow]{escape(note)}[/yellow]")
            continue
        names.append(action.name)
        # The POST is this write action now: as an API exchange it would also be
        # written to the spec and clients, where nothing asks for --submit.
        urls = {post.url for post in posts if post.xhr}
        if urls:
            session.capture.exchanges[:] = [
                ex
                for ex in session.capture.exchanges
                if ex.request.method.upper() != "POST" or ex.request.url not in urls
            ]
        given = "".join(f"{p.name}=<value> " for p in action.endpoint.parameters if p.required)
        settable = ", ".join(p.name for p in action.endpoint.parameters if not p.required)
        session._say(
            f"[bold green]Registered write action for {escape(domain)}:[/bold green]"
            f" {escape(action.name)} ({escape(note)})"
        )
        session._say(
            f"  run: site2cli run {escape(domain)} {escape(action.name)} {escape(given)}--submit"
            + (f"  [dim]optional: {escape(settable)}[/dim]" if settable else "")
        )
        session._say(
            "  Session fields (a form key, a CSRF token) are read from the page on every run;"
            " each run sends the form once and is never retried."
        )
    return names
