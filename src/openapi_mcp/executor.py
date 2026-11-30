"""Execute a tool call as a real HTTP request, safely."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from .spec import Operation


@dataclass
class AuthConfig:
    """Credentials come from environment variables, never from the model."""

    bearer_env: str | None = None          # e.g. API_TOKEN -> Authorization: Bearer <token>
    header_name: str | None = None         # e.g. X-API-Key
    header_env: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)

    def headers(self) -> dict[str, str]:
        h = dict(self.extra_headers)
        if self.bearer_env and (tok := os.getenv(self.bearer_env)):
            h["Authorization"] = f"Bearer {tok}"
        if self.header_name and self.header_env and (val := os.getenv(self.header_env)):
            h[self.header_name] = val
        return h


class ToolInputError(ValueError):
    pass


@dataclass
class CallResult:
    ok: bool
    status: int
    text: str
    data: Any = None


class Executor:
    def __init__(self, base_url: str, auth: AuthConfig | None = None, timeout: float = 30.0,
                 max_response_chars: int = 20_000, client: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.auth = auth or AuthConfig()
        self.max_chars = max_response_chars
        self._client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)

    def build_request(self, op: Operation, args: dict[str, Any]) -> httpx.Request:
        args = dict(args or {})
        known = {p.name for p in op.params} | ({"body"} if op.body_schema is not None else set())
        if unknown := set(args) - known:
            raise ToolInputError(f"unknown argument(s): {', '.join(sorted(unknown))}")
        missing = [p.name for p in op.params if p.required and p.name not in args]
        if op.body_required and "body" not in args:
            missing.append("body")
        if missing:
            raise ToolInputError(f"missing required argument(s): {', '.join(missing)}")

        path = op.path
        query: dict[str, Any] = {}
        headers = self.auth.headers()
        for p in op.params:
            if p.name not in args:
                continue
            v = args[p.name]
            if p.location == "path":
                if str(v).strip() in ("", ".", ".."):
                    # "." and ".." survive quoting and get resolved by the URL parser,
                    # which would send the call to a different endpoint
                    raise ToolInputError(f"invalid value for path parameter '{p.name}'")
                # quote everything, including "/", so a value can't escape its path segment
                path = path.replace("{" + p.name + "}", quote(str(v), safe=""))
            elif p.location == "query":
                query[p.name] = json.dumps(v) if isinstance(v, (dict, list)) else v
            elif p.location == "header" and p.name.lower() != "authorization":
                headers[p.name] = str(v)
        return self._client.build_request(op.method.upper(), self.base_url + path, params=query,
                                          headers=headers, json=args.get("body"))

    async def call(self, op: Operation, args: dict[str, Any]) -> CallResult:
        try:
            req = self.build_request(op, args)
        except ToolInputError as e:
            return CallResult(False, 0, f"Invalid input: {e}")
        try:
            resp = await self._client.send(req)
        except httpx.HTTPError as e:
            return CallResult(False, 0, f"Request failed: {type(e).__name__}: {e}")
        text = resp.text
        data = None
        try:
            data = resp.json()
            text = json.dumps(data, indent=2, ensure_ascii=False)
        except ValueError:
            pass
        if len(text) > self.max_chars:
            text = text[: self.max_chars] + f"\n... [truncated {len(text) - self.max_chars} chars]"
        prefix = f"HTTP {resp.status_code}\n"
        return CallResult(resp.is_success, resp.status_code, prefix + text, data)
