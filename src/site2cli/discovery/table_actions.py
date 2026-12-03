"""Register a server-rendered HTML table page as a runnable action (issue #50)."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlparse

from site2cli.discovery.spec_generator import make_unique_operation_ids
from site2cli.models import EndpointInfo, ParameterInfo, SiteAction, SiteEntry, Tier
from site2cli.outcome import Outcome
from site2cli.registry import SiteRegistry
from site2cli.tiers.direct_api import DirectAPIExecutor


class TableDiscoveryError(Exception):
    """The page could not be registered; nothing was written."""


async def discover_table_action(
    registry: SiteRegistry, domain: str, base_url: str, url: str, select: str
) -> tuple[SiteAction, dict]:
    """Fetch ``url`` the way ``run`` will, and register its table as an action.

    The fetch goes through the API tier itself (stored cookies, ``--header``,
    proxy, outcome classification), so a page that registers is a page that runs.
    Returns the stored action and the rows of this first fetch.
    """
    # ponytail: the path is stored literally, so a page per record
    # (/order/view/order_id/300/) is one action per record. Upgrade: accept a
    # {placeholder} in the URL plus an example value to fetch at discovery.
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    endpoint = EndpointInfo(
        method="GET",
        path_pattern=parsed.path or "/",
        parameters=[ParameterInfo(name=k, location="query", example=v) for k, v in query.items()],
        response_content_type="text/html",
        # "candidates" asks this one fetch for the tables not chosen; it is not stored.
        html_table={"select": "" if select == "auto" else select, "columns": [], "candidates": 1},
    )

    site = registry.get_site(domain)
    if site is None or site.domain != domain:  # a bare host may resolve to another port's site
        site = SiteEntry(
            domain=domain, base_url=base_url, description=f"Auto-discovered API for {domain}"
        )

    result = await DirectAPIExecutor().execute(site, endpoint, query)
    if result.get("outcome") != Outcome.SUCCESS.value:
        raise TableDiscoveryError(
            f"No table registered ({result.get('outcome')}): {result.get('error')}"
        )
    data = result["data"]
    endpoint.html_table = {"select": endpoint.html_table["select"], "columns": data["columns"]}

    def same_page(action: SiteAction) -> bool:
        ep = action.endpoint
        return ep is not None and (ep.method.upper(), ep.path_pattern) == (
            "GET",
            endpoint.path_pattern,
        )

    existing = next((a for a in site.actions if same_page(a)), None)
    if existing is not None and existing.endpoint.html_table is None:
        # Same key as _merge_endpoints uses; a second action here would be
        # folded into the first on the next discover.
        raise TableDiscoveryError(
            f"GET {endpoint.path_pattern} is already registered as action '{existing.name}'"
        )
    if existing is not None:
        # Merge, not replace: counters, transport evidence and known parameters stay.
        names = {p.name for p in endpoint.parameters}
        endpoint.parameters += [p for p in existing.endpoint.parameters if p.name not in names]
        action = existing.model_copy(update={"endpoint": endpoint})
    else:
        # The ID a full discover would give it, after the endpoints already known.
        known = [a.endpoint for a in site.actions if a.endpoint]
        name = make_unique_operation_ids([*known, endpoint])[-1]
        if any(a.name == name for a in site.actions):
            raise TableDiscoveryError(f"Action name '{name}' is already taken on {domain}")
        action = SiteAction(
            name=name,
            description=f"Rows of the HTML table at {endpoint.path_pattern}",
            tier=Tier.API,
            endpoint=endpoint,
        )
    others = [a for a in site.actions if a is not existing]
    registry.add_site(site.model_copy(update={"actions": [*others, action]}))
    return action, data
