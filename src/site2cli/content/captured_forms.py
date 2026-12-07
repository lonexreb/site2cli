"""A form POST as the browser really sent it, kept as a replayable template (issue #122).

A form that JavaScript builds has no fields in the page's HTML to rebuild a
request from. `discover --interactive` therefore notes the request the page
made (:class:`FormPost`); :func:`build` turns one or two of them into what an
action stores, and :func:`replay_pairs` rebuilds the request at run time.

What is stored: where the page and the POST live, the field names, and the
value of each field that is neither secret nor per-session. A field the page
holds as a hidden input (a form key, a CSRF token) is stored as a name only
and read from a fresh copy of the page on every run. So is a field or a CSRF
request header whose value is the content of one ``<meta name=...>`` tag of
the page (issue #133): the meta tag's name is stored, never the value. Nothing
here sends a request.
"""

from __future__ import annotations

import email
import email.policy
import json
import re
import secrets as _random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

from site2cli.content.forms import HtmlForm, loose_controls, parse_forms, submission
from site2cli.discovery.analyzer import _normalize_path
from site2cli.har import _SECRET_NAME
from site2cli.models import ParameterInfo

_NUMBER = re.compile(r"(\d+)")
_SEGMENT = re.compile(r"\[\d+\]")
_SLASH = re.compile(r"(/)")
_WORD = re.compile(r"[A-Za-z][A-Za-z_]*")
_SLOT = re.compile(r"\{([^{}]+)\}")
PRECHECK_OVERLAP = 0.9  # share of a fetch/XHR POST's field names a later POST must also carry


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
    step: int = 0  # the confirmed click it followed: the session's count of them so far
    # The last confirmed click made in the document that sent it, 0 for none (#138):
    # what a replay may expect of that click. `step` also counts later documents.
    owner: int = field(default=0, compare=False)
    # The page as read over HTTP just before that click, when it could be (issue
    # #127): after the step a one-shot form's page may no longer serve the form.
    page_html: str | None = field(default=None, repr=False, compare=False)
    # Names of the controls the session's own fill, select and switch steps set in
    # the document that sent it (issue #127): their posted values are the session's.
    edited: set[str] = field(default_factory=set, compare=False)
    # Steps that may have edited a field the session cannot name: a control with
    # no name, or an earlier confirmed click in that document. Their labels.
    unclear: list[str] = field(default_factory=list, compare=False)
    # Request headers of a fetch/XHR POST whose name holds "csrf" or "xsrf" (issue
    # #133), lower-case names. Values are per-session: compared, never stored.
    headers: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    # The (name, content) of the meta tags in the browser's document just before
    # the confirmed click, when they could be read. Compared, never stored.
    metas: list[tuple[str, str]] | None = field(default=None, repr=False, compare=False)
    # File inputs left empty (issue #133): (how many of `pairs` come before it, name).
    empty_files: list[tuple[int, str]] = field(default_factory=list)


Multipart = tuple[list[tuple[str, str]], list[tuple[int, str]]]


def parse_multipart(content_type: str, body: str | None) -> Multipart | None:
    """``(text fields, empty file parts)`` of a multipart form body, or ``None``
    when it cannot be replayed: a part is a file, or the browser gave no readable
    body. A file input left empty still posts a part (``filename=""``, no
    content): it is no file, and is returned as ``(text fields before it, name)``.
    """
    # ponytail: a part with a filename or any content is a file, and uploading
    # files is out of scope. Upgrade: a file argument read from disk at run time.
    if body is None:
        return None
    head = f"Content-Type: {content_type}\r\n\r\n".encode()
    message = email.message_from_bytes(head + body.encode(), policy=email.policy.HTTP)
    if not message.is_multipart():
        return None
    pairs: list[tuple[str, str]] = []
    empty: list[tuple[int, str]] = []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_param("filename", header="content-disposition")
        # A part that is itself multipart has no payload of its own, and is not empty.
        if name is None or part.is_multipart():
            return None
        content = part.get_payload(decode=True) or b""
        if filename is not None and (filename or content):
            return None
        if filename is not None:
            empty.append((len(pairs), str(name)))
        else:
            pairs.append((str(name), content.decode("utf-8", "replace")))
    return pairs, empty


def encode_multipart(
    pairs: list[tuple[str, str]],
    empty_files: Iterable[Sequence] = (),
    boundary: str = "",
) -> tuple[bytes, str]:
    """``(body, content type)`` for text fields sent as multipart/form-data, with
    each of ``empty_files`` (:func:`parse_multipart`) as the empty file part a
    browser sends for a file input nothing was chosen in.

    Built here rather than streamed by the HTTP client, so the body that was
    sent can be recorded (``run --har``).
    """
    boundary = boundary or _random.token_hex(16)

    def head(name: str) -> str:
        # As a browser escapes a field name (HTML multipart/form-data encoding).
        safe = name.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
        return f'--{boundary}\r\nContent-Disposition: form-data; name="{safe}"'

    parts = [f"{head(name)}\r\n\r\n{value}\r\n" for name, value in pairs]
    # ponytail: the position is a count of text fields, so it shifts when a run
    # sends fewer or more of them than the capture did. Upgrade: store the
    # neighbouring field's name.
    # Last first, so that parts with the same position keep their order.
    for at, name in reversed(sorted(empty_files, key=lambda e: e[0])):
        file = f'{head(name)}; filename=""\r\nContent-Type: application/octet-stream\r\n\r\n\r\n'
        parts.insert(min(at, len(pairs)), file)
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
    )


def group_posts(posts: list[FormPost]) -> list[list[FormPost]]:
    """Posts of the same step together: the same page and target once ids are
    set aside. The field names need not match: a form built by script posts
    another set of them for each record, and grouping on them made every record
    a step of its own, each replacing the last at registration (issue #127).
    :func:`build` lines the fields up."""
    # ponytail: query strings must be equal. Two different forms of one page that
    # post to one target are one step here. Upgrade: ask which is meant.
    groups: dict[tuple, list[FormPost]] = {}
    for post in posts:
        groups.setdefault(_shape(post), []).append(post)
    # A group holding a navigating POST is offered before one sent only by fetch/XHR
    # (the sort is stable).
    return sorted(groups.values(), key=lambda group: all(post.xhr for post in group))


def _rows(posts: list[FormPost]) -> list[tuple[tuple[str, ...], tuple[str, ...], bool]]:
    """The fields of one step's captures lined up: ``(the name in each capture,
    the value in each, partial)``. Two fields are the same one when their names
    are equal once the numbers in them are set aside, and they are the same
    occurrence of that name. ``partial``: not every capture posted it; the name
    and value are then those of the first capture that did."""
    # ponytail: a record with one more row than another has that row as a partial
    # field under its literal name, numbers and all. Upgrade: align repeated rows.
    keyed: list[dict[tuple[str, int], tuple[str, str]]] = []
    for post in posts:
        seen: dict[str, int] = {}
        fields: dict[tuple[str, int], tuple[str, str]] = {}
        for raw, value in post.pairs:
            shape = _NUMBER.sub("0", raw)
            seen[shape] = seen.get(shape, 0) + 1
            fields[(shape, seen[shape])] = (raw, value)
        keyed.append(fields)
    rows: list[tuple[tuple[str, ...], tuple[str, ...], bool]] = []
    for i, fields in enumerate(keyed):
        for key, (raw, value) in fields.items():
            if any(key in earlier for earlier in keyed[:i]):
                continue
            if all(key in other for other in keyed):
                rows.append(
                    (tuple(o[key][0] for o in keyed), tuple(o[key][1] for o in keyed), False)
                )
            else:
                rows.append(((raw,) * len(posts), (value,) * len(posts), True))
    return rows


def cleared_fields(posts: list[FormPost], html: str) -> list[str]:
    """Fields a capture posted empty although a value is known for them on that
    record: the captured step itself may have cleared them there (issue #127).
    ``html`` is the page of ``posts[0]`` as read over HTTP at registration."""
    # ponytail: the prior value is known in two cases only. An earlier capture of
    # the same record in this session posted one; or the page's own HTML form
    # holds one, and that page is read after the step ran, so it shows a value
    # only when the save did not take the empty one. A form built by script and
    # captured once gives no prior value, and no note. Upgrade: read the form's
    # values in the browser before each confirmed click.
    found: list[str] = []
    for i, post in enumerate(posts):
        held = _current(html, post.url, post.page) if post.page == posts[0].page else {}
        earlier = [p for p in posts[:i] if (p.page, p.url) == (post.page, post.url)]
        for name, value in post.pairs:
            before = [v for p in earlier for n, v in p.pairs if n == name] + held.get(name, [])
            if not value and any(before) and name not in found:
                found.append(name)
    return found


def _short(value: str) -> str:
    return repr(value[:40] + ("..." if len(value) > 40 else ""))


def step_changes(
    posts: list[FormPost], unshown: Iterable[str] = ()
) -> tuple[dict[str, list[str]], str]:
    """What a captured step changed on its record: each field's value on the
    form's page as read just before the step (``FormPost.page_html``), against
    the value the step posted. Returns ``({"cleared", "endings", "changed"}, why)``;
    ``why`` says why no comparison could be made, and is ``""`` when one was.

    ``endings`` are fields that differ in line endings only: a browser sends a
    textarea's LF as CRLF, so even an unedited Save rewrites the record. A
    ``changed`` entry carries both values, cut short, except for a field named
    in ``unshown`` (its value may be a secret, issue #148): the name alone."""
    unshown = set(unshown)
    # ponytail: only fields both the page's form would send and the step posted
    # are compared, value by value in order; a hidden input and a secret-named or
    # password field are skipped. A box unticked, an option deselected or a field
    # a script added or removed is therefore not reported, and an edit the user
    # made on purpose is "changed" like any other. Upgrade: read the form's values
    # in the browser before the click, which also covers a form built by script.
    # "differs": the bare names of "cleared" and "changed", for edited_fields.
    found: dict[str, list[str]] = {"cleared": [], "endings": [], "changed": [], "differs": []}
    why = "no copy of the form's page from before the step was kept"
    compared = False
    seen: set[str] = set()
    for post in posts:
        if post.page_html is None:
            continue
        forms = _posting(post.page_html, post.url, post.page)
        if len(forms) != 1:
            why = (
                "no one form in the HTML of the page posts to this target (a form built by"
                " script holds its values in the browser only)"
            )
            continue
        compared = True
        controls = forms[0].controls
        skip = {
            c.name
            for c in controls
            if c.type in ("hidden", "password") or _SECRET_NAME.search(c.name)
        } | post.password_names
        held: dict[str, list[str]] = {}
        for name, value in submission(forms[0], {})[0]:
            held.setdefault(name, []).append(value)
        for c in controls:  # a disabled field is not sent, but it holds a value
            if c.disabled and c.name not in held and (c.value or "".join(c.parts).strip()):
                held[c.name] = [c.value or "".join(c.parts)]
        sent: dict[str, list[str]] = {}
        for name, value in post.pairs:
            sent.setdefault(name, []).append(value)
        for name, values in sent.items():
            was = held.get(name)
            if was is None or was == values or name in skip | seen or _SECRET_NAME.search(name):
                continue
            seen.add(name)
            unix = [[v.replace("\r\n", "\n") for v in each] for each in (was, values)]
            if unix[0] != unix[1]:
                found["differs"].append(name)
            if not any(values) and any(was):
                found["cleared"].append(name)
            elif unix[0] == unix[1]:
                found["endings"].append(name)
            elif len(was) == len(values) == 1 and name not in unshown:
                found["changed"].append(f"{name} ({_short(was[0])} -> {_short(values[0])})")
            else:
                found["changed"].append(name)
    return found, "" if compared else why


def edited_fields(posts: list[FormPost]) -> set[str]:
    """Posted field names whose values came from the capture session's own edits
    (issue #127): such a value is not a default of the action. A field is one
    when a fill, select or switch step of the session set the control of that
    name, or when the page as read before the step holds it in its HTML with
    another value than was posted (:func:`step_changes`)."""
    # ponytail: by the control's name only. An edit made through a control with no
    # name, by a script, or by a control whose name is not the posted one is not
    # seen (FormPost.unclear says when that may be so); and on a static form a
    # value the page's own script rewrote before the save counts as an edit.
    # Upgrade: read the form's values in the browser before and after each step.
    names = {name for post in posts for name, _ in post.pairs if name in post.edited}
    names -= multi_select_edits(posts)
    for post in posts:
        # Each capture on its own: step_changes reports a name once, and a capture
        # that only changed its line endings would hide another's real edit.
        try:
            names.update(step_changes([post])[0]["differs"])
        except Exception:
            pass  # a page that cannot be read as a form gives no comparison
    return names


def multi_select_edits(posts: list[FormPost]) -> set[str]:
    """Posted names that are an edited control's name followed by ``[]`` or
    ``[<index>]`` (``website_ids`` posts ``website_ids[]``), or an edited name
    posted more than once: an edited multi-select (issue #127). It cannot be
    given as an argument, so its values stay captured, and that is said."""
    # ponytail: an indexed name (groups[0]) could be an argument of its own, but
    # how many there are is the selection, so it is kept whole. Upgrade: a
    # list-valued argument.
    found: set[str] = set()
    for post in posts:
        names = [name for name, _ in post.pairs]
        for name in names:
            base = re.sub(r"\[\d*\]$", "", name)
            if (base != name and base in post.edited) or (
                name in post.edited and names.count(name) > 1
            ):
                found.add(name)
    return found


def precheck_of(post: FormPost, later: list[FormPost]) -> FormPost | None:
    """The later POST of the same step that `post` only checked for (a validation
    XHR sent before the real save), or None: `post` is then a write of its own."""
    # ponytail: a pre-check is a fetch/XHR POST of which at least PRECHECK_OVERLAP
    # of the field names appear in a later POST of the same step to another path
    # (the later one may add a form key; the check may carry a few fields the
    # save drops, as a product with variations does). A site that saves by XHR
    # and then posts the same fields elsewhere would lose the first, and so would
    # a second form that shares nine names in ten with the save. Upgrade: compare
    # the responses, or ask the user.
    names = {name for name, _ in post.pairs}
    if not post.xhr or not names:
        return None
    path = urlsplit(post.url).path
    for other in later:
        shared = names & {name for name, _ in other.pairs}
        if urlsplit(other.url).path != path and len(shared) >= PRECHECK_OVERLAP * len(names):
            return other
    return None


def prechecks(posts: list[FormPost]) -> dict[int, FormPost]:
    """``{index of a pre-check: the POST it checked for}`` over a session's posts.

    The later POST must come from the same page and follow the same confirmed
    click: two deliberate actions are never collapsed. When it arrived does not
    matter: a slow page navigates with the save after the step's wait is over.
    """
    found: dict[int, FormPost] = {}
    for i, post in enumerate(posts):
        later = [p for p in posts[i + 1 :] if (p.step, p.page) == (post.step, post.page)]
        real = precheck_of(post, later)
        if real is not None:
            found[i] = real
    return found


class _Hidden(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "input" and attr.get("type", "").lower() == "hidden" and attr.get("name"):
            self.values.setdefault(attr["name"], set()).add(attr.get("value", ""))


class _Meta(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.contents: dict[str, set[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: v or "" for k, v in attrs}
        if tag == "meta" and attr.get("name"):
            self.contents.setdefault(attr["name"], set()).add(attr.get("content", ""))


CSRF_HEADER = re.compile(r"csrf|xsrf", re.I)
TOKEN_LENGTH = 16  # a meta content shorter than this is no token


def meta_contents(html: str) -> dict[str, set[str]]:
    """The page's ``<meta name=...>`` tags: ``{name: the contents it has}``."""
    parser = _Meta()
    parser.feed(html)
    parser.close()
    return parser.contents


def meta_value(html: str, name: str) -> str | None:
    """The content of the page's one ``<meta name=name>`` tag; ``None`` when it is
    missing, empty, or there with different contents."""
    contents = meta_contents(html).get(name, set())
    return next(iter(contents)) if len(contents) == 1 and "" not in contents else None


def _meta_of(value: str, contents: dict[str, set[str]]) -> str | None:
    if len(value) < TOKEN_LENGTH or any(c.isspace() for c in value):
        return None
    names = [name for name, held in contents.items() if held == {value}]
    return names[0] if len(names) == 1 else None


def meta_sources(posts: list[FormPost], html: str) -> tuple[dict[str, str], dict[str, str]]:
    """Posted fields and CSRF request headers whose value is a token the page
    keeps in a meta tag (issue #133): ``({field: meta name}, {header: meta name})``.

    A value counts when it is token-like (at least ``TOKEN_LENGTH`` characters,
    no whitespace) and is the content of exactly one meta name of the page that
    sent it: the browser's document just before the step (``FormPost.metas``: a
    site may hand out another token with every page load, so the copy read over
    HTTP holds another), else that HTTP copy, else ``html``, the page as read at
    registration. The page as read over HTTP must hold exactly one meta tag of
    that name too, since a run reads it there. Every capture that carries the
    field or header must agree on the meta name. A header counts only under a
    name that holds ``csrf`` or ``xsrf``.
    """
    # ponytail: by equal value only, so a meta tag that happens to repeat a long
    # one-word field value (an application name) makes that field page-sourced
    # too; a token the script transforms (masks, prefixes) or keeps in a script
    # variable is not found. Upgrade: named JS variables, read in the browser.
    fields: dict[str, set[str | None]] = {}
    headers: dict[str, set[str | None]] = {}
    for post in posts:
        http = post.page_html if post.page_html is not None else html
        contents = meta_contents(http)
        if post.metas is not None:
            contents = {}
            for name, content in post.metas:
                contents.setdefault(name, set()).add(content)

        def source(value: str, contents: dict = contents, http: str = http) -> str | None:
            # Unique among all the meta tags the sender held first; only then
            # whether a run can read that one over HTTP.
            name = _meta_of(value, contents)
            return name if name and meta_value(http, name) is not None else None

        for name, value in post.pairs:
            fields.setdefault(name, set()).add(source(value))
        for name, value in post.headers.items():
            if CSRF_HEADER.search(name):
                headers.setdefault(name, set()).add(source(value))

    def agreed(found: dict[str, set[str | None]]) -> dict[str, str]:
        one = {name: next(iter(metas)) for name, metas in found.items() if len(metas) == 1}
        return {name: meta for name, meta in one.items() if meta}

    return agreed(fields), agreed(headers)


def meta_error(metas: Iterable[str], what: str) -> str:
    tags = ", ".join(f'<meta name="{name}">' for name in dict.fromkeys(metas))
    return (
        f"The form's page does not hold exactly one {tags} tag with a content (missing, or"
        f" several with different contents), so {what} cannot be re-read. Nothing was sent."
    )


def replay_headers(captured: dict, html: str) -> tuple[dict[str, str], str]:
    """The request headers a run takes from the page's meta tags: ``(headers, error)``."""
    sources = captured.get("meta_headers") or {}
    headers = {name: meta_value(html, meta) for name, meta in sources.items()}
    lost = [name for name, value in headers.items() if value is None]
    if lost:
        return {}, meta_error(
            [sources[name] for name in lost], f"request header(s) {', '.join(lost)}"
        )
    return {name: value for name, value in headers.items() if value is not None}, ""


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
    # ponytail: a token kept only in a script variable is not found (one in a
    # <meta> tag is: meta_sources). Upgrade: named JS variables.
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


def id_name(before: str) -> str:
    """The argument an id is named after: the last word of the text before it
    (``/edit/id/`` -> ``id``, ``/page_id/`` -> ``page_id``, ``/product/`` -> ``product_id``)."""
    words = _WORD.findall(before)
    base = words[-1] if words else "id"
    return base if base.lower().endswith("id") else f"{base}_id"


def build(
    posts: list[FormPost],
    hidden: dict[str, list[str] | None],
    secrets: Iterable[str] = (),
    metas: dict[str, str] | None = None,
    uninspected: Iterable[str] = (),
) -> tuple[dict, list[ParameterInfo], str]:
    """What an action stores for a captured step: ``(captured, parameters, error)``.

    ``posts`` is one capture, or several of the same step for different records.
    With several, every part of the page path, the target path and the field
    names that differs between them becomes a parameter; the same values in the
    same order are the same parameter wherever they appear. A field whose value
    differs and is no such parameter is a required argument, and no value is
    kept for it. So is a field the session edited in any of the captures
    (:func:`edited_fields`, issue #127), with one capture too: what the user
    chose then is not what every later run wants. A field that not every
    capture posted is an optional argument with no captured value: it is sent
    when given, or with the value the record's own page form holds for it, and otherwise left out.

    With one capture everything stays literal, with one way out: each id in the
    page or target path is an optional argument whose default is the captured
    id (``defaults``), so the step can be pointed at another record by hand.

    ``hidden`` are the hidden inputs of the page as fetched over HTTP now: a
    posted field among them is per-session, so only its name is stored, and it
    is never an argument: a caller's old value must not replace the fresh one.
    ``secrets`` are values typed as secrets or stored as credentials. A secret
    field the page does not hold cannot be supplied at run time: an error.
    ``uninspected`` are values typed into a box that could not be inspected
    (issue #148): possibly secret, so never stored, but no evidence against the
    field that posts one. It is a required argument with no value kept.
    ``metas`` (:func:`meta_sources`) are fields the page holds in a meta tag
    instead: stored as the field's and the meta tag's names, and no argument.
    """
    # ponytail: a typed password cannot be supplied later. Upgrade: an argument
    # read from the keyring.
    first = posts[0]
    files = sorted(n for _, n in first.empty_files)  # a name as often as it was posted
    if any(sorted(n for _, n in p.empty_files) != files for p in posts):
        # ponytail: Upgrade: send it only for the records whose page has the input.
        return {}, [], "a file field was left empty in some captures and not posted in others"
    # ponytail: with one capture only path ids can be given; a number inside a
    # field name stays fixed. Upgrade: capture the step for a second record.
    single = all((p.page, p.url) == (first.page, first.url) for p in posts)
    named: dict[tuple[str, ...], str] = {}
    examples: dict[str, str] = {}
    # Every capture's field names: one only a later capture posts is an argument too.
    taken = {name for post in posts for name, _ in post.pairs}

    def parameter(pair: tuple[str, ...], before: str) -> str:
        if pair not in named:
            base = id_name(before)
            name, n = base, 1
            while name in taken:
                n += 1
                name = f"{base}_{n}"
            taken.add(name)
            named[pair] = name
            examples[name] = pair[0]
        return "{" + named[pair] + "}"

    def template(texts: Sequence[str], split: re.Pattern[str], ids: bool = False) -> str:
        parts = split.split(texts[0])
        return "".join(
            parameter(column, "".join(parts[:i]))
            if len(set(column)) > 1
            or (ids and single and _normalize_path(f"/{column[0]}") == "/{id}")
            else column[0]
            for i, column in enumerate(zip(*(split.split(text) for text in texts)))
        )

    page = template([urlsplit(p.page).path for p in posts], _SLASH, ids=True)
    target = template([urlsplit(p.url).path for p in posts], _SLASH, ids=True)
    defaults = {name: pair[0] for pair, name in named.items() if len(set(pair)) == 1}
    rows = _rows(posts)
    names = [template(raws, _NUMBER) for raws, _, _ in rows]
    passwords = set().union(*(p.password_names for p in posts))
    marks = edited_fields(posts)
    secrets = [s for s in secrets if s]
    uninspected = [s for s in uninspected if s]
    fields: list[dict] = []
    required: set[str] = set()
    # Names that are no argument: re-read from the page, or bound to a record id.
    fixed: set[str] = set()
    for name, (raws, values, partial) in zip(names, rows):
        raw, a = raws[0], values[0]
        secret = bool(
            any(_SECRET_NAME.search(r) or r in passwords for r in raws)
            or any(s in text for s in secrets for text in (*values, *raws))
        )
        repeated = names.count(name) > 1
        unseen = not repeated and any(s in text for s in uninspected for text in values)
        from_page = raw in hidden
        if from_page and hidden[raw] is None:
            return {}, [], (
                f"the form's page holds hidden field {raw} with different values, and no single"
                " form in its HTML posts to this target, so the one sent cannot be re-read"
            )
        if from_page and len(hidden[raw]) != [r[0] for r, _, _ in rows].count(raw):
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
        elif (
            raw in (metas or {})
            and not repeated
            and not partial
            # Captures line up fields whose names differ in a number: one meta
            # tag for all of them, or the field is not re-read.
            and len({(metas or {}).get(r) for r in raws}) == 1
        ):
            fields.append({"name": name, "from": "page", "meta": (metas or {})[raw]})
            fixed.add(name)
        elif secret:
            # The name is the page's own; a value is never part of the message.
            shown = raw if not any(s in raw for s in secrets) else "(a field)"
            return {}, [], (
                f"{shown} is a password or secret-named field that the form's page does not"
                " hold as a hidden input, so it cannot be re-read at run time"
            )
        elif partial and repeated:
            # A repeated name is no argument, so the occurrence could never be given.
            return {}, [], (
                f"{raw} is posted more than once, and not as often in every capture: a"
                " repeated field cannot be given as an argument"
            )
        elif partial:
            # Not posted for every record, so no captured value is kept: no record's
            # value is another's. At run time it takes the value the record's own
            # page form holds for it (a browser would post that), else it is sent
            # only when passed.
            # (So an edit of it leaves nothing behind either, and it stays optional.)
            fields.append({"name": name, "optional": True})
        elif unseen:
            # ponytail: a repeated name is no argument, so one that posts such a
            # value keeps it and the caller refuses the action (the value is in it).
            fields.append({"name": name, "edited": True, "uninspected": True})
            required.add(name)
        elif marks.intersection(raws) and not repeated and not (
            len(set(values)) > 1 and values in named
        ):
            # An edited multi-select is no mark: it stays captured (multi_select_edits).
            # Values that follow the record's id across captures stay bound to it
            # below; one capture's value that merely equals the URL's id does not.
            fields.append({"name": name, "edited": True})
            required.add(name)
        elif len(set(values)) == 1:
            fields.append({"name": name, "value": a})
        elif values in named:
            # Bound to the record's id: an argument of its own could name another record.
            fields.append({"name": name, "value": "{" + named[values] + "}"})
            fixed.add(name)
        elif repeated:
            return {}, [], (
                f"{raw} is posted more than once with values that differ between the"
                " captures, and a repeated field cannot be given as an argument"
            )
        else:
            fields.append({"name": name})
            required.add(name)
    stale = [
        raws[0]
        for name, (raws, _, _) in zip(names, rows)
        if raws[0] in hidden and name not in fixed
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
        "captures": len(posts),
        "fields": fields,
    }
    if defaults:
        captured["defaults"] = defaults
    if first.multipart:
        captured["enctype"] = "multipart"
    if first.empty_files:
        # Markers, never arguments: sent as the same empty file part on every run.
        captured["empty_files"] = [list(e) for e in first.empty_files]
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


CREATE_SEGMENTS = frozenset({"new", "create", "add"})


def creates_record(captured: dict) -> bool:
    """Whether the step's page is positively a "new record" form (issue #133): a
    segment of its path is ``new``, ``create`` or ``add``. Anything else may be
    an edit form, also one whose record only the session knows (/account/edit)."""
    # ponytail: the page's path says so or nothing does. A create form under
    # another word (/register, a dialog on a list page) keeps the omission and
    # gets the hint after a 5xx. Upgrade: a per-action flag set at registration.
    segments = urlsplit(captured["page"]).path.lower().split("/")
    return bool(CREATE_SEGMENTS.intersection(segments))


def argument_error(
    captured: dict, parameters: list[ParameterInfo], params: dict, *, moved: bool = False
) -> str:
    """Why ``params`` cannot be sent, or ``""``. Checked before any request.

    ``moved``: run on another record than the single captured one. An edited
    field with a number in brackets is then left to :func:`replay_pairs`: it may
    be a member of a family the record's own fields replace."""
    edited = {f["name"] for f in captured["fields"] if f.get("edited")}
    family = {name for name in edited if moved and _SEGMENT.search(name)}
    missing = [
        p.name for p in parameters if p.required and p.name not in params and p.name not in family
    ]
    if missing:
        error = f"Missing required argument(s): {', '.join(missing)}"
        mine = [name for name in missing if name in edited]
        if mine:
            error += (
                f". {', '.join(mine)} was edited during the capture, so no value is kept for"
                " it: say what to send"
            )
        return error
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


def _current(html: str, target: str, page: str, loose: bool = False) -> dict[str, list[str]]:
    """What the submitted form would send now, per field name. Only the one
    form in the HTML that posts to ``target`` is read: when the captured form
    is built by script, another form with the same field names (a search form)
    is not it, and nothing is known.

    ``loose`` (issue #133): when no form posts to ``target``, the page's controls
    that are inside no form element are read instead, as a script that posts by
    fetch/XHR reads them. A name they hold with different values is there but
    not known: it maps to ``[]``, which is not the same as absent."""
    posting = _posting(html, target, page)
    values: dict[str, list[str]] = {}
    if len(posting) == 1:
        for name, value in submission(posting[0], {})[0]:
            values.setdefault(name, []).append(value)
    elif loose and not posting:
        # ponytail: by exact name only, and one value per name; a block that posts
        # a name several times (name[]) is not read. Upgrade: scope the lookup to
        # the element the script serialises, read in the browser at capture.
        for name, value in submission(loose_controls(html), {})[0]:
            values.setdefault(name, []).append(value)
        values = {n: v[:1] if len(set(v)) == 1 else [] for n, v in values.items()}
    return values


def siblings(name: str, names: Iterable[str]) -> list[str]:
    """The ``names`` that differ from ``name`` only in the number of one bracketed
    segment: ``shipment[items][1561]`` and ``shipment[items][1565]`` (issue #127)."""
    # ponytail: only a whole bracketed segment of digits counts (items[1561]); a
    # number elsewhere in a name (item_1561_qty) is no family. The number may be
    # any one segment, not only the last (memo[items][1561][qty]); with several,
    # the first that has a sibling. Upgrade: capture the step on a second record,
    # which makes the number a parameter.
    names = list(names)
    for match in _SEGMENT.finditer(name):
        shape = re.compile(
            re.escape(name[: match.start()]) + r"\[\d+\]" + re.escape(name[match.end() :])
        )
        found = [other for other in names if other != name and shape.fullmatch(other)]
        if found:
            return found
    return []


def replay_pairs(
    captured: dict,
    html: str,
    params: dict,
    *,
    moved: bool = False,
    target: str = "",
    page: str = "",
    own: dict | None = None,
    record_fields: list[str] | None = None,
    carried: list[str] | None = None,
) -> tuple[list[tuple[str, str]], set[str], str, str, list[str]]:
    """The pairs to send now: ``(pairs, names re-read from the page, error,
    missing, omitted)``. Nothing may be sent when ``error`` or ``missing`` is set.

    ``html`` is the form's page as just fetched: every field stored as
    ``from: page`` takes the value of the hidden input of that name there,
    whatever the caller gave (see :func:`hidden_inputs` for ``target`` and
    ``page``); one stored with ``meta`` takes the content of the page's one meta
    tag of that name, and a page without exactly one is an error. A name stored
    several times takes the page's values in order;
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
    the fresh form is held by the page, and is sent empty.) Only on a page that
    is positively a "new record" form (:func:`creates_record`) is nothing there
    to blank: the server may require the field, and it is sent empty as
    captured (issue #133).

    ``moved`` says a single capture is being run on another record than the
    captured one. The captured values are that other record's content, so none
    is sent: a field the page does not hold is ``missing``. One exception
    (issue #127): a captured name with a number in brackets
    (``shipment[items][1561]``, a line-item id) that this record's form does
    not hold, while it holds names differing only in that number and holds
    none of the captured names of that family. (If it holds one, the numbers
    are rows the page counts the same on every record, ``tracking[1]``,
    ``tracking[2]``, and a missing row is ``missing``.) The captured name is
    then dropped and the record's own such fields are sent, each with its own
    current value, or with the value given for that very name in ``own``
    (arguments named like the record's fields). They are appended to
    ``record_fields``. A value given for a captured name is never moved to
    another name: it is ``missing``, as is a name in ``own`` that is not such
    a field of this record. A captured number is never sent to another record.

    On another record, a step that was sent by fetch/XHR and that no form of the
    page posts also takes values from the page's controls outside any form
    element (issue #133, see :func:`_current`); never from another form. A
    name those controls hold with different values is ``missing``, itself or as
    the record's member of a numbered family: it is never swapped or guessed.

    The names sent with a captured value, rather than a given or a page value,
    are appended to ``carried`` (issue #127): what the action carried over.
    """
    # ponytail: only fields the captured request had are sent; a box ticked on
    # the target record but not on the captured one is left out, and a field the
    # target leaves unticked is reported missing. Upgrade: a second capture.
    hidden = hidden_inputs(html, target, page)
    names = [fill(item["name"], captured, params) for item in captured["fields"]]
    reads = [
        n
        for item, n in zip(captured["fields"], names)
        if item.get("from") == "page" and not item.get("meta")
    ]
    fresh = {n: list(v) for n, v in hidden.items() if v is not None and len(v) == reads.count(n)}
    # ponytail: only on another record, where no captured value may be sent; on
    # the captured record the captured values stay the defaults, as they were.
    # "xhr" is stored for a POST sent with X-Requested-With: a bare fetch() is
    # not covered. Upgrade: store how the POST was sent for every capture.
    current = _current(html, target, page, loose=moved and bool(captured.get("xhr")))
    creates = creates_record(captured)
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
    own = own or {}
    swapped: list[str] = [] if record_fields is None else record_fields
    foreign: list[str] = []
    lost: list[str] = []  # fields whose meta tag the page does not hold (issue #133)
    for item, name in zip(captured["fields"], names):
        if item.get("meta"):
            reread.add(name)
            token = meta_value(html, item["meta"])
            if token is None:
                lost.append(name)
            else:
                pairs.append((name, token))
            continue
        family = (
            siblings(name, current)
            if moved and item.get("from") != "page" and name not in current
            else []
        )
        if any(member in names for member in family):
            family = []  # the record holds a captured number: rows, not record ids
        # Held outside a form with different values (see _current): no value to send.
        unclear = [m for m in (name, *family) if current.get(m) == [] and m not in own]
        if item.get("from") != "page" and item["name"] not in params and unclear:
            absent += [m for m in unclear if m not in absent]
            continue
        if item.get("from") == "page":
            reread.add(name)
            if name in fresh:
                pairs.append((name, fresh[name].pop(0)))
            elif name not in gone:
                gone.append(name)
        elif family:
            # The captured number is the captured record's: this record's own
            # members of the family go in its place, once for the family.
            if item["name"] in params:
                foreign.append(name)
            for member in family:
                if member not in swapped:
                    swapped.append(member)
                    values = [str(own[member])] if member in own else current[member]
                    pairs += [(member, value) for value in values]
        elif item["name"] in params:
            pairs.append((name, str(params[item["name"]])))
        elif name in grouped:
            continue  # sent with the name's first occurrence
        elif current.get(name):
            pairs += [(name, value) for value in current[name]]
            grouped.add(name)
        elif moved and not item.get("optional"):
            absent.append(name)
        elif item.get("value"):
            pairs.append((name, fill(item["value"], captured, params)))
            # A value bound to the record's id is the caller's, not a captured one.
            if carried is not None and name not in carried and pairs[-1][1] == item["value"]:
                carried.append(name)
        elif "value" in item and creates:
            pairs.append((name, ""))  # a create form: captured empty, sent empty
            if carried is not None and name not in carried:
                carried.append(name)
        elif name not in omitted:
            omitted.append(name)
    error = (
        f"The form's page does not hold hidden field(s) {', '.join(gone)} as captured"
        " (missing, or not the same number of them)"
        if gone
        else ""
    )
    if lost:
        metas = [item["meta"] for item in captured["fields"] if item.get("meta")]
        error = meta_error(metas, f"field(s) {', '.join(lost)}")
    missing = (
        "This action was captured on another record, and its captured values are that"
        f" record's. The page of this record does not hold field(s) {', '.join(absent)}:"
        " pass them explicitly. Nothing was sent."
        if absent
        else ""
    )
    foreign += [name for name in own if name not in swapped]
    if foreign:
        missing = (
            f"{', '.join(foreign)} is no field of this record's form"
            + (f" (its own: {', '.join(swapped)})" if swapped else "")
            + ": a number inside a field name belongs to one record. Nothing was sent."
        )
    return pairs, reread, error, missing, omitted
