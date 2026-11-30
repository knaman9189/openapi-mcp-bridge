import json
from pathlib import Path

import httpx
import pytest
from mcp import Client

from openapi_mcp.executor import AuthConfig, Executor
from openapi_mcp.server import build_server, main
from openapi_mcp.spec import load_spec, parse_operations

SPEC = load_spec(str(Path(__file__).resolve().parents[1] / "examples/taskboard.yaml"))


def fake_api(seen: list[httpx.Request]) -> httpx.AsyncClient:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.method == "GET" and req.url.path == "/v1/projects":
            return httpx.Response(200, json={"items": [{"id": "p1", "name": "Launch"}]})
        if req.method == "POST" and req.url.path.endswith("/tasks"):
            return httpx.Response(201, json={"id": "t9", **json.loads(req.content)})
        if req.method == "DELETE":
            return httpx.Response(403, json={"error": "forbidden"})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_tools_generated_with_names_and_schemas():
    ops = {o.tool_name: o for o in parse_operations(SPEC)}
    assert set(ops) == {"list_projects", "create_project", "get_project", "delete_project",
                        "get_projects_tasks_by_project_id", "create_task"}
    schema = ops["create_task"].input_schema()
    assert schema["required"] == ["projectId", "body"]
    assert schema["properties"]["body"]["required"] == ["title"]  # $ref resolved
    # recursive $ref (subtasks -> NewTask) is cut off instead of looping forever
    sub = schema["properties"]["body"]["properties"]["subtasks"]["items"]
    assert "recursive" in sub["description"]


def test_read_only_and_tag_filters():
    assert all(o.method == "get" for o in parse_operations(SPEC, read_only=True))
    names = {o.tool_name for o in parse_operations(SPEC, exclude_tags={"admin"})}
    assert "delete_project" not in names
    assert {o.tool_name for o in parse_operations(SPEC, include_tags={"tasks"})} == {
        "get_projects_tasks_by_project_id", "create_task"}


async def test_executor_builds_safe_requests(monkeypatch):
    monkeypatch.setenv("TB_TOKEN", "secret")
    seen: list[httpx.Request] = []
    ex = Executor("https://api.taskboard.example/v1", AuthConfig(bearer_env="TB_TOKEN"), client=fake_api(seen))
    ops = {o.tool_name: o for o in parse_operations(SPEC)}

    r = await ex.call(ops["create_task"], {"projectId": "../admin", "body": {"title": "Ship"}})
    assert r.ok and r.data["title"] == "Ship"
    req = seen[-1]
    assert req.url.raw_path.decode().startswith("/v1/projects/..%2Fadmin/tasks")  # no path escape
    assert req.headers["authorization"] == "Bearer secret"  # creds from env, not from the model

    r = await ex.call(ops["list_projects"], {"limit": 5, "status": "active"})
    assert r.ok and seen[-1].url.params["limit"] == "5"


async def test_executor_validates_inputs():
    ex = Executor("https://x", client=fake_api([]))
    ops = {o.tool_name: o for o in parse_operations(SPEC)}
    assert "missing required" in (await ex.call(ops["create_task"], {"projectId": "p1"})).text
    assert "unknown argument" in (await ex.call(ops["get_project"], {"projectId": "p", "x": 1})).text


async def test_dot_segments_cannot_escape_the_path():
    seen: list[httpx.Request] = []
    ex = Executor("https://x", client=fake_api(seen))
    ops = {o.tool_name: o for o in parse_operations(SPEC)}
    for bad in ("..", ".", " "):
        assert "invalid value" in (await ex.call(ops["get_project"], {"projectId": bad})).text
    assert seen == []


async def test_mcp_server_end_to_end():
    seen: list[httpx.Request] = []
    ops = parse_operations(SPEC)
    server = build_server(ops, Executor("https://api.taskboard.example/v1", client=fake_api(seen)))
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert len(tools) == 6
        assert tools["list_projects"].annotations.read_only_hint is True
        assert tools["delete_project"].annotations.destructive_hint is True

        res = await client.call_tool("list_projects", {"limit": 1})
        assert not res.is_error and "Launch" in res.content[0].text

        res = await client.call_tool("delete_project", {"projectId": "p1"})
        assert res.is_error and "403" in res.content[0].text


def test_cli_list(capsys):
    main(["--spec", str(Path(__file__).resolve().parents[1] / "examples/taskboard.yaml"), "--list", "--read-only"])
    out = capsys.readouterr().out
    assert "list_projects" in out and "delete_project" not in out and "3 tools" in out
