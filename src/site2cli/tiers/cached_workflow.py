"""Tier 2: Cached/recorded workflow replay."""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from site2cli.config import get_config
from site2cli.models import ParameterInfo, RecordedWorkflow, WorkflowStep

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

    from site2cli.har import HarRecorder


class WorkflowRecorder:
    """Records browser interactions as replayable workflows."""

    def __init__(self, domain: str = "", name: str = "") -> None:
        self._config = get_config()
        self._domain = domain
        self._name = name
        self._steps: list[WorkflowStep] = []
        self._parameters: list[ParameterInfo] = []

    @property
    def steps(self) -> list[WorkflowStep]:
        return self._steps

    def add_step(self, step: WorkflowStep) -> None:
        self._steps.append(step)

    def parameterize(
        self, literal_or_map: str | dict[str, str], param_name: str | None = None
    ) -> None:
        """Replace hardcoded values with parameter templates.

        Supports two calling conventions:
            parameterize("SFO", "departure_city")          # (literal, name)
            parameterize({"departure_city": "SFO", ...})   # dict mapping name→literal
        """
        if isinstance(literal_or_map, dict):
            param_map = literal_or_map
        else:
            if param_name is None:
                raise ValueError("param_name required when first arg is a literal value")
            param_map = {param_name: literal_or_map}

        for name, literal_value in param_map.items():
            self._parameters.append(
                ParameterInfo(name=name, location="body", param_type="string", required=True)
            )
            for step in self._steps:
                if step.value and literal_value in step.value:
                    step.value = step.value.replace(literal_value, f"{{{name}}}")
                    step.parameterized = True

    def build(
        self, site_domain: str | None = None, action_name: str | None = None
    ) -> RecordedWorkflow:
        return RecordedWorkflow(
            id=str(uuid.uuid4()),
            site_domain=site_domain or self._domain,
            action_name=action_name or self._name,
            steps=self._steps,
            parameters=self._parameters,
            recorded_at=datetime.utcnow(),
        )


class WorkflowPlayer:
    """Replays recorded workflows with parameter substitution."""

    def __init__(self, har: HarRecorder | None = None) -> None:
        self._config = get_config()
        self._har = har

    async def replay(
        self,
        workflow: RecordedWorkflow,
        params: dict[str, str],
        start_url: str | None = None,
        *,
        profile: str | None = None,
        inject_cookies_for: str | None = None,
    ) -> dict:
        """Replay a recorded workflow with substituted parameters.

        Returns:
            Dict with results from the workflow execution.
        """
        results: list[dict] = []  # filled as steps run, also when the replay raises
        try:
            return await self._replay(
                workflow,
                params,
                start_url,
                results,
                profile=profile,
                inject_cookies_for=inject_cookies_for,
            )
        except Exception as exc:
            from site2cli.browser.session import SessionError

            if not workflow.auto_cached or isinstance(exc, (ImportError, SessionError)):
                raise  # as before: the router has its own answer to these
            # Raised outside a step (browser launch, start navigation, the
            # final check). Reported like a failed step so that the router
            # counts it and, when no step ran, may hand the action to the LLM.
            from site2cli.outcome import Outcome, failure

            ran = len(results)
            tags: dict = {"cached_steps": True, "may_write": workflow.may_write}
            if not any(step.may_write for step in workflow.steps[:ran]):
                tags["dispatched"] = False
            return {
                **failure(
                    Outcome.FAILED,
                    f"Cached steps could not be replayed: {type(exc).__name__}: {exc}"[:300],
                ),
                "steps_executed": ran,
                "steps_total": len(workflow.steps),
                **tags,
            }

    async def _replay(
        self,
        workflow: RecordedWorkflow,
        params: dict[str, str],
        start_url: str | None,
        results: list[dict],
        *,
        profile: str | None,
        inject_cookies_for: str | None,
    ) -> dict:
        from site2cli.browser.context import create_browser_context

        config = self._config
        cookie_domain = inject_cookies_for or workflow.site_domain
        async with create_browser_context(
            profile=profile or config.browser.profile,
            inject_cookies_for=cookie_domain,
            har=self._har,
        ) as (_browser, _context, page):
            cached = workflow.auto_cached
            if start_url:
                try:
                    await page.goto(
                        start_url,
                        wait_until="networkidle",
                        timeout=config.browser.timeout_ms,
                    )
                except Exception:
                    if not cached:
                        raise
                    # Same start as the LLM-driven run the steps came from.
                    await page.goto(
                        start_url, wait_until="domcontentloaded", timeout=config.browser.timeout_ms
                    )
            if cached:
                try:
                    from site2cli.browser.cookie_banner import dismiss_cookie_banner

                    await dismiss_cookie_banner(page)
                except Exception:
                    pass

            for i, step in enumerate(workflow.steps):
                try:
                    result = await self._execute_step(page, step, params, lenient=cached)
                    results.append({"step": i, "action": step.action, "success": True, **result})
                except Exception as e:
                    results.append({
                        "step": i,
                        "action": step.action,
                        "success": False,
                        "error": str(e),
                    })
                    break

            # Try to extract final page data
            final_data = {}
            try:
                final_data["url"] = page.url
                final_data["title"] = await page.title()
            except Exception:
                pass

            outcome: dict = {}
            if cached:
                outcome = await self._check_cached(page, workflow, params, results)

        return {
            "steps_executed": len(results),
            "steps_total": len(workflow.steps),
            "results": results,
            "final_page": final_data,
            **outcome,
        }

    async def _check_cached(
        self, page: Page, workflow: RecordedWorkflow, params: dict[str, str], results: list[dict]
    ) -> dict:
        """Evidence for a replay of remembered Tier 1 steps (issue #16).

        No LLM looks at the page, so executing every step is not enough: the
        replay must end where the LLM-driven run ended (not on a login page,
        same URL path) and every result field must be readable again.

        A failure is marked ``dispatched: False`` only when no step that may
        write was reached (the failed one included), which is what lets the
        router hand the action back to the LLM-driven tier in the same run.
        """
        from urllib.parse import unquote, urlsplit

        from site2cli.outcome import Outcome, failure

        ran = workflow.steps[: len(results)]
        tags: dict = {"cached_steps": True, "may_write": workflow.may_write}
        if not any(step.may_write for step in ran):
            tags["dispatched"] = False
        # A login page comes first: it explains a failed step (the start URL
        # redirected there) and says nothing against the steps themselves.
        try:
            from site2cli.browser.detectors import detect_auth_page

            if (await detect_auth_page(page)).detected:
                return {
                    **failure(Outcome.AUTH_REQUIRED, "Cached steps ended on a login page"),
                    **tags,
                }
        except Exception:
            pass
        if results and results[-1]["success"] is False:
            return {
                **failure(
                    Outcome.FAILED,
                    f"Cached step {len(results) - 1} ({results[-1]['action']}) failed:"
                    f" {str(results[-1]['error'])[:200]}",
                ),
                **tags,
            }
        expected = workflow.expect_path or ""
        for name, value in params.items():
            expected = expected.replace(f"{{{name}}}", str(value))
        actual = unquote(urlsplit(page.url).path)
        if workflow.expect_path is None or actual != expected:
            return {
                **failure(
                    Outcome.UNEXPECTED_RESPONSE,
                    f"Cached steps ended on {actual!r}, not on {expected!r}",
                ),
                **tags,
            }
        data: dict[str, str] = {}
        for key, selector in workflow.extract.items():
            try:
                await page.wait_for_selector(selector, state="attached", timeout=5000)
                data[key] = (await page.text_content(selector) or "").strip()
            except Exception:
                return {
                    **failure(
                        Outcome.UNEXPECTED_RESPONSE,
                        f"Result field '{key}' is no longer on the page ({selector})",
                    ),
                    **tags,
                }
        tags.pop("dispatched", None)
        return {"result": data, "outcome": Outcome.SUCCESS.value, **tags}

    async def _execute_step(
        self,
        page: Page,
        step: WorkflowStep,
        params: dict[str, str],
        *,
        lenient: bool = False,
    ) -> dict:
        """Execute a single workflow step.

        ``lenient`` (cached Tier 1 steps) tolerates what the LLM-driven loop
        tolerated: a page that never goes network-idle after a click.
        """
        # Substitute parameters in value
        value = step.value
        if value and step.parameterized:
            for param_name, param_value in params.items():
                value = value.replace(f"{{{param_name}}}", str(param_value))

        if step.action == "navigate":
            url = step.url or value or ""
            for param_name, param_value in params.items():
                url = url.replace(f"{{{param_name}}}", param_value)
            await page.goto(url, wait_until="networkidle", timeout=10000)
            return {"url": page.url}

        elif step.action == "click":
            await page.click(step.selector or "", timeout=5000)
            await self._settle(page, lenient)
            return {}

        elif step.action == "press":
            await page.keyboard.press(value or "Enter")
            await self._settle(page, lenient)
            return {}

        elif step.action == "scroll":
            await page.evaluate("(y) => window.scrollBy(0, y)", int(value or "500"))
            return {}

        elif step.action == "fill":
            _, held = await fill_exactly(page, page.locator(step.selector or ""), value or "", 5000)
            # The value itself is not repeated here: it may be one the page masks.
            return {"filled": value, **({"differs": True} if held != (value or "") else {})}

        elif step.action == "select":
            await page.select_option(step.selector or "", value or "", timeout=5000)
            return {"selected": value}

        elif step.action == "wait":
            if value and not value.isdigit():
                # A condition as the LLM-driven tier names them ("exists:#rows").
                from site2cli.browser.wait import wait_for_condition

                # Only a wait whose condition was met is remembered, so an
                # unmet one means the page no longer behaves as recorded.
                if not await wait_for_condition(page, value, 5000):
                    raise TimeoutError(f"wait condition not met: {value}")
                return {}
            await page.wait_for_timeout(int(value or "2000"))
            return {}

        elif step.action == "extract":
            selector = step.selector or "body"
            text = await page.text_content(selector)
            return {"extracted": text}

        else:
            return {"warning": f"Unknown action: {step.action}"}

    @staticmethod
    async def _settle(page: Page, lenient: bool) -> None:
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            if not lenient:
                raise


def save_workflow(workflow: RecordedWorkflow, output_dir: Path) -> Path:
    """Save a recorded workflow to disk."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{workflow.id}.json"
    with open(path, "w") as f:
        f.write(workflow.model_dump_json(indent=2))
    return path


def load_workflow(path: Path) -> RecordedWorkflow:
    """Load a recorded workflow from disk."""
    with open(path) as f:
        return RecordedWorkflow.model_validate_json(f.read())



async def fill_exactly(page: Page, locator: Locator, text: str, timeout: int) -> tuple[bool, str]:
    """Fill the box so that it holds exactly ``text``: ``(retyped, what it holds now)``.

    A fill focuses the box, selects its text and inserts the new one. A page
    script that writes the box on focus or on input (a SKU mirrored from the
    name until it is edited) drops that selection, and the text lands after
    what the script wrote (issue #133). So the value is read back, and when it
    differs the text is selected and inserted once more, by key this time.
    """
    # ponytail: one retry; a script that rewrites every input (a mask, an
    # upper-casing field) is reported by the caller, not fought. The LLM-driven
    # tier's fills (browser_explorer) do not use this yet.
    await locator.fill(text, timeout=timeout)
    try:
        if await locator.input_value(timeout=1000) == text:
            return False, text
    except Exception:
        return False, text  # no value to read (a contenteditable): nothing to compare
    await locator.press("ControlOrMeta+a", timeout=2000)
    await page.keyboard.insert_text(text)
    return True, await locator.input_value(timeout=1000)
