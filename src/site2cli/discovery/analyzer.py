"""LLM-assisted pattern analysis of captured API traffic."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from urllib.parse import parse_qs, parse_qsl, urlparse

from site2cli.config import get_config
from site2cli.graphql import graphql_calls
from site2cli.models import (
    AuthType,
    CapturedExchange,
    EndpointInfo,
    ParameterInfo,
)

# Regex for common path parameter patterns (UUIDs, numeric IDs, slugs)
PATH_PARAM_PATTERNS = [
    (re.compile(r"/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "/{id}"),
    (re.compile(r"/\d+(?=/|$)"), "/{id}"),
    (re.compile(r"/[0-9a-f]{24}(?=/|$)"), "/{id}"),  # MongoDB ObjectIDs
]


def _normalize_path(path: str) -> str:
    """Replace dynamic path segments with parameter placeholders."""
    for pattern, replacement in PATH_PARAM_PATTERNS:
        path = pattern.sub(replacement, path)
    return path


def _infer_query_param_type(value: str | None) -> str:
    """Infer a JSON Schema type from a query-string example value.

    Query values are always strings on the wire, but typing "limit=5" as
    integer keeps generated clients and MCP tool schemas consistent with
    body parameters (which are inferred from JSON).
    """
    if value is None or value == "":
        return "string"
    if value.lower() in ("true", "false"):
        return "boolean"
    if re.fullmatch(r"-?\d+", value):
        return "integer"
    if re.fullmatch(r"-?\d+\.\d+", value):
        return "number"
    return "string"


# Lower-cased query parameter names. A name only counts with an integer example.
_PAGE_PARAMS = (
    "page", "p", "page[number]", "paging[current]", "page_number", "pagenumber", "pageno",
    "currentpage",
)
_OFFSET_PARAMS = ("offset", "start", "page[offset]")
_SIZE_PARAMS = (
    "limit", "per_page", "perpage", "page_size", "pagesize", "page[size]", "page[limit]",
    "paging[pagesize]",
)
_LINK_NEXT = re.compile(r"""<[^>]*>[^<]*\brel\s*=\s*(?:"[^"]*\bnext\b|next\b)""", re.IGNORECASE)


_CURSOR_PARAMS = (
    "cursor", "after", "page_token", "pagetoken", "next_token", "nexttoken", "next_cursor",
    "nextcursor", "next_page_token", "nextpagetoken", "starting_after", "continuation",
    "continuation_token",
)
_CURSOR_FIELDS = (
    "next_cursor", "nextCursor", "next_page_token", "nextPageToken", "cursor", "after", "next",
    "endCursor", "end_cursor",
)
_CURSOR_CONTAINERS = ("meta", "paging", "pagination", "page_info", "pageInfo")


def _cursor_fields(data: object) -> dict[str, object]:
    """Known next-token fields of a response body: dotted path -> value.

    Top level, or one level down in a known container (``pageInfo.endCursor``).
    """
    if not isinstance(data, dict):
        return {}
    found = {k: v for k, v in data.items() if k in _CURSOR_FIELDS}
    for container in _CURSOR_CONTAINERS:
        inner = data.get(container)
        if isinstance(inner, dict):
            found.update({f"{container}.{k}": v for k, v in inner.items() if k in _CURSOR_FIELDS})
    return {
        k: v for k, v in found.items()
        if v is None or (isinstance(v, (str, int)) and not isinstance(v, bool))
    }


def _detect_cursor(exchanges: Sequence[CapturedExchange]) -> dict | None:
    """Cursor hint from an endpoint's exchanges, in capture order.

    Confirmed when the capture shows the pairing: a known token field of one
    response is the value of a query parameter of a later request (whatever
    that parameter is called), or is a URL whose query a later request used.
    Otherwise the names alone give an unconfirmed hint: a known token field
    next to a recorded query parameter with a known cursor name, or a token
    that is itself a URL. ``--all-pages`` checks an unconfirmed hint as it runs.
    """
    pages: list[tuple[dict[str, str], dict[str, object]]] = []
    for ex in exchanges:
        try:
            body = json.loads(ex.response.body) if ex.response.body else None
        except (json.JSONDecodeError, TypeError):
            body = None
        query = dict(parse_qsl(urlparse(ex.request.url).query, keep_blank_values=True))
        pages.append((query, _cursor_fields(body)))

    def is_url(value: object) -> bool:
        return isinstance(value, str) and value.startswith(("http://", "https://"))

    for index, (asked, fields) in enumerate(pages):
        for path, value in fields.items():
            if value is None or value == "":
                continue
            for later, _ in pages[index + 1:]:
                if is_url(value):
                    sent = dict(parse_qsl(urlparse(str(value)).query, keep_blank_values=True))
                    if sent and sent.items() <= later.items():
                        return {"style": "cursor", "field": path, "confirmed": True}
                    continue
                # A parameter that had this value before the token existed (a page
                # size that happens to equal it) did not carry it. A known cursor
                # name wins among those that did.
                carried = sorted(
                    (
                        name for name, v in later.items()
                        if v == str(value) and asked.get(name) != v
                    ),
                    key=lambda name: name.lower() not in _CURSOR_PARAMS,
                )
                param = carried[0] if carried else None
                if param:
                    return {"style": "cursor", "param": param, "field": path, "confirmed": True}

    for query, fields in pages:
        param = next((name for name in query if name.lower() in _CURSOR_PARAMS), None)
        # Prefer a field that holds a token over one that is null on this page.
        for path, value in sorted(fields.items(), key=lambda kv: kv[1] is None):
            if is_url(value):
                return {"style": "cursor", "field": path, "confirmed": False}
            if param:
                return {"style": "cursor", "param": param, "field": path, "confirmed": False}
    return None


def detect_pagination(
    method: str,
    query_examples: dict[str, str | None],
    link_headers: list[str],
    exchanges: Sequence[CapturedExchange] = (),
) -> dict | None:
    """Pagination hint for a GET endpoint, or None when nothing recognisable was seen.

    In order: a page-number parameter, an offset parameter next to a page-size
    parameter, a ``Link`` response header with ``rel="next"``, a cursor token
    in the response body (see ``_detect_cursor``).
    """
    if method.upper() != "GET":
        return None

    def first(names: tuple[str, ...]) -> str | None:
        for name, example in query_examples.items():
            if name.lower() in names and re.fullmatch(r"\d+", example or ""):
                return name
        return None

    size = first(_SIZE_PARAMS)
    with_size = {"size_param": size} if size else {}
    page = first(_PAGE_PARAMS)
    if page:
        return {"style": "page", "param": page, **with_size}
    offset = first(_OFFSET_PARAMS)
    if offset and size:  # "start" alone could be anything
        return {"style": "offset", "param": offset, **with_size}
    if any(_LINK_NEXT.search(value) for value in link_headers):
        return {"style": "link"}
    return _detect_cursor(exchanges)


def _infer_json_schema(data: object) -> dict:
    """Infer a JSON Schema from a sample value."""
    if data is None:
        return {"type": "null"}
    if isinstance(data, bool):
        return {"type": "boolean"}
    if isinstance(data, int):
        return {"type": "integer"}
    if isinstance(data, float):
        return {"type": "number"}
    if isinstance(data, str):
        return {"type": "string"}
    if isinstance(data, list):
        if not data:
            return {"type": "array", "items": {}}
        return {"type": "array", "items": _infer_json_schema(data[0])}
    if isinstance(data, dict):
        properties = {}
        for k, v in data.items():
            properties[k] = _infer_json_schema(v)
        return {"type": "object", "properties": properties}
    return {}


def _detect_auth_type(exchanges: list[CapturedExchange]) -> AuthType:
    """Detect the authentication scheme from request headers."""
    for ex in exchanges:
        for header in ex.request.headers:
            name_lower = header.name.lower()
            if name_lower == "authorization":
                val = header.value.lower()
                if val.startswith("bearer"):
                    return AuthType.OAUTH
                if val.startswith("basic"):
                    return AuthType.API_KEY
            if name_lower == "x-api-key":
                return AuthType.API_KEY
            if name_lower == "cookie" and header.value:
                return AuthType.COOKIE
    return AuthType.NONE


class TrafficAnalyzer:
    """Analyzes captured traffic to discover API patterns."""

    def __init__(self, exchanges: list[CapturedExchange]) -> None:
        self.exchanges = exchanges
        self._grouped: dict[str, list[CapturedExchange]] | None = None

    def group_by_endpoint(self) -> dict[str, list[CapturedExchange]]:
        """Group exchanges by normalized endpoint pattern."""
        if self._grouped is not None:
            return self._grouped
        groups: dict[str, list[CapturedExchange]] = {}
        for ex in self.exchanges:
            if graphql_calls(ex):
                continue  # one endpoint per operation: see _graphql_endpoints
            parsed = urlparse(ex.request.url)
            norm_path = _normalize_path(parsed.path)
            key = f"{ex.request.method} {norm_path}"
            groups.setdefault(key, []).append(ex)
        self._grouped = groups
        return groups

    def extract_endpoints(self) -> list[EndpointInfo]:
        """Extract endpoint info from grouped exchanges (no LLM needed)."""
        groups = self.group_by_endpoint()
        endpoints = []
        for key, exchanges in groups.items():
            method, path_pattern = key.split(" ", 1)
            ex = exchanges[0]  # Use first exchange as representative

            # Extract query parameters (merge across all exchanges in group)
            params = []
            seen_query_params: dict[str, str | None] = {}
            for exch in exchanges:
                parsed_ex = urlparse(exch.request.url)
                for param_name, values in parse_qs(parsed_ex.query).items():
                    if param_name not in seen_query_params:
                        seen_query_params[param_name] = values[0] if values else None
            for param_name, example_val in seen_query_params.items():
                params.append(
                    ParameterInfo(
                        name=param_name,
                        location="query",
                        param_type=_infer_query_param_type(example_val),
                        required=False,
                        example=example_val,
                    )
                )

            # Extract path parameters
            if "/{id}" in path_pattern:
                params.append(
                    ParameterInfo(
                        name="id",
                        location="path",
                        param_type="string",
                        required=True,
                    )
                )

            # Extract request body schema
            request_schema = None
            example_request = None
            if ex.request.body:
                try:
                    body_data = json.loads(ex.request.body)
                    request_schema = _infer_json_schema(body_data)
                    example_request = body_data
                    # Also extract body params
                    if isinstance(body_data, dict):
                        for param_name, val in body_data.items():
                            schema = _infer_json_schema(val)
                            params.append(
                                ParameterInfo(
                                    name=param_name,
                                    location="body",
                                    param_type=schema.get("type", "string"),
                                    required=True,
                                    example=str(val) if val is not None else None,
                                )
                            )
                except (json.JSONDecodeError, TypeError):
                    pass

            # Extract response schema
            response_schema = None
            example_response = None
            # The first exchange whose body parses: one body-less capture must
            # not leave the endpoint without a shape (issue #91).
            for with_body in exchanges:
                if not with_body.response.body:
                    continue
                try:
                    resp_data = json.loads(with_body.response.body)
                except (json.JSONDecodeError, TypeError):
                    continue
                response_schema = _infer_json_schema(resp_data)
                # Truncate example if too large
                if len(json.dumps(resp_data)) < 5000:
                    example_response = resp_data
                break

            # Detect auth
            auth_required = any(
                h.name.lower() in ("authorization", "x-api-key", "cookie")
                for h in ex.request.headers
            )

            endpoints.append(
                EndpointInfo(
                    method=method,
                    path_pattern=path_pattern,
                    parameters=params,
                    request_content_type=ex.request.content_type,
                    response_content_type=ex.response.content_type,
                    request_schema=request_schema,
                    response_schema=response_schema,
                    example_request=example_request,
                    example_response=example_response,
                    auth_required=auth_required,
                    pagination=detect_pagination(
                        method,
                        seen_query_params,
                        [
                            h.value
                            for exch in exchanges
                            for h in exch.response.headers
                            if h.name.lower() == "link"
                        ],
                        exchanges,
                    ),
                )
            )
        return endpoints + self._graphql_endpoints()

    def _graphql_endpoints(self) -> list[EndpointInfo]:
        """One endpoint per GraphQL operation seen, in first-seen order (issue #8).

        The operation's variables become body parameters and the ``data`` object
        of its own response becomes the response example, so the shape check
        works per operation.
        """
        # ponytail: only variables present in a captured `variables` object are
        # exposed, top level only (a nested input object is one JSON value), none
        # marked required, typed by their example. Reading the document's variable
        # definitions, or the schema, is the upgrade. The first document seen for
        # an operation name is the one stored.
        found: dict[tuple[str, str], EndpointInfo] = {}
        for ex in self.exchanges:
            for call in graphql_calls(ex):
                # The path is kept literal: a "{id}" placeholder could not be filled.
                path = urlparse(ex.request.url).path
                endpoint = found.get((path, call.key))
                if endpoint is None:
                    endpoint = found[(path, call.key)] = EndpointInfo(
                        method="POST",
                        path_pattern=path,
                        description=f"GraphQL {call.operation_type} {call.key}",
                        request_content_type="application/json",
                        response_content_type=ex.response.content_type,
                        auth_required=any(
                            h.name.lower() in ("authorization", "x-api-key", "cookie")
                            for h in ex.request.headers
                        ),
                        graphql={
                            "key": call.key,
                            "operation_type": call.operation_type,
                            "operation_name": call.operation_name,
                            "query": call.query,
                        },
                    )
                known = {p.name for p in endpoint.parameters}
                for name, value in call.variables.items():
                    if name in known:
                        continue
                    kind = _infer_json_schema(value).get("type", "string")
                    endpoint.parameters.append(
                        ParameterInfo(
                            name=name,
                            location="body",
                            param_type="string" if kind == "null" else kind,
                            example=value if isinstance(value, str) else json.dumps(value),
                        )
                    )
                data = call.response.get("data") if isinstance(call.response, dict) else None
                if endpoint.response_schema is None and isinstance(data, dict):
                    endpoint.response_schema = _infer_json_schema(data)
                    if len(json.dumps(data)) < 5000:
                        endpoint.example_response = data
        return list(found.values())

    def detect_auth(self) -> AuthType:
        return _detect_auth_type(self.exchanges)

    async def analyze_with_llm(self, endpoints: list[EndpointInfo]) -> list[EndpointInfo]:
        """Use LLM to enhance endpoint descriptions and parameter info.

        The tokens this call spent are left in ``self.llm_usage`` (zeros when
        no LLM was reached) for the caller to record.
        """
        self.llm_usage = {"input_tokens": 0, "output_tokens": 0}
        config = get_config()
        try:
            import anthropic

            client = anthropic.Anthropic(api_key=config.llm.get_api_key())
        except (ImportError, ValueError):
            return endpoints  # Return unenhanced if no LLM available

        # Prepare a summary for the LLM
        endpoint_summaries = []
        for ep in endpoints:
            summary = {
                "method": ep.method,
                "path": ep.path_pattern,
                "params": [p.model_dump() for p in ep.parameters],
                "request_schema": ep.request_schema,
                "response_schema": ep.response_schema,
            }
            endpoint_summaries.append(summary)

        prompt = f"""Analyze these API endpoints discovered from \
network traffic and provide descriptions.

Endpoints:
{json.dumps(endpoint_summaries, indent=2)}

For each endpoint, respond with a JSON array where each element has:
- "index": the endpoint index (0-based)
- "description": a clear description of what this endpoint does
- "param_descriptions": a dict mapping parameter name to description
- "inferred_name": a snake_case action name (e.g., "search_flights", "get_user_profile")

Respond with ONLY the JSON array, no other text."""

        try:
            response = client.messages.create(
                model=config.llm.model,
                max_tokens=config.llm.max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            for key in self.llm_usage:
                self.llm_usage[key] = int(getattr(getattr(response, "usage", None), key, 0) or 0)
            text = response.content[0].text
            # Extract JSON from response
            json_match = re.search(r"\[.*\]", text, re.DOTALL)
            if json_match:
                enhancements = json.loads(json_match.group())
                for enh in enhancements:
                    idx = enh.get("index", -1)
                    if 0 <= idx < len(endpoints):
                        endpoints[idx].description = enh.get("description", "")
                        for param in endpoints[idx].parameters:
                            desc = enh.get("param_descriptions", {}).get(param.name)
                            if desc:
                                param.description = desc
        except Exception:
            pass  # Gracefully degrade if LLM fails

        return endpoints
