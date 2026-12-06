"""Register a server-rendered HTML table page as a runnable action (issue #50)."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlparse

from site2cli.content.forms import settable
from site2cli.discovery.analyzer import _normalize_path
from site2cli.discovery.spec_generator import make_unique_operation_ids
from site2cli.models import (
    EndpointInfo,
    ParameterInfo,
    SiteAction,
    SiteEntry,
    Tier,
    html_kind,
)
from site2cli.outcome import Outcome
from site2cli.registry import SiteRegistry
from site2cli.tiers.direct_api import DirectAPIExecutor

# Magento-style /key/value/ pairs: the key names the parameter (order_id/230, id/353).
_ID_KEY = re.compile(r"(?:[a-z0-9]+_)*id", re.IGNORECASE)


class TableDiscoveryError(Exception):
    """The page could not be registered; nothing was written."""


def _parameterise(path: str, taken: set[str]) -> tuple[str, dict[str, str], str]:
    """Turn id-like segments of ``path`` into ``{name}`` placeholders (#71).

    Uses the analyzer's normaliser, so a table page and a JSON endpoint agree on
    what is an id (numbers, UUIDs, ObjectIDs); words are never parameterised.
    Returns the pattern, the values found, and the path the action is named
    after: a ``key/value`` pair is left out of it, so the name carries no id.
    ``taken`` are names already used by the URL's query parameters.
    """
    # ponytail: only a key that is "id" or ends in "_id" names its parameter;
    # other ids are id, id_2, ... A filter held in a path segment that is not
    # id-like (Magento's base64 /filter/<blob>/) stays literal. Upgrade: let the
    # caller mark a segment, e.g. discover --table --path-param filter.
    raw = path.split("/")
    normalised = _normalize_path(path).split("/")
    pattern, label = list(raw), list(raw)
    values: dict[str, str] = {}
    for i, segment in enumerate(raw):
        if len(normalised) != len(raw) or normalised[i] != "{id}" or segment == "{id}":
            continue
        paired = i > 0 and _ID_KEY.fullmatch(raw[i - 1]) is not None
        base = raw[i - 1] if paired else "id"
        name, n = base, 1
        while name in values or name in taken:
            n += 1
            name = f"{base}_{n}"
        values[name] = segment
        pattern[i] = f"{{{name}}}"
        if paired and name == base:
            label[i - 1] = label[i] = ""
    named_after = re.sub(r"/{2,}", "/", "/".join(label))
    return "/".join(pattern), values, named_after


async def discover_table_action(
    registry: SiteRegistry, domain: str, base_url: str, url: str, select: str, kind: str = "table"
) -> tuple[SiteAction, dict]:
    """Fetch ``url`` the way ``run`` will, and register its table as an action.

    ``kind`` is what the action reads from the page: ``"table"`` its rows,
    ``"page"`` the page itself (#110: title, text and links; ``select`` is not
    read), ``"form"`` a form's current field values (#111). Each is the same
    GET; nothing is ever submitted. ``"form_submit"`` reads the form the same
    way, and registers an action that submits it when run with ``--submit``.

    The fetch goes through the API tier itself (stored cookies, ``--header``,
    proxy, outcome classification), so a page that registers is a page that runs.
    Returns the stored action and the rows of this first fetch.
    """
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    path = parsed.path or "/"
    pattern, path_values, named_after = _parameterise(path, set(query))
    submit = kind == "form_submit"
    read_as = "form" if submit else kind  # discovery itself only ever reads
    marker = f"html_{read_as}"
    # "candidates" asks this one fetch for the tables/forms not chosen; it is not stored.
    # A page has no title yet: the first fetch has nothing to compare.
    spec = {} if kind == "page" else {"select": "" if select == "auto" else select, "candidates": 1}
    endpoint = EndpointInfo(
        method="GET",
        path_pattern=pattern,
        parameters=[
            *(
                ParameterInfo(name=k, location="path", required=True, example=v)
                for k, v in path_values.items()
            ),
            *(ParameterInfo(name=k, location="query", example=v) for k, v in query.items()),
        ],
        # The operation ID is built from the description when there is one, so
        # the name survives a later full discover, which recomputes every ID.
        description=f"GET {named_after}" if named_after != path else "",
        response_content_type="text/html",
        **{marker: spec},
    )

    site = registry.get_site(domain)
    if site is None or site.domain != domain:  # a bare host may resolve to another port's site
        site = SiteEntry(
            domain=domain, base_url=base_url, description=f"Auto-discovered API for {domain}"
        )

    result = await DirectAPIExecutor().execute(site, endpoint, {**query, **path_values})
    if result.get("outcome") != Outcome.SUCCESS.value:
        raise TableDiscoveryError(
            f"No {kind} registered ({result.get('outcome')}): {result.get('error')}"
        )
    data = result["data"]
    if read_as == "form":
        # Evidence for later runs: names and labels of the readable fields.
        # Never a value, and never a secret field's name (form_key is on the
        # login page too, so it would vouch for it).
        shown = [f for f in data["fields"] if not f.get("redacted")]
        evidence = {
            "select": spec["select"],
            "fields": list(dict.fromkeys(f["name"] for f in shown)),
            "labels": {f["name"]: f["label"] for f in shown if f["label"]},
        }
    elif kind == "page":
        evidence = {"title": data["title"]}
    else:
        evidence = {"select": spec["select"], "columns": data["columns"]}
    setattr(endpoint, marker, evidence)
    if submit:
        form = data["form"]
        if form["method"] not in ("get", "post") or "multipart" in form.get("enctype", ""):
            raise TableDiscoveryError(
                f"No form_submit registered: a {form['method']} {form.get('enctype', '')} form"
                " cannot be submitted over HTTP here (only urlencoded GET or POST)"
            )
        # ponytail: a field named like one of the page URL's own arguments
        # cannot be set (the name is taken); it is sent as the page holds it.
        taken = {p.name for p in endpoint.parameters}
        names = dict.fromkeys(f["name"] for f in data["fields"] if settable(f))
        endpoint = endpoint.model_copy(
            update={
                "method": form["method"].upper(),
                "html_form": None,
                "html_form_submit": evidence,
                # Names only, as for the read action: no example value is stored.
                "parameters": [
                    *endpoint.parameters,
                    *(ParameterInfo(name=n, location="body") for n in names if n not in taken),
                ],
                "description": f"submit {named_after}",
                "response_content_type": "text/html",
            }
        )

    def same_page(action: SiteAction) -> bool:
        ep = action.endpoint
        return ep is not None and (ep.method.upper(), ep.path_pattern) == (
            endpoint.method,
            endpoint.path_pattern,
        )

    # One action per kind on a path (#115); endpoint_key tells the kinds apart.
    here = [a for a in site.actions if same_page(a)]
    plain = next((a for a in here if html_kind(a.endpoint) is None), None)
    if plain is not None:
        # ponytail: a path already captured as an API endpoint is still refused;
        # upgrade by giving the HTML action its kind suffix here too.
        raise TableDiscoveryError(
            f"{endpoint.method} {endpoint.path_pattern} is already registered as"
            f" action '{plain.name}'"
        )
    existing = next((a for a in here if html_kind(a.endpoint) == kind), None)
    if existing is not None:
        # Merge, not replace: counters, transport evidence and known parameters stay.
        names = {p.name for p in endpoint.parameters}
        endpoint.parameters += [p for p in existing.endpoint.parameters if p.name not in names]
        # The description names the action on a full discover: keep it, suffix and all.
        endpoint.description = existing.endpoint.description
        action = existing.model_copy(update={"endpoint": endpoint})
    else:
        if here:
            # The first kind on this path keeps the plain name; a later one says
            # what it is. In the description, so a full discover (which rebuilds
            # every ID from it) gives the same name whatever the order.
            endpoint.description = f"{endpoint.method} {named_after} {kind}"
        # The ID a full discover would give it, after the endpoints already known.
        known = [a.endpoint for a in site.actions if a.endpoint]
        name = make_unique_operation_ids([*known, endpoint])[-1]
        if any(a.name == name for a in site.actions):
            raise TableDiscoveryError(f"Action name '{name}' is already taken on {domain}")
        action = SiteAction(
            name=name,
            description=(
                f"Submits the form at {endpoint.path_pattern} ({endpoint.method}; a write:"
                " runs only with --submit)"
                if submit
                else f"Current field values of the form at {endpoint.path_pattern} (read-only)"
                if kind == "form"
                else f"Title, text and links of the page at {endpoint.path_pattern}"
                if kind == "page"
                else f"Rows of the HTML table at {endpoint.path_pattern}"
            ),
            tier=Tier.API,
            endpoint=endpoint,
        )
    others = [a for a in site.actions if a is not existing]
    registry.add_site(site.model_copy(update={"actions": [*others, action]}))
    if existing is None and here:
        data = {**data, "same_page_as": [f"{a.name} ({html_kind(a.endpoint)})" for a in here]}
    return action, data
