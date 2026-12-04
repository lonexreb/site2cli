"""Generate Python API clients from OpenAPI specs."""

from __future__ import annotations

import re
from pathlib import Path


def _sanitize_name(name: str) -> str:
    """Convert a string to a valid Python identifier."""
    name = re.sub(r"[^a-zA-Z0-9_]", "_", name)
    name = re.sub(r"_+", "_", name).strip("_")
    if name and name[0].isdigit():
        name = f"_{name}"
    return name.lower()


def _operation_id_to_method(op_id: str) -> str:
    """Convert an operationId to a Python method name."""
    return _sanitize_name(op_id)


def _schema_to_type_hint(schema: dict) -> str:
    """Convert JSON Schema to Python type hint."""
    type_map = {
        "string": "str",
        "integer": "int",
        "number": "float",
        "boolean": "bool",
        "array": "list",
        "object": "dict",
        "null": "None",
    }
    t = schema.get("type", "any")
    if t == "array":
        items = schema.get("items", {})
        item_type = _schema_to_type_hint(items)
        return f"list[{item_type}]"
    return type_map.get(t, "Any")


def generate_client_code(spec: dict, class_name: str | None = None) -> str:
    """Generate a Python client class from an OpenAPI spec.

    Returns the Python source code as a string.
    """
    info = spec.get("info", {})
    title = info.get("title", "API")
    if not class_name:
        class_name = _sanitize_name(title.replace("API", "").strip()).title().replace("_", "")
        if class_name and class_name[0].isdigit():
            # Identifiers can't start with a digit (e.g. "127.0.0.1" or "9gag.com" hosts)
            class_name = f"Site{class_name}"
        class_name = f"{class_name}Client" if class_name else "APIClient"

    servers = spec.get("servers", [])
    base_url = servers[0]["url"] if servers else "http://localhost"

    methods = []
    for path, path_item in spec.get("paths", {}).items():
        for http_method, operation in path_item.items():
            if http_method in ("parameters", "summary", "description"):
                continue
            if "x-stream" in operation:
                # An event stream never ends: response.json() would wait forever
                # (issue #11). `site2cli run` reads it with bounds instead.
                continue
            op_id = operation.get("operationId", f"{http_method}_{path}")
            method_name = _operation_id_to_method(op_id)
            summary = operation.get("summary", "")

            # Build parameters
            params = []
            path_params = []
            query_params = []
            for param in operation.get("parameters", []):
                p_name = _sanitize_name(param["name"])
                p_type = _schema_to_type_hint(param.get("schema", {"type": "string"}))
                required = param.get("required", False)
                if required:
                    params.append(f"{p_name}: {p_type}")
                else:
                    params.append(f"{p_name}: {p_type} | None = None")
                if param["in"] == "path":
                    path_params.append((param["name"], p_name))
                elif param["in"] == "query":
                    query_params.append((param["name"], p_name))

            # Body parameters
            body_param = None
            req_body = operation.get("requestBody", {})
            if req_body:
                content = req_body.get("content", {})
                for ct, ct_info in content.items():
                    schema = ct_info.get("schema", {})
                    if schema.get("type") == "object" and "properties" in schema:
                        for prop_name, prop_schema in schema["properties"].items():
                            p_name = _sanitize_name(prop_name)
                            p_type = _schema_to_type_hint(prop_schema)
                            required_props = schema.get("required", [])
                            if prop_name in required_props:
                                params.append(f"{p_name}: {p_type}")
                            else:
                                params.append(f"{p_name}: {p_type} | None = None")
                        body_param = "body_props"
                    else:
                        params.append("body: dict | None = None")
                        body_param = "body"
                    break

            # Sort params: required first, then optional (Python syntax rule)
            required_params = [p for p in params if "= None" not in p and "= " not in p]
            optional_params = [
                p for p in params
                if "= None" in p or ("= " in p and p not in required_params)
            ]
            params = required_params + optional_params

            # Build method body
            param_str = ", ".join(["self"] + params)

            # Build URL
            # The f-string must reference the Python argument, not the wire name.
            py_path = path
            for wire, p_name in path_params:
                py_path = py_path.replace(f"{{{wire}}}", f"{{{p_name}}}")
            url_expr = f'f"{py_path}"' if path_params else f'"{path}"'

            # Build query params dict
            query_dict_lines = ""
            if query_params:
                # Arguments are Python identifiers; the server gets the original names.
                items = ", ".join(f"{wire!r}: {p}" for wire, p in query_params)
                query_dict_lines = f"""
        params = {{{items}}}
        params = {{k: v for k, v in params.items() if v is not None}}"""

            # Build body dict
            body_lines = ""
            if body_param == "body_props":
                schema = list(content.values())[0].get("schema", {})
                items = ", ".join(
                    f"{p!r}: {_sanitize_name(p)}" for p in schema.get("properties", {})
                )
                body_lines = f"""
        json_body = {{{items}}}
        json_body = {{k: v for k, v in json_body.items() if v is not None}}"""

            # Build request call
            request_args = [f'"{http_method.upper()}"', f"self._base_url + {url_expr}"]
            if query_params:
                request_args.append("params=params")
            if body_param == "body_props":
                request_args.append("json=json_body")
            elif body_param == "body":
                request_args.append("json=body")

            method_code = f'''    def {method_name}({param_str}) -> dict:
        """{summary}"""
        {query_dict_lines.strip()}
        {body_lines.strip()}
        response = self._client.request({", ".join(request_args)})
        response.raise_for_status()
        return response.json() if response.content else None
'''.rstrip()

            methods.append(method_code)

    methods_str = "\n\n".join(methods)

    code = f'''"""Auto-generated API client for {title}."""

from __future__ import annotations

import httpx

WIRE_NAMES = True  # arguments are sent under their original (unsanitised) names


class {class_name}:
    """{title} client.

    Auto-generated by site2cli from OpenAPI spec.
    """

    def __init__(
        self,
        base_url: str = "{base_url}",
        headers: dict[str, str] | None = None,
        cookies: httpx.Cookies | dict[str, str] | None = None,
        timeout: float = 30.0,
        proxy: str | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = httpx.Client(
            headers=headers or {{}},
            cookies=cookies,
            timeout=timeout,
            proxy=proxy,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "{class_name}":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

{methods_str}
'''
    return code


def save_client(code: str, output_path: Path) -> Path:
    """Save generated client code to a file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        f.write(code)
    return output_path
