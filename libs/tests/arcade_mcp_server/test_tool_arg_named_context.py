"""A tool argument named ``context`` reaches the tool on every tools/call path."""

import asyncio
from typing import Annotated

import pytest
import pytest_asyncio
from arcade_core.catalog import ToolCatalog
from arcade_mcp_server import tool
from arcade_mcp_server.server import MCPServer
from arcade_mcp_server.session import ServerSession
from arcade_mcp_server.types import JSONRPCError, JSONRPCResponse, ToolExecution


@tool(execution=ToolExecution(taskSupport="optional"))
def answer(
    question: Annotated[str, "The question"],
    context: Annotated[str, "Background text for the question"] = "",
) -> Annotated[str, "The question and its background"]:
    """Answer a question from background text."""
    return f"{question}|{context}"


@tool
def echo(text: Annotated[str, "Text to echo"]) -> Annotated[str, "The same text"]:
    """Echo the text."""
    return text


@pytest_asyncio.fixture
async def server(mcp_settings):
    catalog = ToolCatalog()
    catalog.add_tool(answer, "Qa")
    catalog.add_tool(echo, "Qa")
    server = MCPServer(catalog=catalog, name="Test", version="1.0.0", settings=mcp_settings)
    await server.start()
    yield server
    await server.stop()


@pytest_asyncio.fixture
async def session(server):
    session = ServerSession(server=server, read_stream=None, write_stream=None)
    session.mark_initialized()
    return session


def _call(params: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}


@pytest.mark.asyncio
async def test_tool_argument_named_context_is_passed_to_the_tool(server, session):
    response = await server.handle_message(
        _call({"name": "Qa.Answer", "arguments": {"question": "q", "context": "c"}}), session
    )

    assert isinstance(response, JSONRPCResponse), response
    assert response.result.isError is False
    assert response.result.content[0].text == "q|c"


@pytest.mark.asyncio
async def test_task_call_passes_tool_argument_named_context(server, session):
    session.negotiated_version = "2025-11-25"
    session._negotiated_capabilities = {"tasks": {"requests": {"tools": {"call": {}}}}}
    response = await server.handle_message(
        _call({
            "name": "Qa.Answer",
            "arguments": {"question": "q", "context": "c"},
            "task": {"ttl": 60000},
        }),
        session,
    )

    stored = await asyncio.wait_for(
        server._task_manager.get_result(
            response.result.task.taskId, context_key=f"session:{session.session_id}"
        ),
        timeout=5.0,
    )
    assert stored.isError is False
    assert stored.content[0].text == "q|c"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["zzz", "context", "func", "definition", "input_model", "output_model"]
)
async def test_undeclared_argument_is_an_input_error_not_an_internal_error(server, session, name):
    response = await server.handle_message(
        _call({"name": "Qa.Echo", "arguments": {"text": "a", name: "x"}}), session
    )

    # The same answer as for any other undeclared argument: invalid params (-32602),
    # not an internal error (-32603).
    assert isinstance(response, JSONRPCError), response
    assert response.error["code"] == -32602


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["zzz", "context", "func", "definition", "input_model", "output_model"]
)
async def test_undeclared_argument_is_a_tool_input_error_on_current_protocol(server, session, name):
    # Sessions that negotiate tool_input_errors get an isError result, not a JSON-RPC error.
    session.negotiated_version = "2025-11-25"
    response = await server.handle_message(
        _call({"name": "Qa.Echo", "arguments": {"text": "a", name: "x"}}), session
    )

    assert isinstance(response, JSONRPCResponse), response
    assert response.result.isError is True
