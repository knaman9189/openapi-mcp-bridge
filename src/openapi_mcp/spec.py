"""Turn an OpenAPI 3.x document into a list of agent-friendly tool definitions."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

HTTP_METHODS = ("get", "post", "put", "patch", "delete")


@dataclass
class Param:
    name: str
    location: str  # path | query | header
    required: bool
    schema: dict[str, Any]
    description: str = ""


@dataclass
class Operation:
    tool_name: str
    method: str
    path: str
    description: str
    params: list[Param] = field(default_factory=list)
    body_schema: dict[str, Any] | None = None
    body_required: bool = False
    tags: list[str] = field(default_factory=list)

    @property
    def read_only(self) -> bool:
        return self.method == "get"

    @property
    def destructive(self) -> bool:
        return self.method == "delete"

    def input_schema(self) -> dict[str, Any]:
        props: dict[str, Any] = {}
        required: list[str] = []
        for p in self.params:
            s = dict(p.schema)
            if p.description:
                s["description"] = p.description
            props[p.name] = s
            if p.required:
                required.append(p.name)
        if self.body_schema is not None:
            props["body"] = {**self.body_schema, "description":
                             self.body_schema.get("description", "JSON request body")}
            if self.body_required:
                required.append("body")
        schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
        if required:
            schema["required"] = required
        return schema


def load_spec(source: str) -> dict[str, Any]:
    """Load a spec from a file path or http(s) URL (JSON or YAML)."""
    if source.startswith(("http://", "https://")):
        r = httpx.get(source, timeout=30, follow_redirects=True)
        r.raise_for_status()
        text = r.text
    else:
        text = Path(source).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return yaml.safe_load(text)


def _resolve(node: Any, root: dict, seen: frozenset[str] = frozenset()) -> Any:
    """Inline local $refs (#/components/...). Recursive refs are cut off safely."""
    if isinstance(node, dict):
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/"):
            ref = node["$ref"]
            if ref in seen:
                return {"type": "object", "description": f"(recursive {ref.split('/')[-1]})"}
            target: Any = root
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            return _resolve(copy.deepcopy(target), root, seen | {ref})
        return {k: _resolve(v, root, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, root, seen) for v in node]
    return node


def _snake(s: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s)
    return re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()


def _tool_name(op: dict, method: str, path: str) -> str:
    if op.get("operationId"):
        name = _snake(op["operationId"])
    else:
        parts = [p for p in path.split("/") if p and not p.startswith("{")]
        by = [p[1:-1] for p in path.split("/") if p.startswith("{")]
        name = _snake("_".join([method, *parts] + (["by", *by] if by else [])))
    return name[:64]


def parse_operations(spec: dict[str, Any], *, include_tags: set[str] | None = None,
                     exclude_tags: set[str] | None = None, read_only: bool = False,
                     methods: set[str] | None = None) -> list[Operation]:
    spec = _resolve(spec, spec)
    ops: list[Operation] = []
    names: set[str] = set()
    for path, item in (spec.get("paths") or {}).items():
        shared = item.get("parameters", [])
        for method in HTTP_METHODS:
            op = item.get(method)
            if not op:
                continue
            if read_only and method != "get":
                continue
            if methods and method not in methods:
                continue
            tags = op.get("tags", [])
            if include_tags and not include_tags & set(tags):
                continue
            if exclude_tags and exclude_tags & set(tags):
                continue

            params = []
            for p in [*shared, *op.get("parameters", [])]:
                if p.get("in") not in ("path", "query", "header"):
                    continue
                params.append(Param(p["name"], p["in"], p.get("required", p["in"] == "path"),
                                    p.get("schema", {"type": "string"}), p.get("description", "")))

            body_schema, body_required = None, False
            rb = op.get("requestBody")
            if rb:
                content = rb.get("content", {})
                media = content.get("application/json") or next(iter(content.values()), {})
                body_schema = media.get("schema", {"type": "object"})
                body_required = rb.get("required", False)

            name = _tool_name(op, method, path)
            base, i = name, 2
            while name in names:
                name, i = f"{base}_{i}", i + 1
            names.add(name)

            desc = " - ".join(x for x in [op.get("summary", ""), op.get("description", "")] if x)
            desc = (desc or f"{method.upper()} {path}")[:1000]
            ops.append(Operation(name, method, path, f"{desc}\n\n[{method.upper()} {path}]",
                                 params, body_schema, body_required, tags))
    return ops


def default_base_url(spec: dict[str, Any]) -> str | None:
    servers = spec.get("servers") or []
    return servers[0]["url"] if servers and "url" in servers[0] else None
