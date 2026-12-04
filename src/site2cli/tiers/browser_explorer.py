"""Tier 1: LLM-driven browser automation for unknown sites."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from site2cli.config import get_config
from site2cli.discovery.capture import TrafficCapture

if TYPE_CHECKING:
    from playwright.async_api import Page

    from site2cli.har import HarRecorder
    from site2cli.tiers.step_cache import StepTrace


class BrowserExplorer:
    """Tier 1 executor: uses LLM to drive browser interactions."""

    def __init__(self, registry: object | None = None, har: HarRecorder | None = None) -> None:
        self._config = get_config()
        self._registry = registry  # SiteRegistry for saving workflows
        self._har = har  # records the requests of execute_action, not of explore

    async def explore(self, url: str, goal: str) -> dict:
        """Use LLM-driven browser to accomplish a goal on a website.

        Args:
            url: The URL to navigate to.
            goal: Natural language description of what to accomplish.

        Returns:
            Dict with extracted data, captured traffic and the LLM tokens spent.
        """
        capture = TrafficCapture(target_domain=_extract_domain(url))
        usage: dict = {}

        async def interaction(page: Page) -> None:
            usage.update((await self._llm_driven_interaction(page, goal)).get("llm_usage") or {})

        await capture.capture_page_traffic(url, interaction_callback=interaction)

        return {
            "llm_usage": usage,
            "exchanges": capture.get_api_exchanges(),
            "summary": capture.summarize(),
            "stats": capture.stats,
        }

    async def execute_action(
        self,
        url: str,
        action: str,
        params: dict | None = None,
        *,
        profile: str | None = None,
        inject_cookies_for: str | None = None,
    ) -> dict:
        """Execute a specific action on a website using browser automation.

        When the router names a registered action (``step_cache.cache_request``),
        the steps of a run that reaches ``done`` are remembered as a workflow
        if a replay can be trusted; the result's ``cache`` entry says whether
        they were, and why not.

        Args:
            url: The URL to navigate to.
            action: The action to perform (e.g., "search flights").
            params: Parameters for the action.
            profile: Browser profile name to use.
            inject_cookies_for: Domain to inject stored cookies for.

        Returns:
            Dict with the result of the action.
        """
        from site2cli.browser.context import create_browser_context

        config = self._config
        domain = _extract_domain(url)
        from site2cli.tiers.step_cache import StepTrace, cache_request, known_secrets

        trace = None
        cache = cache_request.get()
        if cache is not None and self._registry is not None:
            trace = StepTrace(params=dict(params or {}), secrets=known_secrets(cache.site))
        async with create_browser_context(
            profile=profile or config.browser.profile,
            inject_cookies_for=inject_cookies_for or domain,
            har=self._har,
        ) as (_browser, _context, page):
            try:
                await page.goto(url, wait_until="networkidle", timeout=config.browser.timeout_ms)
            except Exception:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=config.browser.timeout_ms
                )

            # Dismiss cookie banners before interaction
            try:
                from site2cli.browser.cookie_banner import dismiss_cookie_banner

                await dismiss_cookie_banner(page)
            except Exception:
                pass

            if trace is None:
                result = await self._llm_driven_interaction(page, action, params)
            else:
                result = await self._llm_driven_interaction(page, action, params, trace)

        # This run used the LLM, whatever happens to its steps.
        result["cached_steps"] = False
        if result.get("outcome") == "success":
            if trace is None or cache is None:
                result["cache"] = {
                    "status": "not_saved",
                    "reason": "the site is not registered, so there is no action to attach to",
                }
            else:
                from site2cli.tiers.step_cache import remember

                result["cache"] = remember(trace, cache, self._registry)
        return result

    async def _llm_driven_interaction(
        self,
        page: Page,
        goal: str,
        params: dict | None = None,
        trace: StepTrace | None = None,
    ) -> dict:
        """Use LLM to decide what actions to take on the page.

        This is the core LLM-browser loop:
        1. Get page state (DOM snapshot, screenshot)
        2. Ask LLM what to do next
        3. Execute the action
        4. Repeat until goal is achieved or max steps reached
        """
        config = self._config
        try:
            import anthropic

            client = anthropic.Anthropic(api_key=config.llm.get_api_key())
        except (ImportError, ValueError) as e:
            return {
                "error": str(e),
                "message": "LLM not available for browser exploration",
                "outcome": "failed",
                "dispatched": False,  # no page action was taken
            }

        max_steps = 25
        history: list[dict] = []
        usage = {"input_tokens": 0, "output_tokens": 0}  # summed over every LLM step
        result_data: dict = {}
        # Only an explicit "done" from the agent counts as completion; an LLM
        # error, an unparseable reply or running out of steps does not.
        outcome = "failed"
        a11y_error = ""  # why the [@N] element listing was not offered, if it was not

        # Step 0: Page preparation — cookie banners and auth detection
        try:
            from site2cli.browser.cookie_banner import dismiss_cookie_banner

            await dismiss_cookie_banner(page)
        except Exception:
            pass

        try:
            from site2cli.browser.detectors import detect_auth_page

            auth_result = await detect_auth_page(page)
            if auth_result.detected and auth_result.requires_human:
                from urllib.parse import urlparse as _urlparse

                _domain = _urlparse(page.url).hostname or ""
                return {
                    "error": "Auth required",
                    "outcome": "auth_required",
                    "dispatched": False,  # detected before any page action
                    "auth_kind": auth_result.kind,
                    "provider": auth_result.provider,
                    "suggestion": f"Run site2cli auth login {_domain}",
                }
        except Exception:
            pass

        for step in range(max_steps):
            # Get page state
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            try:
                page_title = await page.title()
            except Exception:
                page_title = "(loading)"
            page_url = page.url

            # Get page elements — prefer a11y tree, fall back to CSS queries
            use_a11y = False
            a11y_nodes = []
            try:
                from site2cli.browser.a11y import extract_a11y_tree, format_a11y_for_llm

                a11y_nodes = await extract_a11y_tree(page)
                if a11y_nodes:
                    page_elements_str = format_a11y_for_llm(a11y_nodes)
                    use_a11y = True
            except Exception as exc:
                from site2cli.browser.a11y import warn_a11y_unavailable

                warn_a11y_unavailable("browser exploration", exc)
                a11y_error = f"{type(exc).__name__}: {exc}"[:300]

            if not use_a11y:
                visible_text = await page.evaluate("""() => {
                    const elements = document.querySelectorAll(
                        'a, button, input, select, textarea, '
                        + 'h1, h2, h3, p, span, label, '
                        + '[role="button"], [role="link"]'
                    );
                    const items = [];
                    for (const el of elements) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width === 0 && rect.height === 0) continue;
                        const tag = el.tagName.toLowerCase();
                        const text = el.textContent?.trim().slice(0, 200) || '';
                        if (!text && !el.href && !el.name && !el.placeholder) continue;
                        const attrs = {};
                        if (el.id) attrs.id = el.id;
                        if (el.name) attrs.name = el.name;
                        if (el.type) attrs.type = el.type;
                        if (el.placeholder) attrs.placeholder = el.placeholder;
                        if (el.href) attrs.href = el.href;
                        if (el.value) attrs.value = el.value.slice(0, 50);
                        if (el.download !== undefined && el.download !== '')
                            attrs.download = el.download;
                        const selector = el.id ? '#' + el.id
                            : el.name ? `${tag}[name="${el.name}"]`
                            : el.className ? `${tag}.${el.className.split(' ')[0]}`
                            : tag;
                        items.push({tag, text, attrs, selector});
                    }
                    return items.slice(0, 100);
                }""")
                page_elements_str = json.dumps(visible_text, indent=2)

            # Ask LLM what to do
            elements_label = "Accessibility tree" if use_a11y else "Interactive elements on page"
            a11y_note = (
                "\n- Interactive elements are shown as [@N] [role] \"name\"."
                " You can use click_index/fill_index with the element number N"
                " for more reliable interaction, or use CSS selectors."
                if use_a11y
                else ""
            )
            prompt = f"""You are navigating a website to accomplish a goal.

Goal: {goal}
Parameters: {json.dumps(params) if params else "None"}

Current page:
- Title: {page_title}
- URL: {page_url}{a11y_note}

{elements_label}:
{page_elements_str}

Previous actions taken:
{json.dumps(history, indent=2)}

What should I do next? Respond with a JSON object:
- If an action is needed: {{"action": "click|fill|select|navigate|scroll|wait|press|download|\
click_index|fill_index", \
"selector": "CSS selector", "index": N, "value": "value if filling/pressing key/download URL", \
"reason": "why"}}
- Use "click_index" with "index": N to click element [@N] (preferred over CSS selectors)
- Use "fill_index" with "index": N and "value" to type into element [@N]
- Use "press" with value like "Enter", "Tab", "Escape" for keyboard actions
- Use "download" with value as the file URL to download a file
- Use "scroll" with value as pixels to scroll (default 500)
- Use "wait" with value as condition: "network-idle", "load", "domcontentloaded", \
"exists:<selector>", "visible:<selector>", "hidden:<selector>", \
"url-contains:<text>", "text-contains:<text>", "stable"
- If the goal is achieved: {{"action": "done", \
"result": {{"extracted data here"}}, "reason": "why"}}
- If the goal can't be achieved: {{"action": "fail", \
"reason": "why"}}

Respond with ONLY the JSON object."""

            try:
                response = client.messages.create(
                    model=config.llm.model,
                    max_tokens=1024,
                    messages=[{"role": "user", "content": prompt}],
                )
                for key in usage:
                    usage[key] += int(getattr(getattr(response, "usage", None), key, 0) or 0)
                text = response.content[0].text.strip()
                # Parse JSON from response
                import re
                json_match = re.search(r"\{.*\}", text, re.DOTALL)
                if not json_match:
                    result_data = {"error": "LLM reply contained no JSON instruction"}
                    break
                instruction = json.loads(json_match.group())
            except Exception as e:
                # Say why the loop stopped (bad API key, unknown model, bad JSON)
                # instead of a generic "did not reach the goal".
                result_data = {"error": f"LLM step failed: {type(e).__name__}: {e}"[:300]}
                break

            action = instruction.get("action", "fail")
            history.append({"step": step, "instruction": instruction})

            if action == "done":
                result_data = instruction.get("result", {})
                outcome = "success"
                if trace:
                    await trace.finish(page, result_data)
                break
            elif action == "fail":
                result_data = {"error": instruction.get("reason", "Unknown failure")}
                break
            elif action == "click":
                selector = instruction.get("selector", "")
                try:
                    from site2cli.browser.retry import with_retry

                    info = await trace.inspect(page.locator(selector).first) if trace else None
                    await with_retry(
                        lambda: page.click(selector, timeout=5000),
                        retries=config.browser.action_retries,
                        delay_ms=config.browser.retry_delay_ms,
                    )
                    if trace:  # the click happened, whether or not the page settles
                        trace.add("click", selector=selector, info=info)
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception as e:
                    history.append({"step": step, "error": str(e)})
            elif action == "fill":
                selector = instruction.get("selector", "")
                value = instruction.get("value", "")
                try:
                    from site2cli.browser.retry import with_retry

                    info = await trace.inspect(page.locator(selector).first) if trace else None
                    await with_retry(
                        lambda: page.fill(selector, value),
                        retries=config.browser.action_retries,
                        delay_ms=config.browser.retry_delay_ms,
                    )
                    if trace:
                        trace.add(
                            "fill", selector=selector, info=info, value=value
                        )
                except Exception as e:
                    history.append({"step": step, "error": str(e)})
            elif action == "select":
                selector = instruction.get("selector", "")
                value = instruction.get("value", "")
                try:
                    from site2cli.browser.retry import with_retry

                    info = await trace.inspect(page.locator(selector).first) if trace else None
                    await with_retry(
                        lambda: page.select_option(selector, value),
                        retries=config.browser.action_retries,
                        delay_ms=config.browser.retry_delay_ms,
                    )
                    if trace:
                        trace.add(
                            "select", selector=selector, info=info, value=value
                        )
                except Exception as e:
                    history.append({"step": step, "error": str(e)})
            elif action == "navigate":
                url = instruction.get("value", "")
                if url:
                    try:
                        await page.goto(url, wait_until="networkidle", timeout=10000)
                        if trace:
                            trace.add("navigate", value=url)
                    except Exception as e:
                        if trace:
                            trace.problems.append("a navigation did not finish loading")
                        history.append({"step": step, "error": str(e)})
            elif action == "press":
                key = instruction.get("value", "Enter")
                try:
                    from site2cli.browser.retry import with_retry

                    # Classified by what has focus before the key is sent,
                    # recorded only once it was sent.
                    pressed = await trace.describe_press(page, str(key)) if trace else None
                    await with_retry(
                        lambda: page.keyboard.press(key),
                        retries=config.browser.action_retries,
                        delay_ms=config.browser.retry_delay_ms,
                    )
                    if trace and pressed:
                        trace.add_press(*pressed)
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception as e:
                    history.append({"step": step, "error": str(e)})
            elif action == "download":
                download_url = instruction.get("value", "")
                if trace:
                    trace.unsupported("download")
                if download_url:
                    try:
                        from pathlib import Path

                        import httpx

                        resp = httpx.get(download_url, follow_redirects=True)
                        fname = download_url.split("/")[-1]
                        if not fname or "." not in fname:
                            fname = "download.pdf"
                        dl_dir = Path.cwd() / "downloads"
                        dl_dir.mkdir(exist_ok=True)
                        dl_path = dl_dir / fname
                        dl_path.write_bytes(resp.content)
                        result_data = {
                            "downloaded": str(dl_path),
                            "size_bytes": len(resp.content),
                        }
                        history.append({
                            "step": step,
                            "info": f"Downloaded {len(resp.content)} bytes to {dl_path}",
                        })
                    except Exception as e:
                        history.append({"step": step, "error": str(e)})
            elif action == "click_index":
                idx = instruction.get("index")
                if idx is not None and a11y_nodes:
                    try:
                        from site2cli.browser.a11y import get_node_by_index, locator_for_node
                        from site2cli.browser.retry import with_retry

                        target = get_node_by_index(a11y_nodes, int(idx))
                        if target:
                            element = await locator_for_node(page, target)
                            # Resolved to a selector now, from the exact element
                            # the tree named: the index means nothing later.
                            info = (
                                await trace.inspect(element, (target.role, target.name))
                                if trace
                                else None
                            )
                            await with_retry(
                                lambda: element.click(timeout=5000),
                                retries=config.browser.action_retries,
                                delay_ms=config.browser.retry_delay_ms,
                            )
                            if trace:
                                trace.add(
                                    "click",
                                    info=info,
                                    resolve=True,
                                    description=f"[{target.role}] {target.name}",
                                )
                            await page.wait_for_load_state("networkidle", timeout=5000)
                        else:
                            history.append({"step": step, "error": f"No element at index {idx}"})
                    except Exception as e:
                        history.append({"step": step, "error": str(e)})
            elif action == "fill_index":
                idx = instruction.get("index")
                value = instruction.get("value", "")
                if idx is not None and a11y_nodes:
                    try:
                        from site2cli.browser.a11y import get_node_by_index, locator_for_node
                        from site2cli.browser.retry import with_retry

                        target = get_node_by_index(a11y_nodes, int(idx))
                        if target:
                            element = await locator_for_node(page, target)
                            # Resolved to a selector now, from the exact element
                            # the tree named: the index means nothing later.
                            info = (
                                await trace.inspect(element, (target.role, target.name))
                                if trace
                                else None
                            )
                            await with_retry(
                                lambda: element.fill(value),
                                retries=config.browser.action_retries,
                                delay_ms=config.browser.retry_delay_ms,
                            )
                            if trace:
                                trace.add(
                                    "fill",
                                    info=info,
                                    value=value,
                                    resolve=True,
                                    description=f"[{target.role}] {target.name}",
                                )
                        else:
                            history.append({"step": step, "error": f"No element at index {idx}"})
                    except Exception as e:
                        history.append({"step": step, "error": str(e)})
            elif action == "scroll":
                distance = int(instruction.get("value", "500"))
                await page.evaluate(f"window.scrollBy(0, {distance})")
                if trace:
                    trace.add("scroll", value=distance)
            elif action == "wait":
                condition = instruction.get("value", "network-idle")
                timeout = int(instruction.get("timeout", "5000"))
                try:
                    from site2cli.browser.wait import wait_for_condition

                    met = await wait_for_condition(page, condition, timeout)
                    if trace and met:
                        trace.add("wait", value=condition)
                except ValueError:
                    await page.wait_for_timeout(2000)

        result = {
            "result": result_data,
            "steps_taken": len(history),
            "history": history,
            "outcome": outcome,
            "llm_usage": usage,  # the router stores this in the metrics table
        }
        if a11y_error:
            result["a11y_unavailable"] = a11y_error
        if outcome != "success":
            result["error"] = result_data.get("error") or "Browser agent did not reach the goal"
        return result


def _extract_domain(url: str) -> str:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.hostname or url
