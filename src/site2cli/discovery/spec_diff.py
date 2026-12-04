"""What a re-discovery changed about a site's known endpoints (issue #13).

Re-discovery merges (issue #46): nothing is ever removed, so there is no
"removed" record. A known endpoint the run did not see is reported as
information only; the page may simply not have called it.
"""

from __future__ import annotations

from dataclasses import dataclass

from site2cli.models import EndpointInfo, html_kind, is_html_action

ADDED = "added"
PARAM_ADDED = "param_added"
PARAM_CHANGED = "param_changed"
RESPONSE_CHANGED = "response_changed"
NOT_SEEN = "not_seen"


@dataclass(frozen=True)
class EndpointChange:
    kind: str
    method: str
    path: str
    detail: str
    removed_keys: tuple[str, ...] = ()  # response keys the stored spec has, this run lacks


def endpoint_key(ep: EndpointInfo) -> tuple[str, str]:
    """What makes two discovered endpoints the same one: method and path.

    GraphQL operations share both (issue #8), so the operation is part of the
    path here, after a ``#`` that a request path cannot contain. So is the kind
    of an HTML action (#115): a page's table, page and form actions are three
    endpoints, and none of them is a JSON endpoint a capture may see there.
    """
    path = ep.path_pattern
    if ep.graphql is not None:
        path += f"#{ep.graphql.get('key')}"
    elif html_kind(ep) is not None:
        path += f"#html_{html_kind(ep)}"
    return (ep.method.upper(), path)


_key = endpoint_key


def _response_keys(ep: EndpointInfo) -> set[str] | None:
    props = (ep.response_schema or {}).get("properties")
    return set(props) if isinstance(props, dict) else None


def diff_endpoints(
    known: list[EndpointInfo], merged: list[EndpointInfo], seen: list[EndpointInfo]
) -> list[EndpointChange]:
    """Compare what was ``known`` with the ``merged`` result and this run's ``seen``.

    Records come in ``merged`` order, the not-seen ones last.
    """
    before = {_key(ep): ep for ep in known}
    this_run = {_key(ep): ep for ep in reversed(seen)}  # first occurrence wins, as in the merge
    changes: list[EndpointChange] = []
    for ep in merged:
        method, path = _key(ep)
        old = before.get((method, path))
        if old is None:
            changes.append(EndpointChange(ADDED, method, path, "new endpoint"))
            continue
        new = this_run.get((method, path))
        if new is None:
            continue
        had = {(p.name, p.location): p for p in old.parameters}
        fresh = {(p.name, p.location): p for p in new.parameters}
        for param in ep.parameters:
            ident = (param.name, param.location)
            was = had.get(ident)
            need = "required" if param.required else "optional"
            if was is None:
                detail = f'added param "{param.name}" ({need})'
                changes.append(EndpointChange(PARAM_ADDED, method, path, detail))
                continue
            if was.required != param.required:
                detail = f'param "{param.name}" is now {need}'
                changes.append(EndpointChange(PARAM_CHANGED, method, path, detail))
            now = fresh.get(ident)
            if now is not None and now.param_type != was.param_type:
                # The merge keeps the stored type; this only reports the disagreement.
                detail = (
                    f'param "{param.name}" looked like {now.param_type} this run'
                    f" (stored as {was.param_type})"
                )
                changes.append(EndpointChange(PARAM_CHANGED, method, path, detail))
        # ponytail: response changes are top-level key names of a JSON object only;
        # arrays, nested objects and value types need a recursive schema diff. The
        # merge keeps the stored schema, so the same difference shows on every run.
        old_keys, new_keys = _response_keys(old), _response_keys(new)
        if old_keys is not None and new_keys is not None and old_keys != new_keys:
            parts = []
            if new_keys - old_keys:
                parts.append("new keys " + ", ".join(sorted(new_keys - old_keys)))
            if old_keys - new_keys:
                parts.append("missing keys " + ", ".join(sorted(old_keys - new_keys)))
            detail = "response this run: " + "; ".join(parts)
            changes.append(
                EndpointChange(
                    RESPONSE_CHANGED, method, path, detail, tuple(sorted(old_keys - new_keys))
                )
            )
    changes += [
        EndpointChange(NOT_SEEN, *_key(ep), "known, not seen this run")
        for ep in known
        # An HTML action is fetched from its page, never seen in captured traffic.
        if _key(ep) not in this_run and not is_html_action(ep)
    ]
    return changes


def is_breaking(change: EndpointChange) -> bool:
    """Would this change break a caller written against the stored spec?

    Breaking: a parameter became (or arrived) required, a parameter's type
    changed, a top-level response key disappeared. A new endpoint, a new
    optional parameter, a parameter turning optional and new response keys are
    not. Neither is ``not_seen``: the page may simply not have called it.
    """
    # ponytail: reads the detail text diff_endpoints writes above; give
    # EndpointChange structured fields if a third consumer needs more than yes/no.
    if change.kind == PARAM_ADDED:
        return change.detail.endswith("(required)")
    if change.kind == PARAM_CHANGED:
        return not change.detail.endswith("is now optional")
    if change.kind == RESPONSE_CHANGED:
        return bool(change.removed_keys)  # not the text: a key may be named anything
    return False
