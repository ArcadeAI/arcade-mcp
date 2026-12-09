"""A tool called from inside another tool records its error on its own span.

``context.tools.call_raw`` runs the nested tool while the caller's span is
current. If the nested tool fails and the caller succeeds, the caller's span
must not carry the nested tool's error metadata.
"""

from typing import Annotated, Any

import pytest
import pytest_asyncio
from arcade_core.catalog import ToolCatalog
from arcade_core.errors import UpstreamError
from arcade_mcp_server import Context, tool
from arcade_mcp_server import server as server_module
from arcade_mcp_server.server import MCPServer
from arcade_mcp_server.session import ServerSession
from arcade_mcp_server.settings import MCPSettings
from arcade_mcp_server.types import JSONRPCResponse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


@tool
def lookup_contact(email: Annotated[str, "Contact email"]) -> str:
    """Look up a contact."""
    raise UpstreamError(f"No contact with email {email}", status_code=404)


@tool
async def find_or_default(context: Context, email: Annotated[str, "Contact email"]) -> str:
    """Look up a contact, falling back to a default when it fails."""
    nested = await context.tools.call_raw("Crm_LookupContact", {"email": email})
    return "default" if nested.isError else "found"


@tool
async def find_strict(context: Context, email: Annotated[str, "Contact email"]) -> str:
    """Look up a contact through another tool, then fail on its own."""
    await context.tools.call_raw("Crm_LookupContact", {"email": email})
    raise UpstreamError("The CRM is unavailable", status_code=503)


@pytest.fixture
def provider(monkeypatch) -> TracerProvider:
    provider = TracerProvider()
    monkeypatch.setattr(server_module.trace, "get_tracer", provider.get_tracer)
    return provider


@pytest.fixture
def exporter(provider) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest_asyncio.fixture
async def server_and_session(mock_read_stream, mock_write_stream):
    catalog = ToolCatalog()
    for func in (lookup_contact, find_or_default, find_strict):
        catalog.add_tool(func, "Crm")
    server = MCPServer(catalog=catalog, name="Nested", version="0.0.0", settings=MCPSettings())
    await server.start()
    session = ServerSession(
        server=server, read_stream=mock_read_stream, write_stream=mock_write_stream
    )
    session.mark_initialized()
    try:
        yield server, session
    finally:
        await server.stop()


async def _call_under_request_span(
    provider: TracerProvider, server: MCPServer, session: ServerSession, name: str
) -> dict[str, Any]:
    """Call a tool with a ``tools/call`` span current, as instrumented servers do."""
    with provider.get_tracer("test").start_as_current_span("tools/call"):
        response = await server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {"email": "jane@example.com"}},
            },
            session=session,
        )
    assert isinstance(response, JSONRPCResponse)
    return response.result.model_dump(by_alias=True, exclude_none=True)


@pytest.mark.asyncio
async def test_nested_tool_error_stays_off_caller_span(provider, exporter, server_and_session):
    server, session = server_and_session
    result = await _call_under_request_span(provider, server, session, "Crm_FindOrDefault")
    assert result["isError"] is False

    spans = {s.name: s for s in exporter.get_finished_spans()}
    request = spans["tools/call"]
    assert not any(key.startswith("tool_error_") for key in request.attributes)
    assert "execution_id" not in request.attributes

    nested = spans["RunTool"]
    assert nested.parent.span_id == request.context.span_id
    assert nested.attributes["tool_name"] == "Crm_LookupContact"
    assert nested.attributes["tool_error_kind"] == "UPSTREAM_RUNTIME_NOT_FOUND"
    assert nested.attributes["execution_id"]
    for span in exporter.get_finished_spans():
        assert "jane@example.com" not in str(dict(span.attributes))


@pytest.mark.asyncio
async def test_caller_and_nested_errors_land_on_their_own_spans(
    provider, exporter, server_and_session
):
    server, session = server_and_session
    result = await _call_under_request_span(provider, server, session, "Crm_FindStrict")
    assert result["isError"] is True

    spans = {s.name: s for s in exporter.get_finished_spans()}
    request, nested = spans["tools/call"], spans["RunTool"]
    assert request.attributes["tool_error_kind"] == "UPSTREAM_RUNTIME_SERVER_ERROR"
    assert nested.attributes["tool_error_kind"] == "UPSTREAM_RUNTIME_NOT_FOUND"
    assert request.attributes["execution_id"] != nested.attributes["execution_id"]
