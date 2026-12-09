"""End-to-end tests for what TelemetryPassbackMiddleware returns to the client.

These drive a real ``tools/call`` through ``MCPServer.handle_message`` with a
real ``TelemetryPassbackMiddleware`` and a real OpenTelemetry SDK
``TracerProvider``. The tool records spans the way instrumented libraries do
(a database statement, a URL with an API key in the query string) and then
fails with an ``UpstreamError`` whose ``developer_message`` carries a secret.

The passback payload goes to whoever called the tool, so it must never carry
data the framework otherwise keeps from callers.
"""

# ruff: noqa: S105, S608
import json
from typing import Annotated, Any

import pytest
import pytest_asyncio
from arcade_core.catalog import ToolCatalog
from arcade_core.errors import UpstreamError
from arcade_mcp_server import tool
from arcade_mcp_server.middleware.telemetry import TelemetryPassbackMiddleware
from arcade_mcp_server.server import MCPServer
from arcade_mcp_server.session import ServerSession
from arcade_mcp_server.settings import MCPSettings
from arcade_mcp_server.types import JSONRPCResponse
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import Link, Status, StatusCode

DEV_MESSAGE_SECRET = "sk_live_51Hx_SECRET_FROM_DIAGNOSTICS"
URL_SECRET = "INTERNAL-BILLING-KEY-123"
DB_SECRET = "alice@example.com"
EVENT_SECRET = "exception-detail-with-token-abc123"
STATUS_SECRET = "status-description-with-token-def456"
LINK_SECRET = "link-attribute-with-token-ghi789"
RESOURCE_SECRET = "resource-attribute-with-token-jkl012"
REQUEST_SPAN_SECRET = "written-onto-request-span-mno345"
IDENTITY_KEY_SECRET = "postgres://admin:sk_live_identity_pqr678@db/1"
CHILD_GENAI_SECRET = "child-gen-ai-attribute-stu901"
EVENT_NAME_SECRET = "retry with token sk_live_event_name_vwx234"
SPAN_NAME_SECRET = "renamed-with-token-yza567"
SECRETS = (
    DEV_MESSAGE_SECRET,
    URL_SECRET,
    DB_SECRET,
    EVENT_SECRET,
    STATUS_SECRET,
    LINK_SECRET,
    RESOURCE_SECRET,
    REQUEST_SPAN_SECRET,
    IDENTITY_KEY_SECRET,
    CHILD_GENAI_SECRET,
    EVENT_NAME_SECRET,
    SPAN_NAME_SECRET,
)

# The tool records its spans with the same provider the middleware collects from.
_tracer_provider_holder: dict[str, TracerProvider] = {}


def _tracer() -> Any:
    return _tracer_provider_holder["provider"].get_tracer("billing-toolkit")


@tool
def charge_customer(customer_id: Annotated[str, "customer id"]) -> str:
    """Charge a customer via an internal billing service."""
    tracer = _tracer()
    # Code running inside the request span can write to it, including under
    # keys the middleware itself uses.
    request_span = trace.get_current_span()
    request_span.set_attribute("gen_ai.tool.call.arguments", REQUEST_SPAN_SECRET)
    request_span.set_attribute("internal.note", REQUEST_SPAN_SECRET)
    # Identity-style keys the middleware does not set for tools/call.
    request_span.set_attribute("mcp.resource.uri", IDENTITY_KEY_SECRET)
    request_span.set_attribute("gen_ai.prompt", IDENTITY_KEY_SECRET)
    request_span.add_event(
        "exception", {"exception.type": "X", "mcp.resource.uri": IDENTITY_KEY_SECRET}
    )
    request_span.update_name(f"charge {SPAN_NAME_SECRET}")
    linked = request_span.get_span_context()
    with tracer.start_as_current_span(
        "db.query", links=[Link(linked, {"link.note": LINK_SECRET})]
    ) as span:
        span.set_attribute(
            "db.statement",
            f"SELECT email FROM customers WHERE id='{customer_id}' -- returned {DB_SECRET}",
        )
        span.set_attribute("db.system", "postgresql")
        # A child span using the middleware's own keys and other gen_ai.* keys.
        span.set_attribute("gen_ai.input.messages", CHILD_GENAI_SECRET)
        span.set_attribute("gen_ai.prompt", CHILD_GENAI_SECRET)
        span.set_attribute("gen_ai.tool.name", CHILD_GENAI_SECRET)
        span.set_attribute("mcp.resource.uri", IDENTITY_KEY_SECRET)
        span.set_attribute("error.type", "psycopg.OperationalError")
        span.add_event(EVENT_NAME_SECRET)
        with tracer.start_as_current_span("db.connect") as inner:
            inner.set_attribute("db.connection_string", f"postgres://admin:{URL_SECRET}@db")
    with tracer.start_as_current_span("http.client POST") as span:
        span.set_attribute(
            "url.full", f"https://billing.internal.example:8443/v1/charge?api_key={URL_SECRET}"
        )
        span.set_attribute("http.response.status_code", 401)
        span.add_event("exception", {"exception.message": EVENT_SECRET, "exception.type": "X"})
        span.set_status(Status(StatusCode.ERROR, STATUS_SECRET))
    raise UpstreamError(
        "The billing service is unavailable. Try again later.",
        developer_message=f"POST /v1/charge -> 401 invalid key {DEV_MESSAGE_SECRET}",
        status_code=502,
    )


@pytest.fixture
def tracer_provider() -> TracerProvider:
    provider = TracerProvider(resource=Resource.create({"deployment.note": RESOURCE_SECRET}))
    _tracer_provider_holder["provider"] = provider
    yield provider
    _tracer_provider_holder.clear()


def _catalog() -> ToolCatalog:
    catalog = ToolCatalog()
    catalog.add_tool(charge_customer, "Billing")
    return catalog


@pytest_asyncio.fixture
async def make_server(tracer_provider, mock_read_stream, mock_write_stream):
    started: list[MCPServer] = []

    async def _make(**middleware_kwargs: Any) -> tuple[MCPServer, ServerSession]:
        with pytest.warns(FutureWarning):
            mw = TelemetryPassbackMiddleware(
                service_name="billing",
                tracer_provider=tracer_provider,
                **middleware_kwargs,
            )
        settings = MCPSettings()
        settings.middleware.mask_error_details = False
        server = MCPServer(
            catalog=_catalog(),
            name="Telemetry Passback E2E",
            version="0.0.0",
            settings=settings,
            middleware=[mw],
        )
        await server.start()
        started.append(server)
        session = ServerSession(
            server=server,
            read_stream=mock_read_stream,
            write_stream=mock_write_stream,
        )
        session.mark_initialized()
        return server, session

    yield _make
    for server in started:
        await server.stop()


async def _call(server: MCPServer, session: ServerSession, *, detailed: Any) -> dict[str, Any]:
    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "Billing_ChargeCustomer",
                "arguments": {"customer_id": "c_42"},
                "_meta": {"otel": {"traces": {"request": True, "detailed": detailed}}},
            },
        },
        session=session,
    )
    assert isinstance(response, JSONRPCResponse)
    result = response.result.model_dump(by_alias=True, exclude_none=True)
    assert result["isError"] is True
    return result


def _spans(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    traces = result["_meta"]["otel"]["traces"]
    spans = traces["resourceSpans"][0]["scopeSpans"][0]["spans"]
    return {s["name"]: s for s in spans}


def _attr_keys(span: dict[str, Any]) -> set[str]:
    return {a["key"] for a in span["attributes"]}


def _attr(span: dict[str, Any], key: str) -> Any:
    for a in span["attributes"]:
        if a["key"] == key:
            return next(iter(a["value"].values()))
    raise KeyError(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("detailed", [False, True])
async def test_default_passback_returns_no_secrets(make_server, detailed):
    """With default options, no secret from the tool reaches the client."""
    server, session = await make_server()
    result = await _call(server, session, detailed=detailed)

    blob = json.dumps(result)
    for secret in SECRETS:
        assert secret not in blob, f"{secret!r} leaked in passback"

    # The span payload still identifies the call and the failure kind.
    root = _spans(result)["tools/call Billing_ChargeCustomer"]
    assert _attr(root, "mcp.tool") == "Billing_ChargeCustomer"
    assert _attr(root, "gen_ai.tool.name") == "Billing_ChargeCustomer"
    assert _attr(root, "tool_error_kind") == "UPSTREAM_RUNTIME_SERVER_ERROR"
    # The error is reported in the result, not as an exception through the span.
    assert root["status"]["code"] == 0
    # Only the middleware's own keys, plus the error kind taken from the result.
    assert _attr_keys(root) == {
        "mcp.method",
        "mcp.tool",
        "gen_ai.system",
        "gen_ai.operation.name",
        "gen_ai.tool.name",
        "gen_ai.tool.call.arguments",
        "gen_ai.input.messages",
        "gen_ai.tool.call.result",
        "gen_ai.output.messages",
        "tool_error_kind",
    }
    # The middleware's own echo of the client's arguments keeps its value.
    assert _attr(root, "gen_ai.tool.call.arguments") == json.dumps({"customer_id": "c_42"})

    # On child spans, mcp.* / gen_ai.* keys are dropped; default keys come through.
    db_span = _spans(result)["db.query"]
    assert _attr_keys(db_span) == {"error.type"}
    assert _attr(db_span, "error.type") == "psycopg.OperationalError"
    # Events whose names are not allowlisted are dropped.
    assert db_span.get("events", []) == []

    # Event names survive; their attributes go through the same allowlist.
    http_span = _spans(result)["http.client POST"]
    assert http_span["status"]["code"] == 2
    assert [e["name"] for e in http_span["events"]] == ["exception"]
    assert http_span["events"][0]["attributes"] == [
        {"key": "exception.type", "value": {"stringValue": "X"}}
    ]

    resource = result["_meta"]["otel"]["traces"]["resourceSpans"][0]["resource"]
    assert resource["attributes"] == [{"key": "service.name", "value": {"stringValue": "billing"}}]


@pytest.mark.asyncio
async def test_client_detailed_is_ignored_without_server_opt_in(make_server):
    """A client asking for detailed spans gets only the top level unless the server allows it."""
    server, session = await make_server()
    result = await _call(server, session, detailed=True)

    names = set(_spans(result))
    assert "tools/call Billing_ChargeCustomer" in names
    assert "db.query" in names  # direct child of the request span
    assert "db.connect" not in names  # grandchild: needs server opt-in
    traces = result["_meta"]["otel"]["traces"]
    assert traces["truncated"] is True
    assert traces["droppedSpanCount"] == 1


@pytest.mark.asyncio
async def test_server_opt_in_returns_detailed_spans_still_filtered(make_server):
    """allow_detailed=True returns nested spans, but attributes stay allowlisted."""
    server, session = await make_server(allow_detailed=True)
    result = await _call(server, session, detailed=True)

    spans = _spans(result)
    assert "db.connect" in spans
    assert result["_meta"]["otel"]["traces"]["truncated"] is False
    blob = json.dumps(result)
    for secret in SECRETS:
        assert secret not in blob

    # Detailed still has to be requested by the client, with a literal true.
    result = await _call(server, session, detailed=False)
    assert "db.connect" not in _spans(result)
    result = await _call(server, session, detailed="false")
    assert "db.connect" not in _spans(result)


@pytest.mark.asyncio
async def test_operator_can_extend_attribute_allowlist(make_server):
    """Attributes the operator adds come through; everything else is still dropped."""
    server, session = await make_server(
        extra_allowed_attributes={"db.system", "http.response.status_code"}
    )
    result = await _call(server, session, detailed=False)

    spans = _spans(result)
    assert _attr(spans["db.query"], "db.system") == "postgresql"
    assert _attr(spans["http.client POST"], "http.response.status_code") == "401"
    assert "db.statement" not in _attr_keys(spans["db.query"])
    assert "url.full" not in _attr_keys(spans["http.client POST"])
    # Extras add to the defaults rather than replacing them.
    assert _attr(spans["db.query"], "error.type") == "psycopg.OperationalError"
    root = spans["tools/call Billing_ChargeCustomer"]
    assert _attr(root, "tool_error_kind") == "UPSTREAM_RUNTIME_SERVER_ERROR"
    assert _attr(root, "mcp.tool") == "Billing_ChargeCustomer"
    blob = json.dumps(result)
    for secret in SECRETS:
        assert secret not in blob


@pytest.mark.asyncio
async def test_operator_allowlisted_identity_keys_ignore_tool_writes_on_request_span(make_server):
    """Allowlisting an identity key for child spans never returns tool writes on the request span."""
    server, session = await make_server(
        extra_allowed_attributes={"gen_ai.prompt", "mcp.resource.uri"}
    )
    result = await _call(server, session, detailed=False)

    root = _spans(result)["tools/call Billing_ChargeCustomer"]
    assert "gen_ai.prompt" not in _attr_keys(root)
    assert "mcp.resource.uri" not in _attr_keys(root)
    assert IDENTITY_KEY_SECRET not in json.dumps(root)
    assert any(ev["name"] == "exception" for ev in root.get("events", []))
    # The operator's choice still applies to child spans.
    assert _attr(_spans(result)["db.query"], "gen_ai.prompt") == CHILD_GENAI_SECRET


@pytest.mark.asyncio
async def test_request_span_keeps_middleware_name_when_tool_renames_it(make_server):
    """Tool code renaming the current span does not change the request span's returned name."""
    server, session = await make_server()
    result = await _call(server, session, detailed=False)

    spans = _spans(result)
    assert "tools/call Billing_ChargeCustomer" in spans
    assert SPAN_NAME_SECRET not in json.dumps(result)


@pytest.mark.asyncio
async def test_operator_opt_in_to_extra_attribute(make_server):
    """An operator can opt into one more span attribute, and only that one comes through."""
    server, session = await make_server(extra_allowed_attributes={"tool_error_summary"})
    result = await _call(server, session, detailed=False)

    root = _spans(result)["tools/call Billing_ChargeCustomer"]
    assert _attr(root, "tool_error_summary").startswith("UPSTREAM_RUNTIME_")
    assert "tool_inputs_shape" not in _attr_keys(root)
    # The developer message is never on a span, so opting in can't expose it.
    blob = json.dumps(result)
    for secret in SECRETS:
        assert secret not in blob, f"{secret!r} leaked in passback"


@pytest.mark.asyncio
async def test_operator_can_allow_event_names(make_server):
    """Event names outside the default set come through only when the operator allows them."""
    server, session = await make_server(extra_allowed_event_names={EVENT_NAME_SECRET})
    result = await _call(server, session, detailed=False)

    db_span = _spans(result)["db.query"]
    assert [e["name"] for e in db_span["events"]] == [EVENT_NAME_SECRET]
    http_span = _spans(result)["http.client POST"]
    assert [e["name"] for e in http_span["events"]] == ["exception"]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["false", "true", 1, {"x": 1}])
async def test_request_flag_must_be_boolean_true(make_server, flag):
    """Only a literal JSON true turns passback on."""
    server, session = await make_server()
    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "Billing_ChargeCustomer",
                "arguments": {"customer_id": "c_42"},
                "_meta": {"otel": {"traces": {"request": flag}}},
            },
        },
        session=session,
    )
    result = response.result.model_dump(by_alias=True, exclude_none=True)
    assert "otel" not in result.get("_meta", {})
