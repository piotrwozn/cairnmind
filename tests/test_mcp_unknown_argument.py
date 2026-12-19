"""An MCP tool call with an argument the tool does not declare is refused and names it (#169)."""
from __future__ import annotations

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from cairnmind.config import Settings
from cairnmind.mcp.mcp_server import create_server


class FakeService:
    def __init__(self):
        self.calls = []

    async def post(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        return {"ok": True}

    async def get(self, endpoint, params=None):
        self.calls.append((endpoint, params))
        return {"checks": []}


def server_of(tmp_path):
    bridge = FakeService()
    return create_server(Settings(data_dir=tmp_path), bridge), bridge


@pytest.mark.asyncio
async def test_remember_with_state_beside_the_record_is_refused_and_nothing_is_saved(tmp_path):
    server, bridge = server_of(tmp_path)
    record = {"kind": "task", "content": "Do it"}
    with pytest.raises(ToolError) as refused:
        await server.call_tool("remember", {"project": "demo", "record": record, "sources": [], "state": "in_progress"})
    assert "'state'" in str(refused.value) and "record" in str(refused.value) and bridge.calls == []
    await server.call_tool("remember", {"project": "demo", "record": record, "sources": []})
    assert [endpoint for endpoint, _ in bridge.calls] == ["/remember"]


@pytest.mark.asyncio
async def test_every_tool_refuses_an_argument_it_does_not_declare(tmp_path):
    server, bridge = server_of(tmp_path)
    tools = await server.list_tools()
    assert len(tools) >= 8
    for tool in tools:
        with pytest.raises(ToolError, match="no argument named 'surprise'"):
            await server.call_tool(tool.name, {"surprise": 1})
    assert bridge.calls == []


@pytest.mark.asyncio
async def test_a_parameter_a_tool_declares_later_is_accepted_with_no_other_edit(tmp_path):
    # The refusal reads each tool's own schema, never a fixed list: a new parameter (such as full_packet) just works.
    server, _ = server_of(tmp_path)

    def probe(project: str, full_packet: bool = False) -> dict:
        return {"project": project, "full_packet": full_packet}

    server.add_tool(probe)
    result = await server.call_tool("probe", {"project": "demo", "full_packet": True})
    assert '"full_packet": true' in str(result)
    with pytest.raises(ToolError, match="no argument named 'surprise'.*full_packet, project"):
        await server.call_tool("probe", {"project": "demo", "surprise": 1})


@pytest.mark.asyncio
async def test_the_refusal_reaches_a_client_over_the_protocol_as_an_error_result(tmp_path):
    from mcp.shared.memory import create_connected_server_and_client_session
    server, bridge = server_of(tmp_path)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        result = await client.call_tool("resume_context", {"project": "demo"})
        assert result.isError and "no argument named 'project'" in result.content[0].text
        assert not (await client.call_tool("resume_context", {})).isError
    assert [endpoint for endpoint, _ in bridge.calls] == ["/sessions/context"]


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [None, {"project": "demo", "worktree": None}])
async def test_every_mcp_tool_declares_complete_schema_descriptions_and_required_array(tmp_path, external):
    from mcp.shared.memory import create_connected_server_and_client_session

    server = create_server(Settings(data_dir=tmp_path), FakeService(), external=external)
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        listed = await client.list_tools()
    assert len(listed.tools) >= 8
    for tool in listed.tools:
        assert isinstance(tool.description, str) and tool.description.strip(), tool.name
        schema = tool.inputSchema
        assert isinstance(schema, dict), tool.name
        props = schema.get("properties")
        assert isinstance(props, dict) and props, tool.name
        assert isinstance(schema.get("required"), list), f"{tool.name} missing required array"
        for prop_name, prop_def in props.items():
            desc = prop_def.get("description") if isinstance(prop_def, dict) else None
            assert isinstance(desc, str) and desc.strip(), f"{tool.name}.{prop_name} missing description"


def test_run_does_not_eagerly_start_service_before_tool_call(tmp_path, monkeypatch):
    from cairnmind.mcp import mcp_server

    data_dir = tmp_path / "mem"
    settings = Settings(data_dir=data_dir)
    events: list[tuple[object, object]] = []

    class DummyServer:
        def run(self, transport: str = "stdio"):
            events.append(("serve", transport))

    monkeypatch.setattr(
        mcp_server,
        "start_service",
        lambda _s: pytest.fail("mcp_server.run must not spawn service before a tool call"),
    )
    monkeypatch.setattr(
        mcp_server,
        "create_server",
        lambda s, service=None, *, external=None: DummyServer(),
    )

    mcp_server.run(settings, external={"project": "demo", "worktree": None})
    mcp_server.run(settings)
    assert events == [("serve", "stdio"), ("serve", "stdio")]


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [None, {"project": "demo", "worktree": None}])
async def test_save_plan_plan_description_matches_plan_manager_fields(tmp_path, external):
    server = create_server(Settings(data_dir=tmp_path), FakeService(), external=external)
    tools = {tool.name: tool for tool in await server.list_tools()}
    plan_desc = tools["save_plan"].inputSchema["properties"]["plan"]["description"]
    assert plan_desc == (
        "Plan header object (title, optional goal, constraints list of nonempty strings, "
        "and optional existing id)."
    )
    assert "summary" not in plan_desc and "metadata" not in plan_desc
