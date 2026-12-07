"""Tier router — picks the best available execution method for a site+action."""

from __future__ import annotations

import re
import time
from contextvars import ContextVar

from site2cli.browser.session import SessionError
from site2cli.config import get_config
from site2cli.har import HarRecorder
from site2cli.models import RecordedWorkflow, SiteAction, SiteEntry, Tier, Transport
from site2cli.outcome import (
    REJECTED,
    Outcome,
    TierUnavailableError,
    failure,
    is_replay_safe,
    outcome_of,
)
from site2cli.registry import SiteRegistry, site_key
from site2cli.tiers.browser_explorer import BrowserExplorer
from site2cli.tiers.cached_workflow import (
    WorkflowPlayer,
    as_switch,
    load_workflow,
    save_workflow,
    slots,
)
from site2cli.tiers.direct_api import DirectAPIExecutor

# Per-run notes for remembering Tier 1 steps (issue #16): whether writes may be
# remembered and why remembered steps were not used. Per task, not on the
# router, which the MCP server shares between calls.
_step_cache_notes: ContextVar[dict] = ContextVar("site2cli_step_cache_notes")


class Router:
    """Routes action execution to the best available tier."""

    def __init__(self, registry: SiteRegistry, har: HarRecorder | None = None) -> None:
        self._registry = registry
        self._config = get_config()
        self._browser = BrowserExplorer(registry=registry, har=har)
        self._workflow_player = WorkflowPlayer(har=har)
        self._direct_api = DirectAPIExecutor(har=har)

    async def execute(
        self,
        domain: str,
        action_name: str,
        params: dict,
        *,
        all_pages: bool = False,
        cache_steps: bool = False,
        confirm_submit: bool = False,
    ) -> dict:
        """Execute an action using the best available tier.

        Tries tiers in order: API (3) → Workflow (2) → Browser (1).
        Falls back to lower tiers on failure.

        With ``all_pages`` only the direct-API tier runs (no other tier can
        paginate). The whole walk is one ``run``: it counts as one success or
        one failure of the action, however many pages were fetched.

        A successful LLM-driven browser run is remembered as a workflow when it
        only read (issue #16); ``cache_steps`` also remembers one that may write.

        A form-submit action sends its form only with ``confirm_submit``, and
        only over direct HTTP: no other tier is ever tried for it.
        """
        site = self._registry.get_site(domain)
        if not site and all_pages:
            return _no_all_pages(f"'{domain}' is not a discovered site")
        if not site:
            candidates = self._registry.matching_sites(domain)
            if len(candidates) > 1:
                return {
                    **failure(
                        Outcome.FAILED,
                        f"'{domain}' matches several sites: {', '.join(candidates)}",
                        dispatched=False,
                    ),
                    "candidates": candidates,
                }
            try:
                return await self._fallback_browser(domain, action_name, params)
            except SessionError as exc:
                return failure(Outcome.FAILED, str(exc), dispatched=False)

        domain = site.domain  # the stored key, whichever name it was found by
        action = _find_action(site, action_name)
        if not action:
            # A known site with an unknown action is a user error: fail fast
            # with the valid names instead of silently launching a browser.
            return {
                "error": f"Unknown action '{action_name}' for {domain}",
                "available_actions": [a.name for a in site.actions],
            }

        # Try the action's current tier, then fall back
        failures: list[dict] = []
        notes: dict = {
            "allow_writes": cache_steps,
            "refresh_reason": None,
            "confirm_submit": confirm_submit,
        }
        _step_cache_notes.set(notes)
        browser_only = action.transport is Transport.BROWSER_REQUIRED
        tiers = _tier_fallback_order(action.tier)
        submits = action.endpoint is not None and action.endpoint.html_form_submit is not None
        if submits:
            # A browser or a replayed workflow attempting it after a failure
            # would be a second, unconfirmed submission.
            tiers = [Tier.API]
        if all_pages:
            if browser_only or action.endpoint is None:
                return _no_all_pages(f"{domain}/{action.name} has no direct-API endpoint")
            tiers = [Tier.API]
        for tier in tiers:
            if tier is Tier.API and browser_only:
                continue  # explicit requirement; survives any success count
            started = time.monotonic()
            try:
                if all_pages:
                    result = await self._direct_api.execute_all_pages(
                        site, action.endpoint, params
                    )
                else:
                    result = await self._execute_tier(site, action, tier, params)
            except (TierUnavailableError, ImportError):
                # ImportError: an optional dependency (e.g. Playwright) is absent.
                continue  # Nothing was dispatched; not a failure of the action.
            except SessionError as exc:
                # Raised while acquiring the browser, before any page action.
                # Do not continue on another tier outside the chosen session.
                return failure(Outcome.FAILED, str(exc), dispatched=False)
            except Exception as exc:
                # The tier started work, so completion cannot be established.
                result = failure(
                    Outcome.UNKNOWN,
                    f"{domain}/{action.name}: {tier.name} tier raised "
                    f"{type(exc).__name__}: {exc}",
                    requires_review=True,
                )

            if result.get("invalid_arguments") or result.get("confirmation_required"):
                # A caller error says nothing about the action and must not be
                # retried on a tier that would act on the same arguments.
                if failures:
                    break  # a fallback's refusal does not hide why the first tier failed
                return result

            outcome = outcome_of(result)
            self._record_metric(domain, action.name, tier, result, outcome, started)
            if tier is Tier.WORKFLOW and result.get("cached_steps"):
                self._note_replay(domain, action, outcome, result, notes)
            if tier is Tier.API and not submits:  # one accepted write verifies nothing
                self._record_http_evidence(domain, action, outcome)
            if outcome is Outcome.SUCCESS:
                self._registry.record_action_result(domain, action.name, success=True)
                self._maybe_promote(domain, action)
                return result

            self._registry.record_action_result(domain, action.name, success=False)
            failed = _as_failure(result, outcome, tier)
            failures.append(failed)
            if not _may_try_next_tier(action, tier, outcome, failed):
                break

        if not failures:
            return failure(Outcome.FAILED, f"All tiers failed for {domain}/{action_name}")
        return _report(failures)

    async def _execute_tier(
        self,
        site: SiteEntry,
        action: SiteAction,
        tier: Tier,
        params: dict,
    ) -> dict:
        """Execute on a specific tier."""
        notes = _step_cache_notes.get(None) or {}
        if tier == Tier.API and action.endpoint:
            # Only a confirmed run says so: every other call stays the plain three arguments.
            confirm = {"confirm_submit": True} if notes.get("confirm_submit") else {}
            return await self._direct_api.execute(site, action.endpoint, params, **confirm)

        elif tier == Tier.WORKFLOW and action.workflow_id:
            workflow_path = self._config.workflows_dir / f"{action.workflow_id}.json"
            if workflow_path.exists():
                try:
                    workflow = load_workflow(workflow_path)
                except Exception as exc:
                    raise TierUnavailableError(f"Unreadable workflow: {exc}") from exc
                if workflow.auto_cached and set(params) != {p.name for p in workflow.parameters}:
                    # Remembered steps type exactly the arguments of the run they
                    # came from; replaying them would drop or miss one silently.
                    notes["refresh_reason"] = "the arguments differ from the remembered run"
                    raise TierUnavailableError("Cached steps take other arguments")
                used = dict(params)
                if not workflow.auto_cached:
                    refused = _workflow_refusal(workflow, params, bool(notes.get("confirm_submit")))
                    if refused:
                        return refused  # before a browser is opened
                    # Only steps that read fall back on the session's values: a write
                    # with a value nobody gave would change a record with it.
                    defaults = {
                        p.name: p.example
                        for p in workflow.parameters
                        if p.example is not None and not workflow.may_write
                    }
                    used = {**defaults, **{k: str(v) for k, v in params.items()}}
                result = await self._workflow_player.replay(
                    workflow, used, start_url=site.base_url
                )
                # Which record and values the steps ran with, defaults included.
                said: dict = {"arguments": used} if used and not workflow.auto_cached else {}
                if workflow.may_write and not workflow.auto_cached and "outcome" not in result:
                    if outcome_of(result) is Outcome.SUCCESS:
                        said.update(_write_evidence(result))
                return {**result, "transport": "workflow", **said}

        elif tier == Tier.BROWSER:
            from site2cli.tiers.step_cache import CacheRequest, cache_request

            token = cache_request.set(
                CacheRequest(
                    site=site,
                    action=action,
                    known_read=action.endpoint is not None and is_replay_safe(action.endpoint),
                    allow_writes=bool(notes.get("allow_writes")),
                    refresh_reason=notes.get("refresh_reason"),
                )
            )
            try:
                result = await self._browser.execute_action(site.base_url, action.name, params)
            finally:
                cache_request.reset(token)
            return {**result, "transport": "browser"}

        raise TierUnavailableError(f"Cannot execute on tier {tier}")

    def _note_replay(
        self, domain: str, action: SiteAction, outcome: Outcome, result: dict, notes: dict
    ) -> None:
        """Count how a replay of remembered Tier 1 steps went; drop them when they keep failing.

        A login wall says the session is gone, not that the steps are wrong,
        so it does not count against them.
        """
        from site2cli.tiers.step_cache import forget

        path = self._config.workflows_dir / f"{action.workflow_id}.json"
        try:
            workflow = load_workflow(path)
            if outcome is Outcome.SUCCESS:
                if workflow.consecutive_failures:
                    workflow.consecutive_failures = 0
                    save_workflow(workflow, self._config.workflows_dir)
                return
            notes["refresh_reason"] = f"the remembered steps failed: {result.get('error')}"
            if outcome is Outcome.AUTH_REQUIRED:
                return
            workflow.consecutive_failures += 1
            limit = self._config.browser.step_cache_max_failures
            if workflow.consecutive_failures < limit:
                save_workflow(workflow, self._config.workflows_dir)
                return
            forget(self._registry, workflow.id)
            tier = Tier.BROWSER if action.tier is Tier.WORKFLOW else action.tier
            self._registry.set_action_workflow(domain, action.name, None, tier)
            # The action object is reused by a fallback in this run.
            action.workflow_id = None
            result["cache"] = {
                "status": "dropped",
                "reason": f"the remembered steps failed {workflow.consecutive_failures} times"
                f" in a row; the action is back on the LLM-driven tier",
            }
        except Exception:
            # Bookkeeping, like metrics: it must not change the run's result.
            pass

    async def _fallback_browser(
        self, domain: str, action_name: str, params: dict
    ) -> dict:
        """Fall back to browser exploration for unknown sites."""
        # Nothing is stored for an unknown site; https is only a guess, so a
        # caller who knows better can pass a full URL.
        url = domain if "://" in domain else f"https://{domain}"
        goal = f"{action_name}: {params}" if params else action_name
        started = time.monotonic()
        result = await self._browser.execute_action(url, goal, params)
        outcome = outcome_of(result)
        # The action of an unregistered site is the caller's free-text goal, so
        # it is not stored; only the host (never the URL's path or query) is.
        self._record_metric(site_key(url), "(unregistered)", Tier.BROWSER, result, outcome, started)
        return _as_failure(result, outcome, Tier.BROWSER)

    def _record_metric(
        self,
        site: str,
        action_name: str,
        tier: Tier,
        result: object,
        outcome: Outcome,
        started: float,
    ) -> None:
        """Store one executed attempt for `site2cli stats`: names and numbers only."""
        try:
            info = result if isinstance(result, dict) else {}
            usage = info.get("llm_usage") or {}
            self._registry.record_metric(
                site,
                action_name,
                tier.value,
                str(info.get("transport") or ("browser" if tier is Tier.BROWSER else "")),
                outcome.value,
                int((time.monotonic() - started) * 1000),
                int(usage.get("input_tokens") or 0),
                int(usage.get("output_tokens") or 0),
            )
        except Exception:
            # Deliberately swallowed, the one place that is right: metrics are
            # bookkeeping, and a failed write (locked or read-only database, odd
            # tier result) must never fail or change the run it describes.
            pass

    def _record_http_evidence(
        self, domain: str, action: SiteAction, outcome: Outcome
    ) -> None:
        """Update what is known about direct HTTP from a real direct call."""
        if outcome is Outcome.SUCCESS:
            new = Transport.HTTP_VERIFIED
        elif outcome in REJECTED:
            # Auth, session or site changes can make old evidence stale. The
            # endpoint stays registered; it just has to prove itself again.
            new = Transport.HTTP_CANDIDATE
        else:
            return
        if action.transport is not new:
            self._registry.update_action_transport(domain, action.name, new)

    def _maybe_promote(self, domain: str, action: SiteAction) -> None:
        """Auto-promote action to a higher tier if it's consistently successful."""
        if action.tier == Tier.API:
            return  # Already at highest tier
        if action.tier == Tier.WORKFLOW and not _may_use_direct_http(action):
            return  # Browser successes are not evidence that plain HTTP works

        # Promote after 5 consecutive successes with 0 recent failures
        if action.success_count >= 5 and action.failure_count == 0:
            if action.tier == Tier.BROWSER:
                new_tier = Tier.WORKFLOW
            else:
                new_tier = Tier.API

            self._registry.update_action_tier(domain, action.name, new_tier)


def _workflow_refusal(workflow: RecordedWorkflow, params: dict, confirmed: bool) -> dict | None:
    """Why a recorded workflow is not replayed with these arguments, or ``None`` (issue #138).

    Nothing has been opened yet. The rules are the ones of a captured form
    action: one that may write runs only with ``--submit``, and an argument
    the steps have no place for is an error, not ignored (the steps would run
    on the record they were recorded on).
    """
    # ponytail: steps remembered from an LLM-driven run (`auto_cached`) keep
    # their own rule: `--cache-steps` was the opt-in, and a refusal here would
    # only hand the same write to the LLM-driven tier.
    known = sorted({p.name for p in workflow.parameters} | slots(workflow))
    takes = {"known_arguments": known}
    if workflow.may_write and not confirmed:
        # The very dict a captured form action answers with when --submit is
        # missing (direct_api._submit_form). Not `invalid_arguments`: the
        # arguments were not looked at, a go-ahead is what is missing.
        return {
            **failure(
                Outcome.FAILED,
                "This workflow's steps may submit or change something on the site. Nothing"
                " was opened. Re-run with --submit to replay them.",
                dispatched=False,
            ),
            "confirmation_required": True,
        }
    unknown = sorted(set(params) - set(known))
    examples = {p.name: p.example for p in workflow.parameters if p.example is not None}
    if workflow.may_write:
        # Every argument must be given: one left out would be written with the
        # value of the recording session, on whatever record was asked for.
        said = {n: f" (for example {v}, the recording's value)" for n, v in examples.items()}
        missing = [name + said.get(name, "") for name in known if name not in params]
    else:
        missing = sorted(slots(workflow) - set(params) - set(examples))
    switches = {p.name for p in workflow.parameters if p.param_type == "boolean"}
    unclear = sorted(n for n in switches & set(params) if as_switch(str(params[n])) is None)
    if unknown or missing or unclear:
        return {
            **failure(
                Outcome.FAILED,
                (f"Unknown argument(s): {', '.join(unknown)}. " if unknown else "")
                + (f"Missing argument(s): {', '.join(missing)}. " if missing else "")
                + (f"Give true or false for: {', '.join(unclear)}. " if unclear else "")
                + f"This workflow takes: {', '.join(known) or 'no arguments'}. Nothing was opened.",
                dispatched=False,
                invalid_arguments=True,
            ),
            **takes,
        }
    return None


def _write_evidence(result: dict) -> dict:
    """What a finished replay of steps that may write is evidence of, under the
    ``outcome`` and ``submitted`` keys a captured form action answers with."""
    saw = [f"{s['saw']} ({s['status']})" for s in result.get("results") or [] if s.get("saw")]
    if result.get("nothing_sent"):
        evidence = (
            "The record already had the requested values, so its save was not clicked and"
            " nothing was sent."
        )
    elif saw:
        evidence = (
            "Success means the save request recorded for these steps was sent and answered: "
            f"{'; '.join(saw)}. The saved values were not read back."
        )
    else:
        evidence = (
            "Every step ran, but no save request was recorded for these steps, so nothing"
            " shows that anything was saved."
        )
    return {"outcome": Outcome.SUCCESS.value, "submitted": bool(saw), "evidence": evidence}


def _no_all_pages(why: str) -> dict:
    """`--all-pages` refused before anything was dispatched."""
    return failure(
        Outcome.FAILED,
        f"--all-pages needs a discovered direct-API action: {why}",
        dispatched=False,
        invalid_arguments=True,
    )


def _may_use_direct_http(action: SiteAction) -> bool:
    """Whether an action may be moved onto the direct-HTTP tier.

    Verified actions may. An unverified one may only if it is a safe read, so
    that the first real call doubles as the check; a mutation is never sent
    just to find out whether plain HTTP works.
    """
    if action.endpoint is None or action.transport is Transport.BROWSER_REQUIRED:
        return False
    if action.transport is Transport.HTTP_VERIFIED:
        return True
    return is_replay_safe(action.endpoint)


def _normalize_action_name(name: str) -> str:
    """Normalize an action name for tolerant matching."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def _find_action(site: SiteEntry, action_name: str) -> SiteAction | None:
    """Find an action by name in a site entry.

    Matches exactly first, then falls back to normalized comparison so
    operationId-style names (``get_api_products``) resolve against legacy
    registry entries (``GET_/api/products``) and vice versa.
    """
    for action in site.actions:
        if action.name == action_name:
            return action
    wanted = _normalize_action_name(action_name)
    matches = [a for a in site.actions if _normalize_action_name(a.name) == wanted]
    if len(matches) == 1:
        return matches[0]
    # Zero matches, or ambiguous (several actions normalize to the same
    # name): let the caller report the available actions.
    return None


def _tier_fallback_order(starting_tier: Tier) -> list[Tier]:
    """Get the order of tiers to try, starting from the given tier."""
    all_tiers = [Tier.API, Tier.WORKFLOW, Tier.BROWSER]
    idx = all_tiers.index(starting_tier)
    return all_tiers[idx:] + all_tiers[:idx]


def _as_failure(result: object, outcome: Outcome, tier: Tier) -> dict:
    """Make sure a non-success result says so in machine-readable form."""
    if outcome is Outcome.SUCCESS or not isinstance(result, dict):
        return result  # type: ignore[return-value]
    return {
        "error": f"{tier.name} tier did not complete the action",
        **result,
        "outcome": outcome.value,
        "tier": tier.name.lower(),
    }


def _may_try_next_tier(
    action: SiteAction, tier: Tier, outcome: Outcome, result: dict
) -> bool:
    """Whether another tier may attempt the action without risking a duplicate.

    Rate limits are never bypassed by switching tiers. Otherwise a retry is
    allowed when the request provably did not execute (one HTTP request that
    the server rejected, or a tier that says it dispatched nothing) or when
    the operation is a safe read. A browser or workflow run may have clicked
    and submitted before it hit a login wall, so its rejection proves nothing.
    """
    if outcome is Outcome.RATE_LIMITED:
        return False
    if tier is Tier.WORKFLOW and result.get("requires_review"):
        return False  # a recorded step that may write was reached (issue #138)
    if result.get("dispatched") is False:
        return True
    if action.endpoint is not None and is_replay_safe(action.endpoint):
        return True
    # A rejection read from a GraphQL 200 body is marked for review when the
    # operation is a mutation: part of it may have run (issue #8).
    return tier is Tier.API and outcome in REJECTED and not result.get("requires_review")


def _report(failures: list[dict]) -> dict:
    """Pick the failure the caller should see when several tiers failed.

    An attempt whose completion is uncertain always wins, because the caller
    must review it. Otherwise it is the first one: why the action's own tier
    failed (e.g. auth_required) says more than a fallback's generic failure.
    """
    main = next((f for f in failures if f.get("requires_review")), failures[0])
    others = [f for f in failures if f is not main]
    if others:
        main["fallbacks"] = [
            {"tier": f.get("tier"), "outcome": f["outcome"], "error": f.get("error")}
            for f in others
        ]
    return main
