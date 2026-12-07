"""Generate OpenAPI 3.1 specs from discovered endpoints."""

from __future__ import annotations

import json
import re
from pathlib import Path

from site2cli.models import DiscoveredAPI, EndpointInfo, ParameterInfo


def make_operation_id(endpoint: EndpointInfo) -> str:
    """Build the canonical operation/action ID for an endpoint.

    Produces identifier-safe names like ``get_api_users_id`` so the same ID
    works as an OpenAPI operationId, a registry action name, a generated
    client method, and an MCP tool-name component.
    """
    raw = endpoint.description or f"{endpoint.method} {endpoint.path_pattern}"
    if endpoint.graphql is not None:
        # Never the description: the name must not change when an LLM pass adds one.
        raw = f"graphql {endpoint.graphql.get('key')}"
    op_id = re.sub(r"[^a-zA-Z0-9]+", "_", raw.lower()).strip("_")
    return op_id or "operation"


def make_unique_operation_ids(endpoints: list[EndpointInfo]) -> list[str]:
    """Build collision-free operation IDs for a list of endpoints.

    Normalization is lossy (``/a-b`` and ``/a_b`` collapse to the same ID),
    so duplicates get a deterministic ``_2``, ``_3``, ... suffix in endpoint
    order. Callers that iterate the same endpoint list (spec generation and
    registry action naming) therefore agree on every ID.
    """
    seen: dict[str, int] = {}
    ids = []
    for ep in endpoints:
        base = make_operation_id(ep)
        count = seen.get(base, 0) + 1
        seen[base] = count
        ids.append(base if count == 1 else f"{base}_{count}")
    return ids


def _param_to_openapi(param: ParameterInfo) -> dict:
    """Convert a ParameterInfo to OpenAPI parameter or schema property."""
    type_map = {
        "string": "string",
        "integer": "integer",
        "number": "number",
        "boolean": "boolean",
        "array": "array",
        "object": "object",
    }
    schema = {"type": type_map.get(param.param_type, "string")}
    if param.example:
        schema["example"] = param.example

    if param.location in ("query", "path", "header"):
        result = {
            "name": param.name,
            "in": param.location,
            "required": param.required,
            "schema": schema,
        }
        if param.description:
            result["description"] = param.description
        return result
    return schema


def _endpoint_to_openapi_path(endpoint: EndpointInfo, operation_id: str | None = None) -> dict:
    """Convert an EndpointInfo to an OpenAPI path item operation."""
    operation: dict = {
        "operationId": operation_id or make_operation_id(endpoint),
        "summary": endpoint.description or f"{endpoint.method} {endpoint.path_pattern}",
    }

    # Parameters (query, path, header)
    params = []
    body_props = {}
    body_required = []
    for param in endpoint.parameters:
        if param.location in ("query", "path", "header"):
            params.append(_param_to_openapi(param))
        elif param.location == "body":
            body_props[param.name] = _param_to_openapi(param)
            if param.required:
                body_required.append(param.name)

    if params:
        operation["parameters"] = params

    # Request body
    if body_props or endpoint.request_schema:
        schema = endpoint.request_schema or {
            "type": "object",
            "properties": body_props,
        }
        if body_required and "required" not in schema:
            schema["required"] = body_required
        operation["requestBody"] = {
            "required": True,
            "content": {
                endpoint.request_content_type
                or "application/json": {"schema": schema},
            },
        }

    # Responses
    responses: dict = {"200": {"description": "Successful response"}}
    if endpoint.response_schema:
        responses["200"]["content"] = {
            endpoint.response_content_type
            or "application/json": {"schema": endpoint.response_schema},
        }
    operation["responses"] = responses

    # Security
    if endpoint.auth_required:
        operation["security"] = [{"bearerAuth": []}]

    if endpoint.stream is not None:
        # The response never ends, so the generated clients skip an operation
        # marked this way (issue #11). The example event is not copied here.
        operation["x-stream"] = {k: v for k, v in endpoint.stream.items() if k != "example"}

    return operation


def generate_openapi_spec(api: DiscoveredAPI) -> dict:
    """Generate a complete OpenAPI 3.1 spec from a DiscoveredAPI."""
    spec: dict = {
        "openapi": "3.1.0",
        "info": {
            "title": f"{api.site_url} API",
            "description": api.description or f"Auto-discovered API for {api.site_url}",
            "version": "1.0.0",
            "x-generated-by": "site2cli",
        },
        "servers": [{"url": api.base_url}],
        "paths": {},
    }

    # Group endpoints by path
    op_ids = make_unique_operation_ids(api.endpoints)
    for endpoint, op_id in zip(api.endpoints, op_ids):
        if endpoint.graphql is not None:
            # Every GraphQL operation is a POST to one path, and an OpenAPI path
            # has one POST. They are listed in an extension instead; the generated
            # clients read `paths` only, so they do not cover them (issue #8).
            spec.setdefault("x-graphql-operations", []).append(
                {
                    "operationId": op_id,
                    "path": endpoint.path_pattern,
                    "operationType": endpoint.graphql.get("operation_type"),
                    "operationName": endpoint.graphql.get("operation_name"),
                    "query": endpoint.graphql.get("query"),
                    "variables": {
                        p.name: _param_to_openapi(p)
                        for p in endpoint.parameters
                        if p.location == "body"
                    },
                    "dataSchema": endpoint.response_schema,
                }
            )
            continue
        if endpoint.html_form_submit is not None:
            # A form submission is not a plain POST to its path: it needs a fresh
            # read of the form's page and the --submit gate, which only `run`
            # has. Listed here, kept out of `paths` and so out of the clients.
            spec.setdefault("x-form-submit-actions", []).append(
                {"operationId": op_id, "path": endpoint.path_pattern}
            )
            continue
        path = endpoint.path_pattern
        if path not in spec["paths"]:
            spec["paths"][path] = {}
        method = endpoint.method.lower()
        spec["paths"][path][method] = _endpoint_to_openapi_path(endpoint, op_id)

    if api.websockets:
        # Seen, not runnable: no action is registered for a WebSocket (issue #11).
        spec["x-websockets"] = [
            {
                "url": ws.url,
                "runnable": False,
                "framesReceived": ws.frames_received,
                "framesSent": ws.frames_sent,
                "messageShapes": ws.message_shapes,
            }
            for ws in api.websockets
        ]

    if api.webmcp_tools:
        # Declared by a page, not an endpoint: the callback lives in that page's
        # document, so no action is registered for a WebMCP tool (issue #22).
        spec["x-webmcp-tools"] = [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": tool.annotations,
                "page": tool.page,
                "source": tool.source,
                "runnable": False,
            }
            for tool in api.webmcp_tools
        ]

    # Add security schemes if any endpoint requires auth
    if any(ep.auth_required for ep in api.endpoints):
        spec["components"] = {
            "securitySchemes": {
                "bearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                },
                "apiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                },
                "cookieAuth": {
                    "type": "apiKey",
                    "in": "cookie",
                    "name": "session",
                },
            }
        }

    return spec


def save_spec(spec: dict, output_path: Path) -> Path:
    """Save an OpenAPI spec to JSON or YAML based on file extension."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = output_path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        import yaml

        with open(output_path, "w") as f:
            yaml.safe_dump(spec, f, sort_keys=False)
    else:
        with open(output_path, "w") as f:
            json.dump(spec, f, indent=2)
    return output_path


def load_spec(spec_path: Path) -> dict:
    """Load an OpenAPI spec from a JSON or YAML file."""
    suffix = spec_path.suffix.lower()
    text = Path(spec_path).read_text()
    if suffix in (".yaml", ".yml"):
        import yaml

        return yaml.safe_load(text)
    return json.loads(text)
