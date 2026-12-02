from unittest.mock import AsyncMock, patch

import anyio
import pytest
from arcade_mcp_server.transports.http_session_manager import (
    MCP_SESSION_ID_HEADER,
    HTTPSessionManager,
)


class TestHTTPSessionManager:
    """Test HTTPSessionManager initialization and lifecycle."""

    @pytest.mark.asyncio
    async def test_run_cannot_be_reused(self, mcp_server):
        """Test that run() can only be called once per instance."""
        manager = HTTPSessionManager(server=mcp_server)

        # First call should work
        async with manager.run():
            pass

        # Second call should raise error
        with pytest.raises(RuntimeError):
            async with manager.run():
                pass

    @pytest.mark.asyncio
    async def test_handle_request_without_run_raises_error(self, mcp_server):
        """Test that handle_request raises error if run() not called."""
        manager = HTTPSessionManager(server=mcp_server)

        scope = {"type": "http", "method": "POST"}
        receive = AsyncMock()
        send = AsyncMock()

        with pytest.raises(RuntimeError):
            await manager.handle_request(scope, receive, send)

    @pytest.mark.asyncio
    async def test_stateless_mode_routing(self, mcp_server):
        """Test that stateless mode routes to _handle_stateless_request."""
        manager = HTTPSessionManager(server=mcp_server, stateless=True)

        scope = {"type": "http", "method": "POST", "headers": []}
        receive = AsyncMock()
        send = AsyncMock()

        with patch.object(manager, "_handle_stateless_request") as mock_stateless:
            async with manager.run():
                await manager.handle_request(scope, receive, send)

            mock_stateless.assert_called_once_with(scope, receive, send)

    @pytest.mark.asyncio
    async def test_stateful_mode_routing(self, mcp_server):
        """Test that stateful mode routes to _handle_stateful_request."""
        manager = HTTPSessionManager(server=mcp_server, stateless=False)

        scope = {"type": "http", "method": "POST", "headers": []}
        receive = AsyncMock()
        send = AsyncMock()

        with patch.object(manager, "_handle_stateful_request") as mock_stateful:
            async with manager.run():
                await manager.handle_request(scope, receive, send)

            mock_stateful.assert_called_once_with(scope, receive, send)


# class TestHTTPSessionManagerStateless:
#     """Test stateless request handling."""

#     @pytest.mark.asyncio
#     async def test_stateless_creates_new_transport(self, mcp_server):
#         """Test that stateless mode creates a new transport for each request."""
#         manager = HTTPSessionManager(server=mcp_server, stateless=True, json_response=True)

#         scope = {"type": "http", "method": "POST"}
#         receive = AsyncMock()
#         send = AsyncMock()

#         with patch(
#             "arcade_mcp_server.transports.http_session_manager.HTTPStreamableTransport"
#         ) as mock_transport_class:
#             mock_transport = AsyncMock()
#             mock_transport_class.return_value = mock_transport
#             mock_transport.connect.return_value.__aenter__ = AsyncMock(
#                 return_value=(AsyncMock(), AsyncMock())
#             )
#             mock_transport.connect.return_value.__aexit__ = AsyncMock(return_value=None)

#             async with manager.run():
#                 await manager.handle_request(scope, receive, send)

#             # Verify transport was created with correct parameters
#             mock_transport_class.assert_called_once_with(
#                 mcp_session_id=None,
#                 is_json_response_enabled=True,
#                 event_store=None,
#             )

#             # Verify transport methods were called
#             mock_transport.handle_request.assert_called_once_with(scope, receive, send)
#             mock_transport.terminate.assert_called_once()

#     @pytest.mark.asyncio
#     async def test_stateless_handles_transport_errors(self, mcp_server):
#         """Test that stateless mode handles transport creation errors gracefully."""
#         manager = HTTPSessionManager(server=mcp_server, stateless=True)

#         scope = {"type": "http", "method": "POST"}
#         receive = AsyncMock()
#         send = AsyncMock()

#         with patch(
#             "arcade_mcp_server.transports.http_session_manager.HTTPStreamableTransport"
#         ) as mock_transport_class:
#             mock_transport_class.side_effect = Exception("Transport creation failed")

#             async with manager.run():
#                 # Should not raise exception, error handling is internal
#                 with pytest.raises(Exception, match="Transport creation failed"):
#                     await manager.handle_request(scope, receive, send)


class TestHTTPSessionManagerStateful:
    """Test stateful request handling."""

    @pytest.mark.asyncio
    async def test_existing_session_routing(self, mcp_server):
        """Test routing to existing session when session ID provided."""
        manager = HTTPSessionManager(server=mcp_server, stateless=False)

        # Pre-populate with an existing transport
        existing_transport = AsyncMock()
        existing_session_id = "existing-session-456"
        manager._server_instances[existing_session_id] = existing_transport

        scope = {
            "type": "http",
            "method": "POST",
            "headers": [
                (MCP_SESSION_ID_HEADER.lower().encode(), existing_session_id.encode()),
                (b"accept", b"application/json, text/event-stream"),
            ],
        }
        receive = AsyncMock()
        send = AsyncMock()

        async with manager.run():
            await manager.handle_request(scope, receive, send)

            # Verify existing transport was used
            existing_transport.handle_request.assert_called_once_with(scope, receive, send)

            # Verify no new transport was created
            assert len(manager._server_instances) == 1

    @pytest.mark.asyncio
    async def test_invalid_session_id_error(self, mcp_server):
        """Test error response for invalid session ID."""
        manager = HTTPSessionManager(server=mcp_server, stateless=False)

        scope = {
            "type": "http",
            "method": "POST",
            "headers": [
                (MCP_SESSION_ID_HEADER.lower().encode(), b"invalid-session-id"),
                (b"accept", b"application/json, text/event-stream"),
            ],
        }
        receive = AsyncMock()
        send = AsyncMock()

        async with manager.run():
            await manager.handle_request(scope, receive, send)

            # Verify error response was sent
            send.assert_called()
            # Check that a response was sent (the Response.__call__ method)
            call_args = send.call_args_list
            assert len(call_args) > 0

    @pytest.mark.asyncio
    async def test_session_cleanup_on_manager_shutdown(self, mcp_server):
        """Test that sessions are cleaned up when manager shuts down."""
        manager = HTTPSessionManager(server=mcp_server, stateless=False)

        # Add some mock sessions
        manager._server_instances["session-1"] = AsyncMock()
        manager._server_instances["session-2"] = AsyncMock()

        async with manager.run():
            assert len(manager._server_instances) == 2

        # After context exit, sessions should be cleared
        assert len(manager._server_instances) == 0


def _scope(method: str, body: bytes = b"") -> dict:
    headers = [
        (b"accept", b"application/json, text/event-stream"),
        (b"content-type", b"application/json"),
    ]
    if body:
        headers.append((b"content-length", str(len(body)).encode()))
    return {"type": "http", "method": method, "path": "/mcp", "headers": headers}


def _receive(body: bytes):
    """The request body once, then a client disconnect."""
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            await anyio.sleep(0)
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _status(send: AsyncMock) -> int:
    for call in send.call_args_list:
        message = call.args[0]
        if message.get("type") == "http.response.start":
            return message["status"]
    raise AssertionError("no response was sent")


INITIALIZE = (
    b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25",'
    b'"capabilities":{},"clientInfo":{"name":"t","version":"0"}}}'
)


class TestHTTPSessionManagerSessionCreation:
    """Only an initialize request opens a session, up to transport.max_sessions."""

    @pytest.mark.asyncio
    async def test_non_initialize_post_without_session_creates_no_session(self, mcp_server):
        manager = HTTPSessionManager(server=mcp_server, stateless=False)
        body = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
        send = AsyncMock()

        with anyio.fail_after(10):
            async with manager.run():
                await manager.handle_request(_scope("POST", body), _receive(body), send)
                assert _status(send) == 400
                assert len(manager._server_instances) == 0

    @pytest.mark.asyncio
    async def test_get_without_session_creates_no_session(self, mcp_server):
        manager = HTTPSessionManager(server=mcp_server, stateless=False)
        send = AsyncMock()

        with anyio.fail_after(10):
            async with manager.run():
                await manager.handle_request(_scope("GET"), _receive(b""), send)
                assert _status(send) == 400
                assert len(manager._server_instances) == 0

    @pytest.mark.asyncio
    async def test_initialize_refused_when_max_sessions_reached(self, mcp_server):
        mcp_server.settings.transport.max_sessions = 1
        manager = HTTPSessionManager(server=mcp_server, stateless=False)
        existing = AsyncMock()
        existing.is_terminated = False
        manager._server_instances["existing"] = existing
        send = AsyncMock()

        with anyio.fail_after(10):
            async with manager.run():
                await manager.handle_request(_scope("POST", INITIALIZE), _receive(INITIALIZE), send)
                assert _status(send) == 503
                assert list(manager._server_instances) == ["existing"]

    @pytest.mark.asyncio
    async def test_terminated_session_does_not_count_against_max_sessions(self, mcp_server):
        # A session that has ended (e.g. after a DELETE) must not keep occupying
        # the cap, or new initialize requests would be refused forever.
        mcp_server.settings.transport.max_sessions = 1
        manager = HTTPSessionManager(server=mcp_server, stateless=False)
        dead = AsyncMock()
        dead.is_terminated = True
        manager._server_instances["dead"] = dead
        send = AsyncMock()

        with patch(
            "arcade_mcp_server.transports.http_session_manager.HTTPStreamableTransport"
        ) as mock_transport_class:
            mock_transport = AsyncMock()
            mock_transport.mcp_session_id = "new"
            mock_transport.is_terminated = False
            mock_transport_class.return_value = mock_transport

            with anyio.fail_after(10):
                async with manager.run():
                    # Don't actually start the session task; we only check the cap.
                    manager._task_group.start = AsyncMock()
                    await manager.handle_request(
                        _scope("POST", INITIALIZE), _receive(INITIALIZE), send
                    )

                    # Check inside manager.run(): on exit it clears the registry.
                    # The dead session did not occupy the cap: the request was not
                    # refused with 503, and a new session was created instead.
                    statuses = [
                        call.args[0]["status"]
                        for call in send.call_args_list
                        if call.args
                        and isinstance(call.args[0], dict)
                        and call.args[0].get("type") == "http.response.start"
                    ]
                    assert 503 not in statuses
                    mock_transport_class.assert_called_once()
                    assert "new" in manager._server_instances
