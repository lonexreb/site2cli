"""A form POST as the browser really sent it, kept as a replayable template (issue #122).

A form that JavaScript builds has no fields in the page's HTML to rebuild a
request from. `discover --interactive` therefore notes the request the page
made (:class:`FormPost`); :func:`build` turns one or two of them into what an
action stores, and :func:`replay_pairs` rebuilds the request at run time.

What is stored: where the page and the POST live, the field names, and the
value of each field that is neither secret nor per-session. A field the page
holds as a hidden input (a form key, a CSRF token) is stored as a name only
and read from a fresh copy of the page on every run. Nothing here sends a
request.
"""

from __future__ import annotations

import email
import email.policy
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

from site2cli.discovery.analyzer import _normalize_path
from site2cli.har import _SECRET_NAME
from site2cli.models import ParameterInfo

_NUMBER = re.compile(r"(\d+)")
_SLASH = re.compile(r"(/)")
_WORD = re.compile(r"[A-Za-z][A-Za-z_]*")
_SLOT = re.compile(r"\{([^{}]+)\}")


@dataclass
class FormPost:
    """One form POST a page made (text fields only), and the page it was made from."""

    page: str
    url: str
    pairs: list[tuple[str, str]]
    password_names: set[str] = field(default_factory=set)  # type=password inputs on the page
    multipart: bool = False  # sent as multipart/form-data rather than urlencoded


def parse_multipart(content_type: str, body: str | None) -> list[tuple[str, str]] | None:
    """The fields of a multipart form body, or ``None`` when it cannot be
    replayed: a part is a file, or the browser gave no readable body."""
    # ponytail: a file input left empty still posts a part with filename="", so a
    # form that has one is refused even when no file was chosen. Upgrade: replay
    # an empty file part as the browser sends it.
    if body is None:
        return None
    head = f"Content-Type: {content_type}\r\n\r\n".encode()
    message = email.message_from_bytes(head + body.encode(), policy=email.policy.HTTP)
    if not message.is_multipart():
        return None
    pairs: list[tuple[str, str]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if name is None or part.get_param("filename", header="content-disposition") is not None:
            return None
        pairs.append((str(name), (part.get_payload(decode=True) or b"").decode("utf-8", "replace")))
    return pairs


def _relative(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _shape(post: FormPost) -> tuple:
    page, target = urlsplit(post.page), urlsplit(post.url)
    return (
        _normalize_path(page.path),
        page.query,
        _normalize_path(target.path),
        target.query,
        post.multipart,
        tuple(_NUMBER.sub("0", name) for name, _ in post.pairs),
    )


def group_posts(posts: list[FormPost]) -> list[list[FormPost]]:
    """Posts of the same step together: the same page and target once ids are
    set aside, and the same field names once the numbers in them are."""
    # ponytail: query strings must be equal, and so must the number of fields: a
    # record with one more row is a different step. Upgrade: align repeated rows.
    groups: dict[tuple, list[FormPost]] = {}
    for post in posts:
        groups.setdefault(_shape(post), []).append(post)
    return list(groups.values())


class _Hidden(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "input" and attr.get("type", "").lower() == "hidden" and attr.get("name"):
            self.values.setdefault(attr["name"], set()).add(attr.get("value", ""))


def hidden_inputs(html: str) -> dict[str, str]:
    """``{name: value}`` of the page's hidden inputs, in a form or not."""
    # ponytail: a name the page holds with two different values is left out (which
    # one is the form's?), and a token kept only in a script variable or a <meta>
    # tag is not found. Upgrade: read meta[name=csrf-token] and named JS variables.
    parser = _Hidden()
    parser.feed(html)
    parser.close()
    return {name: next(iter(values)) for name, values in parser.values.items() if len(values) == 1}


def build(
    posts: list[FormPost], hidden: dict[str, str], secrets: Iterable[str] = ()
) -> tuple[dict, list[ParameterInfo], str]:
    """What an action stores for a captured step: ``(captured, parameters, error)``.

    ``posts`` is one capture, or two of the same step for different records.
    With two, every part of the page path, the target path and the field names
    that differs between them becomes a parameter; the same pair of values is
    the same parameter wherever it appears. A field whose value differs and is
    no such pair is a required argument, and no value is kept for it.

    With one capture everything stays literal, with one way out: each id in the
    page or target path is an optional argument whose default is the captured
    id (``defaults``), so the step can be pointed at another record by hand.

    ``hidden`` are the hidden inputs of the page as fetched over HTTP now: a
    posted field among them is per-session, so only its name is stored.
    ``secrets`` are values typed as secrets or stored as credentials. A secret
    field the page does not hold cannot be supplied at run time: an error.
    """
    # ponytail: a third capture of the step is not read, and a typed password
    # cannot be supplied later. Upgrade: an argument read from the keyring.
    first, second = posts[0], posts[min(1, len(posts) - 1)]
    # ponytail: with one capture only path ids can be given; a number inside a
    # field name stays fixed. Upgrade: capture the step for a second record.
    single = (first.page, first.url) == (second.page, second.url)
    named: dict[tuple[str, str], str] = {}
    examples: dict[str, str] = {}
    taken = {name for name, _ in first.pairs}

    def parameter(pair: tuple[str, str], before: str) -> str:
        if pair not in named:
            words = _WORD.findall(before)
            base = words[-1] if words else "id"
            base = base if base.lower().endswith("id") else f"{base}_id"
            name, n = base, 1
            while name in taken:
                n += 1
                name = f"{base}_{n}"
            taken.add(name)
            named[pair] = name
            examples[name] = pair[0]
        return "{" + named[pair] + "}"

    def template(a: str, b: str, split: re.Pattern[str], ids: bool = False) -> str:
        parts = split.split(a)
        return "".join(
            parameter((x, y), "".join(parts[:i]))
            if x != y or (ids and single and _normalize_path(f"/{x}") == "/{id}")
            else x
            for i, (x, y) in enumerate(zip(parts, split.split(b)))
        )

    page = template(urlsplit(first.page).path, urlsplit(second.page).path, _SLASH, ids=True)
    target = template(urlsplit(first.url).path, urlsplit(second.url).path, _SLASH, ids=True)
    defaults = {name: pair[0] for pair, name in named.items() if pair[0] == pair[1]}
    names = [template(a, b, _NUMBER) for (a, _), (b, _) in zip(first.pairs, second.pairs)]
    secrets = [s for s in secrets if s]
    fields: list[dict] = []
    required: set[str] = set()
    fixed: set[str] = set()  # names that can only be re-read, never given
    for name, (raw, a), (other, b) in zip(names, first.pairs, second.pairs):
        secret = bool(
            _SECRET_NAME.search(raw)
            or raw in first.password_names | second.password_names
            or any(s in value for s in secrets for value in (a, b, raw, other))
        )
        if raw in hidden:
            fields.append({"name": name, "from": "page"})
            if secret:
                fixed.add(name)
        elif secret:
            # The name is the page's own; a value is never part of the message.
            shown = raw if not any(s in raw for s in secrets) else "(a field)"
            return {}, [], (
                f"{shown} is a password or secret-named field that the form's page does not"
                " hold as a hidden input, so it cannot be re-read at run time"
            )
        elif a == b:
            fields.append({"name": name, "value": a})
        elif (a, b) in named:
            fields.append({"name": name, "value": "{" + named[(a, b)] + "}"})
        else:
            fields.append({"name": name})
            required.add(name)
    query = urlsplit(first.page).query + "&" + urlsplit(first.url).query
    if _SECRET_NAME.search(query) or any(s in first.page + first.url for s in secrets):
        return {}, [], "the form's page or target URL carries a credential-like value"
    captured = {
        "page": page + _relative(first.page)[len(urlsplit(first.page).path):],
        "target": target + _relative(first.url)[len(urlsplit(first.url).path):],
        "params": list(named.values()),
        "captures": len(posts[:2]),
        "fields": fields,
    }
    if defaults:
        captured["defaults"] = defaults
    if first.multipart:
        captured["enctype"] = "multipart"
    parameters = [
        ParameterInfo(
            name=name,
            location="path" if "{" + name + "}" in page + target else "body",
            required=name not in defaults,
            example=examples[name],
        )
        for name in named.values()
    ]
    # ponytail: a name posted more than once (a multi-select, name[]) is sent as
    # captured and cannot be given. Upgrade: a list-valued argument.
    once = [n for n in names if names.count(n) == 1 and n not in fixed]
    parameters += [
        # Names only, as for the static form action: no example value.
        ParameterInfo(name=n, location="body", required=n in required)
        for n in once
    ]
    return captured, parameters, ""


def literal_ids(captured: dict) -> str:
    """The ids a one-capture action holds literally, for the note at registration."""
    defaults = captured.get("defaults") or {}
    parts = [
        f"{name}={value} in the URL (pass {name}=<id> to run on another record)"
        for name, value in defaults.items()
    ]
    names = [f["name"] for f in captured["fields"] if _NUMBER.search(f["name"])]
    if names:
        parts.append(f"fixed in field name(s) {', '.join(names)}")
    same = [f["name"] for f in captured["fields"] if f.get("value") in defaults.values()]
    if same:
        parts.append(f"field(s) {', '.join(same)} hold the URL's id and must be passed with it")
    return "; ".join(parts) or "none found"


def argument_error(captured: dict, parameters: list[ParameterInfo], params: dict) -> str:
    """Why ``params`` cannot be sent, or ``""``. Checked before any request."""
    missing = [p.name for p in parameters if p.required and p.name not in params]
    if missing:
        return f"Missing required argument(s): {', '.join(missing)}"
    for name in captured["params"]:
        value = str(params[name])
        if not value or value in (".", "..") or "/" in value or "\\" in value:
            return (
                f"Invalid value for argument {name}: {value!r}"
                " (must be one non-empty path segment)"
            )
    return ""


def fill(text: str, captured: dict, params: dict, *, encode: bool = False) -> str:
    """``text`` with the step's ``{parameters}`` replaced by their arguments."""

    def value(match: re.Match[str]) -> str:
        if match[1] not in captured["params"]:
            return match[0]
        given = str(params[match[1]])
        return quote(given, safe="") if encode else given

    return _SLOT.sub(value, text)


def replay_pairs(
    captured: dict, html: str, params: dict
) -> tuple[list[tuple[str, str]], set[str], str]:
    """The pairs to send now: ``(pairs, names re-read from the page, error)``.

    ``html`` is the form's page as just fetched: every field stored as
    ``from: page`` takes the value of the hidden input of that name there.
    """
    hidden = hidden_inputs(html)
    pairs: list[tuple[str, str]] = []
    reread: set[str] = set()
    gone: list[str] = []
    for item in captured["fields"]:
        name = fill(item["name"], captured, params)
        if item["name"] in params:
            pairs.append((name, str(params[item["name"]])))
        elif item.get("from") == "page":
            reread.add(name)
            if name in hidden:
                pairs.append((name, hidden[name]))
            else:
                gone.append(name)
        else:
            pairs.append((name, fill(item.get("value", ""), captured, params)))
    error = f"The form's page no longer holds hidden field(s): {', '.join(gone)}" if gone else ""
    return pairs, reread, error
