"""HTML form fields as data (issue #111).

An edit page keeps a record's values in its form controls: a review's rating is
the checked radio, a product's colour the selected ``<option>``. This reads a
form's current values with the stdlib parser, and never returns the value of
a password or secret-named field.

For the opt-in submit action it also builds the name/value pairs a browser
would send (:func:`submission`) and judges the page a submission ended on
(:func:`submit_result`). Nothing here sends a request.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

import httpx

from site2cli.content.tables import _PASSWORD_FIELD
from site2cli.har import _SECRET_NAME
from site2cli.outcome import Outcome, failure, is_challenge

_BUTTONS = frozenset({"submit", "button", "image", "reset"})  # controls, not values
_NO_TEXT = frozenset({"script", "style", "template"})
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "wbr"}
)
# ponytail: an error is an element whose class says so (error, errors, errorlist,
# invalid-feedback, alert-danger, message-error...) and that holds text, or a
# control with aria-invalid="true". A site that words its failure in a plain
# paragraph is missed; one that always ships a filled error element (Bootstrap's
# static invalid-feedback) is always refused. Upgrade: a per-action success marker.
_ERROR_CLASS = re.compile(r"(?:^|[\s_-])(?:errors?|errorlist|invalid|danger)(?:$|[\s_-])", re.I)
_SUCCESS_CLASS = re.compile(r"(?:^|[\s_-])success(?:$|[\s_-])", re.I)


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
    enctype: str = ""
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
        self.loose = HtmlForm(index=0)  # controls outside any <form> (issue #133)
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
        # Outside a form, a control with form="id" is that form's, not a loose one.
        if not attr.get("name") or (self._form is None and attr.get("form")):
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
        (self.loose if self._form is None else self._form).controls.append(control)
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
                enctype=attr.get("enctype", "").lower(),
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


def loose_controls(html: str) -> HtmlForm:
    """The named controls that are inside no ``<form>`` element, as one form-like
    object: a block a script posts by fetch/XHR (an order's comment box)."""
    parser = _FormParser()
    parser.feed(html)
    parser.close()
    return parser.loose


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
    if form.enctype:
        payload["form"]["enctype"] = form.enctype
    if discovering and not select:
        # Discovery only: what "auto" passed over, so the user can pick explicitly.
        payload["candidates"] = [
            {"index": f.index, "id": f.id, "classes": list(f.classes), "fields": f.size}
            for f in forms
            if f is not form
        ]
    return {**result, "data": payload}


# --- submission (opt-in: `discover --form-submit`, `run --submit`) ---


def settable(item: dict) -> bool:
    """Whether a field (an item of :meth:`HtmlForm.fields`) may be given as an argument."""
    return not (item.get("redacted") or item.get("disabled") or item["type"] == "file")


def secret_names(form: HtmlForm) -> set[str]:
    return {c.name for c in form.controls if _secret(c)}


def submission(form: HtmlForm, values: dict) -> tuple[list[tuple[str, str]], str]:
    """The name/value pairs a browser would send for ``form``, with ``values``
    in place of the page's own for the fields they name. Returns ``(pairs, error)``.

    Everything not named is sent as the page holds it, hidden and secret fields
    (a CSRF token, a form key) included. A secret, disabled or file field cannot
    be named. A radio, checkbox or select only takes a value the page offers;
    ``""`` unticks a checkbox.
    """
    # ponytail: the pressed button's own name=value is not sent (the parser
    # does not read buttons), and a typed password cannot be supplied. Upgrade:
    # a --submit-button choice, and reading a secret field from the keyring.
    open_to = {
        c.name: [o for o in form.controls if o.name == c.name]
        for c in form.controls
        if not (c.disabled or _secret(c) or c.type == "file")
    }
    missing = sorted(set(values) - set(open_to))
    if missing:
        return [], f"Field(s) not in the form now, or not settable: {', '.join(missing)}"
    pairs: list[tuple[str, str]] = []
    for c in form.controls:
        if c.disabled or c.type == "file" or c.name in values:
            continue
        if c.type in ("checkbox", "radio"):
            pairs += [(c.name, c.value)] * c.checked
        elif c.type == "textarea":
            text = "".join(c.parts)
            pairs.append((c.name, text[1:] if text.startswith("\n") else text))
        elif c.type.startswith("select"):
            chosen = [o for o in c.options if o[2]]
            if c.type == "select":
                chosen = chosen[-1:] or c.options[:1]
            pairs += [(c.name, o[0]) for o in chosen]
        else:
            pairs.append((c.name, c.value))
    for name, value in values.items():
        given = [str(v) for v in value] if isinstance(value, list) else [str(value)]
        controls = open_to[name]
        if all(c.type in ("checkbox", "radio") or c.type.startswith("select") for c in controls):
            if all(c.type == "checkbox" for c in controls):
                given = [v for v in given if v]
            offered = {c.value for c in controls if not c.type.startswith("select")}
            offered |= {o[0] for c in controls for o in c.options}
            bad = [v for v in given if v not in offered]
            if bad:
                return [], (
                    f"Invalid value for {name}: {bad[0]!r}. The form offers: "
                    + ", ".join(sorted(offered))
                )
        pairs += [(name, v) for v in given]
    return pairs, ""


def _hidden(tag: str, attr: dict[str, str]) -> bool:
    return (
        tag in _NO_TEXT
        or "hidden" in attr
        or "display:none" in attr.get("style", "").replace(" ", "").lower()
    )


class _MarkerParser(HTMLParser):
    """Text of the visible, non-empty elements whose class matches ``pattern``."""

    # ponytail: hidden means the hidden attribute, an inline display:none, or
    # template/script/style content, on the element or an ancestor. An element
    # only a stylesheet hides looks visible here (see submit_result's `before`),
    # and a hidden element that is never closed hides the rest of the page.
    # `hidden_text` is each run of text in hidden content: a message split by
    # inline tags there is not matched (see _hidden_messages).
    # Upgrade: judge the landing page in the browser tier.

    def __init__(self, pattern: re.Pattern[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.messages: list[str] = []
        self.invalid = False
        self.hidden_text: list[str] = []
        self._pattern = pattern
        self._depth = 0  # open elements inside the matching element being read
        self._parts: list[str] = []
        # The hidden element being skipped: its tag and how many of that tag
        # are open, so an unclosed <p> or <li> inside it cannot end it early.
        self._hidden_tag = ""
        self._hidden_open = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._hidden_open:
            self._hidden_open += tag == self._hidden_tag
            return
        attr = {k: v or "" for k, v in attrs}
        if attr.get("aria-invalid") == "true":
            self.invalid = True
        if tag in _VOID:
            return
        if _hidden(tag, attr):
            self._hidden_tag, self._hidden_open = tag, 1
        elif self._depth:
            self._depth += 1
        elif self._pattern.search(attr.get("class", "")):
            self._depth, self._parts = 1, []

    def handle_endtag(self, tag: str) -> None:
        if self._hidden_open:
            self._hidden_open -= tag == self._hidden_tag
        elif self._depth and tag not in _VOID:
            self._depth -= 1
            if not self._depth and _clean(self._parts):
                self.messages.append(_clean(self._parts)[:200])

    def handle_data(self, data: str) -> None:
        if self._hidden_open:
            self.hidden_text.append(data)
        elif self._depth:
            self._parts.append(data)


def _markers(html: str, pattern: re.Pattern[str]) -> _MarkerParser:
    parser = _MarkerParser(pattern)
    parser.feed(html)
    parser.close()
    return parser


def _hidden_messages(chunks: list[str]) -> set[str]:
    """Whole messages kept in hidden content: each run of text, and the error
    elements of a template a <script> holds as one string. Whole, so hidden
    "Required field help" is not a visible "Required"."""
    found = {_clean([chunk]) for chunk in chunks}
    for chunk in chunks:
        if "<" in chunk:
            found.update(_markers(chunk, _ERROR_CLASS).messages)
    return found


def error_markers(html: str) -> list[str]:
    """Text of the page's visible error elements (at most five)."""
    parser = _markers(html, _ERROR_CLASS)
    return parser.messages[:5] or ["a field is marked invalid"] * parser.invalid


def submit_result(
    result: dict, spec: dict, *, before: str = "", moved_away: str = "", regardless: str = ""
) -> dict:
    """Judge the page a submission ended on (a successful HTML fetch).

    An HTTP 200 proves little: a login page, the form shown again with an
    error, or the dashboard a refused session is redirected to, is also a 200.
    The rule (issue #123), first match wins:

    1. a visible error element, or a login page: not success;
    2. redirected to a page that is neither the form's page nor its target
       (``moved_away``, that page's path) with no visible success element:
       ``unexpected_response`` to review, since nothing says the write was taken;
    3. otherwise success.

    An error element is passed over, and only beside a success element, when
    its exact text is static markup a stylesheet hides, not this submission's
    error: the form page (``before``) already showed it, a plain GET of the
    landed page (``regardless``) shows it too, or the landed page repeats it
    in hidden or template content (issue #126). The page itself is never returned.
    """
    # ponytail: a success element is one whose class says "success" and holds
    # text; a site that confirms in plain words after redirecting elsewhere is
    # reported for review, never as saved. Upgrade: a per-action success marker.
    data = result.get("data")
    html = data.get("text", "") if isinstance(data, dict) else ""
    base = {**result, "data": None}
    if is_challenge(httpx.Headers(result.get("headers") or {}), html):
        return {**base, **failure(Outcome.CHALLENGE, "Bot challenge page returned")}
    expected = set(spec.get("fields") or [])
    returned = any(expected & f.names for f in parse_forms(html))
    saved = _markers(html, _SUCCESS_CLASS).messages
    found = _markers(html, _ERROR_CLASS)
    errors = found.messages[:5] or ["a field is marked invalid"] * found.invalid
    if errors and saved:
        static = set(error_markers(before)) | set(error_markers(regardless))
        static |= _hidden_messages(found.hidden_text)
        errors = [e for e in errors if e not in static]
    if errors:
        what = "The form came back with an error" if returned else "The page shows an error"
        return {
            **base,
            **failure(Outcome.FAILED, f"{what}: {'; '.join(errors)}", requires_review=True),
        }
    if not returned and _PASSWORD_FIELD.search(html):
        return {
            **base,
            **failure(
                Outcome.AUTH_REQUIRED,
                "Got a login page after submitting; check whether the change was made",
                requires_review=True,
            ),
        }
    if moved_away and not saved:
        return {
            **base,
            **failure(
                Outcome.UNEXPECTED_RESPONSE,
                f"The submission was redirected to {moved_away}, which is not the form's page"
                " or its target and shows no success message; check whether the change was made",
                requires_review=True,
            ),
        }
    return {
        **base,
        "outcome": Outcome.SUCCESS.value,
        "data": {"form_returned": returned, "success_message": saved[0] if saved else ""},
    }
