"""Remember a successful LLM-driven browser run as a replayable workflow (issue #16).

The steps of a Tier 1 run that reached ``done`` are stored as an ordinary
``RecordedWorkflow`` and linked from the action, so the existing Tier 2 path
replays them next time without the LLM. A run is only remembered when a replay
can be trusted; every refusal is reported with its reason.

What counts as a possible write (no LLM judges the page on a replay):

* a click, unless it is on a link with a real ``href``, on the submit control
  of a ``method=get`` form, or on a text-like input, select, textarea or label;
* a key press other than a navigation key, unless the focused element sits in
  a ``method=get`` form.

Typing, selecting, navigating, scrolling and waiting are reads.
ponytail: structural only. A page whose script writes on a link click, on
typing, or from a GET form's submit handler is not recognised; a per-step
record of the requests the step caused would be the upgrade.
"""

from __future__ import annotations

import contextlib
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from site2cli.config import extra_headers, get_config
from site2cli.har import _SECRET_NAME
from site2cli.models import RecordedWorkflow, SiteAction, SiteEntry, Tier, WorkflowStep
from site2cli.tiers.cached_workflow import WorkflowRecorder, load_workflow, save_workflow

if TYPE_CHECKING:
    from playwright.async_api import Page

    from site2cli.registry import SiteRegistry

# Keys that move focus or the viewport; anything else may activate a control.
_SAFE_KEYS = frozenset(
    {"Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight",
     "PageUp", "PageDown", "Home", "End"}
)
_READ_CLICK_TAGS = frozenset({"select", "textarea", "label", "summary", "option"})
_ACTING_INPUT_TYPES = frozenset(
    {"button", "submit", "image", "reset", "checkbox", "radio", "file"}
)

# Describes an element: what kind of control it is and which selectors find
# exactly it. Selector order: name, id, test id, aria-label, then a short CSS
# path (at most 4 levels below <body> or an ancestor with an id). A candidate is
# kept only when it matches that one element on the page as it is then; the
# first kept one is the step's selector, and a step with none is not replayable.
# A name comes before an id because a script-built form gives its inputs a new
# id on every load (issue #138: "#F0O998T") and the name is what it posts.
# An id counts as generated, and is skipped, when it has a run of 4+ digits, or
# has an upper-case letter and a digit and none of the separators - _ : .
# ("F0O998T", "GT05Y7G"; "save-button", "q", "Step_2" and "h1" are kept).
# ponytail: a guess from one read of the page. A lower-case generated id
# ("ember42x") passes, a hand-written "H1" does not. Upgrade: read the page a
# second time and drop every id that differs.
STABLE_ID_JS = r"""
const stableId = (id) => !!id && !/\d{4,}/.test(id)
  && !(/[A-Z]/.test(id) && /\d/.test(id) && !/[-_:.]/.test(id));
"""
_DESCRIBE_JS = STABLE_ID_JS + r"""
const describe = (el) => {
  const q = (s) => s.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const cands = [];
  const push = (kind, selector) => {
    try {
      const m = document.querySelectorAll(selector);
      if (m.length === 1 && m[0] === el) cands.push({kind, selector});
    } catch (e) {}
  };
  const tag = el.tagName.toLowerCase();
  const name = el.getAttribute('name');
  if (name) push('name', `${tag}[name="${q(name)}"]`);
  if (stableId(el.id)) push('id', '#' + CSS.escape(el.id));
  for (const a of ['data-testid', 'data-test', 'data-qa']) {
    const v = el.getAttribute(a);
    if (v) push('testid', `[${a}="${q(v)}"]`);
  }
  const label = el.getAttribute('aria-label');
  if (label) push('label', `${tag}[aria-label="${q(label)}"]`);
  const parts = [];
  let node = el;
  let anchored = false;
  while (node && node.nodeType === 1 && node !== document.body
         && node !== document.documentElement) {
    if (node !== el && stableId(node.id)) {
      parts.unshift('#' + CSS.escape(node.id));
      anchored = true;
      break;
    }
    let seg = node.tagName.toLowerCase();
    const sibs = node.parentElement
      ? [...node.parentElement.children].filter((c) => c.tagName === node.tagName) : [];
    if (sibs.length > 1) seg += `:nth-of-type(${sibs.indexOf(node) + 1})`;
    parts.unshift(seg);
    node = node.parentElement;
  }
  if (!anchored) parts.unshift('body');
  if (parts.length <= 5) push('path', parts.join(' > '));

  const ctl = el.closest('button, input, a[href], select, textarea, label, summary') || el;
  const ctag = ctl.tagName.toLowerCase();
  const type = (ctl.getAttribute('type') || '').toLowerCase();
  const form = ctl.closest('form');
  const href = ctag === 'a' ? (ctl.getAttribute('href') || '') : '';
  return {
    tag: ctag,
    type,
    field: el.getAttribute('name') || (stableId(el.id) ? el.id : ''),
    name: el.getAttribute('name') || '',
    names: [ctl.getAttribute('name'), ctl.id, ctl.getAttribute('autocomplete')]
      .filter(Boolean).join(' '),
    in_form: !!form,
    form_method: form
      ? (ctl.getAttribute('formmethod') || form.getAttribute('method') || 'get').toLowerCase()
      : null,
    submit: !!form && ((ctag === 'button' && (type === '' || type === 'submit'))
      || (ctag === 'input' && (type === 'submit' || type === 'image'))),
    link: !!href && !href.startsWith('#') && !/^javascript:/i.test(href),
    candidates: cands,
  };
};
"""
_INSPECT_JS = "(el) => {" + _DESCRIBE_JS + "return describe(el); }"
# The innermost element whose whole text is the given value.
_LOCATE_TEXT_JS = (
    "(text) => {" + _DESCRIBE_JS + r"""
  const own = (e) => (e.textContent || '').trim();
  for (const el of document.body.querySelectorAll('*')) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(el.tagName)) continue;
    if (own(el) !== text || [...el.children].some((c) => own(c) === text)) continue;
    const d = describe(el);
    if (d.candidates.length) return d;
  }
  return null;
}"""
)


@dataclass
class CacheRequest:
    """What the router tells Tier 1 about the action whose steps may be remembered."""

    site: SiteEntry
    action: SiteAction
    known_read: bool = False  # the action's endpoint is replay-safe
    allow_writes: bool = False  # `run --cache-steps`
    refresh_reason: str | None = None  # why the previous cached steps were not used


# Set by the router around one Tier 1 call. A context variable rather than an
# argument so that it is per task (the MCP server shares one router).
cache_request: ContextVar[CacheRequest | None] = ContextVar("site2cli_step_cache", default=None)


def known_secrets(site: SiteEntry) -> set[str]:
    """Values that must never be written into a workflow, by provenance."""
    from site2cli.auth.manager import AuthManager

    values = set(extra_headers.get().values())
    try:
        auth = AuthManager()
        values.update(auth.get_headers(site.domain).values())
        values.update(auth.get_auth_headers(site.domain, site.auth_type).values())
        host = urlsplit(site.base_url).hostname or site.domain
        values.update(str(c.get("value") or "") for c in auth.get_cookies(host) or [])
    except Exception:
        # No readable credential store: the field-name rule still applies.
        pass
    secrets = set()
    for value in values:
        secrets.add(value)
        secrets.add(value.split(" ", 1)[-1])  # "Bearer <token>" -> the token
    return {s for s in secrets if len(s) >= 4}


@dataclass
class StepTrace:
    """Collects the steps of one LLM-driven run as they succeed."""

    params: dict[str, Any] = field(default_factory=dict)
    secrets: set[str] = field(default_factory=set)
    steps: list[WorkflowStep] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # each one forbids caching
    expect_path: str | None = None
    extract: dict[str, str] = field(default_factory=dict)
    # Steps that submit a non-GET form: a write whatever the action's endpoint says.
    certain_writes: list[WorkflowStep] = field(default_factory=list)
    # The name (or stable id) of the field each fill or check step set, by id(step).
    fields: dict[int, str] = field(default_factory=dict)

    async def inspect(self, target: Any, role: tuple[str, str] | None = None) -> dict | None:
        """Describe a locator's element before it is acted on; None if it cannot be."""
        try:
            info = await target.evaluate(_INSPECT_JS, timeout=2000)
        except Exception:
            return None
        if role and role[1]:
            # role+name comes after id and name, before test id and CSS path.
            escaped = role[1].replace("\\", "\\\\").replace('"', '\\"')
            selector = f'role={role[0]}[name="{escaped}"]'
            try:
                same = await target.page.locator(selector).count() == 1 and await target.evaluate(
                    "(el, other) => el === other",
                    await target.page.locator(selector).element_handle(timeout=2000),
                )
            except Exception:
                same = False
            if same:
                cands = info["candidates"]
                at = sum(1 for c in cands if c["kind"] in ("id", "name"))
                cands.insert(at, {"kind": "role", "selector": selector})
        return info

    def add(
        self,
        action: str,
        *,
        selector: str | None = None,
        info: dict | None = None,
        value: object = None,
        description: str = "",
        resolve: bool = False,
    ) -> None:
        """Record one step that just succeeded.

        ``resolve`` is for index-based steps: the selector comes from ``info``
        and the run is not cacheable when no stable one was found.
        """
        text = None if value is None else str(value)
        may_write = False
        if action in ("click", "check", "fill", "select"):
            if info is None:
                self.problems.append(f"the element of a {action} step could not be inspected")
                return
            if resolve:
                if not info["candidates"]:
                    self.problems.append(
                        f"no stable selector for the {info['tag']} element of {description!r}"
                    )
                    return
                selector = info["candidates"][0]["selector"]
            if "data-site2cli-node" in (selector or ""):
                # The tag locator_for_node puts on an element lasts one page load.
                self.problems.append("a step's selector only exists for one page load")
                return
            if action in ("click", "check"):
                may_write = _click_may_write(info)
            elif info["type"] == "password" or _SECRET_NAME.search(info["names"]):
                self.problems.append("a value was typed into a password or credential field")
                return
        if text and any(secret in text for secret in self.secrets):
            self.problems.append("a step used a stored credential or --header value")
            return
        if action == "navigate" and any(
            _SECRET_NAME.search(key) for key in re.findall(r"[?&]([^=&#]+)=", text or "")
        ):
            self.problems.append("a navigation URL carries a credential-like query parameter")
            return
        step = WorkflowStep(
            action=action,
            selector=selector,
            value=text,
            description=description,
            may_write=may_write,
        )
        self.steps.append(step)
        if action in ("fill", "check") and info:
            self.fields[id(step)] = info.get("field") or ""
        if action == "click" and info and info["submit"] and may_write:
            self.certain_writes.append(step)

    async def describe_press(self, page: Page, key: str) -> tuple[str, bool, bool]:
        """Classify a key press by the element that has focus, before it is sent.

        Returns ``(key, may_write, certain_write)`` for ``add_press``.
        """
        may_write = key not in _SAFE_KEYS
        certain = False
        if may_write:
            try:
                info = await page.evaluate(
                    "() => {" + _DESCRIBE_JS + "return describe(document.activeElement); }"
                )
                may_write = not (info["in_form"] and info["form_method"] == "get")
                certain = info["in_form"] and may_write
            except Exception:
                pass  # unknown focus: stays a possible write
        return key, may_write, certain

    def add_press(self, key: str, may_write: bool, certain: bool) -> None:
        """Record a key press that was sent."""
        step = WorkflowStep(action="press", value=key, may_write=may_write)
        self.steps.append(step)
        if certain:
            self.certain_writes.append(step)

    def unsupported(self, action: str) -> None:
        self.problems.append(f"a '{action}' step cannot be replayed")

    async def finish(self, page: Page, result: object) -> None:
        """Fingerprint the final page the LLM accepted: URL path and where its data is."""
        from site2cli.browser.detectors import detect_auth_page

        try:
            if (await detect_auth_page(page)).detected:
                self.problems.append("the run ended on a login page")
                return
            segments = unquote(urlsplit(page.url).path).split("/")
            for name, value in self.params.items():
                segments = [f"{{{name}}}" if s and s == str(value) else s for s in segments]
            self.expect_path = "/".join(segments)
            # ponytail: only a flat object of text values that appear verbatim
            # on the page can be re-read without the LLM; lists, numbers and
            # nested data make the run uncacheable instead of approximated.
            # An empty result leaves only the URL path as evidence: an error
            # page on the same path would replay as a success.
            if not isinstance(result, dict) or not result:
                self.problems.append("the result is not an object of named values")
                return
            for key, value in result.items():
                found = None
                if isinstance(value, str) and value.strip():
                    found = await page.evaluate(_LOCATE_TEXT_JS, value.strip())
                if not found:
                    self.problems.append(
                        f"result field '{key}' is not text found in one stable element of the page"
                    )
                    return
                self.extract[str(key)] = found["candidates"][0]["selector"]
        except Exception as exc:
            self.problems.append(f"the final page could not be inspected: {type(exc).__name__}")

    def build(self, request: CacheRequest) -> tuple[RecordedWorkflow | None, str]:
        """The workflow to save, or None and why this run is not remembered."""
        if self.problems:
            return None, self.problems[0]
        if self.expect_path is None:
            return None, "the final page was not fingerprinted"
        recorder = WorkflowRecorder()
        for step in self.steps:
            recorder.add_step(step)
        # Every argument must be typed into the page as a whole value; otherwise
        # a replay with another argument would silently ignore it.
        for name, raw in self.params.items():
            literal = str(raw)
            typed = [s for s in recorder.steps if s.action in ("fill", "select")]
            if not literal or not any(s.value == literal for s in typed):
                return None, (
                    f"argument '{name}' was not typed into the page as given,"
                    " so a replay could not honour another value"
                )
            if any(s.value and literal in s.value and s.value != literal for s in recorder.steps):
                return None, f"the value of argument '{name}' also appears inside another step"
            recorder.parameterize(literal, name)
        workflow = recorder.build(request.site.domain, request.action.name)
        workflow.auto_cached = True
        workflow.expect_path = self.expect_path
        workflow.extract = self.extract
        if request.known_read:
            # A replay-safe endpoint settles the steps that only might write
            # (a script-driven button). A submitted non-GET form stays a write.
            for step in workflow.steps:
                step.may_write = any(step is certain for certain in self.certain_writes)
        workflow.may_write = any(step.may_write for step in workflow.steps)
        if workflow.may_write and not request.allow_writes:
            return None, (
                "the steps may submit or change something; run with --cache-steps"
                " to remember them anyway"
            )
        return workflow, ""


def _click_may_write(info: dict) -> bool:
    if info["submit"]:
        return info["form_method"] != "get"
    if info["link"] or info["tag"] in _READ_CLICK_TAGS:
        return False
    return not (info["tag"] == "input" and info["type"] not in _ACTING_INPUT_TYPES)


def remember(trace: StepTrace, request: CacheRequest, registry: SiteRegistry) -> dict:
    """Save a successful run's steps for the action. Returns the result's "cache" note."""
    workflow, reason = trace.build(request)
    if workflow is None:
        return {"status": "not_saved", "reason": reason}
    config = get_config()
    action, domain = request.action, request.site.domain
    old = action.workflow_id
    if old:
        try:
            if not load_workflow(config.workflows_dir / f"{old}.json").auto_cached:
                return {
                    "status": "not_saved",
                    "reason": "the action already has a recorded workflow",
                }
        except Exception:
            pass  # missing or unreadable: nothing of the user's to protect
    try:
        save_workflow(workflow, config.workflows_dir)
        registry.save_workflow(workflow)  # listed by `site2cli workflows list`
        # An action on the API tier keeps it; the workflow becomes its fallback.
        tier = Tier.WORKFLOW if action.tier is Tier.BROWSER else action.tier
        registry.set_action_workflow(domain, action.name, workflow.id, tier)
    except Exception as exc:
        with contextlib.suppress(Exception):
            forget(registry, workflow.id)  # no unreferenced file or row is left behind
        return {"status": "not_saved", "reason": f"could not be stored: {type(exc).__name__}"}
    note: dict = {"status": "saved", "workflow_id": workflow.id, "may_write": workflow.may_write}
    if old:
        # Bookkeeping after a run that succeeded: it must not change the result.
        with contextlib.suppress(Exception):
            forget(registry, old)
    if old or request.refresh_reason:
        note["status"] = "refreshed"
        note["reason"] = request.refresh_reason or "the action ran through the LLM again"
    return note


def forget(registry: SiteRegistry, workflow_id: str) -> None:
    """Delete a cached workflow's file and registry row."""
    (get_config().workflows_dir / f"{workflow_id}.json").unlink(missing_ok=True)
    registry.delete_workflow(workflow_id)
