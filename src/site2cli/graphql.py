"""GraphQL operations seen in captured traffic, and how they are sent again (issue #8).

Nothing here asks a server for its schema: an operation is known only from a
captured ``POST`` whose JSON body carries a ``query`` document.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from site2cli.models import CapturedExchange, EndpointInfo
from site2cli.outcome import Outcome, failure, is_replay_safe, shape_failure

_OPERATION_TYPES = ("query", "mutation", "subscription")
# Strings and comments are matched so that braces inside them are skipped.
_TOKEN = re.compile(
    r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|#[^\n]*|[{}()]|[A-Za-z_][A-Za-z0-9_]*|[^\s,]'
)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# `extensions.code` values servers use for "not logged in" / "not allowed".
_AUTH_CODES = {"UNAUTHENTICATED": Outcome.AUTH_REQUIRED, "FORBIDDEN": Outcome.FORBIDDEN}


def parse_operations(document: str) -> list[tuple[str, str | None]]:
    """``(type, name)`` of every operation in a GraphQL document, ``[]`` if it is not one.

    The text must start as a document does (``query``/``mutation``/``subscription``,
    ``fragment`` or a bare ``{`` selection) and each operation must open a
    selection set, so a search box posting ``{"query": "red shoes"}`` is not GraphQL.
    """
    # ponytail: a tokenizer that finds operation headers, not a GraphQL parser; a
    # malformed document is accepted as long as it starts like one.
    tokens = [t for t in _TOKEN.findall(document) if t[0] not in '"#']
    if not tokens or tokens[0] not in (*_OPERATION_TYPES, "fragment", "{"):
        return []
    operations: list[tuple[str, str | None]] = []
    header: tuple[str, str | None] | None = None  # operation whose "{" is still to come
    in_definition = False
    braces = parens = 0
    for i, token in enumerate(tokens):
        if token == "(":
            parens += 1
        elif token == ")":
            parens -= 1
        elif parens:
            continue  # variable definitions and arguments; values may contain braces
        elif token == "{":
            if braces == 0:
                if not in_definition:
                    header = ("query", None)  # shorthand: a bare selection set
                if header:
                    operations.append(header)
                header, in_definition = None, True
            braces += 1
        elif token == "}":
            braces -= 1
            if braces == 0:
                in_definition = False
        elif braces == 0 and not in_definition:
            in_definition = True
            if token in _OPERATION_TYPES:
                following = tokens[i + 1] if i + 1 < len(tokens) else ""
                header = (token, following if _NAME.fullmatch(following) else None)
            elif token != "fragment":
                return []
    return operations


@dataclass(frozen=True)
class GraphQLCall:
    """One operation of one captured request, with the response element answering it."""

    key: str  # what makes it one action: the operation name, or a hash when anonymous
    operation_type: str
    operation_name: str | None
    query: str
    variables: dict
    response: object


def _call(item: object, response: object) -> GraphQLCall | None:
    if not isinstance(item, dict) or not isinstance(item.get("query"), str):
        return None
    wanted, variables = item.get("operationName"), item.get("variables")
    if not isinstance(wanted, (str, type(None))) or not isinstance(variables, (dict, type(None))):
        return None
    operations = parse_operations(item["query"])
    if wanted:
        operations = [op for op in operations if op[1] == wanted]
    if len(operations) != 1:
        # Not GraphQL, or which operation runs cannot be told (so neither can
        # whether it is a read): leave the request to the ordinary REST grouping.
        return None
    kind, name = operations[0]
    normalised = " ".join(item["query"].split())
    key = name or "anon_" + hashlib.sha256(normalised.encode()).hexdigest()[:8]
    return GraphQLCall(key, kind, name, item["query"], variables or {}, response)


def graphql_calls(exchange: CapturedExchange) -> list[GraphQLCall]:
    """The GraphQL operations a captured exchange carries, ``[]`` when it is not GraphQL.

    Recognised by the body, never by the URL: a ``POST`` whose JSON body is an
    object with a ``query`` document, or an array of such objects (a batch; each
    element is recorded as its own operation and paired with the response element
    at the same position). ``GET ?query=`` and persisted queries (no ``query``
    text in the body) are not recognised.
    """
    if exchange.request.method.upper() != "POST" or not exchange.request.body:
        return []
    try:
        body = json.loads(exchange.request.body)
    except (ValueError, TypeError):
        return []
    try:
        response = json.loads(exchange.response.body or "null")
    except (ValueError, TypeError):
        response = None
    if isinstance(body, list):
        paired = isinstance(response, list) and len(response) == len(body)
        responses = response if paired else [None] * len(body)
    else:
        body, responses = [body], [response]
    calls = [_call(item, answer) for item, answer in zip(body, responses)]
    if not calls or None in calls:
        return []
    return calls  # type: ignore[return-value]


def request_body(endpoint: EndpointInfo, variables: dict) -> dict:
    """The JSON body that runs a stored operation with the caller's variables.

    The CLI passes every value as text. A variable captured as a number,
    boolean, object or array is read as JSON; text that is not JSON is sent as
    it is (an ``ID`` captured as ``5`` may also be ``"abc"``) and the server's
    own type check answers.
    """
    kinds = {p.name: p.param_type for p in endpoint.parameters}
    sent = {}
    for name, value in variables.items():
        if isinstance(value, str) and kinds.get(name, "string") != "string":
            try:
                value = json.loads(value)
            except ValueError:
                pass
        sent[name] = value
    operation = endpoint.graphql or {}
    body = {"query": operation.get("query"), "variables": sent}
    if operation.get("operation_name"):
        body["operationName"] = operation["operation_name"]
    return body


def graphql_result(result: dict, endpoint: EndpointInfo, expected_keys: frozenset[str]) -> dict:
    """Re-classify an HTTP-successful result by what the GraphQL body says.

    GraphQL reports failure inside a 200. ``errors`` without ``data`` is not a
    success; ``data`` with ``errors`` (a partial answer) is, and the errors stay
    in the result as ``graphql_errors``. On success ``data`` becomes the
    operation's ``data`` object, the shape recorded at discovery.
    """
    if result.get("outcome") != Outcome.SUCCESS.value:
        return result
    body = result.get("data")
    if not isinstance(body, dict) or not {"data", "errors"} & body.keys():
        return {
            **result,
            **failure(
                Outcome.UNEXPECTED_RESPONSE,
                "Not a GraphQL response: neither data nor errors",
                requires_review=True,
            ),
        }
    errors = body.get("errors") if isinstance(body.get("errors"), list) else []
    reported = {"graphql_errors": errors} if errors else {}
    data = body.get("data")
    if data is None:
        dicts = [e for e in errors if isinstance(e, dict)]
        codes = [
            str(e["extensions"].get("code", "")).upper()
            for e in dicts
            if isinstance(e.get("extensions"), dict)
        ]
        outcome = next(
            (_AUTH_CODES[c] for c in codes if c in _AUTH_CODES), Outcome.UNEXPECTED_RESPONSE
        )
        message = str(dicts[0].get("message", ""))[:200] if dicts else "no data"
        # A mutation may have run before a non-null field failed and nulled
        # `data`, so for a write even an auth error does not prove nothing ran.
        review = outcome is Outcome.UNEXPECTED_RESPONSE or not is_replay_safe(endpoint)
        return {
            **result,
            **reported,
            **failure(outcome, f"GraphQL errors without data: {message}", requires_review=review),
        }
    mismatch = shape_failure(data, expected_keys)
    return {**result, **reported, "data": data, **(mismatch or {})}
