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
import json
import re
import secrets as _random
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

from site2cli.content.forms import HtmlForm, parse_forms, submission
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
    xhr: bool = False  # sent by fetch/XHR rather than by a navigating form (issue #127)
    requested_with: bool = False  # ... with an X-Requested-With header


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


def encode_multipart(pairs: list[tuple[str, str]], boundary: str = "") -> tuple[bytes, str]:
    """``(body, content type)`` for text fields sent as multipart/form-data.

    Built here rather than streamed by the HTTP client, so the body that was
    sent can be recorded (``run --har``).
    """
    boundary = boundary or _random.token_hex(16)
    parts = []
    for name, value in pairs:
        # As a browser escapes a field name (HTML multipart/form-data encoding).
        safe = name.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{safe}"\r\n\r\n{value}\r\n'
        )
    body = "".join(parts) + f"--{boundary}--\r\n"
    return body.encode(), f"multipart/form-data; boundary={boundary}"


def json_error(body: str) -> str | None:
    """What a JSON answer to a submission says went wrong (issue #127).

    ``None``: the body is not a JSON object, so the HTML rule applies. ``""``:
    a JSON object with no error flag. Otherwise the error, in the site's words.
    The flags: a truthy ``error``, a non-empty ``errors``, or ``success: false``.
    """
    # ponytail: only these top-level flags; a site that reports failure in other
    # words (``status: "fail"``) reads as success. Upgrade: a per-action marker.
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if not (data.get("error") or data.get("errors") or data.get("success") is False):
        return ""
    said = [data.get(k) for k in ("message", "messages", "error", "errors")]
    text = next((v for v in said if v and v is not True), "an error flag is set")
    return (text if isinstance(text, str) else json.dumps(text))[:200]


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
    # A group holding a navigating POST is offered before one sent only by fetch/XHR
    # (the sort is stable).
    return sorted(groups.values(), key=lambda group: all(post.xhr for post in group))


def precheck_of(post: FormPost, later: list[FormPost]) -> FormPost | None:
    """The later POST of the same step that `post` only checked for (a validation
    XHR sent before the real save), or None: `post` is then a write of its own."""
    # ponytail: a pre-check is a fetch/XHR POST whose field names all appear in a
    # later POST of the same step to another path (the later one may add a form
    # key). A site that saves by XHR and then posts the same fields elsewhere
    # would lose the first. Upgrade: compare the responses, or ask the user.
    names = {name for name, _ in post.pairs}
    if not post.xhr or not names:
        return None
    path = urlsplit(post.url).path
    for other in later:
        if urlsplit(other.url).path != path and names <= {name for name, _ in other.pairs}:
            return other
    return None


class _Hidden(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "input" and attr.get("type", "").lower() == "hidden" and attr.get("name"):
            self.values.setdefault(attr["name"], set()).add(attr.get("value", ""))


def _posting(html: str, target: str, page: str) -> list[HtmlForm]:
    """The forms in the HTML that post to ``target`` (actions resolved against ``page``)."""
    wanted = urlsplit(target).path.rstrip("/")
    return [
        form
        for form in parse_forms(html)
        if target
        and form.method == "post"
        and urlsplit(urljoin(page, form.action)).path.rstrip("/") == wanted
    ]


def hidden_inputs(html: str, target: str = "", page: str = "") -> dict[str, list[str] | None]:
    """The page's hidden inputs: ``{name: values}``.

    When exactly one form in the HTML posts to ``target`` (its action resolved
    against ``page``), it is the form that was submitted: only its hidden
    inputs count, and a name it holds several times keeps every value, in
    order (``stores[]``). Another form's field of the same name is not this
    form's.

    Otherwise (a form built by script is not in the HTML) every hidden input
    of the page counts, in a form or not: a name with one value everywhere is
    ``[value]``, and a name the page holds with different values is ``None``:
    it is there, but which one the form sends is not known.
    """
    # ponytail: a token kept only in a script variable or a <meta> tag is not
    # found. Upgrade: read meta[name=csrf-token] and named JS variables.
    posting = _posting(html, target, page)
    if len(posting) == 1:
        own: dict[str, list[str]] = {}
        for control in posting[0].controls:
            if control.type == "hidden" and not control.disabled:
                own.setdefault(control.name, []).append(control.value)
        return dict(own)
    parser = _Hidden()
    parser.feed(html)
    parser.close()
    return {
        name: list(values) if len(values) == 1 else None
        for name, values in parser.values.items()
    }


def build(
    posts: list[FormPost], hidden: dict[str, list[str] | None], secrets: Iterable[str] = ()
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
    posted field among them is per-session, so only its name is stored, and it
    is never an argument: a caller's old value must not replace the fresh one.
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
    # Names that are no argument: re-read from the page, or bound to a record id.
    fixed: set[str] = set()
    for name, (raw, a), (other, b) in zip(names, first.pairs, second.pairs):
        secret = bool(
            _SECRET_NAME.search(raw)
            or raw in first.password_names | second.password_names
            or any(s in value for s in secrets for value in (a, b, raw, other))
        )
        repeated = names.count(name) > 1
        from_page = raw in hidden
        if from_page and hidden[raw] is None:
            return {}, [], (
                f"the form's page holds hidden field {raw} with different values, and no single"
                " form in its HTML posts to this target, so the one sent cannot be re-read"
            )
        if from_page and len(hidden[raw]) != [n for n, _ in first.pairs].count(raw):
            # Not one page value per posted one, so they are not re-read in order.
            if len(hidden[raw]) > 1:
                return {}, [], (
                    f"the form holds hidden field {raw} {len(hidden[raw])} times but posted a"
                    " different number of them: which is which is not known"
                )
            if secret:
                return {}, [], (
                    f"{raw} is posted more than once and is a per-session field: the"
                    " occurrences cannot be told apart"
                )
            # A hidden default and a ticked checkbox share a name: only the
            # occurrence that is the page's own value is re-read.
            from_page = a == hidden[raw][0] and name not in fixed
        if from_page:
            fields.append({"name": name, "from": "page"})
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
            # Bound to the record's id: an argument of its own could name another record.
            fields.append({"name": name, "value": "{" + named[(a, b)] + "}"})
            fixed.add(name)
        elif repeated:
            return {}, [], (
                f"{raw} is posted more than once with values that differ between the two"
                " captures, and a repeated field cannot be given as an argument"
            )
        else:
            fields.append({"name": name})
            required.add(name)
    stale = [
        raw for name, (raw, _) in zip(names, first.pairs) if raw in hidden and name not in fixed
    ]
    if stale:
        return {}, [], (
            f"{stale[0]} is posted more than once and none of its values is the one the page"
            " holds, so it cannot be re-read"
        )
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
    # No guess at which field "holds the id": an equal value is a coincidence
    # as often as not. Run on another record, no captured value is sent at all.
    return "; ".join(parts) or "none found"


def id_fields(captured: dict) -> dict[str, str]:
    """Body fields that carry the record id of the form page's URL (issue #126):
    ``{field name: path parameter}``. Giving one is giving the other."""
    # ponytail: a field is the id when its captured value is the page URL's id
    # and it is named "id" or like the path segment before that id
    # (/page_id/3/ and page_id=3). An id under another name is not recognised
    # and stays a plain field. Upgrade: capture the step on a second record.
    by_value = {
        value: name
        for name, value in (captured.get("defaults") or {}).items()
        if "{" + name + "}" in captured["page"]
    }
    found: dict[str, str] = {}
    for item in captured["fields"]:
        param = by_value.get(item.get("value", ""))
        words = _WORD.findall(item["name"])
        if param is None or not words:
            continue
        before = captured["page"].split("{" + param + "}")[0].rstrip("/").rsplit("/", 1)[-1]
        if words[-1].lower() in ("id", before.lower()):
            found[item["name"]] = param
    return found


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


def _current(html: str, target: str, page: str) -> dict[str, list[str]]:
    """What the submitted form would send now, per field name. Only the one
    form in the HTML that posts to ``target`` is read: when the captured form
    is built by script, another form with the same field names (a search form)
    is not it, and nothing is known."""
    posting = _posting(html, target, page)
    values: dict[str, list[str]] = {}
    if len(posting) == 1:
        for name, value in submission(posting[0], {})[0]:
            values.setdefault(name, []).append(value)
    return values


def replay_pairs(
    captured: dict,
    html: str,
    params: dict,
    *,
    moved: bool = False,
    target: str = "",
    page: str = "",
) -> tuple[list[tuple[str, str]], set[str], str, str, list[str]]:
    """The pairs to send now: ``(pairs, names re-read from the page, error,
    missing, omitted)``. Nothing may be sent when ``error`` or ``missing`` is set.

    ``html`` is the form's page as just fetched: every field stored as
    ``from: page`` takes the value of the hidden input of that name there,
    whatever the caller gave (see :func:`hidden_inputs` for ``target`` and
    ``page``). A name stored several times takes the page's values in order;
    a page that holds another number of them than was captured is an error.

    A field that was not given takes the value the submitted form (the one
    posting to ``target``) holds for it in the fresh page (issue #126): what
    was captured may be stale by now. A name sent several times takes all the
    form's values for it, as many as there are now, never some of them beside
    captured ones. One the
    page does not hold takes the captured value, unless that is empty: the
    browser sent an empty value for a control the page shows disabled or fills
    by script, and sending it again would blank what the record holds. Such a
    field is left out and named in ``omitted``. (An enabled, empty control of
    the fresh form is held by the page, and is sent empty.)

    ``moved`` says a single capture is being run on another record than the
    captured one. The captured values are that other record's content, so none
    is sent: a field the page does not hold is ``missing``.
    """
    # ponytail: only fields the captured request had are sent; a box ticked on
    # the target record but not on the captured one is left out, and a field the
    # target leaves unticked is reported missing. Upgrade: a second capture.
    hidden = hidden_inputs(html, target, page)
    names = [fill(item["name"], captured, params) for item in captured["fields"]]
    reads = [n for item, n in zip(captured["fields"], names) if item.get("from") == "page"]
    fresh = {n: list(v) for n, v in hidden.items() if v is not None and len(v) == reads.count(n)}
    current = _current(html, target, page)
    for name in set(reads):
        # A hidden value re-read as such is not this name's other occurrence too
        # (a hidden default and its checkbox share a name).
        for value in hidden.get(name) or []:
            if value in current.get(name, []):
                current[name].remove(value)
    grouped: set[str] = set()
    pairs: list[tuple[str, str]] = []
    reread: set[str] = set()
    gone: list[str] = []
    absent: list[str] = []
    omitted: list[str] = []
    for item, name in zip(captured["fields"], names):
        if item.get("from") == "page":
            reread.add(name)
            if name in fresh:
                pairs.append((name, fresh[name].pop(0)))
            elif name not in gone:
                gone.append(name)
        elif item["name"] in params:
            pairs.append((name, str(params[item["name"]])))
        elif name in grouped:
            continue  # sent with the name's first occurrence
        elif current.get(name):
            pairs += [(name, value) for value in current[name]]
            grouped.add(name)
        elif moved:
            absent.append(name)
        elif item.get("value"):
            pairs.append((name, fill(item["value"], captured, params)))
        else:
            omitted.append(name)
    error = (
        f"The form's page does not hold hidden field(s) {', '.join(gone)} as captured"
        " (missing, or not the same number of them)"
        if gone
        else ""
    )
    missing = (
        "This action was captured on another record, and its captured values are that"
        f" record's. The page of this record does not hold field(s) {', '.join(absent)}:"
        " pass them explicitly. Nothing was sent."
        if absent
        else ""
    )
    return pairs, reread, error, missing, omitted
