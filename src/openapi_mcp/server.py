"""MCP server that exposes every OpenAPI operation as a tool.

    openapi-mcp --spec https://api.example.com/openapi.json --bearer-env EXAMPLE_TOKEN --read-only
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .executor import AuthConfig, Executor
from .spec import Operation, default_base_url, load_spec, parse_operations


def build_server(operations: list[Operation], executor: Executor, name: str = "openapi-mcp") -> Server:
    by_name = {op.tool_name: op for op in operations}

    tools = [
        types.Tool(
            name=op.tool_name,
            description=op.description,
            inputSchema=op.input_schema(),
            annotations=types.ToolAnnotations(
                readOnlyHint=op.read_only,
                destructiveHint=op.destructive,
                idempotentHint=op.method in ("get", "put", "delete"),
                openWorldHint=True,
            ),
        )
        for op in operations
    ]

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        op = by_name.get(params.name)
        if op is None:
            return types.CallToolResult(content=[types.TextContent(text=f"Unknown tool: {params.name}")],
                                        isError=True)
        result = await executor.call(op, params.arguments or {})
        return types.CallToolResult(
            content=[types.TextContent(text=result.text)],
            structuredContent=result.data if isinstance(result.data, dict) else None,
            isError=not result.ok,
        )

    return Server(name, version="0.1.0",
                  instructions=f"Tools generated from an OpenAPI spec ({len(tools)} operations).",
                  on_list_tools=list_tools, on_call_tool=call_tool)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="openapi-mcp", description="Serve any OpenAPI spec as MCP tools")
    ap.add_argument("--spec", required=True, help="Path or URL of the OpenAPI 3.x spec (JSON/YAML)")
    ap.add_argument("--base-url", help="API base URL (default: first entry in spec 'servers')")
    ap.add_argument("--bearer-env", help="Env var holding a bearer token")
    ap.add_argument("--api-key-header", help="Header name for an API key, e.g. X-API-Key")
    ap.add_argument("--api-key-env", help="Env var holding the API key")
    ap.add_argument("--read-only", action="store_true", help="Expose GET operations only")
    ap.add_argument("--include-tags", help="Comma-separated tags to include")
    ap.add_argument("--exclude-tags", help="Comma-separated tags to exclude")
    ap.add_argument("--list", action="store_true", help="Print the generated tools and exit")
    args = ap.parse_args(argv)

    spec = load_spec(args.spec)
    ops = parse_operations(
        spec, read_only=args.read_only,
        include_tags=set(args.include_tags.split(",")) if args.include_tags else None,
        exclude_tags=set(args.exclude_tags.split(",")) if args.exclude_tags else None)

    if args.list:
        for op in ops:
            flag = "read" if op.read_only else ("DESTRUCTIVE" if op.destructive else "write")
            print(f"{op.tool_name:40s} {op.method.upper():6s} {op.path:40s} [{flag}]")
        print(f"\n{len(ops)} tools")
        return

    base = args.base_url or default_base_url(spec)
    if not base:
        sys.exit("No base URL: pass --base-url or add 'servers' to the spec")
    executor = Executor(base, AuthConfig(args.bearer_env, args.api_key_header, args.api_key_env))
    server = build_server(ops, executor, name=spec.get("info", {}).get("title", "openapi-mcp"))

    async def run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(run)


if __name__ == "__main__":
    main()
