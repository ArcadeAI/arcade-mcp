"""Stateful session lifecycle: creation, cap, idle expiry, and removal.

Drives real requests through ``HTTPSessionManager`` so the session map is
observed exactly as a running server would leave it.
"""

import json
from typing import Any

import anyio
import pytest
from arcade_mcp_server.resource_server.base import ResourceOwner
from arcade_mcp_server.server import MCPServer
from arcade_mcp_server.transports.http_session_manager import HTTPSessionManager
from starlette.types import Message, Receive, Scope

PROTOCOL_VERSION = "2025-06-18"

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": "test-client", "version": "1.0.0"},
    },
}
PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}


class Response:
    def __init__(self, messages: list[Message]) -> None:
        start = next(m for m in messages if m["type"] == "http.response.start")
        self.status: int = start["status"]
        self.headers = {
            name.decode("latin-1").lower(): value.decode("latin-1")
            for name, value in start.get("headers", [])
        }
        self.body = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )

    def json(self) -> Any:
        return json.loads(self.body)


async def send_request(
    manager: HTTPSessionManager,
    method: str = "POST",
    payload: dict[str, Any] | None = None,
    session_id: str | None = None,
    owner: ResourceOwner | None = None,
) -> Response:
    headers = [
        (b"content-type", b"application/json"),
        (b"accept", b"application/json, text/event-stream"),
    ]
    if session_id is not None:
        headers.append((b"mcp-session-id", session_id.encode("ascii")))
        headers.append((b"mcp-protocol-version", PROTOCOL_VERSION.encode("ascii")))
    scope: Scope = {
        "type": "http",
        "method": method,
        "path": "/mcp/",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
    }
    if owner is not None:
        # ResourceServerMiddleware puts the authenticated user here.
        scope["resource_owner"] = owner
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await anyio.sleep_forever()
        raise AssertionError("unreachable")

    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    receive_fn: Receive = receive
    with anyio.fail_after(5):
        await manager.handle_request(scope, receive_fn, send)
    return Response(messages)


async def initialize(manager: HTTPSessionManager, owner: ResourceOwner | None = None) -> str:
    response = await send_request(manager, payload=INITIALIZE, owner=owner)
    assert response.status == 200, response.body
    return response.headers["mcp-session-id"]


async def wait_until_removed(manager: HTTPSessionManager, session_id: str) -> None:
    with anyio.fail_after(5):
        while session_id in manager._server_instances:
            await anyio.sleep(0.01)


class TestSessionCreation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
    async def test_request_without_session_id_that_is_not_initialize_creates_no_session(
        self, mcp_server: MCPServer, method: str
    ) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True)
        async with manager.run():
            for _ in range(3):
                response = await send_request(
                    manager, method=method, payload=PING if method == "POST" else None
                )
                assert response.status == 400
                assert "mcp-session-id" not in response.headers
                assert "Missing session ID" in response.json()["error"]["message"]
            assert manager._server_instances == {}

    @pytest.mark.asyncio
    async def test_initialize_creates_a_session_that_serves_later_requests(
        self, mcp_server: MCPServer
    ) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True)
        async with manager.run():
            session_id = await initialize(manager)
            assert list(manager._server_instances) == [session_id]

            response = await send_request(manager, payload=PING, session_id=session_id)
            assert response.status == 200
            assert response.json()["result"] == {}

    @pytest.mark.asyncio
    async def test_unknown_session_id_returns_404(self, mcp_server: MCPServer) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True)
        async with manager.run():
            response = await send_request(manager, payload=PING, session_id="doesnotexist")
            assert response.status == 404
            assert manager._server_instances == {}


class TestMaxSessions:
    @pytest.mark.asyncio
    async def test_initialize_beyond_the_cap_is_rejected_with_503(
        self, mcp_server: MCPServer
    ) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True, max_sessions=2)
        async with manager.run():
            first = await initialize(manager)
            second = await initialize(manager)

            response = await send_request(manager, payload=INITIALIZE)
            assert response.status == 503
            assert "mcp-session-id" not in response.headers
            assert set(manager._server_instances) == {first, second}

    @pytest.mark.asyncio
    async def test_cap_frees_up_after_a_session_is_deleted(self, mcp_server: MCPServer) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True, max_sessions=1)
        async with manager.run():
            first = await initialize(manager)
            response = await send_request(manager, method="DELETE", session_id=first)
            assert response.status == 200
            await wait_until_removed(manager, first)

            second = await initialize(manager)
            assert list(manager._server_instances) == [second]


class TestSessionRemoval:
    @pytest.mark.asyncio
    async def test_deleted_session_is_removed_and_then_returns_404(
        self, mcp_server: MCPServer
    ) -> None:
        manager = HTTPSessionManager(mcp_server, json_response=True)
        async with manager.run():
            session_id = await initialize(manager)
            response = await send_request(manager, method="DELETE", session_id=session_id)
            assert response.status == 200

            await wait_until_removed(manager, session_id)
            assert manager._last_activity == {}
            assert manager._active_requests == {}

            response = await send_request(manager, payload=PING, session_id=session_id)
            assert response.status == 404


class TestIdleExpiry:
    @pytest.mark.asyncio
    async def test_idle_session_is_closed_after_the_timeout(
        self, mcp_server: MCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(
            "arcade_mcp_server.transports.http_session_manager._now",
            lambda: now[0],
        )
        manager = HTTPSessionManager(mcp_server, json_response=True, session_timeout_seconds=60)
        async with manager.run():
            idle = await initialize(manager)
            now[0] += 30
            active = await initialize(manager)
            transport = manager._server_instances[idle]

            now[0] += 31  # idle: 61s since last request, active: 31s
            await manager._close_idle_sessions()

            assert transport.is_terminated
            assert list(manager._server_instances) == [active]
            assert idle not in manager._last_activity

            response = await send_request(manager, payload=PING, session_id=idle)
            assert response.status == 404

    @pytest.mark.asyncio
    async def test_any_request_refreshes_the_idle_timer(
        self, mcp_server: MCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(
            "arcade_mcp_server.transports.http_session_manager._now",
            lambda: now[0],
        )
        manager = HTTPSessionManager(mcp_server, json_response=True, session_timeout_seconds=60)
        async with manager.run():
            session_id = await initialize(manager)
            now[0] += 50
            response = await send_request(manager, payload=PING, session_id=session_id)
            assert response.status == 200

            now[0] += 50  # 100s since initialize, 50s since the ping
            await manager._close_idle_sessions()
            assert session_id in manager._server_instances

    @pytest.mark.asyncio
    async def test_session_with_a_request_in_flight_is_not_closed(
        self, mcp_server: MCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(
            "arcade_mcp_server.transports.http_session_manager._now",
            lambda: now[0],
        )
        manager = HTTPSessionManager(mcp_server, json_response=True, session_timeout_seconds=60)
        async with manager.run():
            session_id = await initialize(manager)
            manager._active_requests[session_id] = 1  # e.g. an open GET stream

            now[0] += 1000
            await manager._close_idle_sessions()
            assert session_id in manager._server_instances

    @pytest.mark.asyncio
    @pytest.mark.parametrize("activity", ["request_starts", "request_finishes"])
    async def test_session_that_becomes_active_during_cleanup_is_not_closed(
        self, mcp_server: MCPServer, monkeypatch: pytest.MonkeyPatch, activity: str
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(
            "arcade_mcp_server.transports.http_session_manager._now",
            lambda: now[0],
        )
        manager = HTTPSessionManager(mcp_server, json_response=True, session_timeout_seconds=60)
        async with manager.run():
            first = await initialize(manager)
            second = await initialize(manager)
            now[0] += 1000  # both sessions are idle when cleanup starts

            # Closing the first session yields, and the second session sees
            # activity while cleanup is waiting.
            first_transport = manager._server_instances[first]
            second_transport = manager._server_instances[second]
            original_terminate = first_transport.terminate

            async def terminate_then_touch_second() -> None:
                await original_terminate()
                if activity == "request_starts":
                    manager._active_requests[second] = 1
                else:
                    manager._last_activity[second] = now[0]

            monkeypatch.setattr(first_transport, "terminate", terminate_then_touch_second)
            assert list(manager._last_activity) == [first, second]  # cleanup visits first

            await manager._close_idle_sessions()

            assert first not in manager._server_instances
            assert manager._server_instances.get(second) is second_transport
            assert not second_transport.is_terminated

    @pytest.mark.asyncio
    async def test_background_cleanup_closes_idle_sessions(self, mcp_server: MCPServer) -> None:
        manager = HTTPSessionManager(
            mcp_server,
            json_response=True,
            session_timeout_seconds=0.05,
            cleanup_interval_seconds=0.01,
        )
        async with manager.run():
            session_id = await initialize(manager)
            await wait_until_removed(manager, session_id)

    @pytest.mark.asyncio
    async def test_no_timeout_means_sessions_are_never_expired(
        self, mcp_server: MCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr(
            "arcade_mcp_server.transports.http_session_manager._now",
            lambda: now[0],
        )
        manager = HTTPSessionManager(mcp_server, json_response=True)
        async with manager.run():
            session_id = await initialize(manager)
            now[0] += 10**6
            await manager._close_idle_sessions()
            assert session_id in manager._server_instances


class TestSettingsWiring:
    @pytest.mark.asyncio
    async def test_lifespan_applies_transport_settings(self, tool_catalog: Any) -> None:
        from arcade_mcp_server.settings import MCPSettings, TransportSettings
        from arcade_mcp_server.worker import create_lifespan

        settings = MCPSettings(
            transport=TransportSettings(
                max_sessions=7, session_timeout_seconds=45, cleanup_interval_seconds=3
            )
        )
        async with create_lifespan(tool_catalog, settings) as components:
            manager = components["session_manager"]
            assert manager.max_sessions == 7
            assert manager.session_timeout_seconds == 45
            assert manager.cleanup_interval_seconds == 3


def make_owner(
    user_id: str = "alice",
    issuer: str = "https://auth.example.com",
    client_id: str = "app",
    scopes: frozenset[str] = frozenset(),
) -> ResourceOwner:
    return ResourceOwner(
        user_id=user_id, client_id=client_id, granted_scopes=scopes, claims={"iss": issuer}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
@pytest.mark.parametrize(
    "intruder",
    [
        pytest.param(make_owner(user_id="bob"), id="other-user"),
        pytest.param(make_owner(issuer="https://other.example.com"), id="same-sub-other-issuer"),
        pytest.param(make_owner(client_id="other-app"), id="other-client"),
        pytest.param(None, id="no-owner"),
    ],
)
async def test_session_is_not_found_for_anyone_but_its_owner(
    mcp_server: MCPServer, method: str, intruder: ResourceOwner | None
) -> None:
    manager = HTTPSessionManager(server=mcp_server, json_response=True)
    async with manager.run():
        session_id = await initialize(manager, owner=make_owner())
        payload = PING if method == "POST" else None

        response = await send_request(manager, method, payload, session_id, owner=intruder)
        assert response.status == 404

        # The owner's session survives the attempt.
        response = await send_request(
            manager, payload=PING, session_id=session_id, owner=make_owner()
        )
        assert response.status == 200


@pytest.mark.asyncio
async def test_session_owner_can_come_back_with_a_new_token(mcp_server: MCPServer) -> None:
    manager = HTTPSessionManager(server=mcp_server, json_response=True)
    async with manager.run():
        session_id = await initialize(manager, owner=make_owner())
        refreshed = make_owner(scopes=frozenset({"extra"}))
        response = await send_request(manager, payload=PING, session_id=session_id, owner=refreshed)
        assert response.status == 200
