"""HTTP Session Manager for MCP servers.

Manages HTTP streaming sessions with optional resumability via event store.
"""

import contextlib
import ipaddress
import json
import logging
import re
from collections.abc import AsyncIterator, Callable, Coroutine
from http import HTTPStatus
from typing import Any, Optional
from uuid import uuid4

import anyio
from anyio.abc import TaskStatus
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

from arcade_mcp_server.server import MCPServer
from arcade_mcp_server.session import InitializationState, ServerSession
from arcade_mcp_server.transports.http_streamable import (
    MCP_PROTOCOL_VERSION_HEADER,
    MCP_SESSION_ID_HEADER,
    EventStore,
    HTTPStreamableTransport,
)
from arcade_mcp_server.types import (
    INVALID_REQUEST,
    STATELESS_PROTOCOL_VERSION,
    SUPPORTED_HTTP_PROTOCOL_VERSIONS,
)

logger = logging.getLogger(__name__)


def _now() -> float:
    """Clock used to measure session idle time."""
    return anyio.current_time()


def _create_transport_error_response(
    status_code: int,
    message: str,
    code: int = INVALID_REQUEST,
) -> Response:
    """Create a transport-level error response.

    The body MUST OMIT the id field entirely — transport errors have no
    associated request id. Uses a raw dict, not the JSONRPCError model.
    """
    body = {"jsonrpc": "2.0", "error": {"code": code, "message": message}}
    return Response(
        json.dumps(body),
        status_code=status_code,
        media_type="application/json",
    )


def _replay_receive(body: bytes, original_receive: Receive) -> Receive:
    """Return a fresh Receive callable that replays ``body`` as a single
    ``http.request`` message, then chains to ``original_receive``.

    After the session manager reads and parses the incoming HTTP body (to detect
    ``initialize``), the inner transport creates a new Starlette Request and
    calls ``request.body()`` again. On ASGI servers that do not internally
    buffer (e.g. ``httpx.ASGITransport``), the original receive callable is
    exhausted -- the inner call would then hang waiting for more messages.

    This helper hands the inner handler a receive callable that replays the
    consumed body for the first read, then delegates back to the real
    ``receive`` for any subsequent reads. Chaining to the real receive
    preserves genuine ``http.disconnect`` propagation: SSE responses
    (``EventSourceResponse``) read receive() concurrently to detect client
    disconnects, so synthesizing a fake disconnect tears the stream down
    before the response body is sent.
    """
    state = {"sent_request": False}

    async def receive() -> dict:
        if not state["sent_request"]:
            state["sent_request"] = True
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }
        return dict(await original_receive())

    return receive


def _validate_origin(request: Request, allowed_origins: list[str] | None) -> Response | None:
    """Validate the Origin header against ``allowed_origins``.

    Returns a 403 Response if invalid, None if OK.
    """
    origin = request.headers.get("origin")

    if origin is None:
        # No Origin header → non-browser client → allow
        return None

    # If allowed_origins is ["*"], allow any
    if allowed_origins is not None and "*" in allowed_origins:
        return None

    # If allowed_origins is None or empty list, reject any Origin
    if allowed_origins is None or len(allowed_origins) == 0:
        return _create_transport_error_response(
            403, "Forbidden: Origin not allowed", INVALID_REQUEST
        )

    # Check against allowlist
    if origin not in allowed_origins:
        return _create_transport_error_response(
            403, "Forbidden: Origin not allowed", INVALID_REQUEST
        )

    return None


ALLOWED_ORIGINS_SETTING = "MCP_TRANSPORT_ALLOWED_ORIGINS"
ALLOWED_HOSTS_SETTING = "MCP_TRANSPORT_ALLOWED_HOSTS"

HOST_NOT_ALLOWED_MESSAGE = (
    "Forbidden: Host not allowed. This server listens on a loopback address and this Host is "
    "not in the allowed list (localhost, 127.0.0.1, [::1] and any configured hosts). To "
    f"reach it through a tunnel or reverse proxy, add that hostname to {ALLOWED_HOSTS_SETTING} "
    "(or allowed_hosts on MCPApp)."
)

_PORT = re.compile(r"[0-9]{1,5}")


def _split_host(value: str) -> tuple[str, str | None] | None:
    """Split a Host header value (or an allowed-hosts entry) into (hostname, port).

    The hostname is lowercased and IPv6 brackets are removed, so ``[::1]:8000``
    becomes ``("::1", "8000")``. Returns None when the value is malformed: anything
    after ``]`` other than ``:<digits>``, or a non-numeric port.
    """
    value = value.strip().lower()
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return None
        hostname, rest = value[1:end], value[end + 1 :]
        if not rest:
            return hostname, None
        if rest.startswith(":") and _PORT.fullmatch(rest[1:]):
            return hostname, rest[1:]
        return None
    if value.count(":") == 1:
        hostname, port = value.split(":")
        return (hostname, port) if _PORT.fullmatch(port) else None
    # A bare IPv6 address (unbracketed) or a name without a port.
    return value, None


def is_loopback_host(host: str) -> bool:
    """Return True for ``localhost`` and any loopback IP address (IPv4 or IPv6)."""
    hostname = host.strip().lower()
    if hostname.startswith("[") and hostname.endswith("]"):
        hostname = hostname[1:-1]
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _host_is_allowed(host_header: str | None, allowed_hosts: list[str]) -> bool:
    if "*" in allowed_hosts:
        return True
    parsed = _split_host(host_header) if host_header else None
    if parsed is None:
        return False
    hostname, port = parsed
    if is_loopback_host(hostname):
        return True
    for entry in allowed_hosts:
        parsed_entry = _split_host(entry)
        if (
            parsed_entry is not None
            and parsed_entry[0] == hostname
            and (parsed_entry[1] is None or parsed_entry[1] == port)
        ):
            return True
    return False


def _validate_host(request: Request, allowed_hosts: list[str] | None) -> Response | None:
    """Validate the Host header for a server listening on a loopback address.

    Loopback names (``localhost``, ``127.0.0.1``, ``[::1]``) are always accepted, with or
    without a port. ``allowed_hosts`` adds names: an entry without a port matches any port,
    an entry with a port matches only that port, and ``"*"`` turns the check off. A missing
    or malformed Host header is rejected.

    Returns a 403 Response if invalid, None if OK.
    """
    host_header = request.headers.get("host")
    if _host_is_allowed(host_header, list(allowed_hosts or [])):
        return None
    logger.warning(
        "Rejected a request to %s with Host %r: this server listens on a loopback address. "
        "If the request came through a tunnel or reverse proxy, add its hostname to %s.",
        request.url.path,
        (host_header or "")[:255],
        ALLOWED_HOSTS_SETTING,
    )
    return _create_transport_error_response(403, HOST_NOT_ALLOWED_MESSAGE, INVALID_REQUEST)


# A response may carry only one allow-origin value, so anything an earlier layer
# set is replaced rather than joined. Vary may repeat, so it is only added.
_CORS_HEADERS_SET_HERE = frozenset({
    b"access-control-allow-origin",
    b"access-control-expose-headers",
})


def _with_cors_headers(send: Send, origin: str) -> Send:
    """Wrap an ASGI send so the response start carries the CORS headers for ``origin``."""

    async def send_with_cors(message: Message) -> None:
        if message["type"] == "http.response.start":
            headers = [
                (name, value)
                for name, value in message.get("headers", [])
                if name.lower() not in _CORS_HEADERS_SET_HERE
            ]
            headers.append((b"access-control-allow-origin", origin.encode("latin-1")))
            headers.append((
                b"access-control-expose-headers",
                b"Mcp-Session-Id, MCP-Protocol-Version",
            ))
            headers.append((b"vary", b"Origin"))
            message = {**message, "headers": headers}
        await send(message)

    return send_with_cors


def _validate_accept_header(request: Request) -> Response | None:
    """Validate Accept header.

    Client MUST include Accept header listing both application/json
    AND text/event-stream. Wildcards satisfy.
    Returns 406 if invalid, None if OK.
    """
    accept = request.headers.get("accept", "")
    accept_types = [t.strip().split(";")[0].strip() for t in accept.split(",")]

    has_json = any(t in ("application/json", "*/*", "application/*") for t in accept_types)
    has_sse = any(t in ("text/event-stream", "*/*", "text/*") for t in accept_types)

    if not (has_json and has_sse):
        return _create_transport_error_response(
            406,
            "Not Acceptable: Client must accept both application/json and text/event-stream",
            INVALID_REQUEST,
        )
    return None


def _validate_protocol_version_header(
    request: Request,
    session: ServerSession | None = None,
    *,
    is_stateless: bool = False,
    is_initialize: bool = False,
) -> tuple[Response | None, str | None]:
    """Validate MCP-Protocol-Version header.

    Returns (error_response, version_from_header).

    Per MCP 2025-11-25 transports.mdx:
    - Initialize IS the version-negotiation request (carries
      ``params.protocolVersion``) and is exempt from header validation
      in both stateful and stateless modes.
    - On non-initialize requests with no header, the server SHOULD
      assume protocol version ``2025-03-26`` for backwards compatibility.
    """
    header_version = request.headers.get(MCP_PROTOCOL_VERSION_HEADER)

    # Initialize IS version negotiation: skip header validation in both modes.
    if is_initialize:
        return None, header_version

    if is_stateless:
        if header_version is None:
            # Spec backcompat: assume 2025-03-26 when the header is absent
            # on a non-initialize request.
            return None, "2025-03-26"
        if header_version not in SUPPORTED_HTTP_PROTOCOL_VERSIONS:
            return (
                _create_transport_error_response(
                    400, f"Bad Request: Unsupported protocol version: {header_version}"
                ),
                None,
            )
        return None, header_version

    if header_version is not None:
        if header_version not in SUPPORTED_HTTP_PROTOCOL_VERSIONS:
            return (
                _create_transport_error_response(
                    400, f"Bad Request: Unsupported protocol version: {header_version}"
                ),
                None,
            )
        # Hardening: if session has negotiated version, header must match
        if (
            session is not None
            and session.negotiated_version is not None
            and header_version != session.negotiated_version
        ):
            return (
                _create_transport_error_response(
                    400,
                    f"Bad Request: MCP-Protocol-Version {header_version} "
                    f"does not match negotiated version {session.negotiated_version}",
                ),
                None,
            )

    return None, header_version


# Issuer, client ID and user ID, the same context that scopes tasks. A user ID
# alone is only unique within one authorization server.
SessionOwner = tuple[str | None, str | None, str]


def _session_owner(scope: Scope) -> SessionOwner | None:
    """Who a request is authenticated as, or None without front-door auth."""
    resource_owner = scope.get("resource_owner")
    if resource_owner is None:
        return None
    return (
        resource_owner.claims.get("iss"),
        resource_owner.client_id,
        resource_owner.user_id,
    )


class HTTPSessionManager:
    """Manages HTTP streaming sessions with optional resumability.

    This class abstracts session management, event storage, and request handling
    for HTTP streaming transports. It handles:

    1. Session tracking for clients
    2. Resumability via optional event store
    3. Connection management and lifecycle
    4. Request handling and transport setup

    Important: Only one HTTPSessionManager instance should be created per application.
    The instance cannot be reused after its run() context has completed.
    """

    def __init__(
        self,
        server: MCPServer,
        event_store: Optional[EventStore] = None,
        json_response: bool = False,
        stateless: bool = False,
        bind_host: str | None = None,
        trusted_hosts: list[str] | None = None,
        max_sessions: int | None = None,
        session_timeout_seconds: float | None = None,
        cleanup_interval_seconds: float = 10,
    ):
        """Initialize HTTP session manager.

        Args:
            server: The MCP server instance
            event_store: Optional event store for resumability
            json_response: Whether to use JSON responses instead of SSE
            stateless: If True, creates fresh transport for each request
            bind_host: The address the HTTP server is bound to. When it is a loopback
                address, requests whose Host header is not a loopback name (or listed in
                ``server.allowed_hosts`` / ``trusted_hosts``) are rejected with 403. A
                non-loopback bind (``0.0.0.0``, ``::``, a LAN address) is not checked. When
                None (unknown, e.g. the caller runs uvicorn itself), the check applies to
                each connection that arrives on a loopback address (ASGI ``scope["server"]``).
            trusted_hosts: Hostnames accepted in addition to ``server.allowed_hosts``,
                such as the host of the resource server's canonical URL.
            max_sessions: Most stateful sessions open at once. An ``initialize``
                past the cap gets 503. None means no cap.
            session_timeout_seconds: Close a stateful session after this long with
                no request in flight. None means sessions never expire.
            cleanup_interval_seconds: How often to look for idle sessions.
        """
        self.server = server
        self.event_store = event_store
        self.json_response = json_response
        self.stateless = stateless
        self.bind_host = bind_host
        self.trusted_hosts = list(trusted_hosts or [])
        self.max_sessions = max_sessions
        self.session_timeout_seconds = session_timeout_seconds
        self.cleanup_interval_seconds = cleanup_interval_seconds

        # Session tracking (only used if not stateless)
        self._session_creation_lock = anyio.Lock()
        self._server_instances: dict[str, HTTPStreamableTransport] = {}
        # When each session last finished a request, and how many it has open.
        # A session with an open request (e.g. a GET stream) is never idle.
        self._last_activity: dict[str, float] = {}
        self._active_requests: dict[str, int] = {}
        # Who opened each session, or None without front-door auth. Only they can
        # use it, so a leaked session ID is no use to another signed-in user.
        self._session_owners: dict[str, SessionOwner | None] = {}

        # Task group will be set during lifespan
        self._task_group: Optional[anyio.abc.TaskGroup] = None

        # Thread-safe tracking of run() calls
        self._run_lock = anyio.Lock()
        self._has_started = False

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """Run the session manager with lifecycle management.

        This creates and manages the task group for all session operations.

        Important: This method can only be called once per instance.
        Create a new instance if you need to restart.
        """
        async with self._run_lock:
            if self._has_started:
                raise RuntimeError(
                    "HTTPSessionManager.run() can only be called once per instance. "
                    "Create a new instance if you need to run again."
                )
            self._has_started = True

        self._log_request_validation_settings()

        async with anyio.create_task_group() as tg:
            self._task_group = tg
            if self.session_timeout_seconds is not None and not self.stateless:
                # mypy checks for Python 3.10, where it can't read anyio 4.17's typing of start_soon
                # and rejects a function without arguments, so this one's are left open.
                cleanup: Callable[..., Coroutine[Any, Any, None]] = self._run_idle_session_cleanup
                tg.start_soon(cleanup)
            logger.info("HTTP session manager started")
            try:
                yield
            finally:
                logger.info("HTTP session manager shutting down")
                tg.cancel_scope.cancel()
                self._task_group = None
                self._server_instances.clear()
                self._last_activity.clear()
                self._active_requests.clear()
                self._session_owners.clear()

    async def _run_idle_session_cleanup(self) -> None:
        """Close idle sessions every ``cleanup_interval_seconds`` until shutdown."""
        while True:
            await anyio.sleep(self.cleanup_interval_seconds)
            try:
                await self._close_idle_sessions()
            except Exception:
                logger.exception("Idle session cleanup failed")

    async def _close_idle_sessions(self) -> None:
        """Close every session idle for longer than ``session_timeout_seconds``."""
        if self.session_timeout_seconds is None:
            return
        for session_id in list(self._last_activity):
            # Check each session right before closing it, not from a snapshot:
            # terminate() yields, and meanwhile a session can start a request or
            # finish one (refreshing its timer). No await between check and forget.
            if not self._is_idle(session_id):
                continue
            transport = self._server_instances.get(session_id)
            self._forget_session(session_id)
            if transport is not None:
                logger.info(f"Closing idle session {session_id}")
                with anyio.CancelScope(shield=True):
                    await transport.terminate()

    def _is_idle(self, session_id: str) -> bool:
        last_activity = self._last_activity.get(session_id)
        if last_activity is None or self.session_timeout_seconds is None:
            return False
        if self._active_requests.get(session_id):
            return False
        return last_activity < _now() - self.session_timeout_seconds

    def _forget_session(self, session_id: str) -> None:
        self._server_instances.pop(session_id, None)
        self._last_activity.pop(session_id, None)
        self._active_requests.pop(session_id, None)
        self._session_owners.pop(session_id, None)

    async def _handle_session_request(
        self,
        session_id: str,
        transport: HTTPStreamableTransport,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Pass a request to a session's transport, tracking it for idle expiry."""
        tracked = self._server_instances.get(session_id) is transport
        if tracked:
            self._active_requests[session_id] = self._active_requests.get(session_id, 0) + 1
        try:
            await transport.handle_request(scope, receive, send)
        finally:
            if tracked and self._server_instances.get(session_id) is transport:
                self._active_requests[session_id] -= 1
                self._last_activity[session_id] = _now()

    def _allowed_hosts(self) -> list[str]:
        return [*(getattr(self.server, "allowed_hosts", None) or []), *self.trusted_hosts]

    def host_check_applies(self, scope: Scope) -> bool:
        """Whether the Host header is checked for this connection.

        A known bind address decides; otherwise the connection's local address does.
        """
        if self.bind_host is not None:
            return is_loopback_host(self.bind_host)
        server = scope.get("server")
        if not server:
            return False
        return is_loopback_host(str(server[0]))

    async def reject_disallowed_host(self, scope: Scope, receive: Receive, send: Send) -> bool:
        """Send a 403 and return True if this request's Host is not allowed."""
        if not self.host_check_applies(scope):
            return False
        host_error = _validate_host(Request(scope, receive), self._allowed_hosts())
        if host_error is None:
            return False
        await host_error(scope, receive, send)
        return True

    async def reject_disallowed_origin(self, scope: Scope, receive: Receive, send: Send) -> bool:
        """Send a 403 and return True if this request's Origin is not allowed."""
        request = Request(scope, receive)
        allowed_origins = getattr(self.server, "allowed_origins", None)
        origin_error = _validate_origin(request, allowed_origins)
        if origin_error is None:
            return False
        origin = request.headers.get("origin", "")
        if origin == "null":
            # Local files and sandboxed iframes send "null", so any website can send it too.
            advice = (
                "Do not add 'null' to %s: any website can send it. If the request came from a "
                "page of yours, serve that page over http(s) and add its origin instead."
            )
        else:
            advice = "If it came from a web page of yours, add its origin to %s."
        logger.warning(
            "Rejected a request to %s with Origin %r. " + advice,
            request.url.path,
            origin[:255],
            ALLOWED_ORIGINS_SETTING,
        )
        await origin_error(scope, receive, send)
        return True

    def _log_request_validation_settings(self) -> None:
        """Log, once at startup, how Origin and Host headers will be checked."""
        allowed_origins = getattr(self.server, "allowed_origins", None)
        if allowed_origins and "*" in allowed_origins:
            logger.warning(
                "allowed_origins contains '*': any website the user visits can send requests "
                "to this MCP server from their browser. List the origins that need access "
                "instead (MCP_TRANSPORT_ALLOWED_ORIGINS or allowed_origins on MCPApp)."
            )

        configured_hosts = getattr(self.server, "allowed_hosts", None)
        if self.bind_host is not None and not is_loopback_host(self.bind_host):
            if configured_hosts:
                logger.warning(
                    "allowed_hosts is set but the server is bound to %s, which is not a "
                    "loopback address, so the Host header is not checked. allowed_hosts "
                    "applies to loopback binds only.",
                    self.bind_host,
                )
            return
        allowed_hosts = self._allowed_hosts()
        if self.bind_host is None:
            if "*" in allowed_hosts:
                logger.warning(
                    "Host header validation is off (allowed_hosts contains '*') for "
                    "connections on a loopback address."
                )
            return
        if "*" in allowed_hosts:
            logger.warning(
                "Host header validation is off (allowed_hosts contains '*') although the server "
                "is bound to loopback address %s.",
                self.bind_host,
            )
            return
        accepted = ", ".join(["localhost", "127.0.0.1", "[::1]", *allowed_hosts])
        logger.info(
            "Bound to loopback address %s, so MCP requests must use one of these hosts: %s. "
            "To reach this server through a tunnel or reverse proxy, add its hostname to %s.",
            self.bind_host,
            accepted,
            ALLOWED_HOSTS_SETTING,
        )

    async def handle_request(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Process ASGI request with proper session handling.

        Args:
            scope: ASGI scope
            receive: ASGI receive function
            send: ASGI send function
        """
        if self._task_group is None:
            raise RuntimeError("Task group is not initialized. Make sure to use run().")

        request = Request(scope, receive)

        # --- Host validation on a loopback bind (ALL methods, before anything else) ---
        # Guards against DNS rebinding: a request routed to 127.0.0.1 under a foreign
        # hostname carries that hostname in Host, whether or not it has an Origin.
        if await self.reject_disallowed_host(scope, receive, send):
            return

        # --- Origin validation (ALL methods) ---
        if await self.reject_disallowed_origin(scope, receive, send):
            return
        allowed_origins = getattr(self.server, "allowed_origins", None)

        # A browser only lets the page read a cross-origin response that names
        # its origin, so an allowed Origin is echoed on every response, not
        # only on the preflight.
        origin = request.headers.get("origin")
        if origin is not None:
            send = _with_cors_headers(send, origin)

        # --- Handle OPTIONS (CORS preflight) ---
        if request.method == "OPTIONS":
            origin = request.headers.get("origin", "*")
            cors_origin = (
                origin
                if (allowed_origins and "*" in allowed_origins)
                else (origin if allowed_origins and origin in allowed_origins else "*")
            )
            response = Response(
                content=None,
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": cors_origin,
                    "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization, Accept, Mcp-Session-Id, MCP-Protocol-Version",
                    "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version",
                    "Access-Control-Max-Age": "86400",
                },
            )
            await response(scope, receive, send)
            return

        if (
            self.stateless
            or request.headers.get(MCP_PROTOCOL_VERSION_HEADER) == STATELESS_PROTOCOL_VERSION
        ):
            await self._handle_stateless_request(scope, receive, send)
        else:
            await self._handle_stateful_request(scope, receive, send)

    async def _handle_stateless_request(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Process request in stateless mode - new transport per request."""
        request = Request(scope, receive)

        # --- Detect if this is an initialize request ---
        is_initialize = False
        body_bytes: bytes | None = None
        if request.method == "POST":
            try:
                body_bytes = await request.body()
                raw = json.loads(body_bytes) if body_bytes else {}
                is_initialize = isinstance(raw, dict) and raw.get("method") == "initialize"
            except Exception:  # noqa: S110
                pass

        # Replay the body for the inner transport so ASGI servers that do not
        # buffer receive() (e.g. httpx.ASGITransport) can still read the body.
        inner_receive: Receive = (
            _replay_receive(body_bytes, receive) if body_bytes is not None else receive
        )

        # --- Accept header validation (POST only) ---
        # Per MCP 2025-11-25 transports.mdx section 2: "The client MUST include an
        # Accept header, listing both application/json and text/event-stream
        # as supported content types." No carve-out for initialize — the
        # server MAY respond to an initialize POST with an SSE stream, so the
        # client must advertise support for both content types on every POST.
        if request.method == "POST":
            accept_error = _validate_accept_header(request)
            if accept_error is not None:
                await accept_error(scope, receive, send)
                return

        # --- Protocol version header validation ---
        # Initialize is exempt (it carries params.protocolVersion). For
        # other stateless requests without the header, the validator falls
        # back to 2025-03-26 per the spec's backwards-compatibility rule.
        version_error, header_version = _validate_protocol_version_header(
            request, is_stateless=True, is_initialize=is_initialize
        )
        if version_error is not None:
            await version_error(scope, receive, send)
            return

        if header_version == STATELESS_PROTOCOL_VERSION and body_bytes is not None:
            try:
                payload = json.loads(body_bytes)
            except json.JSONDecodeError:
                payload = None  # The transport owns malformed JSON responses.
            if isinstance(payload, dict):
                params = payload.get("params")
                meta = params.get("_meta") if isinstance(params, dict) else None
                body_version = (
                    meta.get("io.modelcontextprotocol/protocolVersion")
                    if isinstance(meta, dict)
                    else None
                )
                if body_version != header_version:
                    response = Response(
                        json.dumps({
                            "jsonrpc": "2.0",
                            "id": payload.get("id"),
                            "error": {"code": -32020, "message": "Protocol version mismatch"},
                        }),
                        status_code=400,
                        media_type="application/json",
                    )
                    await response(scope, receive, send)
                    return

        # --- Stateless version conflict check for initialize ---
        if is_initialize and header_version:
            try:
                raw = json.loads(body_bytes) if body_bytes else {}
                init_version = raw.get("params", {}).get("protocolVersion")
                if init_version and init_version != header_version:
                    error_resp = _create_transport_error_response(
                        400,
                        "Bad Request: MCP-Protocol-Version header conflicts with initialize protocolVersion",
                    )
                    await error_resp(scope, receive, send)
                    return
            except Exception:  # noqa: S110
                pass

        logger.debug("Stateless mode: Creating new transport for this request")

        # Create transport without session ID in stateless mode
        http_transport = HTTPStreamableTransport(
            mcp_session_id=None,
            is_json_response_enabled=self.json_response,
            event_store=None,  # No event store in stateless mode
        )

        # Start server in a new task
        async def run_stateless_server(
            *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
        ) -> None:
            async with http_transport.connect() as streams:
                read_stream, write_stream = streams
                task_status.started()
                try:
                    # Create a new session for this request
                    session = ServerSession(
                        server=self.server,
                        read_stream=read_stream,
                        write_stream=write_stream,
                        init_options={"transport_type": "http"},
                        stateless=True,
                    )

                    # --- Stateless auto-initialize ---
                    if header_version:
                        session.negotiated_version = header_version
                        session._negotiated_capabilities = self.server._build_capabilities(
                            version=header_version, stateless=True
                        )
                        session.initialization_state = InitializationState.INITIALIZED

                    # Set the session on the transport
                    http_transport.session = session

                    # Run the session (start + loop until closed)
                    await session.run()

                    # Brief yield to allow cleanup
                    await anyio.sleep(0)
                except Exception:
                    logger.exception("Stateless session crashed")

        if self._task_group is None:
            raise RuntimeError("Task group not initialized")
        try:
            await self._task_group.start(run_stateless_server)
            # Replay the body so the inner Request() can read it.
            await http_transport.handle_request(scope, inner_receive, send)
        finally:
            # The request's cancellation must not interrupt stream cleanup.
            with anyio.CancelScope(shield=True):
                await http_transport.terminate()

    async def _handle_stateful_request(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        """Process request in stateful mode - maintain session state."""
        request = Request(scope, receive)
        request_mcp_session_id = request.headers.get(MCP_SESSION_ID_HEADER)

        # --- Detect if this is an initialize request ---
        is_initialize = False
        body_bytes: bytes | None = None
        if request.method == "POST" and request_mcp_session_id is None:
            try:
                body_bytes = await request.body()
                raw = json.loads(body_bytes) if body_bytes else {}
                is_initialize = isinstance(raw, dict) and raw.get("method") == "initialize"
            except Exception:  # noqa: S110
                pass

        # If we consumed the body, provide a replay receive so the inner
        # transport (which creates its own Request and calls .body()) can
        # still read it on ASGI hosts that don't buffer receive().
        inner_receive: Receive = (
            _replay_receive(body_bytes, receive) if body_bytes is not None else receive
        )

        # --- Accept header validation (POST only) ---
        # Per MCP 2025-11-25 transports.mdx section 2: "The client MUST include an
        # Accept header, listing both application/json and text/event-stream
        # as supported content types." The rule applies to every POST
        # (including initialize) — the server MAY respond to initialize with
        # an SSE stream, so the client must advertise support for both types.
        if request.method == "POST":
            accept_error = _validate_accept_header(request)
            if accept_error is not None:
                await accept_error(scope, receive, send)
                return

        # --- Session ownership ---
        # Same answer as an unknown session, so nobody else learns that it exists.
        if request_mcp_session_id in self._server_instances and self._session_owners.get(
            request_mcp_session_id
        ) != _session_owner(scope):
            response = _create_transport_error_response(
                HTTPStatus.NOT_FOUND, "Not Found: Invalid or expired session ID"
            )
            await response(scope, receive, send)
            return

        # --- Protocol version header validation ---
        # Find the session for the transport (if existing)
        session: ServerSession | None = None
        if request_mcp_session_id and request_mcp_session_id in self._server_instances:
            transport = self._server_instances[request_mcp_session_id]
            session = transport.session

        version_error, _ = _validate_protocol_version_header(
            request, session=session, is_initialize=is_initialize
        )
        if version_error is not None:
            await version_error(scope, receive, send)
            return

        # Existing session case
        if request_mcp_session_id and request_mcp_session_id in self._server_instances:
            transport = self._server_instances[request_mcp_session_id]
            logger.debug("Session already exists, handling request directly")
            await self._handle_session_request(
                request_mcp_session_id, transport, scope, inner_receive, send
            )
            return

        if request_mcp_session_id is None:
            # Only initialize starts a session. Anything else without a session
            # id is rejected here, before a transport is created for it.
            if not is_initialize:
                response = _create_transport_error_response(
                    HTTPStatus.BAD_REQUEST, "Bad Request: Missing session ID"
                )
                await response(scope, receive, send)
                return

            # New session case
            logger.debug("Creating new transport")
            async with self._session_creation_lock:
                if (
                    self.max_sessions is not None
                    and len(self._server_instances) >= self.max_sessions
                ):
                    logger.warning(
                        f"Rejecting new session: {self.max_sessions} sessions already open"
                    )
                    response = _create_transport_error_response(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        "Service Unavailable: Too many open sessions",
                    )
                    await response(scope, receive, send)
                    return

                new_session_id = uuid4().hex
                http_transport = HTTPStreamableTransport(
                    mcp_session_id=new_session_id,
                    is_json_response_enabled=self.json_response,
                    event_store=self.event_store,
                )

                if http_transport.mcp_session_id is None:
                    raise RuntimeError("MCP session ID not set")
                self._server_instances[http_transport.mcp_session_id] = http_transport
                self._last_activity[http_transport.mcp_session_id] = _now()
                self._session_owners[http_transport.mcp_session_id] = _session_owner(scope)
                logger.info(f"Created new transport with session ID: {new_session_id}")

                # Define the server runner
                async def run_server(
                    *, task_status: TaskStatus[None] = anyio.TASK_STATUS_IGNORED
                ) -> None:
                    async with http_transport.connect() as streams:
                        read_stream, write_stream = streams
                        task_status.started()
                        try:
                            # Create a session for this connection
                            session = ServerSession(
                                server=self.server,
                                read_stream=read_stream,
                                write_stream=write_stream,
                                init_options={"transport_type": "http"},
                            )

                            # Set the session on the transport
                            http_transport.session = session

                            # Run the session (start + loop until closed)
                            await session.run()

                            # Brief yield to allow cleanup
                            await anyio.sleep(0)
                        except Exception as e:
                            logger.error(
                                f"Session {http_transport.mcp_session_id} crashed: {e}",
                                exc_info=True,
                            )
                        finally:
                            # The session ended (DELETE, crash, or idle expiry):
                            # drop it so it stops holding memory.
                            if self._server_instances.get(new_session_id) is http_transport:
                                logger.info(f"Removing ended session {new_session_id}")
                                self._forget_session(new_session_id)

                if self._task_group is None:
                    raise RuntimeError("Task group not initialized")
                await self._task_group.start(run_server)

            # Handle the HTTP request (replay body so inner Request() can
            # read it on ASGI hosts that do not buffer receive()).
            await self._handle_session_request(
                new_session_id, http_transport, scope, inner_receive, send
            )
        else:
            # Unknown, expired, or deleted session. 404 tells the client to
            # start a new session (MCP spec, Session Management).
            response = _create_transport_error_response(
                HTTPStatus.NOT_FOUND, "Not Found: Invalid or expired session ID"
            )
            await response(scope, receive, send)
