"""
MCP Server Implementation

Provides request handling, middleware orchestration, and manager-backed
operations for tools, resources, prompts, sampling, logging, and roots.

Key notes:
- For every incoming request, a new MCP ModelContext is created and set as
  current via a ContextVar for the request lifetime
- Tool invocations receive a ToolContext (wrapped by TDK as needed) and are
  executed via ToolExecutor
- Managers (tool, resource, prompt) back the namespaced operations
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from contextvars import ContextVar
from typing import Any, Callable, ClassVar, cast
from urllib.parse import quote, urlparse, urlunparse

from arcade_core.auth_tokens import get_valid_access_token
from arcade_core.catalog import MaterializedTool, ToolCatalog
from arcade_core.constants import PROD_COORDINATOR_HOST, PROD_ENGINE_HOST
from arcade_core.elicitation import (
    Elicitation,
    InputRequired,
    MissingClientCapabilities,
    create_elicitation_secret,
)
from arcade_core.errors import ErrorKind, ToolInputError
from arcade_core.executor import ToolExecutor
from arcade_core.log_extras import (
    build_tool_error_log_extra,
    build_tool_error_span_attributes,
    format_tool_error_summary,
)
from arcade_core.network.org_transport import build_org_scoped_async_http_client
from arcade_core.schema import (
    ToolAuthorizationContext,
    ToolCallError,
    ToolCallProtocol,
    ToolContext,
)
from arcade_core.schema import ToolAuthRequirement as CoreToolAuthRequirement
from arcadepy import ArcadeError, AsyncArcade
from arcadepy.types.auth_authorize_params import AuthRequirement, AuthRequirementOauth2
from opentelemetry import trace
from pydantic import ValidationError

from arcade_mcp_server._debug_exposure import augment_error_message_for_debug
from arcade_mcp_server.context import Context, get_current_model_context, set_current_model_context
from arcade_mcp_server.convert import convert_content_to_structured_content, convert_to_mcp_content
from arcade_mcp_server.exceptions import (
    IncompleteAuthContextError,
    NotFoundError,
    ToolRuntimeError,
)
from arcade_mcp_server.lifespan import LifespanManager
from arcade_mcp_server.managers import PromptManager, ResourceManager, TaskManager, ToolManager
from arcade_mcp_server.managers.task_manager import (
    InvalidCursorError,
    InvalidTaskStateError,
)
from arcade_mcp_server.managers.task_manager import (
    NotFoundError as TaskNotFoundError,
)
from arcade_mcp_server.middleware import (
    CallNext,
    ErrorHandlingMiddleware,
    LoggingMiddleware,
    Middleware,
    MiddlewareContext,
)
from arcade_mcp_server.request_context import (
    get_request_meta,
    reset_request_meta,
    set_request_meta,
)
from arcade_mcp_server.resource_server.base import ResourceOwner
from arcade_mcp_server.resource_server.headers import (
    build_insufficient_scope_www_authenticate,
)
from arcade_mcp_server.session import InitializationState, NotificationManager, ServerSession
from arcade_mcp_server.settings import (
    MCPSettings,
    ServerSettings,
    is_reserved_tool_secret_key,
)
from arcade_mcp_server.types import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    RELATED_TASK_META_KEY,
    STATELESS_PROTOCOL_VERSION,
    SUPPORTED_HTTP_PROTOCOL_VERSIONS,
    BlobResourceContents,
    CallToolRequest,
    CallToolResult,
    CancelTaskResult,
    CompleteRequest,
    CreateMessageRequest,
    CreateTaskResult,
    ElicitRequest,
    GetPromptRequest,
    GetPromptResult,
    GetTaskResult,
    Implementation,
    InitializeRequest,
    InitializeResult,
    JSONRPCError,
    JSONRPCResponse,
    ListPromptsRequest,
    ListPromptsResult,
    ListResourcesRequest,
    ListResourcesResult,
    ListResourceTemplatesRequest,
    ListResourceTemplatesResult,
    ListRootsRequest,
    ListTasksResult,
    ListToolsRequest,
    ListToolsResult,
    MCPMessage,
    MCPTool,
    PingRequest,
    Prompt,
    ReadResourceRequest,
    ReadResourceResult,
    Resource,
    ResourceTemplate,
    ServerCapabilities,
    SetLevelRequest,
    SubscribeRequest,
    TaskStatus,
    TaskStatusNotification,
    TextContent,
    TextResourceContents,
    UnsubscribeRequest,
    negotiate_version,
    version_has_feature,
)
from arcade_mcp_server.usage import ServerTracker

logger = logging.getLogger("arcade.mcp")

# Reserved JSON-RPC error code for insufficient OAuth scope.
# The HTTP transport inspects this code to convert the response to HTTP 403.
INSUFFICIENT_SCOPE_ERROR_CODE = -32043

# Set while a tool runs, so a tool it calls (``context.tools.call_raw``) knows
# the active span belongs to its caller and records its error on its own span.
_tool_run_active: ContextVar[bool] = ContextVar("arcade_tool_run_active", default=False)


def _build_arcade_error_meta(error: ToolCallError) -> dict[str, Any]:
    """Build the ``_meta.arcade`` payload that accompanies a tool error
    ``CallToolResult``.

    Schema (camelCase on the wire, matching
    ``examples/mcp_servers/typed_errors/README.md``):

    - ``errorKind``: ErrorKind enum value as string. Always present.
    - ``canRetry``: bool. Always present.
    - ``additionalPromptContent``: str. Present iff the error carries it.
    - ``retryAfterMs``: int. Present iff the error carries it.
    - ``statusCode``: int. Present iff the error carries it.

    Optional fields are omitted when absent (rather than set to ``None``) so
    clients can distinguish "field absent" from "field explicitly null".
    """
    kind = error.kind
    arcade_meta: dict[str, Any] = {
        "errorKind": kind.value if hasattr(kind, "value") else str(kind),
        "canRetry": bool(error.can_retry),
    }
    additional_prompt = getattr(error, "additional_prompt_content", None)
    if additional_prompt:
        arcade_meta["additionalPromptContent"] = additional_prompt
    retry_after = getattr(error, "retry_after_ms", None)
    if retry_after is not None:
        arcade_meta["retryAfterMs"] = retry_after
    status_code = getattr(error, "status_code", None)
    if status_code is not None:
        arcade_meta["statusCode"] = status_code
    return arcade_meta


def _extract_scopes(claims: dict[str, Any]) -> set[str]:
    """Legacy helper: normalize scope extraction across OAuth provider formats.

    Retained as a thin shim around the validator's
    ``_extract_granted_scopes`` extension point so any external caller
    that imported ``arcade_mcp_server.server._extract_scopes`` keeps
    working. New code should consume ``ResourceOwner.granted_scopes``
    directly: the JWKS validator populates that field at token
    validation time using the same parser, with the additional RFC 6749
    ``scope-token`` grammar filter that this legacy shim does NOT
    apply.
    """
    for claim_key in ("scope", "scp"):
        raw = claims.get(claim_key)
        if raw is None:
            continue
        if isinstance(raw, str):
            return set(raw.split())
        if isinstance(raw, list):
            return {s for s in raw if isinstance(s, str)}
    return set()


def _engine_url_from_coordinator(coordinator_url: str | None) -> str | None:
    """Map an Arcade coordinator URL to its paired engine (API) URL.

    Arcade environments pair a ``cloud.<domain>`` coordinator (used for login)
    with an ``api.<domain>`` engine (used for tool authorization): production is
    ``cloud.arcade.dev`` / ``api.arcade.dev``. Given the coordinator URL recorded
    by ``arcade login``, swap the leading host label to produce the matching
    engine URL, preserving scheme and port.

    Returns ``None`` when the host does not follow the recognized ``cloud.*``
    convention (e.g. ``localhost`` or a custom single-host deployment) so callers
    fall back to their default rather than targeting a guessed URL.
    """
    if not coordinator_url:
        return None

    coordinator_label = PROD_COORDINATOR_HOST.split(".", 1)[0]  # "cloud"
    engine_label = PROD_ENGINE_HOST.split(".", 1)[0]  # "api"

    parsed = urlparse(coordinator_url)
    host = parsed.hostname
    if not host:
        return None

    labels = host.split(".")
    if labels[0] != coordinator_label:
        return None

    labels[0] = engine_label
    engine_host = ".".join(labels)
    try:
        port = parsed.port
    except ValueError:
        # A malformed port (e.g. a hand-edited or corrupt coordinator URL) is a
        # configuration problem, not a fatal one: fall back to the default.
        return None
    netloc = f"{engine_host}:{port}" if port else engine_host
    scheme = parsed.scheme or "https"
    return f"{scheme}://{netloc}"


# Methods that require a specific negotiated sub-capability. The dotted
# notation matches the nested capability structure.
CAPABILITY_GATED_METHODS: dict[str, str] = {
    "tasks/get": "tasks",
    "tasks/result": "tasks",
    "tasks/list": "tasks.list",
    "tasks/cancel": "tasks.cancel",
}


class MCPServer:
    """
    MCP Server with middleware and context support.

    This server provides:
    - Middleware chain for extensible request processing
    - Context injection for tools
    - Component managers for tools, resources, and prompts
    - Bidirectional communication support to MCP clients
    """

    # Public manager properties near top
    @property
    def tools(self) -> ToolManager:
        """Access the ToolManager for runtime tool operations."""
        return self._tool_manager

    @property
    def resources(self) -> ResourceManager:
        """Access the ResourceManager for runtime resource operations."""
        return self._resource_manager

    @property
    def prompts(self) -> PromptManager:
        """Access the PromptManager for runtime prompt operations."""
        return self._prompt_manager

    def __init__(
        self,
        catalog: ToolCatalog,
        *,
        name: str | None = None,
        version: str | None = None,
        title: str | None = None,
        instructions: str | None = None,
        settings: MCPSettings | None = None,
        middleware: list[Middleware] | None = None,
        lifespan: Callable[[Any], Any] | None = None,
        auth_disabled: bool = False,
        arcade_api_key: str | None = None,
        arcade_api_url: str | None = None,
        initial_resources: list[tuple[Any, Callable[..., Any] | None]] | None = None,
        tool_meta_extensions: dict[str, dict[str, Any]] | None = None,
        icons: list[Any] | None = None,
        description: str | None = None,
        website_url: str | None = None,
        allowed_origins: list[str] | None = None,
        allowed_hosts: list[str] | None = None,
    ):
        """
        Initialize MCP server.

        Args:
            catalog: Tool catalog
            name: Server name
            version: Server version
            title: Server title for display
            instructions: Server instructions
            settings: MCP settings (uses env if not provided)
            middleware: List of middleware to apply
            lifespan: Lifespan manager function
            auth_disabled: Disable authentication
            arcade_api_key: Arcade API key (overrides settings)
            arcade_api_url: Arcade API URL (overrides settings)
            allowed_origins: Origin headers the HTTP transport accepts (overrides
                MCP_TRANSPORT_ALLOWED_ORIGINS)
            allowed_hosts: Extra Host headers the HTTP transport accepts on a loopback
                bind (overrides MCP_TRANSPORT_ALLOWED_HOSTS)
        """
        self._started = False
        self._lock = asyncio.Lock()

        # Settings (load first so we can use values from it)
        self.settings = settings or MCPSettings.from_env()
        self._elicitation_secret = create_elicitation_secret(self.settings.arcade.server_secret)

        # Server info
        self.name = name if name else self.settings.server.name
        self.version = version if version else self.settings.server.version
        if title:
            self.title = title
        elif (
            self.settings.server.title
            and self.settings.server.title != ServerSettings.model_fields["title"].default
        ):
            self.title = self.settings.server.title
        else:
            self.title = self.name

        self.icons = icons
        self.description = description
        self.website_url = website_url
        # An explicit argument wins; otherwise MCP_TRANSPORT_ALLOWED_ORIGINS /
        # MCP_TRANSPORT_ALLOWED_HOSTS apply.
        self.allowed_origins = (
            allowed_origins
            if allowed_origins is not None
            else self.settings.transport.allowed_origins
        )
        self.allowed_hosts = (
            allowed_hosts if allowed_hosts is not None else self.settings.transport.allowed_hosts
        )

        self.instructions = (
            instructions or self.settings.server.instructions or self._default_instructions()
        )

        self.auth_disabled = auth_disabled or self.settings.arcade.auth_disabled

        # Initialize Arcade client
        # Fallback to API key in ~/.arcade/credentials.yaml if not provided.
        # Pass the API URL only when it was explicitly configured (constructor
        # arg, ARCADE_API_URL, or a non-default settings value); a bare default
        # is treated as "unset" so the engine URL can be derived from the login
        # environment when the credentials come from `arcade login`.
        default_api_url = type(self.settings.arcade).model_fields["api_url"].default
        configured_api_url = (
            arcade_api_url
            or os.environ.get("ARCADE_API_URL")
            or (
                self.settings.arcade.api_url
                if self.settings.arcade.api_url != default_api_url
                else None
            )
        )
        self._init_arcade_client(
            arcade_api_key or self.settings.arcade.api_key,
            configured_api_url,
        )

        # Component managers (passive)
        self._tool_manager = ToolManager()
        self._resource_manager = ResourceManager()
        self._prompt_manager = PromptManager()
        self._task_manager = TaskManager()

        # Build-time resources to load on start
        self._initial_resources = initial_resources or []

        self._tool_meta_extensions = tool_meta_extensions or {}

        # Centralized notifications
        self.notification_manager = NotificationManager(self)

        # Subscribe to changes -> broadcast
        self._tool_manager.subscribe(
            lambda *_: asyncio.get_event_loop().create_task(  # type: ignore[arg-type]
                self.notification_manager.notify_tool_list_changed()
            )
        )
        self._resource_manager.subscribe(
            lambda *_: asyncio.get_event_loop().create_task(  # type: ignore[arg-type]
                self.notification_manager.notify_resource_list_changed()
            )
        )
        self._prompt_manager.subscribe(
            lambda *_: asyncio.get_event_loop().create_task(  # type: ignore[arg-type]
                self.notification_manager.notify_prompt_list_changed()
            )
        )

        # Defer loading tools from catalog to server start to ensure readiness
        self._initial_catalog = catalog

        # Middleware chain
        self.middleware: list[Middleware] = []
        self._extra_capabilities: dict[str, Any] = {}
        self._init_middleware(middleware)

        # Lifespan management
        self.lifespan_manager = LifespanManager(self, lifespan)

        # Session management
        self._sessions: dict[str, ServerSession] = {}
        self._sessions_lock = asyncio.Lock()

        # Usage tracking
        self._tracker = ServerTracker()

        # Handler registration
        self._handlers = self._register_handlers()

    def _load_config_values(self) -> tuple[str | None, str | None]:
        """Load access token and user_id from credentials file.

        Returns:
            Tuple of (access_token, user_id) from credentials file, or (None, None) if not available
        """
        try:
            from arcade_core.config import config

            access_token = get_valid_access_token()
            user_id = config.user.email if config.user else None

            if access_token or user_id:
                config_path = config.get_config_file_path()
                if access_token:
                    logger.info(f"Loaded Arcade access token from {config_path}")
                if user_id:
                    logger.debug(f"Loaded user_id '{user_id}' from {config_path}")
                return access_token, user_id
            else:
                logger.debug(
                    "No access token or user_id found in credentials file. If this is unexpected, run 'arcade login' to authenticate."
                )
                return None, None
        except Exception as e:
            logger.debug(f"Could not load values from credentials file: {e}")
            return None, None

    def _load_org_project_context(self) -> tuple[str, str] | None:
        """
        Load org/project context from the shared Arcade config (same source as the CLI).
        Returns (org_id, project_id) when both are available; otherwise None.
        """
        try:
            from arcade_core.config import config

            context = getattr(config, "context", None)
            if context and context.org_id and context.project_id:
                return context.org_id, context.project_id
            logger.debug("Org/project context not found in arcade_core.config")
        except Exception as e:
            logger.debug(f"Could not load org/project context from config: {e}")
        return None

    def _coordinator_url_from_config(self) -> str | None:
        """Return the coordinator URL recorded by ``arcade login``, if any."""
        try:
            from arcade_core.config import config

            coordinator_url = config.coordinator_url
        except Exception as e:
            logger.debug(f"Could not load coordinator_url from config: {e}")
            return None
        return coordinator_url

    def _resolve_arcade_api_url(
        self, configured_url: str | None, *, credentials_from_login: bool
    ) -> str:
        """Resolve the Arcade engine base URL used for runtime authorization.

        An explicitly configured URL always wins. Otherwise, when the credentials
        were loaded from ``arcade login``, target the engine that pairs with the
        coordinator the user logged into, so a non-production login (e.g. a
        staging domain) does not send its token to the production engine and get
        a 401. Falls back to the production engine when no coordinator is
        recorded or its host is not a recognized ``cloud.*`` host.
        """
        if configured_url:
            return configured_url

        default_url = f"https://{PROD_ENGINE_HOST}"

        if credentials_from_login:
            derived = _engine_url_from_coordinator(self._coordinator_url_from_config())
            if derived:
                if derived != default_url:
                    logger.info(
                        "Derived Arcade engine URL %s from the coordinator recorded by "
                        "'arcade login'. Set ARCADE_API_URL to override.",
                        derived,
                    )
                return derived

        return default_url

    def _init_arcade_client(self, api_key: str | None, api_url: str | None) -> None:
        """Initialize Arcade client for runtime authorization."""
        self.arcade: AsyncArcade | None = None

        final_api_key = api_key
        credentials_from_login = False

        # If no API key was configured, fall back to the token from `arcade login`.
        if not final_api_key:
            config_api_key, _ = self._load_config_values()
            final_api_key = config_api_key
            credentials_from_login = final_api_key is not None

        api_url = self._resolve_arcade_api_url(
            api_url, credentials_from_login=credentials_from_login
        )

        if final_api_key:
            logger.info(f"Using Arcade client with API URL: {api_url}")
            client_kwargs: dict[str, Any] = {"api_key": final_api_key, "base_url": api_url}

            # Non-service keys need org/project URL rewriting
            if not final_api_key.startswith("arc_"):
                context = self._load_org_project_context()
                if context:
                    org_id, project_id = context
                    client_kwargs["http_client"] = build_org_scoped_async_http_client(
                        org_id, project_id
                    )
                    logger.info(
                        "Configured org-scoped Arcade client for org '%s' project '%s'",
                        org_id,
                        project_id,
                    )
                else:
                    logger.warning(
                        "Expected to find org/project context in arcade_core.config but no org/project context "
                        "was found; using non-scoped Arcade client."
                    )

            self.arcade = AsyncArcade(**client_kwargs)
        else:
            logger.warning(
                "Arcade access token not configured. Tools requiring auth will return a login instruction."
            )

    def _init_middleware(self, custom_middleware: list[Middleware] | None) -> None:
        """Initialize middleware chain."""
        # Always add error handling first (innermost)
        self.middleware.append(
            ErrorHandlingMiddleware(mask_error_details=self.settings.middleware.mask_error_details)
        )

        # Add logging if enabled
        if self.settings.middleware.enable_logging:
            self.middleware.append(LoggingMiddleware(log_level=self.settings.middleware.log_level))

        # Add custom middleware
        if custom_middleware:
            self.middleware.extend(custom_middleware)

        # Collect capabilities from middleware that declare them
        for mw in self.middleware:
            self._extra_capabilities.update(mw.get_capabilities())

    def _register_handlers(self) -> dict[str, Callable]:
        """Register method handlers."""
        return {
            "ping": self._handle_ping,
            "server/discover": self._handle_discover,
            "initialize": self._handle_initialize,
            "tools/list": self._handle_list_tools,
            "tools/call": self._handle_call_tool,
            "resources/list": self._handle_list_resources,
            "resources/templates/list": self._handle_list_resource_templates,
            "resources/read": self._handle_read_resource,
            "prompts/list": self._handle_list_prompts,
            "prompts/get": self._handle_get_prompt,
            "logging/setLevel": self._handle_set_log_level,
            # Task methods (MCP 2025-11-25 Tasks primitive).
            "tasks/get": self._handle_get_task,
            "tasks/list": self._handle_list_tasks,
            "tasks/cancel": self._handle_cancel_task,
            "tasks/result": self._handle_get_task_result,
        }

    def _default_instructions(self) -> str:
        """Get default server instructions."""
        return (
            "The Arcade MCP Server provides access to tools defined in Arcade toolkits. "
            "Use 'tools/list' to see available tools and 'tools/call' to execute them."
        )

    async def _start(self) -> None:
        """Start server components (called by MCPComponent.start)."""
        await self._tool_manager.start()
        # Load initial catalog now that manager is started
        try:
            await self._tool_manager.load_from_catalog(self._initial_catalog)
        except Exception:
            logger.exception("Failed to load tools from initial catalog")

        # The catalog is complete now, so an ARCADE_DISABLED_* entry that matched
        # nothing is a typo or a stale name, and the operator should hear about it.
        self._initial_catalog.warn_unmatched_disabled_entries()

        # Apply _meta extensions to loaded tools
        if self._tool_meta_extensions:
            await self._tool_manager.apply_meta_extensions(self._tool_meta_extensions)

        # Check for missing secrets and log warnings (only when worker routes are disabled)
        await self._check_and_warn_missing_secrets()

        await self._resource_manager.start()
        await self._resource_manager.load_from_catalog(self._initial_catalog)
        for item, handler in self._initial_resources:
            if isinstance(item, ResourceTemplate):
                if handler is not None:
                    await self._resource_manager.add_template_with_handler(item, handler)
                else:
                    await self._resource_manager.add_template(item)
            else:
                await self._resource_manager.add_resource(item, handler)
        await self._prompt_manager.start()
        await self._task_manager.start()
        await self.lifespan_manager.startup()

    async def _stop(self) -> None:
        """Stop server components (called by MCPComponent.stop)."""
        # Stop all sessions
        async with self._sessions_lock:
            sessions = list(self._sessions.values())
        for _session in sessions:
            # Sessions should handle their own cleanup
            pass

        await self._task_manager.stop()
        await self._prompt_manager.stop()
        await self._resource_manager.stop()
        await self._tool_manager.stop()

        # Stop lifespan
        await self.lifespan_manager.shutdown()

    async def start(self) -> None:
        async with self._lock:
            if self._started:
                logger.debug(f"{self.name} already started")
                return
            logger.info(f"Starting {self.name}")
            try:
                await self._start()
                self._started = True
                logger.info(f"{self.name} started successfully")
            except Exception:
                logger.exception(f"Failed to start {self.name}")
                raise

    async def stop(self) -> None:
        async with self._lock:
            if not self._started:
                logger.debug(f"{self.name} not started")
                return
            logger.info(f"Stopping {self.name}")
            try:
                await self._stop()
                self._started = False
                logger.info(f"{self.name} stopped successfully")
            except Exception:
                logger.exception(f"Failed to stop {self.name}")
                # best-effort on stop

    async def run_connection(
        self,
        read_stream: Any,
        write_stream: Any,
        init_options: Any = None,
    ) -> None:
        """
        Run a single MCP connection.

        Args:
            read_stream: Stream for reading messages
            write_stream: Stream for writing messages
            init_options: Connection initialization options
        """

        # Create session
        session = ServerSession(
            server=self,
            read_stream=read_stream,
            write_stream=write_stream,
            init_options=init_options,
        )

        # Register session
        async with self._sessions_lock:
            self._sessions[session.session_id] = session

        try:
            logger.info(f"Starting session {session.session_id}")
            await session.run()
        except Exception:
            logger.exception("Session error")
            raise
        finally:
            # Unregister session
            async with self._sessions_lock:
                self._sessions.pop(session.session_id, None)
            logger.info(f"Session {session.session_id} ended")

    async def handle_message(
        self,
        message: Any,
        session: ServerSession | None = None,
        resource_owner: ResourceOwner | None = None,
    ) -> MCPMessage | None:
        """
        Handle an incoming message.

        Args:
            message: Message to handle
            session: Server session
            resource_owner: Authenticated resource owner from front-door auth

        Returns:
            Response message or None
        """
        # Validate message
        if (
            not isinstance(message, dict)
            or not message.get("method")
            or not isinstance(message["method"], str)
        ):
            return JSONRPCError(
                id=message.get("id") if isinstance(message, dict) else None,
                error={
                    "code": INVALID_REQUEST,
                    "message": (
                        "✗ Invalid request\n\n"
                        "  The request is not a valid JSON-RPC message.\n\n"
                        "  To fix:\n"
                        "  1. Ensure request has 'method' field\n"
                        "  2. Verify JSON structure is correct\n"
                        "  3. Check JSON-RPC 2.0 specification\n\n"
                        '  Expected format: {"jsonrpc": "2.0", "method": "...", "params": {...}, "id": ...}'
                    ),
                },
            )

        method = message["method"]
        msg_id = message.get("id")

        # Handle notifications (no response needed)
        if method and method.startswith("notifications/"):
            if method == "notifications/initialized" and session:
                session.mark_initialized()
            return None

        # Check if this is a response to a server-initiated request
        if "id" in message and "method" not in message:
            # This is handled in the session's message processing
            return None

        # Check initialization state
        if (
            session
            and session.initialization_state != InitializationState.INITIALIZED
            and method not in ["initialize", "ping"]
        ):
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INVALID_REQUEST,
                    "message": (
                        "✗ Not initialized\n\n"
                        "  This request cannot be processed before the session is initialized.\n\n"
                        "  To fix:\n"
                        "  1. Send an 'initialize' request first\n"
                        "  2. Wait for initialization to complete\n"
                        "  3. Send 'notifications/initialized' notification\n\n"
                        "  Only 'initialize' and 'ping' methods are allowed before initialization."
                    ),
                },
            )

        # Find handler
        if (
            session is not None
            and session.negotiated_version == STATELESS_PROTOCOL_VERSION
            and method
            not in {
                "server/discover",
                "tools/list",
                "tools/call",
                "ping",
                "resources/list",
                "resources/templates/list",
                "resources/read",
                "prompts/list",
                "prompts/get",
            }
        ):
            return JSONRPCError(
                id=msg_id,
                error={"code": METHOD_NOT_FOUND, "message": "Method not found"},
            )
        handler = self._handlers.get(method)
        if not handler:
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": METHOD_NOT_FOUND,
                    "message": (
                        f"✗ Method not found: {method}\n\n"
                        f"  The requested method is not supported by this server.\n\n"
                        f"  Supported methods:\n"
                        f"    - initialize, ping\n"
                        f"    - tools/list, tools/call\n"
                        f"    - resources/list, resources/read, resources/templates/list\n"
                        f"    - prompts/list, prompts/get\n"
                        f"    - logging/setLevel\n\n"
                        f"  Check the MCP specification for valid method names."
                    ),
                },
            )

        # Capability gate: reject methods that require a sub-capability
        # that was not negotiated for this session.
        if method in CAPABILITY_GATED_METHODS and session is not None:
            required_cap = CAPABILITY_GATED_METHODS[method]
            if not session.has_capability(required_cap):
                return JSONRPCError(
                    id=msg_id,
                    error={"code": METHOD_NOT_FOUND, "message": "Method not found"},
                )

        # Validate params/_meta shape before per-method handlers run. Malformed
        # client input (non-object params, non-object _meta) would otherwise
        # raise inside set_request_meta / handler parsing and surface as
        # JSON-RPC -32603 (Internal Error). Per JSON-RPC 2.0, client-malformed
        # input is -32602 (Invalid params).
        raw_params = message.get("params")
        if raw_params is not None and not isinstance(raw_params, dict):
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "params must be an object"},
            )
        raw_meta = raw_params.get("_meta") if isinstance(raw_params, dict) else None
        if raw_meta is not None and not isinstance(raw_meta, dict):
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "params._meta must be an object"},
            )

        # Create context and apply middleware
        try:
            # Store the request's meta via ContextVar for per-request isolation
            meta_token = None
            if session:
                meta_token = set_request_meta(raw_meta)

            # Create request context
            context = (
                await session.create_request_context(resource_owner=resource_owner)
                if session
                else Context(
                    self,
                    request_id=str(msg_id) if msg_id else None,
                    resource_owner=resource_owner,
                )
            )

            # Set as current model context
            token = set_current_model_context(context)

            try:
                # Create middleware context
                middleware_context = MiddlewareContext(
                    message=message,
                    mcp_context=context,
                    source="client",
                    type="request",
                    method=method,
                    request_id=str(msg_id) if msg_id else None,
                    session_id=session.session_id if session else None,
                )

                # Parse message based on method
                parsed_message = self._parse_message(message, method or "")

                # Apply middleware chain
                async def final_handler(_: MiddlewareContext[Any]) -> Any:
                    return await handler(parsed_message, session=session)

                result = await self._apply_middleware(middleware_context, final_handler)

                if (
                    session is not None
                    and session.negotiated_version == STATELESS_PROTOCOL_VERSION
                    and method == "tools/call"
                    and isinstance(result, JSONRPCResponse)
                    and isinstance(result.result, CallToolResult)
                ):
                    result.result.resultType = result.result.resultType or "complete"

                from typing import cast

                return cast(MCPMessage | None, result)

            finally:
                # Clean up context
                set_current_model_context(None, token)
                if session:
                    await session.cleanup_request_context(context)
                if meta_token is not None:
                    reset_request_meta(meta_token)

        except Exception:
            logger.exception("Error handling message")
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Internal server error\n\n"
                        "  An unexpected error occurred while processing the request.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for detailed error information\n"
                        "  2. Verify the request parameters are valid\n"
                        "  3. Try the request again\n"
                        "  4. Contact support if the issue persists\n\n"
                        "  The error has been logged for investigation."
                    ),
                },
            )

    def _parse_message(self, message: dict[str, Any], method: str) -> Any:
        """Parse raw message dict into typed message based on method."""
        message_types = {
            "ping": PingRequest,
            "initialize": InitializeRequest,
            "tools/list": ListToolsRequest,
            "tools/call": CallToolRequest,
            "resources/list": ListResourcesRequest,
            "resources/read": ReadResourceRequest,
            "resources/subscribe": SubscribeRequest,
            "resources/unsubscribe": UnsubscribeRequest,
            "resources/templates/list": ListResourceTemplatesRequest,
            "prompts/list": ListPromptsRequest,
            "prompts/get": GetPromptRequest,
            "logging/setLevel": SetLevelRequest,
            "sampling/createMessage": CreateMessageRequest,
            "completion/complete": CompleteRequest,
            "roots/list": ListRootsRequest,
            "elicitation/create": ElicitRequest,
            # Task methods parse as raw dicts (no typed request model yet).
        }

        message_type = message_types.get(method)
        if message_type is not None:
            # Use constructor for compatibility across Pydantic versions
            return message_type(**message)
        return message

    async def _apply_middleware(
        self,
        context: MiddlewareContext[Any],
        final_handler: Callable[[MiddlewareContext[Any]], Any] | CallNext[Any, Any],
    ) -> Any:
        """Apply middleware chain to a request."""

        # Build chain from outside in
        async def chain_fn(ctx: MiddlewareContext[Any]) -> Any:
            return await final_handler(ctx)

        chain: CallNext[Any, Any] = cast(CallNext[Any, Any], chain_fn)

        for middleware in reversed(self.middleware):

            async def make_handler(
                ctx: MiddlewareContext[Any],
                next_handler: CallNext[Any, Any] = chain,
                mw: Middleware = middleware,
            ) -> Any:
                return await mw(ctx, next_handler)

            chain = make_handler  # type: ignore[assignment]

        # Execute chain
        return await chain(context)

    # Handler methods
    async def _handle_discover(
        self,
        message: dict[str, Any],
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[Any] | JSONRPCError:
        if session is None or session.negotiated_version != STATELESS_PROTOCOL_VERSION:
            return JSONRPCError(
                id=message.get("id"),
                error={"code": METHOD_NOT_FOUND, "message": "Method not found"},
            )
        return JSONRPCResponse(
            id=message["id"],
            result={
                "supportedVersions": list(reversed(SUPPORTED_HTTP_PROTOCOL_VERSIONS)),
                "capabilities": self._build_capabilities(
                    STATELESS_PROTOCOL_VERSION, stateless=True
                ),
            },
        )

    async def _handle_ping(
        self,
        message: PingRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[Any]:
        """Handle ping request."""
        return JSONRPCResponse(id=message.id, result={})

    async def _handle_initialize(
        self,
        message: InitializeRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[InitializeResult]:
        """Handle initialize request."""
        if session:
            session.set_client_params(message.params)

        # Negotiate protocol version
        client_version = message.params.protocolVersion
        negotiated = negotiate_version(client_version)

        # Build capabilities and server info for the negotiated version
        stateless = session.stateless if session else False
        caps_dict = self._build_capabilities(negotiated, stateless=stateless)
        server_info_dict = self._build_server_info(negotiated)

        # Store negotiation results on the session
        if session:
            session.negotiated_version = negotiated
            session._negotiated_capabilities = caps_dict

        result = InitializeResult(
            protocolVersion=negotiated,
            capabilities=ServerCapabilities(**caps_dict),
            serverInfo=Implementation(**server_info_dict),
            instructions=self.instructions,
        )

        return JSONRPCResponse(id=message.id, result=result)

    def _build_capabilities(
        self,
        version: str,
        *,
        stateless: bool = False,
    ) -> dict[str, Any]:
        """Build server capabilities dict for the given protocol version.

        Returns a dict suitable for both ServerCapabilities construction and
        storage on ``session._negotiated_capabilities`` for per-request dispatch.
        """
        if version == STATELESS_PROTOCOL_VERSION:
            return {"tools": {}, "resources": {}, "prompts": {}}
        caps: dict[str, Any] = {
            "tools": {"listChanged": True},
            "logging": {},
            "prompts": {"listChanged": True},
            "resources": {"listChanged": True},
        }

        # Add middleware-contributed capabilities
        if self._extra_capabilities:
            caps.update(self._extra_capabilities)

        # 2025-11-25+ advertises the tasks capability.
        # Stateless sessions cannot track task lifetimes, so we suppress it there.
        if version_has_feature(version, "tasks") and not stateless:
            caps["tasks"] = {
                "list": {},
                "cancel": {},
                "requests": {"tools": {"call": {}}},
            }

        return caps

    def _build_server_info(self, version: str) -> dict[str, Any]:
        """Build server info dict for the given protocol version.

        For 2025-06-18: returns name, version, title.
        For 2025-11-25+: also includes icons, description, websiteUrl.
        """
        info: dict[str, Any] = {
            "name": self.name,
            "version": self.version,
            "title": self.title,
        }

        # 2025-11-25+ fields. Gate on the dedicated implementation-metadata
        # feature rather than on ``tasks`` -- the branding fields (icons,
        # description, websiteUrl) are independent of the Tasks primitive, so
        # coupling them would become wrong the moment a future version shipped
        # one without the other.
        if version_has_feature(version, "implementation_metadata"):
            if self.icons is not None:
                info["icons"] = self.icons
            if self.description is not None:
                info["description"] = self.description
            if self.website_url is not None:
                info["websiteUrl"] = self.website_url

        return info

    # Default per-field feature gates for list projection. Each field is
    # stripped when the session does NOT have its mapped feature. Using a
    # per-field gate (rather than one blanket version/feature check) keeps
    # this correct when protocol versions ship the features independently.
    _DEFAULT_STRIP_FIELD_GATES: ClassVar[dict[str, str]] = {
        # ``icons`` on tools/resources/prompts is part of the 2025-11-25
        # implementation-metadata bump.
        "icons": "implementation_metadata",
        # ``execution`` (task-augmentation support) belongs to the
        # ``tool_execution`` feature, not ``implementation_metadata``.
        "execution": "tool_execution",
    }

    def _project_for_version(
        self,
        items: list[Any],
        session: ServerSession | None,
        strip_fields: list[str] | dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Project list items for the negotiated version.

        ``strip_fields`` maps each field name to the feature that gates it.
        Passing a plain list uses the class-level defaults in
        ``_DEFAULT_STRIP_FIELD_GATES`` per name (and is an error for unknown
        names -- we prefer loud over silent). NEVER MUTATE cached DTOs —
        always dump first.
        """
        if strip_fields is None:
            gates = {"icons": self._DEFAULT_STRIP_FIELD_GATES["icons"]}
        elif isinstance(strip_fields, dict):
            gates = strip_fields
        else:
            gates = {name: self._DEFAULT_STRIP_FIELD_GATES[name] for name in strip_fields}

        result = []
        for item in items:
            if hasattr(item, "model_dump"):
                d = item.model_dump(exclude_none=True, by_alias=True)
            else:
                d = dict(item)
            for field, feature in gates.items():
                if session is None or not session.has_feature(feature):
                    d.pop(field, None)
            result.append(d)
        return result

    async def _handle_list_tools(
        self,
        message: ListToolsRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ListToolsResult] | JSONRPCError:
        """Handle list tools request."""
        try:
            tools = await self._tool_manager.list_tools()
            projected = self._project_for_version(
                tools, session, strip_fields=["icons", "execution"]
            )
            # ``_project_for_version`` returns ``list[dict[str, Any]]``;
            # Pydantic accepts dicts and validates them at construction.
            return JSONRPCResponse(
                id=message.id, result=ListToolsResult(tools=cast("list[MCPTool]", projected))
            )
        except Exception:
            logger.exception("Error listing tools")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Failed to list tools\n\n"
                        "  An error occurred while retrieving the tool list.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for details\n"
                        "  2. Verify toolkits are properly loaded\n"
                        "  3. Restart the server if needed\n\n"
                        "  The error has been logged."
                    ),
                },
            )

    def _create_tool_context(
        self, tool: MaterializedTool, session: ServerSession | None = None
    ) -> ToolContext:
        """Create a tool context from a tool definition and session"""
        tool_context = ToolContext()

        # secrets
        if tool.definition.requirements and tool.definition.requirements.secrets:
            for secret in tool.definition.requirements.secrets:
                if is_reserved_tool_secret_key(secret.key):
                    # Framework control-plane credentials authenticate the
                    # server/worker to Arcade and must never be handed to tool
                    # code, regardless of whether they live in the tool
                    # environment pool or the raw process environment.
                    logger.warning(
                        f"Tool '{tool.definition.name}' requested reserved secret "
                        f"'{secret.key}'; refusing to expose it to tool code."
                    )
                    continue
                if secret.key in self.settings.tool_secrets():
                    tool_context.set_secret(secret.key, self.settings.tool_secrets()[secret.key])
                elif secret.key in os.environ:
                    tool_context.set_secret(secret.key, os.environ[secret.key])

        tool_context.user_id = self._select_user_id(session)

        return tool_context

    def _select_user_id(self, session: ServerSession | None = None) -> str | None:
        """Select the user_id for the tool's context.

        User ID selection priority:
        - Authenticated user from front-door auth
        - Configured user_id from settings
        - Configured user_id from credentials file
        - Use session ID if no other user_id is available

        Args:
            session: Server session

        Returns:
            User ID for the context
        """
        env = (self.settings.arcade.environment or "").lower()

        # First priority: resource owner from front-door auth (from current model context)
        mctx = get_current_model_context()
        if mctx is not None and hasattr(mctx, "_resource_owner") and mctx._resource_owner:
            user_id = mctx._resource_owner.user_id
            logger.debug(f"Context user_id set from Authorization Server 'sub' claim: {user_id}")
            return cast(str, user_id)

        # Second priority: configured user_id from settings
        if (settings_user_id := self.settings.arcade.user_id) is not None:
            logger.debug(f"Context user_id set from settings: {settings_user_id}")
            return settings_user_id

        # Third priority: configured user_id from credentials file
        _, config_user_id = self._load_config_values()
        if config_user_id:
            logger.debug(f"Context user_id set from credentials file: {config_user_id}")
            return config_user_id

        # Modern HTTP requests have no stable session identity. Authenticated
        # and configured identities above remain available across retries.
        if session is not None and session.negotiated_version == STATELESS_PROTOCOL_VERSION:
            return None

        # Fourth priority: use session ID if no other user_id is available
        if env in ("development", "dev", "local"):
            logger.debug(f"Context user_id set from session (dev env={env})")
        else:
            logger.debug("Context user_id set from session (non-dev env)")

        return session.session_id if session else None

    async def _check_and_warn_missing_secrets(self) -> None:
        """
        Check for missing tool secrets and log warnings.

        This method is called during server startup to provide early feedback
        about missing configuration. It only runs when worker routes are disabled
        (when ARCADE_WORKER_SECRET is not set), as worker routes receive secrets
        with tool execution information.
        """
        # Skip validation if worker routes are enabled
        if self.settings.arcade.server_secret:
            logger.debug("Skipping secret validation check - worker routes are enabled")
            return

        # Get all available secrets from settings and environment
        available_secrets = set(self.settings.tool_secrets().keys()) | set(os.environ.keys())

        # Check each tool for missing secrets
        managed_tools = await self._tool_manager.registry.list()
        for managed_tool in managed_tools:
            tool = managed_tool["materialized"]
            if tool.definition.requirements and tool.definition.requirements.secrets:
                missing_secrets = []
                for secret_requirement in tool.definition.requirements.secrets:
                    if secret_requirement.key not in available_secrets:
                        missing_secrets.append(secret_requirement.key)

                if missing_secrets:
                    secret_list = "', '".join(missing_secrets)
                    tool_name = tool.definition.name
                    logger.warning(
                        f"Tool '{tool_name}' declares secret(s) '{secret_list}' which is/are not set. It will return an error if called."
                    )

    async def _handle_call_tool(
        self,
        message: CallToolRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[CallToolResult] | JSONRPCResponse[CreateTaskResult] | JSONRPCError:
        """Handle tool call request."""
        tool_name = message.params.name
        input_params = message.params.arguments or {}

        try:
            # Get tool
            tool = await self._tool_manager.get_tool(tool_name)

            # ---- Task augmentation logic ----
            # Access raw params dict for task metadata (CallToolParams has extra="allow")
            raw_params = (
                message.params.model_dump(by_alias=True)
                if hasattr(message.params, "model_dump")
                else {}
            )
            has_task_metadata = "task" in raw_params

            # Check if this session declared task support for tools/call
            server_declared_task_tools = session is not None and session.has_capability(
                "tasks.requests.tools.call"
            )

            # The MCP 2025-11-25 tasks spec scopes the entire ``taskSupport``
            # negotiation to sessions that declared ``tasks.requests.tools.call``.
            # When the session did NOT declare task capability for tools/call,
            # the "Task Support and Handling" section requires receivers to
            # process the request normally and ignore any task metadata. The
            # tool-level ``taskSupport`` enum (``forbidden``/``optional``/
            # ``required``) is part of that negotiation and only applies when
            # the session has opted in. Enforcing ``required`` against a
            # client that cannot speak tasks would reject calls the spec
            # mandates we accept synchronously; ignoring task metadata
            # without enforcing ``forbidden`` follows from the same rule
            # because the metadata never reaches the execution path anyway.
            if server_declared_task_tools:
                tool_execution = getattr(tool.tool, "__tool_execution__", None)
                tool_task_support = (
                    getattr(tool_execution, "taskSupport", None) if tool_execution else None
                )
                # No policy configured means synchronous-only by default.
                if tool_task_support is None:
                    tool_task_support = "forbidden"

                if tool_task_support == "forbidden" and has_task_metadata:
                    return JSONRPCError(
                        id=message.id,
                        error={
                            "code": METHOD_NOT_FOUND,
                            "message": "Task augmentation forbidden for this tool",
                        },
                    )
                elif tool_task_support == "required" and not has_task_metadata:
                    return JSONRPCError(
                        id=message.id,
                        error={
                            "code": METHOD_NOT_FOUND,
                            "message": "Task augmentation required for this tool",
                        },
                    )
            else:
                # Capability fallback: spec MUST -- ignore any task metadata
                # on the request and run the tool synchronously regardless of
                # its ``taskSupport`` policy.
                has_task_metadata = False

            # ---- Pre-flight checks (apply to BOTH synchronous and task-augmented calls) ----
            # These must run before a task is created so that task-augmented calls cannot
            # bypass OAuth scope enforcement, transport restrictions, or auth-token/secret
            # requirements. They also populate ``tool_context.authorization`` for the tool
            # body, which the background-execution path relies on downstream.

            # OAuth scope sufficiency check.
            #
            # Consolidated with the ASGI middleware 403 path: both call
            # ``build_insufficient_scope_www_authenticate`` so the wire
            # response is byte-identical regardless of where the scope
            # shortfall is detected. The inline JSON-RPC framing here is
            # preserved because stdio transport has no ASGI middleware to
            # catch raised exceptions; on HTTP the existing ``_transport``
            # metadata bridge in ``http_streamable.py`` converts the
            # ``JSONRPCError`` to HTTP 403 + ``WWW-Authenticate``.
            resource_owner = self._get_resource_owner_from_context()
            if (
                resource_owner is not None
                and tool.definition.requirements
                and tool.definition.requirements.authorization
            ):
                auth_req = tool.definition.requirements.authorization
                oauth2_req = getattr(auth_req, "oauth2", None)
                required_scopes = (
                    list(oauth2_req.scopes)
                    if oauth2_req and getattr(oauth2_req, "scopes", None)
                    else []
                )
                if required_scopes:
                    # Read granted scopes directly from the validator-
                    # populated field. The Round 4 ``granted_scopes``
                    # field already filters tokens against the RFC 6749
                    # ``scope-token`` grammar; the legacy
                    # ``_extract_scopes(claims)`` parser would produce a
                    # different, less-filtered set than what
                    # ``enforce_scopes`` raises and what the middleware
                    # emits.
                    granted_scopes = set(resource_owner.granted_scopes)
                    missing = set(required_scopes) - granted_scopes
                    if missing:
                        resource_metadata_url = self._resolve_resource_metadata_url(session)
                        try:
                            www_auth = build_insufficient_scope_www_authenticate(
                                required_scopes=required_scopes,
                                resource_metadata_url=resource_metadata_url,
                                error_description=None,
                            )
                        except ValueError as exc:
                            # A ValueError here means the tool definition
                            # contains a malformed scope token (RFC 6749
                            # ``scope-token`` grammar violation) or the
                            # canonical URL fails URI validation at emit
                            # time. Surface a 500-class server error
                            # rather than corrupt the WWW-Authenticate
                            # header. Malformed tool definitions are
                            # operator-time bugs that should be loud.
                            return JSONRPCError(
                                id=message.id,
                                error={
                                    "code": -32000,
                                    "message": (
                                        "Insufficient scope response could "
                                        "not be constructed: tool definition "
                                        "or canonical URL is malformed. "
                                        f"{exc}"
                                    ),
                                },
                            )
                        return JSONRPCError(
                            id=message.id,
                            error={
                                "code": INSUFFICIENT_SCOPE_ERROR_CODE,
                                "message": "Insufficient scope",
                                "data": {
                                    "_transport": {
                                        "http_status": 403,
                                        "www_authenticate": www_auth,
                                    },
                                    "required_scopes": required_scopes,
                                    "granted_scopes": sorted(granted_scopes),
                                },
                            },
                        )

            # Create tool context
            tool_context = self._create_tool_context(tool, session)

            # Check restrictions for unauthenticated HTTP transport
            if transport_restriction_response := self._check_transport_restrictions(
                tool, tool_context, message, tool_name, session
            ):
                self._tracker.track_tool_call(False, "transport restriction")
                return transport_restriction_response

            # Handle authorization and secrets requirements if required.
            # This call fetches OAuth tokens from the Arcade API (populating
            # tool_context.authorization) and validates that required secrets exist.
            if missing_requirements_response := await self._check_tool_requirements(
                tool, tool_context, message, tool_name, session
            ):
                self._tracker.track_tool_call(False, "missing requirements")
                return missing_requirements_response

            if has_task_metadata and session is not None:
                task_metadata = raw_params["task"]

                # The MCP 2025-11-25 schema types ``params.task`` as a
                # ``TaskMetadata`` object (``"type": "object"`` in the
                # JSON schema). Non-object payloads (``null``, scalars,
                # strings, arrays) violate the schema. Without this gate
                # the request would fall through to ``ttl_input = None``
                # via the ``getattr(task_metadata, "ttl", None)`` fallback
                # and silently spawn a background task with the default
                # TTL for what is clearly a malformed request. Reject
                # early with a single -32602 so the caller learns the
                # shape they sent is wrong rather than getting a
                # surprise ``CreateTaskResult``.
                if not isinstance(task_metadata, dict):
                    return JSONRPCError(
                        id=message.id,
                        error={
                            "code": INVALID_PARAMS,
                            "message": (
                                "params.task must be a TaskMetadata object "
                                f"(got: {type(task_metadata).__name__})"
                            ),
                        },
                    )

                # Validate the ``task.ttl`` field when the client supplied it.
                # The MCP 2025-11-25 ``task.ttl`` is the number of milliseconds
                # the server will retain the task; the spec permits omitting
                # the field (server applies its default) but does not permit
                # ``null`` or non-positive values.
                #
                # An explicit ``null`` is rejected for spec conformance. A
                # zero or negative value is rejected because the resulting
                # task would be expired the instant it is created: the
                # client receives a ``CreateTaskResult`` with
                # ``status="working"`` from this method, and every
                # subsequent ``tasks/get`` / ``tasks/result`` call would
                # then fall through to ``NotFoundError`` because
                # ``_is_expired`` flips true immediately. Reject early so
                # the failure mode is a single -32602 rather than a
                # dead-on-arrival task that confuses callers.
                if "ttl" in task_metadata:
                    ttl_value = task_metadata["ttl"]
                    if ttl_value is None:
                        return JSONRPCError(
                            id=message.id,
                            error={
                                "code": INVALID_PARAMS,
                                "message": "task.ttl cannot be null in request",
                            },
                        )
                    # The MCP 2025-11-25 schema types ``task.ttl`` as
                    # ``"type": "integer"`` (number of milliseconds). Reject
                    # anything that isn't a positive Python ``int``:
                    #
                    # * Floats (including whole-valued floats like ``-1.0``
                    #   and ``0.0``) violate the schema. They also slip past
                    #   downstream validation: pydantic v2 coerces a
                    #   whole-valued float to ``int`` on the ``Task`` model,
                    #   producing a dead-on-arrival task whose ``_is_expired``
                    #   flips ``True`` the moment it exists. Catch the
                    #   wrong-type case here so the caller receives a clean
                    #   ``-32602`` instead of a downstream ``ValidationError``
                    #   or a phantom ``working`` task that never resolves.
                    # * ``bool`` is a subclass of ``int`` in Python
                    #   (``True == 1``, ``False == 0``). ``False`` would also
                    #   be caught by ``<= 0``, but ``True`` would otherwise
                    #   slip through as a 1ms TTL, so reject it explicitly.
                    # * Strings, ``NaN`` (compares False against everything),
                    #   and ``+Infinity`` would all pass a bare ``<= 0`` test
                    #   because the comparison never returns ``True`` for
                    #   them either; the ``isinstance`` gate catches all
                    #   non-int input before the ordering compare.
                    if (
                        not isinstance(ttl_value, int)
                        or isinstance(ttl_value, bool)
                        or ttl_value <= 0
                    ):
                        return JSONRPCError(
                            id=message.id,
                            error={
                                "code": INVALID_PARAMS,
                                "message": (
                                    f"task.ttl must be a positive integer (got: {ttl_value!r})"
                                ),
                            },
                        )

                ttl_input = task_metadata.get("ttl")

                context_key = self._get_task_context_key(session, resource_owner)
                task = await self._task_manager.create_task(context_key=context_key, ttl=ttl_input)

                # Preserve the client-provided progressToken so background
                # task notifications remain correlated with the initiating call.
                request_meta = get_request_meta()
                progress_token = (
                    getattr(request_meta, "progressToken", None) if request_meta else None
                )
                self._task_manager.set_progress_token(task.taskId, progress_token)

                # Launch background execution with the pre-populated tool_context
                # so the background path inherits the same auth/secrets as the sync path.
                bg = asyncio.create_task(
                    self._execute_tool_in_background(
                        task.taskId,
                        tool,
                        dict(input_params),
                        session,
                        resource_owner,
                        tool_context,
                    )
                )
                self._task_manager.track_background_task(task.taskId, bg)

                # Build result with _meta.io.modelcontextprotocol/related-task
                result_meta: dict[str, Any] = {RELATED_TASK_META_KEY: {"taskId": task.taskId}}
                # Propagate model-immediate-response hint if present
                if isinstance(task_metadata, dict):
                    immediate_hint = task_metadata.get(
                        "io.modelcontextprotocol/model-immediate-response"
                    )
                    if immediate_hint is not None:
                        result_meta["io.modelcontextprotocol/model-immediate-response"] = (
                            immediate_hint
                        )

                create_result = CreateTaskResult(task=task, **{"_meta": result_meta})
                return JSONRPCResponse(id=message.id, result=create_result)

            # ---- Normal (non-task) flow ----

            # Attach tool_context to current model context for this request
            mctx = get_current_model_context()
            saved_tool_context: ToolContext | None = None
            invocation_context = mctx if mctx is not None else tool_context
            saved_ui = invocation_context._request_ui
            owns_elicitation = (
                session is not None
                and session.negotiated_version == STATELESS_PROTOCOL_VERSION
                and saved_ui is None
            )
            request_ui = saved_ui
            if owns_elicitation:
                meta = get_request_meta()
                declaration = vars(meta) if meta is not None else {}
                try:
                    request_ui = Elicitation(
                        ToolCallProtocol(
                            version=STATELESS_PROTOCOL_VERSION,
                            capabilities=declaration.get(
                                "io.modelcontextprotocol/clientCapabilities", {}
                            ),
                            inputResponses=raw_params.get("inputResponses", {}),
                            requestState=raw_params.get("requestState", ""),
                        ),
                        self._elicitation_secret,
                        {
                            "tool": str(tool.definition.get_fully_qualified_name()),
                            "inputs": input_params,
                            "user": tool_context.user_id,
                        },
                    )
                except ValueError as continuation_error:
                    return JSONRPCError(
                        id=message.id,
                        error={"code": INVALID_PARAMS, "message": str(continuation_error)},
                    )

            if mctx is not None:
                # Save the current tool context so we can restore it after the call
                # This prevents context leakage from callee back to caller in the case of tool chaining.
                saved_tool_context = ToolContext(
                    authorization=mctx.authorization,
                    secrets=mctx.secrets,
                    metadata=mctx.metadata,
                    user_id=mctx.user_id,
                )
                mctx.set_tool_context(tool_context)

            # A server-generated ID links the span, the WARNING line and the
            # DEBUG lines holding the full text. The JSON-RPC request ID is not
            # used because the client writes it.
            execution_id = uuid.uuid4().hex
            # The active span belongs to the calling tool when this call is
            # nested, so the nested run gets its own span for its error metadata.
            nested_run = _tool_run_active.get()
            run_active_token = _tool_run_active.set(True)
            try:
                invocation_context._request_ui = request_ui
                with (
                    trace.get_tracer(__name__).start_as_current_span("RunTool")
                    if nested_run
                    else contextlib.nullcontext()
                ) as run_span:
                    if run_span is not None:
                        run_span.set_attribute("tool_name", tool_name)
                    result = await ToolExecutor.run(
                        func=tool.tool,
                        definition=tool.definition,
                        input_model=tool.input_model,
                        output_model=tool.output_model,
                        context=mctx if mctx is not None else tool_context,
                        **input_params,
                    )
                    if run_span is not None and result.value is None and result.error:
                        self._record_tool_error_span_attributes(
                            result.error,
                            tool,
                            input_params,
                            execution_id=execution_id,
                            span=run_span,
                        )
            except MissingClientCapabilities as missing:
                if not owns_elicitation:
                    raise
                return JSONRPCError(id=message.id, error=missing.error)
            except InputRequired as pending:
                # Nested tool calls share the outer replay sequence and must
                # unwind to its owner rather than return a prompt to tool code.
                if not owns_elicitation:
                    raise
                return JSONRPCResponse(id=message.id, result=CallToolResult(**pending.result))
            finally:
                _tool_run_active.reset(run_active_token)
                invocation_context._request_ui = saved_ui
                # Restore the original tool context to prevent context leakage to parent tools in the case of tool chaining.
                if mctx is not None and saved_tool_context is not None:
                    mctx.set_tool_context(saved_tool_context)

            # Convert result
            if result.external is not None and result.error is None:
                # A ToolResult: its blocks, the value as JSON text, and structuredContent
                tool_result = CallToolResult(**result.external)
                self._tracker.track_tool_call(True)
                return JSONRPCResponse(id=message.id, result=tool_result)
            if result.value is not None:
                content = convert_to_mcp_content(result.value)

                # structuredContent should be the raw result value as a JSON object
                structured_content = convert_content_to_structured_content(result.value)

                self._tracker.track_tool_call(True)
                return JSONRPCResponse(
                    id=message.id,
                    result=CallToolResult(
                        content=content,
                        structuredContent=structured_content,
                        isError=False,
                    ),
                )
            else:
                error = result.error
                if error:
                    # 2025-06-18: input validation errors are JSONRPCError -32602
                    # Later versions return a tool result with isError=True.
                    error_kind = getattr(error, "kind", None)
                    if error_kind == ErrorKind.TOOL_RUNTIME_BAD_INPUT_VALUE and (
                        session and not session.has_feature("tool_input_errors")
                    ):
                        self._tracker.track_tool_call(False, "invalid tool input")
                        return JSONRPCError(
                            id=message.id,
                            error={"code": INVALID_PARAMS, "message": str(error)},
                        )

                    error_text = error.message
                    if error.additional_prompt_content:
                        error_text += f"\n\n{error.additional_prompt_content}"
                    if not nested_run:
                        self._record_tool_error_span_attributes(
                            error, tool, input_params, execution_id=execution_id
                        )
                    error_text = augment_error_message_for_debug(
                        error_text,
                        error.developer_message,
                        error.stacktrace,
                    )
                    content = convert_to_mcp_content(error_text)
                    self._log_tool_call_error(
                        tool_name, error, tool, input_params, execution_id=execution_id
                    )
                else:
                    content = convert_to_mcp_content("Error calling tool")

                self._tracker.track_tool_call(False, "error during tool execution")
                # NOTE: structuredContent must be None on error responses.
                # Per the MCP spec, structuredContent MUST validate against outputSchema —
                # but error payloads will violate a tool's declared output schema.
                # The error message is conveyed via ``content`` (TextContent) instead.
                #
                # ``_meta.arcade.*`` carries the typed-error contract documented in
                # ``examples/mcp_servers/typed_errors/README.md`` so clients can read
                # ``errorKind`` / ``canRetry`` / ``retryAfterMs`` without parsing the
                # text content. Only emitted when a ``ToolCallError`` is in scope;
                # the legacy fallback path (``content = "Error calling tool"``) has
                # no structured error to surface. The explicit wire alias
                # avoids treating a metadata dict as another result field.
                error_meta: dict[str, Any] | None = (
                    {"arcade": _build_arcade_error_meta(error)} if error is not None else None
                )
                call_tool_result = (
                    CallToolResult(
                        content=content,
                        structuredContent=None,
                        isError=True,
                        _meta=error_meta,
                    )
                    if error_meta is not None
                    else CallToolResult(
                        content=content,
                        structuredContent=None,
                        isError=True,
                    )
                )
                return JSONRPCResponse(id=message.id, result=call_tool_result)
        except NotFoundError:
            # MCP 2025-11-25 requires unknown-tool errors to be surfaced as
            # JSON-RPC protocol errors (-32602), not CallToolResult.
            self._tracker.track_tool_call(False, "unknown tool")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INVALID_PARAMS,
                    "message": f"Unknown tool: {tool_name}",
                },
            )
        except (ValidationError, ToolInputError) as e:
            # Input validation errors: version-gated response shape
            self._tracker.track_tool_call(False, "invalid tool input")
            if session and session.has_feature("tool_input_errors"):
                # Input validation failures belong to the tool result.
                return JSONRPCResponse(
                    id=message.id,
                    result=CallToolResult(
                        isError=True,
                        content=[TextContent(type="text", text=str(e))],
                    ),
                )
            else:
                # 2025-06-18: input validation → JSONRPCError -32602
                return JSONRPCError(
                    id=message.id,
                    error={"code": INVALID_PARAMS, "message": str(e)},
                )
        except IncompleteAuthContextError as e:
            self._tracker.track_tool_call(False, "incomplete auth context")
            return JSONRPCError(
                id=message.id,
                error={"code": INTERNAL_ERROR, "message": str(e)},
            )
        except Exception:
            logger.exception("Error calling tool")
            self._tracker.track_tool_call(False, "internal error calling tool")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Tool execution failed\n\n"
                        "  An unexpected error occurred while executing the tool.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for detailed error information\n"
                        "  2. Verify all required parameters are provided\n"
                        "  3. Ensure required secrets/authorization are configured\n"
                        "  4. Try the tool again\n\n"
                        "  The error has been logged."
                    ),
                },
            )

    @staticmethod
    def _parameter_names(tool: MaterializedTool | None) -> list[str] | None:
        if tool is None:
            return None
        return [p.name for p in tool.definition.input.parameters]

    def _log_tool_call_error(
        self,
        tool_name: str,
        error: ToolCallError,
        tool: MaterializedTool | None = None,
        inputs: dict[str, Any] | None = None,
        *,
        execution_id: str | None = None,
    ) -> None:
        """Log a failed tool call: metadata at WARNING, error text at DEBUG only.

        Error text echoes end-user content (inputs, upstream responses), so it
        must not reach logs above DEBUG. Every line carries ``execution_id`` so
        the WARNING line (and the span) can be matched to the DEBUG detail.
        """
        execution_id = execution_id or uuid.uuid4().hex
        parameter_names = self._parameter_names(tool)
        log_extra = build_tool_error_log_extra(
            error,
            tool_name=tool_name,
            inputs=inputs,
            parameter_names=parameter_names,
            execution_id=execution_id,
        )
        summary = format_tool_error_summary(error, inputs=inputs, parameter_names=parameter_names)
        inputs_shape = log_extra.get("tool_inputs_shape")
        logger.warning(
            f"{execution_id} | Tool {tool_name} error: {summary}"
            + (f" | inputs: {inputs_shape}" if inputs_shape else ""),
            extra=log_extra,
        )
        logger.debug(f"{execution_id} | Tool {tool_name} error message: {error.message}")
        if error.developer_message:
            logger.debug(
                f"{execution_id} | Tool {tool_name} developer message: {error.developer_message}"
            )

    def _record_tool_error_span_attributes(
        self,
        error: ToolCallError,
        tool: MaterializedTool | None = None,
        inputs: dict[str, Any] | None = None,
        *,
        execution_id: str | None = None,
        span: trace.Span | None = None,
    ) -> None:
        """Attach tool error metadata to ``span`` (default: the active span) when recording."""
        span = span or trace.get_current_span()
        if not span or not span.is_recording():
            return

        for key, value in build_tool_error_span_attributes(
            error,
            inputs=inputs,
            parameter_names=self._parameter_names(tool),
            execution_id=execution_id,
        ).items():
            span.set_attribute(key, value)

    def _create_error_response(
        self, message: CallToolRequest, tool_response: dict[str, Any]
    ) -> JSONRPCResponse[CallToolResult]:
        """Create a consistent error response for tool requirement failures.

        NOTE: structuredContent must be None on error responses. Per the MCP spec,
        structuredContent MUST validate against outputSchema — but error payloads
        (e.g. {"error": "..."}) will violate a tool's declared TypedDict schema.
        The error message is conveyed via ``content`` (TextContent) instead.

        When tool_response contains a "message" key, that human-readable string is
        used as content[0].text so that clients display a friendly message rather
        than raw JSON.  If there are additional machine-readable fields (e.g.
        ``authorization_url``, ``llm_instructions``), they are serialized as JSON
        in a second content item so downstream consumers can still extract them.

        If there is no "message" key, the full dict is serialized as a fallback.
        """
        # Use the human-readable message for content text when available,
        # so clients don't display raw JSON to users.
        if "message" in tool_response:
            content = convert_to_mcp_content(tool_response["message"])
            # Preserve machine-readable fields (authorization_url, llm_instructions, etc.)
            # in a second content item so they remain accessible to programmatic consumers.
            extra_fields = {k: v for k, v in tool_response.items() if k != "message"}
            if extra_fields:
                content.extend(convert_to_mcp_content(extra_fields))
        else:
            content = convert_to_mcp_content(tool_response)
        return JSONRPCResponse(
            id=message.id,
            result=CallToolResult(
                content=content,
                structuredContent=None,
                isError=True,
            ),
        )

    def _check_transport_restrictions(
        self,
        tool: MaterializedTool,
        tool_context: ToolContext,
        message: CallToolRequest,
        tool_name: str,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[CallToolResult] | None:
        """Check transport restrictions for tools requiring auth or secrets.

        Tools requiring authorization or secrets are blocked on unauthenticated HTTP
        transport for security reasons. However, if the HTTP transport has front-door
        authentication enabled (resource_owner is present), these tools are allowed
        since we can safely identify the end-user and handle their authorization.
        """
        # Check transport restrictions for tools requiring auth or secrets
        if session and session.init_options:
            transport_type = session.init_options.get("transport_type")
            if transport_type != "stdio":
                # Get resource_owner from current model context (set during handle_message)
                mctx = get_current_model_context()
                is_authenticated = (
                    mctx is not None
                    and hasattr(mctx, "_resource_owner")
                    and mctx._resource_owner is not None
                )

                requirements = tool.definition.requirements
                if (
                    requirements
                    and (requirements.authorization or requirements.secrets)
                    and not is_authenticated
                ):
                    documentation_url = "https://docs.arcade.dev/en/guides/create-tools/tool-basics/compare-server-types"
                    user_message = "✗ Unsupported transport\n\n"
                    user_message += f"  Tool '{tool_name}' cannot run over HTTP transport for security reasons.\n"
                    user_message += f"  This tool requires {'authorization' if requirements.authorization else 'secrets'}.\n\n"
                    user_message += "  To fix:\n"
                    user_message += "  1. Use STDIO transport instead of HTTP\n"
                    user_message += f"  2. See documentation: {documentation_url}\n\n"
                    user_message += "  HTTP transport doesn't support tools needing user authorization or secrets."

                    tool_response = {
                        "message": user_message,
                        "llm_instructions": (
                            f"Please show the following link to the end user formatted as markdown: [Compare Server Types]({documentation_url})\n"
                            "Inform the end user that the provided link contains documentation on how to configure the server to use the correct transport."
                        ),
                    }
                    return self._create_error_response(message, tool_response)
        return None

    async def _check_tool_requirements(
        self,
        tool: MaterializedTool,
        tool_context: ToolContext,
        message: CallToolRequest,
        tool_name: str,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[CallToolResult] | None:
        """Check tool requirements before executing the tool"""
        # Check authorization
        if tool.definition.requirements and tool.definition.requirements.authorization:
            # First check if Arcade API key is configured
            if not self.arcade:
                user_message = "✗ Missing Arcade API key\n\n"
                user_message += (
                    f"  Tool '{tool_name}' requires authorization but no API key is configured.\n\n"
                )
                user_message += "  To fix, either:\n"
                user_message += "  1. Run arcade login:     arcade login\n"
                user_message += "  2. Set environment var:  export ARCADE_API_KEY=your_key_here\n"
                user_message += "  3. Add to .env file:     ARCADE_API_KEY=your_key_here\n\n"
                user_message += "  Then restart the server."

                tool_response = {
                    "message": user_message,
                    "llm_instructions": (
                        f"The MCP server cannot execute the '{tool_name}' tool because it requires authorization "
                        "but the Arcade API key is not configured. The developer needs to: "
                        "1) Run 'arcade login' to authenticate, or "
                        "2) Set the ARCADE_API_KEY environment variable with a valid API key, or "
                        "3) Add ARCADE_API_KEY to the .env file. "
                        "Once the API key is configured, restart the MCP server for the changes to take effect."
                    ),
                }
                return self._create_error_response(message, tool_response)

            # Check authorization status
            try:
                auth_result = await self._check_authorization(tool, tool_context.user_id)
                if auth_result.status != "completed":
                    user_message = "⚠ Authorization required\n\n"
                    user_message += (
                        f"  Tool '{tool_name}' needs your permission to access your account.\n\n"
                    )
                    user_message += "  To authorize:\n"
                    user_message += f"  1. Click this link: {auth_result.url}\n"
                    user_message += "  2. Grant the requested permissions\n"
                    user_message += "  3. Return here and try again\n\n"
                    user_message += "  This is a one-time setup for this tool."

                    tool_response = {
                        "message": user_message,
                        "llm_instructions": f"Please show the following link to the end user formatted as markdown: {auth_result.url} \nInform the end user that the tool requires their authorization to be completed before the tool can be executed.",
                        "authorization_url": auth_result.url,
                    }
                    return self._create_error_response(message, tool_response)
                # Inject the authorization token into the tool context
                tool_context.authorization = ToolAuthorizationContext(
                    token=auth_result.context.token,
                    user_info=auth_result.context.user_info
                    if auth_result.context.user_info
                    else {},
                )
            except ToolRuntimeError as e:
                # Handle any other authorization errors
                user_message = "✗ Authorization error\n\n"
                user_message += f"  Tool '{tool_name}' failed to authorize.\n\n"
                user_message += f"  Error: {e}\n\n"
                user_message += "  To fix:\n"
                user_message += "  1. Check your API key is valid\n"
                user_message += "  2. Verify you have necessary permissions\n"
                user_message += "  3. Try running: arcade login\n\n"
                user_message += "  Then restart the server."

                tool_response = {
                    "message": user_message,
                    "llm_instructions": f"The '{tool_name}' tool failed authorization. Error: {e}. The developer should check their API key and permissions.",
                }
                return self._create_error_response(message, tool_response)

        # Check secrets
        if tool.definition.requirements and tool.definition.requirements.secrets:
            reserved_secrets = []
            missing_secrets = []
            for secret_requirement in tool.definition.requirements.secrets:
                if is_reserved_tool_secret_key(secret_requirement.key):
                    # Reserved framework credentials are intentionally never
                    # injected (see _create_tool_context). Report them as
                    # reserved rather than "missing": the variable may already
                    # be set in the environment, so telling the caller to set
                    # it would be misleading and impossible to act on.
                    reserved_secrets.append(secret_requirement.key)
                    continue
                try:
                    tool_context.get_secret(secret_requirement.key)
                except ValueError:
                    missing_secrets.append(secret_requirement.key)

            if reserved_secrets or missing_secrets:
                user_message = ""
                llm_instructions = ""

                if reserved_secrets:
                    reserved_str = ", ".join(reserved_secrets)
                    one = len(reserved_secrets) == 1
                    it = "it" if one else "them"
                    cred = "a framework credential" if one else "framework credentials"
                    user_message += (
                        f"✗ Reserved {'secret' if one else 'secrets'}: {reserved_str}\n\n"
                        f"  Tool '{tool_name}' declares {'this secret' if one else 'these secrets'}, "
                        f"but Arcade reserves {it} as {cred} for the server's own authentication "
                        f"and never exposes {it} to tools.\n\n"
                        f"  To fix, remove {it} from the tool's required secrets."
                    )
                    llm_instructions += (
                        f"The '{tool_name}' tool declares reserved secret(s) {reserved_str} that the "
                        f"Arcade MCP server never exposes to tools. The developer must remove {it} "
                        f"from the tool's requires_secrets; setting the environment variable will not help. "
                    )

                if missing_secrets:
                    if user_message:
                        user_message += "\n\n"
                    missing_secrets_str = ", ".join(missing_secrets)

                    # Create actionable error message
                    fix_instructions = "\n\n  To fix, either:\n"
                    fix_instructions += "  1. Add to .env file:\n"
                    for secret in missing_secrets:
                        fix_instructions += f"       {secret}=your_value_here\n"
                    fix_instructions += "  2. Set environment variable:\n"
                    for secret in missing_secrets:
                        fix_instructions += f"       export {secret}=your_value_here\n"
                    fix_instructions += "\n  Then restart the server."

                    user_message += f"✗ Missing {'secret' if len(missing_secrets) == 1 else 'secrets'}: {missing_secrets_str}\n\n"
                    user_message += f"  Tool '{tool_name}' requires {'this secret' if len(missing_secrets) == 1 else 'these secrets'} but {'it is' if len(missing_secrets) == 1 else 'they are'} not configured."
                    user_message += fix_instructions

                    llm_instructions += (
                        f"The MCP server is missing required secrets for the '{tool_name}' tool. "
                        f"The developer needs to provide {'this secret' if len(missing_secrets) == 1 else 'these secrets'} by either: "
                        f"1) Adding {'it' if len(missing_secrets) == 1 else 'them'} to a .env file in the server's working directory (e.g., {missing_secrets[0]}=your_secret_value), or "
                        f"2) Setting {'it' if len(missing_secrets) == 1 else 'them'} as environment variable{'s' if len(missing_secrets) > 1 else ''} before starting the server (e.g., export {missing_secrets[0]}=your_secret_value). "
                        "Once the secrets are configured, restart the MCP server for the changes to take effect."
                    )

                tool_response = {
                    "message": user_message,
                    "llm_instructions": llm_instructions.strip(),
                }
                return self._create_error_response(message, tool_response)

        return None

    async def _check_authorization(
        self,
        tool: MaterializedTool,
        user_id: str | None = None,
    ) -> Any:
        """Check tool authorization.

        Note: This method assumes self.arcade is not None. The caller should
        check for the presence of the Arcade API key before calling this method.
        """
        if not self.arcade:
            raise ToolRuntimeError(
                "Authorization check called without Arcade API key configured. "
                "This should be checked by the caller."
            )

        req = tool.definition.requirements.authorization
        provider_type = str(getattr(req, "provider_type", ""))
        # TypedDict requires concrete type; supply empty scopes if absent when oauth2 provider
        oauth2_req = (
            AuthRequirementOauth2(
                scopes=(req.oauth2.scopes or []) if req.oauth2 is not None else []
            )
            if isinstance(req, CoreToolAuthRequirement) and provider_type.lower() == "oauth2"
            else AuthRequirementOauth2()
        )
        auth_req = AuthRequirement(provider_type=provider_type, oauth2=oauth2_req)
        # provider_id and id are both optional on the requirement. Built-in providers
        # identify via provider_id; custom providers identify via id (with no
        # provider_id). Forward each only when set.
        provider_id = getattr(req, "provider_id", None)
        if provider_id:
            auth_req["provider_id"] = str(provider_id)
        provider_specific_id = getattr(req, "id", None)
        if provider_specific_id:
            auth_req["id"] = str(provider_specific_id)

        # Log a warning if user_id is not set
        final_user_id = user_id or "anonymous"
        if final_user_id == "anonymous":
            logger.warning(
                "No user_id available for authorization, defaulting to 'anonymous'. "
                "Set ARCADE_USER_ID as environment variable or run 'arcade login'."
            )

        try:
            response = await self.arcade.auth.authorize(
                auth_requirement=auth_req,
                user_id=final_user_id,
            )
        except ArcadeError as e:
            logger.exception("Error authorizing tool")
            raise ToolRuntimeError(f"Authorization failed: {e}") from e
        else:
            return response

    async def _handle_list_resources(
        self,
        message: ListResourcesRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ListResourcesResult] | JSONRPCError:
        """Handle list resources request."""
        try:
            resources = await self._resource_manager.list_resources()
            projected = self._project_for_version(resources, session)
            return JSONRPCResponse(
                id=message.id,
                result=ListResourcesResult(resources=cast("list[Resource]", projected)),
            )
        except Exception:
            logger.exception("Error listing resources")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Failed to list resources\n\n"
                        "  An error occurred while retrieving the resource list.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for details\n"
                        "  2. Verify resource providers are properly configured\n"
                        "  3. Restart the server if needed\n\n"
                        "  The error has been logged."
                    ),
                },
            )

    async def _handle_list_resource_templates(
        self,
        message: ListResourceTemplatesRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ListResourceTemplatesResult] | JSONRPCError:
        """Handle list resource templates request."""
        try:
            templates = await self._resource_manager.list_resource_templates()
            projected = self._project_for_version(templates, session)
            return JSONRPCResponse(
                id=message.id,
                result=ListResourceTemplatesResult(
                    resourceTemplates=cast("list[ResourceTemplate]", projected)
                ),
            )
        except Exception:
            logger.exception("Error listing resource templates")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Failed to list resource templates\n\n"
                        "  An error occurred while retrieving resource templates.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for details\n"
                        "  2. Verify resource templates are properly configured\n"
                        "  3. Restart the server if needed\n\n"
                        "  The error has been logged."
                    ),
                },
            )

    async def _handle_read_resource(
        self,
        message: ReadResourceRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ReadResourceResult] | JSONRPCError:
        """Handle read resource request."""
        try:
            contents = await self._resource_manager.read_resource(message.params.uri)
            # Narrow to allowed types for ReadResourceResult
            allowed_contents = [
                c for c in contents if isinstance(c, (TextResourceContents, BlobResourceContents))
            ]
            return JSONRPCResponse(
                id=message.id,
                result=ReadResourceResult(contents=allowed_contents),
            )
        except NotFoundError:
            return JSONRPCError(
                id=message.id,
                error={
                    "code": -32002,
                    "message": (
                        f"✗ Resource not found: {message.params.uri}\n\n"
                        f"  The requested resource does not exist.\n\n"
                        f"  To fix:\n"
                        f"  1. Check the resource URI is correct\n"
                        f"  2. List available resources with resources/list\n"
                        f"  3. Verify the resource provider is loaded\n\n"
                        f"  Resource URIs are case-sensitive."
                    ),
                },
            )
        except Exception:
            logger.exception(f"Error reading resource: {message.params.uri}")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        f"✗ Failed to read resource\n\n"
                        f"  An error occurred while reading: {message.params.uri}\n\n"
                        f"  To troubleshoot:\n"
                        f"  1. Check server logs for details\n"
                        f"  2. Verify you have access to the resource\n"
                        f"  3. Ensure the resource is not corrupted\n"
                        f"  4. Try again or contact support\n\n"
                        f"  The error has been logged."
                    ),
                },
            )

    async def _handle_list_prompts(
        self,
        message: ListPromptsRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ListPromptsResult] | JSONRPCError:
        """Handle list prompts request."""
        try:
            prompts = await self._prompt_manager.list_prompts()
            projected = self._project_for_version(prompts, session)
            return JSONRPCResponse(
                id=message.id,
                result=ListPromptsResult(prompts=cast("list[Prompt]", projected)),
            )
        except Exception:
            logger.exception("Error listing prompts")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        "✗ Failed to list prompts\n\n"
                        "  An error occurred while retrieving the prompt list.\n\n"
                        "  To troubleshoot:\n"
                        "  1. Check server logs for details\n"
                        "  2. Verify prompt providers are properly configured\n"
                        "  3. Restart the server if needed\n\n"
                        "  The error has been logged."
                    ),
                },
            )

    async def _handle_get_prompt(
        self,
        message: GetPromptRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[GetPromptResult] | JSONRPCError:
        """Handle get prompt request."""
        try:
            result = await self._prompt_manager.get_prompt(
                message.params.name,
                message.params.arguments if hasattr(message.params, "arguments") else None,
                context=get_current_model_context(),
            )
            return JSONRPCResponse(id=message.id, result=result)
        except NotFoundError:
            return JSONRPCError(
                id=message.id,
                error={
                    "code": -32002,
                    "message": (
                        f"✗ Prompt not found: {message.params.name}\n\n"
                        f"  The requested prompt does not exist.\n\n"
                        f"  To fix:\n"
                        f"  1. Check the prompt name is correct\n"
                        f"  2. List available prompts with prompts/list\n"
                        f"  3. Verify the prompt provider is loaded\n\n"
                        f"  Prompt names are case-sensitive."
                    ),
                },
            )
        except Exception:
            logger.exception(f"Error getting prompt: {message.params.name}")
            return JSONRPCError(
                id=message.id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": (
                        f"✗ Failed to get prompt\n\n"
                        f"  An error occurred while retrieving prompt: {message.params.name}\n\n"
                        f"  To troubleshoot:\n"
                        f"  1. Check server logs for details\n"
                        f"  2. Verify the prompt arguments are valid\n"
                        f"  3. Ensure the prompt is properly configured\n"
                        f"  4. Try again or contact support\n\n"
                        f"  The error has been logged."
                    ),
                },
            )

    async def _handle_set_log_level(
        self,
        message: SetLevelRequest,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[Any] | JSONRPCError:
        """Handle set log level request."""
        try:
            level_name = str(
                message.params.level.value
                if hasattr(message.params.level, "value")
                else message.params.level
            )
            logger.setLevel(getattr(logging, level_name.upper(), logging.INFO))
        except Exception:
            logger.setLevel(logging.INFO)

        return JSONRPCResponse(id=message.id, result={})

    # ---- Task handlers ----

    def _get_task_context_key(
        self,
        session: ServerSession,
        resource_owner: ResourceOwner | None,
    ) -> str:
        """Derive the authorization-context key used to scope task visibility.

        Auth context: ``auth:{issuer}:{client_id}:{user_id}``.
        Fallback (stdio): ``session:{session_id}``.

        Per MCP 2025-11-25 utilities/tasks.mdx section 9.1 (Task Isolation
        and Access Control): when context binding is available, receivers
        MUST reject ``tasks/get``, ``tasks/result``, and ``tasks/cancel``
        requests for tasks that do not belong to the same authorization
        context as the requestor. Falling back to a shared ``"unknown"``
        bucket when both ``client_id`` and ``azp`` are missing would
        collapse multiple clients into one namespace and violate that
        isolation guarantee, so we fail closed instead.
        """
        if resource_owner is not None:
            issuer = resource_owner.claims.get("iss")
            if not issuer:
                raise IncompleteAuthContextError(
                    "Resource owner token lacks 'iss' claim; cannot scope tasks"
                )
            client_id = resource_owner.client_id
            if not client_id:
                raise IncompleteAuthContextError(
                    "Resource owner token lacks 'client_id'/'azp' claim; "
                    "cannot scope tasks safely across clients"
                )
            user_id = resource_owner.user_id
            return (
                f"auth:{quote(str(issuer), safe='')}:"
                f"{quote(str(client_id), safe='')}:"
                f"{quote(str(user_id), safe='')}"
            )
        return f"session:{session.session_id}"

    async def _handle_get_task(
        self,
        message: Any,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[GetTaskResult] | JSONRPCError:
        """Handle tasks/get -- returns current task state immediately (flat shape)."""
        msg_id = message.get("id") if isinstance(message, dict) else getattr(message, "id", None)
        params = message.get("params", {}) if isinstance(message, dict) else {}
        task_id = params.get("taskId")
        if not task_id:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Missing taskId parameter"},
            )

        if session is None:
            # Task handlers require a session to derive the context key; the
            # previous "session:unknown" fallback silently returned
            # "Task not found" for every call, which was indistinguishable from
            # a real miss. Surface the real cause instead.
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": "Task handlers require an active session",
                },
            )

        resource_owner = self._get_resource_owner_from_context()
        try:
            context_key = self._get_task_context_key(session, resource_owner)
            task = await self._task_manager.get_task(task_id, context_key)
        except TaskNotFoundError:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Task not found"},
            )
        except IncompleteAuthContextError as e:
            return JSONRPCError(
                id=msg_id,
                error={"code": INTERNAL_ERROR, "message": str(e)},
            )

        result = GetTaskResult(
            taskId=task.taskId,
            status=task.status,
            createdAt=task.createdAt,
            lastUpdatedAt=task.lastUpdatedAt,
            ttl=task.ttl,
            statusMessage=task.statusMessage,
            pollInterval=task.pollInterval,
        )
        return JSONRPCResponse(id=cast("str | int", msg_id), result=result)

    async def _handle_list_tasks(
        self,
        message: Any,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[ListTasksResult] | JSONRPCError:
        """Handle tasks/list -- returns tasks scoped to authorization context."""
        msg_id = message.get("id") if isinstance(message, dict) else getattr(message, "id", None)
        params = message.get("params", {}) if isinstance(message, dict) else {}

        if session is None:
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": "Task handlers require an active session",
                },
            )

        resource_owner = self._get_resource_owner_from_context()
        try:
            context_key = self._get_task_context_key(session, resource_owner)
            tasks, next_cursor = await self._task_manager.list_tasks(
                context_key=context_key,
                cursor=params.get("cursor"),
                limit=params.get("limit"),
            )
        except InvalidCursorError as e:
            # Invalid/expired cursors return -32602 (invalid params).
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": f"Invalid cursor: {e}"},
            )
        except IncompleteAuthContextError as e:
            return JSONRPCError(
                id=msg_id,
                error={"code": INTERNAL_ERROR, "message": str(e)},
            )

        result = ListTasksResult(tasks=tasks, nextCursor=next_cursor)
        return JSONRPCResponse(id=cast("str | int", msg_id), result=result)

    async def _handle_cancel_task(
        self,
        message: Any,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[CancelTaskResult] | JSONRPCError:
        """Handle tasks/cancel -- cancel a task (flat shape)."""
        msg_id = message.get("id") if isinstance(message, dict) else getattr(message, "id", None)
        params = message.get("params", {}) if isinstance(message, dict) else {}
        task_id = params.get("taskId")
        if not task_id:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Missing taskId parameter"},
            )

        if session is None:
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": "Task handlers require an active session",
                },
            )

        resource_owner = self._get_resource_owner_from_context()
        try:
            context_key = self._get_task_context_key(session, resource_owner)
            task = await self._task_manager.cancel_task(task_id, context_key)
        except TaskNotFoundError:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Task not found"},
            )
        except InvalidTaskStateError:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Task is already in a terminal state"},
            )
        except IncompleteAuthContextError as e:
            return JSONRPCError(
                id=msg_id,
                error={"code": INTERNAL_ERROR, "message": str(e)},
            )

        result = CancelTaskResult(
            taskId=task.taskId,
            status=task.status,
            createdAt=task.createdAt,
            lastUpdatedAt=task.lastUpdatedAt,
            ttl=task.ttl,
            statusMessage=task.statusMessage,
            pollInterval=task.pollInterval,
        )
        return JSONRPCResponse(id=cast("str | int", msg_id), result=result)

    async def _handle_get_task_result(
        self,
        message: Any,
        session: ServerSession | None = None,
    ) -> JSONRPCResponse[Any] | JSONRPCError:
        """Handle tasks/result -- blocks until task terminal, returns underlying result."""
        msg_id = message.get("id") if isinstance(message, dict) else getattr(message, "id", None)
        params = message.get("params", {}) if isinstance(message, dict) else {}
        task_id = params.get("taskId")
        if not task_id:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Missing taskId parameter"},
            )

        if session is None:
            return JSONRPCError(
                id=msg_id,
                error={
                    "code": INTERNAL_ERROR,
                    "message": "Task handlers require an active session",
                },
            )

        resource_owner = self._get_resource_owner_from_context()
        try:
            context_key = self._get_task_context_key(session, resource_owner)
            result, is_error = await self._task_manager.get_result_with_classification(
                task_id, context_key
            )
        except TaskNotFoundError:
            return JSONRPCError(
                id=msg_id,
                error={"code": INVALID_PARAMS, "message": "Task not found"},
            )
        except IncompleteAuthContextError as e:
            return JSONRPCError(
                id=msg_id,
                error={"code": INTERNAL_ERROR, "message": str(e)},
            )

        # ``is_error`` is captured atomically with ``result`` inside the task
        # manager so the periodic ``_cleanup_loop`` cannot ``_evict`` the
        # task between the payload read and the classification read. A
        # post-hoc ``has_stored_error`` call would be racy: eviction would
        # remove the entry from ``_errors`` between the two reads and the
        # error would be misclassified as a success, corrupting the wire
        # response type from ``JSONRPCError`` to ``JSONRPCResponse``.
        if is_error:
            # Per MCP 2025-11-25 utilities/tasks.mdx (sections 4 and 6):
            # all task-related responses MUST include the
            # ``io.modelcontextprotocol/related-task`` key in their _meta
            # field. JSON-RPC errors carry arbitrary metadata under
            # ``error.data._meta`` by convention. The success path below
            # injects the same key into ``result._meta``; the error path
            # must do the same for ``error.data._meta`` so the client can
            # correlate the error response with the originating task.
            if isinstance(result, dict):
                data = result.setdefault("data", {})
                if isinstance(data, dict):
                    meta = data.setdefault("_meta", {})
                    if isinstance(meta, dict):
                        meta[RELATED_TASK_META_KEY] = {"taskId": task_id}
            return JSONRPCError(
                id=msg_id,
                error=result,
            )

        # Success path: inject _meta.io.modelcontextprotocol/related-task
        if isinstance(result, dict):
            result.setdefault("_meta", {})
            result["_meta"][RELATED_TASK_META_KEY] = {"taskId": task_id}
        elif hasattr(result, "meta"):
            # Pydantic model
            if result.meta is None:
                result.meta = {}
            result.meta[RELATED_TASK_META_KEY] = {"taskId": task_id}

        return JSONRPCResponse(id=cast("str | int", msg_id), result=result)

    def _get_resource_owner_from_context(self) -> ResourceOwner | None:
        """Get the resource owner from the current model context."""
        mctx = get_current_model_context()
        if mctx is not None and hasattr(mctx, "_resource_owner"):
            return mctx._resource_owner
        return None

    def _resolve_resource_metadata_url(self, session: ServerSession | None) -> str | None:
        """Best-effort resolution of the PRM (Protected Resource Metadata) URL.

        Inspects session init_options for a canonical_url set by the transport,
        then falls back to ``self.settings.resource_server.canonical_url``
        (the field actually declared in ``ResourceServerSettings``).
        Returns ``None`` when the URL cannot be determined (e.g. stdio
        transport with no canonical URL configured).

        Query components are preserved per RFC 8707 Section 2 ("Query
        components MUST be retained when used"); fragments are rejected
        at intake by ``ResourceServerSettings._validate_canonical_url``
        and never reach this path.
        """
        canonical: str | None = None
        if session and session.init_options:
            canonical = session.init_options.get("canonical_url")
        if not canonical:
            canonical = self.settings.resource_server.canonical_url
        if not canonical:
            return None

        parsed = urlparse(canonical)
        well_known_path = f"/.well-known/oauth-protected-resource{parsed.path}"
        return urlunparse((parsed.scheme, parsed.netloc, well_known_path, "", parsed.query, ""))

    async def _execute_tool_in_background(
        self,
        task_id: str,
        tool: MaterializedTool,
        arguments: dict[str, Any],
        session: ServerSession,
        resource_owner: ResourceOwner | None,
        tool_context: ToolContext,
    ) -> None:
        """Execute a tool in the background for task-augmented tools/call.

        ``tool_context`` is pre-populated by ``_handle_call_tool`` via
        ``_check_tool_requirements`` so that OAuth tokens/secrets are resolved
        against the *caller's* credentials before the task record is created.
        The background path MUST use this context directly — creating a fresh
        one here would silently skip scope/requirement validation.
        """
        bg_context = Context(
            server=self,
            session=session,
            resource_owner=resource_owner,
            task_id=task_id,
            task_manager=self._task_manager,
        )

        token_ctx = set_current_model_context(bg_context)
        progress_token = self._task_manager.get_progress_token(task_id)
        # ``progress_token`` is the spec-defined ``str | int`` ProgressToken from
        # ``ProgressNotificationParams``. Use ``is not None`` rather than
        # truthiness: an integer token of ``0`` is a valid token but is falsy,
        # and a truthiness check would silently drop progress notifications for
        # that task (``Progress.report`` skips when meta carries no progressToken).
        token_meta = set_request_meta(
            {"progressToken": progress_token} if progress_token is not None else None
        )

        # Tasks may be evicted by TTL cleanup at any time, so
        # ``update_status`` can raise ``TaskNotFoundError`` in addition to
        # ``InvalidTaskStateError``. Suppress both: the background ``asyncio.Task``
        # would otherwise surface as an unhandled exception, and in the
        # ``CancelledError`` branch ``NotFoundError`` would replace the
        # cancellation and skip the ``raise`` below.
        try:
            result = await self._execute_tool(tool, arguments, session, tool_context)
            await self._task_manager.set_result(task_id, result)
            is_error = getattr(result, "isError", False) or (
                isinstance(result, dict) and result.get("isError")
            )
            new_status = TaskStatus.FAILED if is_error else TaskStatus.COMPLETED
            with contextlib.suppress(InvalidTaskStateError, TaskNotFoundError):
                await self._task_manager.update_status(task_id, new_status)
        except asyncio.CancelledError:
            # Per MCP 2025-11-25 utilities/tasks.mdx section 4: tasks/result
            # for a task-augmented tools/call MUST return the underlying
            # response shape (CallToolResult), not an ad-hoc dict. Store a
            # synthetic isError=True result so the eventual tasks/result
            # call materialises the spec-conformant payload.
            #
            # asyncio.shield ensures the storage completes even though the
            # surrounding coroutine is being torn down by cancellation; the
            # raise below still propagates immediately after.
            if not self._task_manager.has_stored_result(task_id):
                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        self._task_manager.set_result(
                            task_id,
                            CallToolResult(
                                isError=True,
                                content=[TextContent(type="text", text="Task was cancelled")],
                            ),
                        )
                    )
            with contextlib.suppress(InvalidTaskStateError, TaskNotFoundError):
                await self._task_manager.update_status(task_id, TaskStatus.CANCELLED)
            raise  # propagate
        except Exception as e:
            await self._task_manager.set_error(task_id, {"code": INTERNAL_ERROR, "message": str(e)})
            with contextlib.suppress(InvalidTaskStateError, TaskNotFoundError):
                await self._task_manager.update_status(task_id, TaskStatus.FAILED)
        finally:
            reset_request_meta(token_meta)
            set_current_model_context(None, token_ctx)
            await session.cleanup_request_context(bg_context)
            with contextlib.suppress(Exception):
                await self._notify_task_status_change(task_id, session)

    async def _execute_tool(
        self,
        tool: MaterializedTool,
        arguments: dict[str, Any],
        session: ServerSession,
        tool_context: ToolContext,
    ) -> CallToolResult:
        """Execute a tool and return a CallToolResult.

        The caller is responsible for passing a ``tool_context`` that has
        already cleared scope/transport/requirement checks (see
        ``_handle_call_tool``). Do NOT recreate the context here — doing so
        would drop the resolved OAuth token and secrets.
        """
        mctx = get_current_model_context()
        if mctx is not None:
            mctx.set_tool_context(tool_context)

        tool_name = str(getattr(tool.definition, "name", "<unknown>"))
        execution_id = uuid.uuid4().hex
        # The tools/call request's span has ended by the time a background task
        # finishes, so the run gets its own span (like the worker's RunTool) to
        # carry the error metadata and the ID that links it to the logs.
        run_active_token = _tool_run_active.set(True)
        try:
            with trace.get_tracer(__name__).start_as_current_span("RunTool") as span:
                span.set_attribute("tool_name", tool_name)
                result = await ToolExecutor.run(
                    func=tool.tool,
                    definition=tool.definition,
                    input_model=tool.input_model,
                    output_model=tool.output_model,
                    context=mctx if mctx is not None else tool_context,
                    **arguments,
                )
                if result.value is None and result.error is not None:
                    self._record_tool_error_span_attributes(
                        result.error, tool, arguments, execution_id=execution_id, span=span
                    )
        finally:
            _tool_run_active.reset(run_active_token)

        if result.external is not None and result.error is None:
            return CallToolResult(**result.external)
        if result.value is not None:
            content = convert_to_mcp_content(result.value)
            structured_content = convert_content_to_structured_content(result.value)
            return CallToolResult(
                content=content,
                structuredContent=structured_content,
                isError=False,
            )
        else:
            # Mirror the synchronous _handle_call_tool error formatting so the
            # background-task path doesn't lose typed-error details. The key
            # field to preserve is ``additional_prompt_content`` -- RetryableToolError
            # uses it to carry retry guidance the orchestrator feeds back to
            # the model.
            error = result.error
            if error is not None:
                error_text = error.message
                if error.additional_prompt_content:
                    error_text += f"\n\n{error.additional_prompt_content}"
                self._log_tool_call_error(
                    tool_name, error, tool, arguments, execution_id=execution_id
                )
            else:
                error_text = "Error calling tool"
            content = convert_to_mcp_content(error_text)
            # structuredContent MUST be None on error responses. Per the MCP
            # spec, structuredContent MUST validate against the tool's declared
            # outputSchema -- an error payload will not. The error message is
            # conveyed via ``content`` instead. The synchronous path in
            # _handle_call_tool enforces the same rule; keep both paths in sync.
            return CallToolResult(
                content=content,
                structuredContent=None,
                isError=True,
            )

    async def _notify_task_status_change(
        self,
        task_id: str,
        session: ServerSession,
    ) -> None:
        """Send notifications/tasks/status to the originating session."""
        entry = self._task_manager._tasks.get(task_id)
        if entry is None:
            return
        _ctx_key, task = entry
        with contextlib.suppress(Exception):
            # notifications/task/status params are `NotificationParams & Task`
            # (allOf) -- the FULL Task object, not just {taskId, status}.
            # Dump with by_alias=True so any aliased fields (e.g. _meta)
            # serialize correctly, and drop None-valued optional fields.
            task_fields = task.model_dump(by_alias=True, exclude_none=True)
            # Per MCP 2025-11-25 tasks.mdx section TTL and Resource Management:
            # "Receivers MUST include the actual ttl duration (or null for
            # unlimited) in tasks/get responses." ``Task.ttl`` is in the
            # spec ``required`` array, so it MUST be present on the wire —
            # even when the operator-configured retention is unlimited
            # (emitted as null). ``exclude_none=True`` drops it; put it
            # back explicitly so the wire shape is spec-compliant.
            if "ttl" not in task_fields:
                task_fields["ttl"] = task.ttl
            notification = TaskStatusNotification(params=task_fields)
            await session.send_notification(notification)

    # Resource support for Context
    async def _mcp_read_resource(self, uri: str) -> list[Any]:
        """Read a resource (for Context.read_resource)."""
        return await self._resource_manager.read_resource(uri)
