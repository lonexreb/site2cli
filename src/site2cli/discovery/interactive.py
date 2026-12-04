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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import quote, quote_plus, unquote, urljoin, urlsplit

from rich.markup import escape

from site2cli.browser.a11y import (
    A11yNode,
    A11yUnavailableError,
    extract_a11y_tree,
    locator_for_node,
)
from site2cli.config import get_config
from site2cli.har import _SECRET_NAME
from site2cli.models import CaptureStats, SiteAction, Tier
from site2cli.registry import site_key
from site2cli.tiers.cached_workflow import WorkflowRecorder, save_workflow
from site2cli.tiers.step_cache import StepTrace, _click_may_write

if TYPE_CHECKING:
    from playwright.async_api import Page
    from rich.console import Console

    from site2cli.discovery.capture import TrafficCapture
    from site2cli.registry import SiteRegistry

PAGE_SIZE = 20
MASK = "********"
HELP = (
    "Commands: N (click element N) | fill N TEXT | select N VALUE | go URL | back |"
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
    final_path: str | None = None
    _items: list[A11yNode] = field(default_factory=list)
    _offset: int = 0
    _reported: int = 0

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
                self.final_path = unquote(urlsplit(page.url).path)
                return  # the caller scrubs once the capture has finished reading
            if verb == "more":
                self._offset += PAGE_SIZE
                self._show(self._items[self._offset : self._offset + PAGE_SIZE])
            elif verb == "find" and rest:
                found = [n for n in self._items if rest.lower() in _label(n).lower()]
                self._show(found[:PAGE_SIZE], total=len(found))
            elif verb == "list":
                await self._list(page)
            elif verb == "back":
                if await self._perform(page, lambda: page.go_back(wait_until="domcontentloaded")):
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
            page, lambda: page.goto(target, wait_until="domcontentloaded", timeout=timeout)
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
            info = await self.trace.inspect(locator, role=(node.role, node.name))
        except Exception:
            self._say("[yellow]The page changed since it was listed; listing it again.[/yellow]")
            await self._list(page)
            return None
        return node, locator, info

    async def _click(self, page: Page, number: str) -> None:
        target = await self._target(page, number)
        if not target:
            return
        node, locator, info = target
        # An element that could not be inspected is no evidence of a read.
        if (info is None or _click_may_write(info)) and not await self._confirm(
            f"Clicking {_label(node)} may submit or change something. Click it?"
        ):
            self._say("Not clicked.")
            return
        if await self._perform(page, lambda: locator.click(timeout=5000)):
            self.trace.add("click", info=info, description=_label(node), resolve=True)
            await self._after(page, f"Clicking {_label(node)}")

    async def _type(self, page: Page, verb: str, rest: str) -> None:
        number, _, text = rest.partition(" ")
        target = await self._target(page, number)
        if not target:
            return
        node, locator, info = target
        secret = info is None or info["type"] == "password" or bool(
            _SECRET_NAME.search(info["names"])
        )
        if not text and secret and verb == "fill":
            text = await self._ask(f"Value for {_label(node)} (hidden): ", secret=True) or ""
        if not text:
            self._say(HELP)
            return
        if secret:
            self.typed_secrets.add(text)
        if self.scripted and verb == "fill":
            self._say(escape(f"site2cli> fill {number} {MASK if secret else text}"))
        act = locator.fill if verb == "fill" else locator.select_option
        if await self._perform(page, lambda: act(text, timeout=5000)):
            # For a password or credential field this records no value, only
            # the reason the steps cannot be saved.
            self.trace.add(verb, info=info, value=text, description=_label(node), resolve=True)
            await self._after(page, f"{verb.capitalize()} on {_label(node)}")

    async def _perform(self, page: Page, act: Callable[[], Awaitable[object]]) -> bool:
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

    async def _report(self, page: Page, what: str) -> None:
        """Say which API-like exchanges were captured since the previous report."""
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
        calls: dict[str, int] = {}
        for ex in new:
            key = f"{ex.request.method} {urlsplit(ex.request.url).path}"  # no query: may be secret
            calls[key] = calls.get(key, 0) + 1
        self._say(f"{escape(what)} caused {len(new)} API call(s)" + (":" if new else "."))
        for key, count in calls.items():
            self._say(f"  [bold]{escape(key)}[/bold]" + (f" x{count}" if count > 1 else ""))
        if site_key(page.url) != site_key(self.start_url):
            self._say(
                f"[yellow]Now on {escape(site_key(page.url))}: only {site_key(self.start_url)}"
                " is captured. Use 'back'.[/yellow]"
            )

    async def _list(self, page: Page) -> None:
        try:
            nodes = await extract_a11y_tree(page, max_depth=50)
        except A11yUnavailableError as exc:
            nodes = []
            self._say(f"[red]The page's elements could not be read:[/red] {escape(str(exc))}")
        self._items = [
            n for n in nodes if n.index is not None and n.role != "option" and not n.disabled
        ]
        self._offset = 0
        try:
            title = await page.title()
        except Exception:
            title = ""
        self._say(f"\n[bold]{escape(_clean(title))}[/bold]  {escape(page.url)}")
        self._show(self._items[:PAGE_SIZE])

    def _show(self, items: list[A11yNode], total: int | None = None) -> None:
        for node in items:
            self._say(f"  [{self._items.index(node) + 1}] {escape(_label(node))}")
        total = len(self._items) if total is None else total
        if not items:
            self._say("  (no elements)" if not total else "  (no more elements)")
        if total > len(items):
            self._say(
                f"  {len(items)} of {total} shown: 'more' for the next, 'find TEXT' to filter"
            )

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
    # ponytail: typed values are replayed as typed; turning one into an argument
    # (WorkflowRecorder.parameterize) needs a prompt for which value is which.
    recorder = WorkflowRecorder()
    for step in trace.steps:
        recorder.add_step(step)
    workflow = recorder.build(domain, name)
    workflow.may_write = any(step.may_write for step in workflow.steps)
    workflow.expect_path = session.final_path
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
        + (" [yellow](may write)[/yellow]" if workflow.may_write else "")
        + f"  [dim]run: site2cli run {escape(domain)} {escape(name)}[/dim]"
    )
