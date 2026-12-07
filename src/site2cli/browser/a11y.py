"""Accessibility tree extraction for better page representation."""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.async_api import Locator, Page

_log = logging.getLogger("site2cli")
_warned: set[str] = set()
_NODE_ATTR = "data-site2cli-node"
# Structural wrappers the tree is read through: their children move up a level.
_TRANSPARENT_ROLES = frozenset({"none", "generic", "InlineTextBox", "LabelText", "MenuListPopup"})


# Roles with no meaning of their own that a page may hang a click handler on.
_BARE_ROLES = frozenset({"generic", "listitem"})
_CLICK_EVENTS = frozenset({"click", "mousedown", "mouseup"})
MAX_REVEALED = 300


@dataclass
class Revealed:
    """What a document showed when it was first read, kept by a caller that reads
    it again after each step: elements that appear later are the revealed ones."""

    root: int | None = None  # the document's node: another one is another page
    base: set[int] = field(default_factory=set)


class A11yUnavailableError(RuntimeError):
    """The accessibility tree could not be read from this page."""


def warn_a11y_unavailable(caller: str, exc: Exception) -> None:
    """Log that `caller` is running without the accessibility tree, once per process."""
    if caller not in _warned:
        _warned.add(caller)
        _log.warning("Accessibility tree unavailable for %s: %s", caller, exc)


async def a11y_snapshot(page: Page, revealed: Revealed | None = None) -> dict | None:
    """Read the page's accessibility tree as nested role/name/value/checked/children dicts.

    `page.accessibility` was removed from Playwright, so this asks Chromium directly
    (CDP `Accessibility.getFullAXTree`). Each node keeps its `backend_node_id` so an
    indexed element can be resolved to the exact DOM node later.

    With ``revealed`` (issue #133), an element without a role of its own that has
    appeared since the document was first read with it, has a click handler and
    text is a node of role ``clickable``: a menu drawn as bare ``<span>``/``<li>``
    items is otherwise nothing but text.

    Raises:
        A11yUnavailableError: the tree could not be read (e.g. not a Chromium page).
    """
    # ponytail: main frame of a Chromium page only; other engines would need
    # locator.aria_snapshot(), which has no element handle for [@N] actions.
    try:
        session = await page.context.new_cdp_session(page)
        try:
            ax_nodes = (await session.send("Accessibility.getFullAXTree"))["nodes"]
            clickable = await _revealed_clickables(session, ax_nodes, revealed)
        finally:
            await session.detach()
        by_id = {n["nodeId"]: n for n in ax_nodes}
        roots = _convert_ax_node(ax_nodes[0], by_id, "", clickable) if ax_nodes else []
    except Exception as exc:
        raise A11yUnavailableError(f"{type(exc).__name__}: {exc}"[:300]) from exc
    return roots[0] if roots else None


async def _revealed_clickables(
    session: object, ax_nodes: list[dict], revealed: Revealed | None
) -> frozenset[int]:
    """DOM node ids of the role-less elements that appeared since ``revealed`` was
    first filled for this document and that have a click handler of their own."""
    # ponytail: covered are elements the tree shows as `generic` (span, div, an
    # anchor without href and without a listener) or `listitem`, absent from the
    # tree at the document's first read (display:none or not yet inserted), with
    # a click/mousedown/mouseup listener on the element itself. The tree does not
    # say an element has a handler (it only un-ignores a <span> that has one, and
    # shows a <div> either way), so the listeners are asked from the debugger for
    # these candidates only, at most MAX_REVEALED per read. Not covered: a handler
    # delegated to an ancestor, a menu hidden by opacity or position (it was in
    # the first read), and anything there when the page loaded. Upgrade: ask the
    # ancestors' listeners, and compare bounding boxes to see what became visible.
    if revealed is None or not ax_nodes:
        return frozenset()
    shown = {
        n["backendDOMNodeId"]: (n.get("role") or {}).get("value", "")
        for n in ax_nodes
        if not n.get("ignored") and n.get("backendDOMNodeId") is not None
    }
    root = ax_nodes[0].get("backendDOMNodeId")
    if revealed.root != root:
        revealed.root, revealed.base = root, set(shown)
        return frozenset()
    new = [i for i, role in shown.items() if role in _BARE_ROLES and i not in revealed.base]
    found: set[int] = set()
    for node_id in new[:MAX_REVEALED]:
        try:
            resolved = await session.send("DOM.resolveNode", {"backendNodeId": node_id})
            listeners = await session.send(
                "DOMDebugger.getEventListeners", {"objectId": resolved["object"]["objectId"]}
            )
        except Exception:
            continue  # gone since the tree was read
        if any(listener["type"] in _CLICK_EVENTS for listener in listeners["listeners"]):
            found.add(node_id)
    return frozenset(found)


def _convert_ax_node(
    ax: dict, by_id: dict[str, dict], parent_label: str, clickable: frozenset[int] = frozenset()
) -> list[dict]:
    """Convert one CDP AX node; an ignored or structural node yields its children instead.

    A node in ``clickable`` that has text of its own becomes a ``clickable`` node
    named by that text."""
    role = (ax.get("role") or {}).get("value", "")
    name = str((ax.get("name") or {}).get("value", "") or "").strip()
    role = {"RootWebArea": "WebArea", "StaticText": "text"}.get(role, role)
    value = (ax.get("value") or {}).get("value")
    transparent = ax.get("ignored") or role in _TRANSPARENT_ROLES
    if role == "text" and (not name or name in parent_label):
        return []  # whitespace, or text its parent's name or value already carries
    label = parent_label if transparent else f"{name}\n{value or ''}"
    children: list[dict] = []
    for child_id in ax.get("childIds", []):
        if child_id in by_id:
            children.extend(_convert_ax_node(by_id[child_id], by_id, label, clickable))
    texts = [c["name"] for c in children if c["role"] == "text"]
    if ax.get("backendDOMNodeId") in clickable and texts and not ax.get("ignored"):
        return [
            {
                "role": "clickable",
                "name": " ".join(texts),
                "children": [c for c in children if c["role"] != "text"],
                "backend_node_id": ax["backendDOMNodeId"],
            }
        ]
    if transparent:
        return children
    node: dict = {"role": role, "name": name, "children": children}
    if ax.get("backendDOMNodeId") is not None:
        node["backend_node_id"] = ax["backendDOMNodeId"]
    if value not in (None, ""):
        node["value"] = str(value)
    for prop in ax.get("properties") or []:
        prop_value = (prop.get("value") or {}).get("value")
        if prop["name"] == "checked":
            node["checked"] = prop_value in (True, "true")
            if prop_value == "mixed":
                node["mixed"] = True
        elif prop["name"] == "expanded":
            node["expanded"] = prop_value in (True, "true")
        elif prop["name"] == "disabled" and prop_value in (True, "true"):
            node["disabled"] = True
        elif prop["name"] == "selected" and role == "option":
            node["selected"] = prop_value in (True, "true")
    return [node]


_INTERACTIVE_ROLES = frozenset({
    "button", "link", "textbox", "checkbox", "combobox",
    "menuitem", "tab", "radio", "switch", "slider",
    "searchbox", "spinbutton", "option", "menuitemcheckbox",
    "menuitemradio",
    # A <select multiple> (or role=listbox) is one control; only its options
    # were indexed, so a list that leaves options out never showed it (#127).
    "listbox",
    # A role-less element with a click handler, revealed after a step (#133).
    "clickable",
})


@dataclass
class A11yNode:
    """Represents a node in the accessibility tree."""

    role: str
    name: str
    level: int = 0
    checked: bool | None = None
    mixed: bool = False  # a checkbox that is neither on nor off
    expanded: bool | None = None  # None: the element does not open or close
    disabled: bool = False
    selected: bool | None = None  # an option: whether it is chosen
    value: str = ""
    index: int | None = None  # Sequential index for interactive elements
    backend_node_id: int | None = None  # Chromium DOM node behind this entry


async def extract_a11y_tree(
    page: Page, max_depth: int = 5, revealed: Revealed | None = None
) -> list[A11yNode]:
    """Extract the accessibility tree (see `a11y_snapshot`).

    Args:
        page: Playwright page instance.
        max_depth: Maximum tree depth to traverse.
        revealed: The caller's baseline; with it, role-less elements with a click
            handler that appeared since the first read are indexed as `clickable`.

    Returns:
        Flattened list of A11yNode objects with indexed interactive elements.

    Raises:
        A11yUnavailableError: the tree could not be read.
    """
    snapshot = await a11y_snapshot(page, revealed)
    if not snapshot:
        return []

    nodes: list[A11yNode] = []
    counter = [0]  # mutable counter for index assignment
    _walk_tree(snapshot, nodes, depth=0, max_depth=max_depth, counter=counter)
    return nodes


def _walk_tree(
    node: dict,
    nodes: list[A11yNode],
    depth: int,
    max_depth: int,
    counter: list[int] | None = None,
) -> None:
    """Recursively walk the accessibility tree and flatten to node list."""
    if depth > max_depth:
        return

    role = node.get("role", "")
    name = (node.get("name") or "").strip()

    # Skip generic/structural roles with no useful info
    if role not in ("none", "generic", "") or name:
        # Assign index to interactive elements
        index = None
        if counter is not None and role in _INTERACTIVE_ROLES:
            index = counter[0]
            counter[0] += 1

        nodes.append(
            A11yNode(
                role=role,
                name=name,
                level=depth,
                checked=node.get("checked"),
                mixed=node.get("mixed", False),
                expanded=node.get("expanded"),
                disabled=node.get("disabled", False),
                selected=node.get("selected"),
                value=node.get("value", ""),
                index=index,
                backend_node_id=node.get("backend_node_id"),
            )
        )

    for child in node.get("children", []):
        _walk_tree(child, nodes, depth + 1, max_depth, counter)


def format_a11y_for_llm(nodes: list[A11yNode], max_items: int = 150) -> str:
    """Format accessibility nodes as concise text for LLM context.

    Interactive elements are prefixed with [@N] for indexed interaction.
    `mixed` and `expanded` are not part of this text: they are shown by
    `discover --interactive` only (issue #133).

    Args:
        nodes: List of A11yNode objects.
        max_items: Maximum number of nodes to include.

    Returns:
        Formatted string representation.
    """
    lines: list[str] = []
    for node in nodes[:max_items]:
        indent = "  " * node.level
        if node.index is not None:
            parts = [f"{indent}[@{node.index}] [{node.role}]"]
        else:
            parts = [f"{indent}[{node.role}]"]
        if node.name:
            parts.append(f'"{node.name}"')
        if node.value:
            parts.append(f"value={node.value}")
        if node.checked is not None:
            parts.append(f"checked={node.checked}")
        if node.disabled:
            parts.append("disabled")
        lines.append(" ".join(parts))

    if len(nodes) > max_items:
        lines.append(f"  ... ({len(nodes) - max_items} more nodes)")

    return "\n".join(lines)


def get_node_by_index(nodes: list[A11yNode], idx: int) -> A11yNode | None:
    """Find an A11yNode by its element index."""
    for node in nodes:
        if node.index == idx:
            return node
    return None


def build_locator_from_node(node: A11yNode) -> str:
    """Build a Playwright locator string from an A11yNode.

    Returns a role-based locator like: role=button[name="Submit"]
    """
    locator = f'role={node.role}[name="{node.name}"]' if node.name else f"role={node.role}"
    return locator


async def get_a11y_hash(page: Page) -> str:
    """Get SHA256 hash of accessibility snapshot for change detection."""
    try:
        snapshot = await a11y_snapshot(page)
    except A11yUnavailableError as exc:
        warn_a11y_unavailable("change detection", exc)
        return ""
    content = json.dumps(snapshot, sort_keys=True, default=str)
    return hashlib.sha256(content.encode()).hexdigest()


async def locator_for_node(page: Page, node: A11yNode) -> Locator:
    """Locator for exactly the element an indexed node was read from.

    Role and name are not unique (two "Save" buttons), so the DOM node the tree
    reported is tagged with an attribute and located by it.
    """
    if node.backend_node_id is None:
        return page.get_by_role(node.role, name=node.name).first
    session = await page.context.new_cdp_session(page)
    try:
        resolved = await session.send("DOM.resolveNode", {"backendNodeId": node.backend_node_id})
        await session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": resolved["object"]["objectId"],
                "functionDeclaration": f"function(v) {{ this.setAttribute('{_NODE_ATTR}', v); }}",
                "arguments": [{"value": str(node.backend_node_id)}],
            },
        )
    finally:
        await session.detach()
    return page.locator(f'[{_NODE_ATTR}="{node.backend_node_id}"]')


async def ask_nodes(
    page: Page, nodes: list[A11yNode], function: str, *, element: bool = False
) -> list:
    """Call ``function`` (a JS function declaration: ``this`` is the element, its one
    argument the node's name) on the DOM element of each node, in one CDP session.

    Returns, per node, the function's value; with ``element`` the function returns
    an element and the answer is that element's backend node id. ``None`` for a
    node that is gone or whose call failed."""
    answers: list = []
    session = await page.context.new_cdp_session(page)
    try:
        for node in nodes:
            try:
                resolved = await session.send(
                    "DOM.resolveNode", {"backendNodeId": node.backend_node_id}
                )
                call = {
                    "objectId": resolved["object"]["objectId"],
                    "functionDeclaration": function,
                    "arguments": [{"value": node.name}],
                    "returnByValue": not element,
                }
                result = (await session.send("Runtime.callFunctionOn", call))["result"]
                if element:
                    described = await session.send(
                        "DOM.describeNode", {"objectId": result["objectId"]}
                    )
                    answers.append(described["node"]["backendNodeId"])
                else:
                    answers.append(result.get("value"))
            except Exception:
                answers.append(None)
    finally:
        await session.detach()
    return answers
