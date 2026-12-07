"""A CSRF token the page keeps in a meta tag is re-read on every run (issue #133).

The fixture hands out another token with every page load and takes each one
once, so a token stored at capture is refused: the server, not the test, says
whether a run re-read it. The page's script copies the meta tag's content into
a posted field (the form) or into an ``X-CSRF-Token`` request header (the
fetch save); neither is a hidden input in the page's HTML.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest
from typer.testing import CliRunner

from site2cli.cli import _get_registry, app
from site2cli.config import extra_headers, reset_config
from site2cli.content.captured_forms import FormPost
from site2cli.models import SiteAction
from site2cli.registry import site_key

META = '<meta name="csrf-token" content="%s">'
EDIT = """<html><head><title>Edit post</title>%s
<meta name="viewport" content="width=device-width">
<meta name="per-page" content="1"></head><body>
<form id="f" method="post" action="/posts/7/save">
<input name="title" aria-label="Title" value="Hello">
<input name="per_page" aria-label="Per page" value="1">
<button type="submit">Save</button></form>
<script>document.getElementById('f').addEventListener('submit', () => {
  const i = document.createElement('input'); i.type = 'hidden'; i.name = 'authenticity_token';
  i.value = document.querySelector('meta[name=csrf-token]').content;
  document.getElementById('f').appendChild(i);
});</script></body></html>"""
NOTE = """<html><head><title>Note</title>%s</head><body>
<textarea id="n" aria-label="Note"></textarea>
<button type="button" onclick="save()">Save note</button><div id="out"></div>
<script>function save() {
  fetch('/notes/7/save', {
    method: 'POST',
    headers: {
      'X-Requested-With': 'XMLHttpRequest',
      'X-CSRF-Token': document.querySelector('meta[name=csrf-token]').content,
    },
    body: new URLSearchParams({note: document.getElementById('n').value}),
  }).then(r => r.text()).then(t => { document.getElementById('out').textContent = t; });
}</script></body></html>"""


class _Blog(BaseHTTPRequestHandler):
    issued: list[str] = []  # every token handed out
    good: set[str] = set()  # ... and not yet used
    posts: list[dict] = []  # accepted saves
    refused = 0
    mode = "ok"

    def log_message(self, *args: object) -> None:
        pass

    def _send(self, status: int, body: str, kind: str = "text/html") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _token(self) -> str:
        token = secrets.token_urlsafe(24)
        type(self).issued.append(token)
        type(self).good.add(token)
        return token

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        page = {"/posts/7/edit": EDIT, "/notes/7": NOTE}.get(path)
        if page is None:
            return self._send(404, "")
        meta = META % self._token()
        if self.mode == "nometa":
            meta = ""
        elif self.mode == "twice":
            meta += META % self._token()
        self._send(200, page % meta)

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        fields = dict(parse_qsl(body, keep_blank_values=True))
        header = self.headers.get("X-CSRF-Token") or ""
        token = fields.get("authenticity_token", "") if path == "/posts/7/save" else header
        if token not in self.good:
            type(self).refused += 1
            return self._send(403, "<p>Invalid token.</p>")
        type(self).good.discard(token)  # each token is good once
        type(self).posts.append(
            {
                "path": path,
                "fields": fields,
                "token": token,
                "requested_with": self.headers.get("X-Requested-With"),
            }
        )
        if path == "/notes/7/save":
            return self._send(200, '{"success": true}', "application/json")
        self._send(200, "<html><body><p>Saved.</p></body></html>")


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    reset_config()
    _Blog.issued, _Blog.good, _Blog.posts, _Blog.refused, _Blog.mode = [], set(), [], 0, "ok"
    yield tmp_path
    extra_headers.set({})
    reset_config()


@pytest.fixture
def base_url() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Blog)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def chromium() -> None:
    async def launch() -> None:
        from playwright.async_api import async_playwright

        async with async_playwright() as pw:
            await (await pw.chromium.launch()).close()

    try:
        asyncio.run(launch())
    except Exception as exc:  # package or browser binary missing
        pytest.skip(f"Chromium not available: {type(exc).__name__}")


def _get(url: str) -> str:
    with urllib.request.urlopen(url) as response:  # noqa: S310 - the local fixture
        return response.read().decode()


def _capture(base_url: str, kind: str) -> tuple[FormPost, str]:
    """What a browser session reports for the fixture's save, without a browser:
    the page loaded (one token), read again over HTTP before the click (another
    token), then posted with the first, which the server has used up since."""
    page = f"{base_url}/posts/7/edit" if kind == "form" else f"{base_url}/notes/7"
    _get(page)
    token = _Blog.issued[-1]
    before = _get(page)
    _Blog.good.discard(token)
    metas = [("csrf-token", token), ("viewport", "width=device-width"), ("per-page", "1")]
    if kind == "form":
        pairs = [("title", "Hello"), ("per_page", "1"), ("authenticity_token", token)]
        target = f"{base_url}/posts/7/save"
        return FormPost(page, target, pairs, page_html=before, metas=metas), token
    post = FormPost(
        page,
        f"{base_url}/notes/7/save",
        [("note", "Hi")],
        xhr=True,
        requested_with=True,
        page_html=before,
        metas=metas,
        headers={"x-csrf-token": token},
    )
    return post, token


def _register(base_url: str, post: FormPost) -> tuple[SiteAction | None, str]:
    from site2cli.discovery.interactive import register_form_post

    domain = site_key(base_url)
    return asyncio.run(register_form_post(_get_registry(), domain, base_url, [post], set()))


def _run(base_url: str, name: str, *args: str) -> dict:
    result = CliRunner().invoke(app, ["run", site_key(base_url), name, "--json", *args])
    return json.loads(result.output)


def _stored(data_dir: Path) -> str:
    return "".join(
        p.read_bytes().decode("utf-8", "replace") for p in data_dir.rglob("*") if p.is_file()
    )


def _session(url: str, data_dir: Path, *lines: str) -> tuple[int, str]:
    script = data_dir / "commands.txt"
    script.write_text("\n".join(lines) + "\n")
    args = ["discover", url, "--interactive", "--commands", str(script), "--no-enhance"]
    result = CliRunner().invoke(app, args)
    script.unlink()
    return result.exit_code, result.output


def _runs_twice(base_url: str, data_dir: Path, name: str, path: str) -> list[dict]:
    """Two runs, each accepted with a token of its own; nothing of a token is kept."""
    har = data_dir / "run.har"
    before = len(_Blog.posts)
    for _ in range(2):
        result = _run(base_url, name, "--submit", "--har", str(har))
        assert result["outcome"] == "success" and result["submitted"] is True, result
    sent = _Blog.posts[before:]
    assert [p["path"] for p in sent] == [path, path] and _Blog.refused == 0
    assert sent[0]["token"] != sent[1]["token"]
    text = har.read_text() + _stored(data_dir)
    assert path in text and not any(token in text for token in _Blog.issued)
    return sent


# --- registration and run rules: no browser needed -------------------------


def test_field_filled_from_a_meta_tag_is_reread_on_every_run(
    base_url: str, data_dir: Path
) -> None:
    post, token = _capture(base_url, "form")
    action, note = _register(base_url, post)
    assert action is not None, note
    captured = action.endpoint.html_form_submit["captured"]
    assert captured["fields"] == [
        {"name": "title", "value": "Hello"},
        # Equal to <meta name="per-page" content="1"> by coincidence: no token.
        {"name": "per_page", "value": "1"},
        {"name": "authenticity_token", "from": "page", "meta": "csrf-token"},
    ]
    assert 'field authenticity_token from <meta name="csrf-token">' in note
    assert token not in note and token not in action.model_dump_json()
    assert "authenticity_token" not in {p.name for p in action.endpoint.parameters}

    sent = _runs_twice(base_url, data_dir, action.name, "/posts/7/save")
    assert sent[0]["fields"] == {
        "title": "Hello", "per_page": "1", "authenticity_token": sent[0]["token"],
    }
    har = json.loads((data_dir / "run.har").read_text())["log"]["entries"]
    params = next(e for e in har if e["request"]["method"] == "POST")["request"]["postData"]
    assert {"name": "authenticity_token", "value": "[redacted]"} in params["params"]

    # A caller's old token can never replace the fresh one.
    refused = _run(base_url, action.name, "authenticity_token=old", "--submit")
    assert refused["invalid_arguments"] and "re-read from the page" in refused["error"], refused
    assert len(_Blog.posts) == 2


def test_csrf_header_filled_from_a_meta_tag_is_reread_on_every_run(
    base_url: str, data_dir: Path
) -> None:
    post, token = _capture(base_url, "xhr")
    action, note = _register(base_url, post)
    assert action is not None, note
    captured = action.endpoint.html_form_submit["captured"]
    assert captured["meta_headers"] == {"x-csrf-token": "csrf-token"}
    assert captured["fields"] == [{"name": "note", "value": "Hi"}]
    assert 'request header x-csrf-token from <meta name="csrf-token">' in note
    assert token not in note and token not in action.model_dump_json()

    sent = _runs_twice(base_url, data_dir, action.name, "/notes/7/save")
    assert sent[0]["fields"] == {"note": "Hi"}
    assert sent[0]["requested_with"] == "XMLHttpRequest"
    har = json.loads((data_dir / "run.har").read_text())["log"]["entries"]
    headers = next(e for e in har if e["request"]["method"] == "POST")["request"]["headers"]
    assert {"name": "x-csrf-token", "value": "[redacted]"} in [
        {"name": h["name"].lower(), "value": h["value"]} for h in headers
    ]


@pytest.mark.parametrize("kind", ["form", "xhr"])
@pytest.mark.parametrize("mode", ["nometa", "twice"])
def test_page_without_exactly_one_such_meta_tag_refuses_before_sending(
    base_url: str, kind: str, mode: str
) -> None:
    action, note = _register(base_url, _capture(base_url, kind)[0])
    assert action is not None, note
    _Blog.mode = mode
    result = _run(base_url, action.name, "--submit")
    assert result["outcome"] == "unexpected_response" and result["submitted"] is False, result
    assert '<meta name="csrf-token">' in result["error"]
    assert ("authenticity_token" if kind == "form" else "x-csrf-token") in result["error"]
    assert not any(token in json.dumps(result) for token in _Blog.issued)
    assert _Blog.posts == [] and _Blog.refused == 0


def test_only_a_token_like_value_of_one_meta_name_is_page_sourced() -> None:
    from site2cli.content.captured_forms import build, meta_sources

    token, other = "tok-" + "a1B2" * 6, "tok-" + "z9Y8" * 6
    html = (
        f'<meta name="csrf-token" content="{token}"><meta name="per-page" content="1">'
        '<meta name="description" content="A page about widgets">'
        '<meta name="short" content="abc123">'
        f'<meta name="twin-a" content="{other}"><meta name="twin-b" content="{other}">'
    )
    pairs = [
        ("_token", token),
        ("per_page", "1"),  # short
        ("code", "abc123"),  # short
        ("summary", "A page about widgets"),  # long enough, but it has whitespace
        ("twin", other),  # the content of two meta names: which one is not known
        ("title", "x" * 20),  # no meta tag holds it
    ]
    headers = {"x-xsrf-token": token, "x-trace": token, "x-csrf-other": "y" * 20}
    post = FormPost("http://h/p", "http://h/save", pairs, xhr=True, headers=headers)
    assert meta_sources([post], html) == ({"_token": "csrf-token"}, {"x-xsrf-token": "csrf-token"})

    captured, parameters, error = build([post], {}, (), {"_token": "csrf-token"})
    assert error == "" and "_token" not in {p.name for p in parameters}
    assert token not in json.dumps(captured)

    # The browser's own meta tags decide (another token per page load), but only
    # a meta tag the page also holds over HTTP can be read by a run.
    post.metas = [("csrf-token", token), ("only-in-browser", other)]
    post.pairs = [("_token", token), ("twin", other)]
    post.page_html = '<meta name="csrf-token" content="another-token-0123456789">'
    assert meta_sources([post], "")[0] == {"_token": "csrf-token"}
    # Two captures must agree on the meta name.
    second = FormPost("http://h/p", "http://h/save", [("_token", "x" * 20)], page_html=html)
    assert meta_sources([post, second], "")[0] == {}


def test_csrf_header_that_no_meta_tag_holds_is_said_not_to_be_sent(base_url: str) -> None:
    post, _ = _capture(base_url, "xhr")
    post.headers = {"x-csrf-token": "from-a-script-variable-0123456789"}
    action, note = _register(base_url, post)
    assert action is not None, note
    assert "meta_headers" not in action.endpoint.html_form_submit["captured"]
    assert "request header(s) x-csrf-token" in note and "does not send it" in note
    assert "from-a-script-variable" not in note


# --- the capture itself: a real Chromium page ------------------------------


def test_form_whose_script_copies_the_meta_token_is_captured_and_runs_twice(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Title  [2] Per page  [3] Save
    code, out = _session(f"{base_url}/posts/7/edit", data_dir, "3", "y", "done", "y")
    assert code == 0, out
    assert "Registered write action" in out, out
    assert 'field authenticity_token from <meta name="csrf-token">' in " ".join(out.split())
    assert len(_Blog.posts) == 1 and _Blog.posts[0]["fields"]["title"] == "Hello"
    assert not any(token in out or token in _stored(data_dir) for token in _Blog.issued)

    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    fields = action.endpoint.html_form_submit["captured"]["fields"]
    assert {"name": "authenticity_token", "from": "page", "meta": "csrf-token"} in fields
    assert {"name": "per_page", "value": "1"} in fields
    _runs_twice(base_url, data_dir, action.name, "/posts/7/save")


def test_fetch_save_with_a_csrf_header_from_the_meta_tag_is_captured_and_runs_twice(
    base_url: str, data_dir: Path, chromium: None
) -> None:
    # [1] Note  [2] Save note
    code, out = _session(f"{base_url}/notes/7", data_dir, "fill 1 Hi", "2", "y", "done", "y")
    assert code == 0, out
    assert "Registered write action" in out, out
    assert 'request header x-csrf-token from <meta name="csrf-token">' in " ".join(out.split())
    assert len(_Blog.posts) == 1
    assert not any(token in out or token in _stored(data_dir) for token in _Blog.issued)

    action = _get_registry().get_site(site_key(base_url)).actions[-1]
    captured = action.endpoint.html_form_submit["captured"]
    assert captured["meta_headers"] == {"x-csrf-token": "csrf-token"}
    result = _run(base_url, action.name, "note=Again", "--submit")
    assert result["outcome"] == "success", result
    assert _Blog.posts[-1]["fields"] == {"note": "Again"}
    assert _Blog.posts[-1]["token"] == _Blog.issued[-1] and _Blog.refused == 0


# --- review of #144 ---------------------------------------------------------


def test_token_held_by_two_browser_meta_names_is_ambiguous_whatever_http_holds() -> None:
    from site2cli.content.captured_forms import meta_sources

    token = "tok-" + "a1B2" * 6
    post = FormPost("http://h/p", "http://h/save", [("_token", token)], xhr=True)
    post.headers = {"x-csrf-token": token}
    post.metas = [("csrf-token", token), ("other-token", token)]
    # Only one of the two names is in the HTTP copy: that does not make it the source.
    post.page_html = '<meta name="csrf-token" content="another-token-0123456789">'
    assert meta_sources([post], "") == ({}, {})


def test_aligned_fields_read_from_different_meta_tags_are_not_page_sourced() -> None:
    from site2cli.content.captured_forms import build, meta_sources
    from site2cli.discovery.interactive import _meta_note

    left, right = "left-" + "a1B2" * 5, "right-" + "z9Y8" * 5
    html = f'<meta name="left" content="{left}"><meta name="right" content="{right}">'
    posts = [
        FormPost(f"http://h/p/{n}", f"http://h/save/{n}", [(f"proof[{n}]", value)], page_html=html)
        for n, value in ((7, left), (8, right))
    ]
    metas = meta_sources(posts, html)[0]
    assert metas == {"proof[7]": "left", "proof[8]": "right"}
    captured, _, error = build(posts, {}, (), metas)
    assert error == "", error
    assert not any(f.get("meta") or f.get("from") for f in captured["fields"]), captured
    assert left not in json.dumps(captured) and right not in json.dumps(captured)
    # Registration says the field is not re-read.
    note = _meta_note(posts, captured, metas)
    assert "proof[7]" in note and "not the same meta tag in every capture" in note
    assert left not in note and right not in note

    # The same meta tag for every aligned name is still re-read.
    posts[1].pairs = [("proof[8]", left)]
    metas = meta_sources(posts, html)[0]
    captured, _, error = build(posts, {}, (), metas)
    assert error == "" and captured["fields"][0]["meta"] == "left", captured
    assert "not the same meta tag" not in _meta_note(posts, captured, metas)
