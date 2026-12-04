"""HTML form fields as data (issue #111).

An edit page keeps a record's values in its form controls: a review's rating is
the checked radio, a product's colour the selected ``<option>``. This reads a
form's current values with the stdlib parser. It never builds or sends a
submission, and never returns the value of a password or secret-named field.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx

from site2cli.content.tables import _PASSWORD_FIELD
from site2cli.har import _SECRET_NAME
from site2cli.outcome import Outcome, failure, is_challenge

_BUTTONS = frozenset({"submit", "button", "image", "reset"})  # controls, not values
_NO_TEXT = frozenset({"script", "style", "template"})


def _clean(parts: list[str]) -> str:
    return " ".join("".join(parts).split())


@dataclass
class _Label:
    target: str  # the ``for`` id; "" for a label that wraps its control
    parts: list[str] = field(default_factory=list)


@dataclass
class _Control:
    """One named control as written in the page."""

    name: str
    type: str
    id: str = ""
    value: str = ""
    aria: str = ""
    checked: bool = False
    disabled: bool = False
    wrapped_by: _Label | None = None
    parts: list[str] = field(default_factory=list)  # textarea text
    # (value, text, selected) per <option>
    options: list[tuple[str, str, bool]] = field(default_factory=list)


@dataclass
class HtmlForm:
    """One ``<form>``: its attributes and its named controls, in page order."""

    index: int  # 1-based position on the page
    id: str = ""
    classes: tuple[str, ...] = ()
    action: str = ""
    method: str = "get"
    controls: list[_Control] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)  # control id -> label text

    def _label(self, control: _Control) -> str:
        if control.id and control.id in self.labels:
            return self.labels[control.id]
        if control.wrapped_by is not None:
            return _clean(control.wrapped_by.parts)
        return control.aria

    @property
    def has_password(self) -> bool:
        return any(c.type == "password" for c in self.controls)

    @property
    def names(self) -> set[str]:
        """Names that identify this form: a secret one (``form_key``) is on every
        page of the site, the login page included, so it is not evidence."""
        return {c.name for c in self.controls if not _secret(c)}

    @property
    def size(self) -> int:
        """Distinct named, visible, non-secret fields: what ``auto`` ranks by."""
        return len({c.name for c in self.controls if c.type != "hidden" and not _secret(c)})

    def fields(self) -> list[dict]:
        """One dict per field, in page order; a radio group is one field."""
        out: list[dict] = []
        groups: dict[str, dict] = {}
        for control in self.controls:
            label = self._label(control)
            item: dict = {"name": control.name, "type": control.type, "label": label}
            if control.type == "radio":
                group = groups.get(control.name)
                if group is None:
                    # The group's own caption is not tied to it in markup: no label.
                    group = groups[control.name] = {
                        **item,
                        "label": "",
                        "value": None,
                        "text": "",
                        "checked": False,
                        "disabled": True,
                    }
                    out.append(group)
                group["disabled"] = group["disabled"] and control.disabled
                if control.checked:
                    # The id often says more than the label (Magento's rating
                    # stars are all labelled with a star; the id is Rating_4).
                    group.update(value=control.value, text=label, checked=True, id=control.id)
                continue
            if _secret(control):
                out.append({**item, "redacted": True, "disabled": control.disabled})
                continue
            if control.type == "textarea":
                text = "".join(control.parts)
                item["value"] = text[1:] if text.startswith("\n") else text
            elif control.type == "select-multiple":
                chosen = [o for o in control.options if o[2]]
                item["value"] = [o[0] for o in chosen]
                item["text"] = [o[1] for o in chosen]
            elif control.type == "select":
                # A browser shows the first option when none is marked selected.
                chosen = [o for o in control.options if o[2]] or control.options[:1]
                item["value"] = chosen[-1][0] if chosen else None
                item["text"] = chosen[-1][1] if chosen else ""
            else:
                item["value"] = control.value
                if control.type == "checkbox":
                    item["checked"] = control.checked
            item["disabled"] = control.disabled
            out.append(item)
        return out


def _secret(control: _Control) -> bool:
    return control.type == "password" or bool(_SECRET_NAME.search(control.name))


def field_values(fields: list[dict]) -> dict:
    """``{name: value}`` as the form holds it now. An unchecked checkbox has no
    value (``None``); a name used by several fields maps to a list."""
    seen: dict[str, list] = {}
    lists: set[str] = set()  # a multi-select, or a name several fields share
    for item in fields:
        if item.get("redacted"):
            continue
        name = item["name"]
        if name in seen or isinstance(item["value"], list):
            lists.add(name)
        values = seen.setdefault(name, [])
        if isinstance(item["value"], list):
            values += item["value"]
        elif item.get("checked", True):
            values.append(item["value"])
    return {
        name: values if name in lists else next(iter(values), None)
        for name, values in seen.items()
    }


class _FormParser(HTMLParser):
    # ponytail: only controls inside a <form> element are read; a control tied
    # to a form by its form="id" attribute, or a page that builds its fields in
    # JavaScript (Magento's product edit page), yields nothing. Upgrade: honour
    # form=, and read such pages in the browser tier.

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[HtmlForm] = []
        self._form: HtmlForm | None = None
        self._labels: list[_Label] = []  # open labels, innermost last
        self._textarea: _Control | None = None
        self._select: _Control | None = None
        self._option: tuple[str | None, bool, list[str]] | None = None
        self._skip = 0

    def _end_option(self) -> None:
        if self._option is not None and self._select is not None:
            value, selected, parts = self._option
            text = _clean(parts)
            self._select.options.append((text if value is None else value, text, selected))
        self._option = None

    def _control(self, attr: dict[str, str], kind: str) -> _Control | None:
        if self._form is None or not attr.get("name"):
            return None
        wrapper = next((lb for lb in reversed(self._labels) if not lb.target), None)
        control = _Control(
            name=attr["name"],
            type=kind,
            id=attr.get("id", ""),
            value=attr.get("value", "on" if kind in ("checkbox", "radio") else ""),
            aria=attr.get("aria-label", ""),
            checked="checked" in attr,
            disabled="disabled" in attr,
            wrapped_by=wrapper,
        )
        self._form.controls.append(control)
        return control

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag in _NO_TEXT:
            self._skip += 1
        elif tag == "form":
            self._form = HtmlForm(
                index=len(self.forms) + 1,
                id=attr.get("id", ""),
                classes=tuple(attr.get("class", "").split()),
                action=attr.get("action", ""),
                method=(attr.get("method") or "get").lower(),
            )
            self.forms.append(self._form)
        elif tag == "label":
            self._labels.append(_Label(target=attr.get("for", "")))
        elif tag == "input":
            kind = (attr.get("type") or "text").lower()
            if kind not in _BUTTONS:
                self._control(attr, kind)
        elif tag == "textarea":
            self._textarea = self._control(attr, "textarea")
        elif tag == "select":
            self._select = self._control(
                attr, "select-multiple" if "multiple" in attr else "select"
            )
        elif tag in ("option", "optgroup"):
            self._end_option()
            if tag == "option":
                self._option = (attr.get("value"), "selected" in attr, [])

    def handle_endtag(self, tag: str) -> None:
        if tag in _NO_TEXT:
            self._skip = max(self._skip - 1, 0)
        elif tag == "form":
            self._form = None
        elif tag == "label" and self._labels:
            label = self._labels.pop()
            if label.target and self._form is not None:
                self._form.labels.setdefault(label.target, _clean(label.parts))
        elif tag == "textarea":
            self._textarea = None
        elif tag in ("option", "optgroup"):
            self._end_option()
        elif tag == "select":
            self._end_option()
            self._select = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._textarea is not None:
            self._textarea.parts.append(data)
        elif self._option is not None:
            self._option[2].append(data)
        elif self._select is None:  # option text is not label text
            for label in self._labels:
                label.parts.append(data)


def parse_forms(html: str) -> list[HtmlForm]:
    """Every ``<form>`` in the document, in page order."""
    parser = _FormParser()
    parser.feed(html)
    parser.close()
    return parser.forms


def rank_forms(forms: list[HtmlForm]) -> list[HtmlForm]:
    """Forms with at least one visible, non-secret field; most such fields first."""
    # ponytail: field count only, so a wide filter form beats a short edit form;
    # the caller lists the others so the user can pick one explicitly.
    return sorted((f for f in forms if f.size), key=lambda f: f.size, reverse=True)


def select_form(forms: list[HtmlForm], select: str = "") -> HtmlForm | None:
    """Pick a form: ``""`` = the best of :func:`rank_forms`, ``"2"`` = second on
    the page, anything else = an ``id`` or a class name (``#``/``.`` prefix optional)."""
    if select.isdigit():
        return forms[int(select) - 1] if 0 < int(select) <= len(forms) else None
    if select:
        name = select.lstrip("#.")
        return next((f for f in forms if f.id == name), None) or next(
            (f for f in forms if name in f.classes), None
        )
    return next(iter(rank_forms(forms)), None)


def form_result(result: dict, spec: dict) -> dict:
    """Turn a successful HTML fetch (a tier result dict) into a form's fields.

    A page without the form is never an empty success: a logged-out page is
    ``auth_required``, anything else ``unexpected_response``.
    """
    data = result.get("data")
    html = data.get("text", "") if isinstance(data, dict) else ""
    select = str(spec.get("select") or "")
    expected = set(spec.get("fields") or [])
    discovering = bool(spec.get("candidates"))
    forms = parse_forms(html)
    # The most fields alone changes with the page: only a form sharing a field
    # name seen at discovery may answer for the action.
    pool = [f for f in forms if expected & f.names] if expected and not select else forms
    form = select_form(pool, select)
    base = {**result, "data": None}  # do not hand the caller the whole page on failure
    if form is not None and not select and discovering and form.has_password:
        # ponytail: a real edit form with a password field (a user's account
        # page) is refused under "auto" too; naming the form registers it.
        return {
            **base,
            **failure(
                Outcome.AUTH_REQUIRED,
                "The page's main form asks for a password: it looks like a login page."
                f" If it is the form you want, name it: --form {form.index}",
            ),
        }
    if form is None or not form.names or (expected and not expected & form.names):
        if is_challenge(httpx.Headers(result.get("headers") or {}), html):
            return {**base, **failure(Outcome.CHALLENGE, "Bot challenge page returned")}
        if _PASSWORD_FIELD.search(html):
            return {
                **base,
                **failure(Outcome.AUTH_REQUIRED, "Got a login page instead of the form"),
            }
        wanted = f"form '{select}'" if select else "form"
        if form is None or not form.names:
            error = f"Page has no {wanted} with named fields ({len(forms)} form(s) found)"
        else:
            error = (
                "Form has none of the fields seen at discovery;"
                f" got: {sorted(form.names)[:10]}"
            )
        return {**base, **failure(Outcome.UNEXPECTED_RESPONSE, error, requires_review=True)}
    fields = form.fields()
    payload: dict = {
        "fields": fields,
        "values": field_values(fields),
        "form": {
            "index": form.index,
            "id": form.id,
            "action": form.action,
            "method": form.method,
            "forms_on_page": len(forms),
        },
    }
    if discovering and not select:
        # Discovery only: what "auto" passed over, so the user can pick explicitly.
        payload["candidates"] = [
            {"index": f.index, "id": f.id, "classes": list(f.classes), "fields": f.size}
            for f in forms
            if f is not form
        ]
    return {**result, "data": payload}
