import importlib
import logging
from collections.abc import Iterable
from functools import lru_cache
from http import HTTPStatus
from typing import Any

from arcade_core.errors import (
    ErrorKind,
    NetworkTransportError,
    ToolRuntimeError,
    UpstreamError,
    UpstreamRateLimitError,
)

from arcade_tdk.providers.http.error_adapter import BaseHTTPErrorMapper

logger = logging.getLogger(__name__)

# The agent gets a fixed message per error class. For a 4xx query error, the messages in the
# API's `errors` payload follow it, labeled as the API's: they say what was wrong with the call,
# often by quoting the call's arguments, and that is what the agent needs to fix it. Server
# errors and rate limits get the fixed message only, because nothing in the API's text helps the
# agent there. A transport error's text is the HTTP client's status line and request URL rather
# than the API's, so it never reaches the agent. The API's messages and codes always go to
# developer_message.
RATE_LIMITED_MESSAGE = (
    "The upstream service is rate-limiting requests for this account. Retry shortly."
)
SERVER_ERROR_MESSAGE = (
    "The upstream service could not complete the request because of a problem on its side. "
    "Retry shortly."
)
UNAUTHORIZED_MESSAGE = (
    "The upstream service rejected this account's authorization. Re-authorize and retry."
)
REFUSED_MESSAGE = (
    "The upstream service refused the request. Check the arguments; "
    "if they are right, this account may not have access to the item."
)

# Standard Apollo/GraphQL error codes mapped to HTTP status codes
_GQL_CODE_TO_STATUS = {
    "UNAUTHENTICATED": 401,
    "NOT_AUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "ACCESS_DENIED": 403,
    "NOT_FOUND": 404,
    "BAD_USER_INPUT": 400,
    "GRAPHQL_VALIDATION_FAILED": 400,
    "GRAPHQL_PARSE_FAILED": 400,
    "RATELIMITED": 429,  # Linear's rate-limit code
    "INTERNAL_SERVER_ERROR": 500,
}


# Resolved from `gql.transport.exceptions`, in the order `from_exception` unpacks them.
_GQL_ERROR_NAMES = (
    "TransportError",
    "TransportQueryError",
    "TransportServerError",
    "TransportConnectionFailed",
    "TransportProtocolError",
)


class _MissingGqlError(Exception):
    """Placeholder for a transport exception the installed gql does not define.

    Never raised, so the ``isinstance()`` checks that receive it stay valid but
    can never match.
    """


@lru_cache(maxsize=1)
def _load_gql_transport_errors() -> (
    tuple[type[Any], type[Any], type[Any], type[Any], type[Any]] | None
):
    """Import gql transport exceptions lazily and cache the result.

    gql's exception inventory varies by version (e.g. ``TransportConnectionFailed``
    is absent on the 3.5.x line). Resolve each class defensively so a missing one
    falls back to a never-matching sentinel.
    """
    try:
        module = importlib.import_module("gql.transport.exceptions")
    except ImportError:
        logger.debug("gql not installed; GraphQL adapter disabled")
        return None

    resolved = {name: getattr(module, name, _MissingGqlError) for name in _GQL_ERROR_NAMES}

    unresolved = [name for name, cls in resolved.items() if cls is _MissingGqlError]
    if unresolved:
        logger.debug(
            "Installed gql does not define %s; the GraphQL error branches matching "
            "%s are disabled. Expected for TransportConnectionFailed on gql < 4.0; "
            "anything else suggests the adapter's class inventory is out of date.",
            ", ".join(unresolved),
            "them" if len(unresolved) > 1 else "it",
        )

    return (
        resolved["TransportError"],
        resolved["TransportQueryError"],
        resolved["TransportServerError"],
        resolved["TransportConnectionFailed"],
        resolved["TransportProtocolError"],
    )


def _message_text(message: Any) -> str:
    """Return the error message as text, or "" if there is none."""
    if not message:
        return ""
    try:
        return str(message)
    except Exception:
        return ""


def _extract_error_message(message: Any) -> str:
    """Return the error message or a fallback."""
    return _message_text(message) or "Unknown GraphQL error"


class GraphQLErrorAdapter(BaseHTTPErrorMapper):
    """Error adapter for GraphQL clients (specifically 'gql' library)."""

    slug = "_graphql"

    def from_exception(self, exc: Exception) -> ToolRuntimeError | None:
        """Translate a gql exception into a ToolRuntimeError."""
        gql_types = _load_gql_transport_errors()
        if not gql_types:
            return None

        (
            TransportError,
            TransportQueryError,
            TransportServerError,
            TransportConnectionFailed,
            TransportProtocolError,
        ) = gql_types

        # GraphQL errors in response (HTTP 200 with errors array)
        if isinstance(exc, TransportQueryError):
            return self._handle_query_error(exc)

        # HTTP-level errors (4xx, 5xx) - these can have rate limit headers
        if isinstance(exc, TransportServerError):
            return self._handle_transport_error(exc)

        # Network/protocol errors — the upstream was never reached or never
        # produced a complete response. No HTTP status is available.
        if isinstance(exc, (TransportConnectionFailed, TransportProtocolError)):
            return NetworkTransportError(
                message=("GraphQL request failed before a complete response was received."),
                developer_message=f"{type(exc).__name__}: {exc}",
                kind=ErrorKind.NETWORK_TRANSPORT_RUNTIME_UNREACHABLE,
                can_retry=True,
                extra={"service": self.slug, "error_type": type(exc).__name__},
            )

        # Catch-all for unknown TransportError subclasses
        if isinstance(exc, TransportError):
            return self._handle_transport_error(exc)

        return None

    def _handle_query_error(self, exc: Any) -> UpstreamError:
        """Handle TransportQueryError (GraphQL errors in response body)."""
        # Normalize `errors` before trusting its shape: an exception raised here
        # escapes to tool.py and drops the real message. str/bytes/dict are single
        # errors; any other iterable is a collection. list() because the payload is
        # traversed twice below — a one-shot iterable would empty out.
        errors_list = exc.errors or []
        if isinstance(errors_list, (str, bytes, dict)) or not isinstance(errors_list, Iterable):
            errors_list = [errors_list]
        else:
            errors_list = list(errors_list)
        logger.debug("GraphQL query errors: %s", errors_list)

        raw_messages = [e.get("message") if isinstance(e, dict) else e for e in errors_list]
        messages = [_extract_error_message(m) for m in raw_messages]
        api_text = "; ".join(t for t in (_message_text(m).strip() for m in raw_messages) if t)
        # A query error raised without an `errors` payload carries its text on the exception.
        detail = "; ".join(messages) if messages else _extract_error_message(exc)

        # Extract error codes and map to HTTP status
        codes: list[str] = []
        mapped_statuses: list[int] = []

        for e in errors_list:
            ext = e.get("extensions") if isinstance(e, dict) else None
            code = ext.get("code") if isinstance(ext, dict) else None
            if isinstance(code, str):
                codes.append(code)
                mapped = _GQL_CODE_TO_STATUS.get(code)
                if mapped:
                    mapped_statuses.append(mapped)

        # Highest recognized code wins; 422 only when no code is recognized (using
        # it as a floor masked 401/403/404/400). One numeric rule for all pairs —
        # auth doesn't out-rank other 4xx; every code is still kept in `extra`.
        status = max(mapped_statuses) if mapped_statuses else HTTPStatus.UNPROCESSABLE_ENTITY.value

        unique_codes = sorted(set(codes))
        code_label = (
            f"GraphQL error codes: {', '.join(unique_codes)}" if unique_codes else "GraphQL error"
        )
        developer_message = f"{code_label}. Message: {detail}"
        extra: dict[str, Any] = {
            "service": self.slug,
            "error_type": "TransportQueryError",
            "gql_error_codes": unique_codes,
        }

        if status == HTTPStatus.TOO_MANY_REQUESTS:
            # A query error carries no response headers, so the default retry delay applies.
            return UpstreamRateLimitError(
                retry_after_ms=self._parse_retry_ms({}),
                message=RATE_LIMITED_MESSAGE,
                developer_message=developer_message,
                extra=extra,
            )

        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            message = SERVER_ERROR_MESSAGE
        elif status == HTTPStatus.UNAUTHORIZED:
            message = UNAUTHORIZED_MESSAGE
        else:
            message = REFUSED_MESSAGE

        if status < HTTPStatus.INTERNAL_SERVER_ERROR and api_text:
            message = f"{message} The GraphQL API's error message: {api_text}"

        return UpstreamError(
            message=message,
            status_code=status,
            developer_message=developer_message,
            extra=extra,
        )

    def _handle_transport_error(self, exc: Any) -> UpstreamError:
        """Handle TransportServerError and other transport errors."""
        status = getattr(exc, "code", None)
        if not isinstance(status, int):
            status = HTTPStatus.INTERNAL_SERVER_ERROR.value

        # Extract headers for rate limit detection (check exc and __cause__)
        headers = self._get_headers(exc) or self._get_headers(exc.__cause__)

        # Extract URL from __cause__ (aiohttp/httpx/requests store it there)
        url, method = self._get_request_info(exc.__cause__)

        return self._map_status_to_error(
            status=status,
            headers=headers or {},
            msg=f"Upstream GraphQL request failed with status code {status}.",
            developer_message=str(exc),
            request_url=url,
            request_method=method,
        )

    def _get_headers(self, obj: Any) -> dict[str, str] | None:
        """Extract headers from an object if available."""
        if obj and hasattr(obj, "response") and hasattr(obj.response, "headers"):
            return {k.lower(): v for k, v in obj.response.headers.items()}
        return None

    def _get_request_info(self, cause: Any) -> tuple[str | None, str | None]:
        """Extract URL and method from the __cause__ exception."""
        if not cause:
            return None, None

        # aiohttp: request_info.url
        if hasattr(cause, "request_info"):
            ri = cause.request_info
            url = getattr(ri, "url", None) or getattr(ri, "real_url", None)
            return (str(url), getattr(ri, "method", None)) if url else (None, None)

        # httpx/requests: response.request.url
        if hasattr(cause, "response") and hasattr(cause.response, "request"):
            req = cause.response.request
            url = getattr(req, "url", None)
            return (str(url), getattr(req, "method", None)) if url else (None, None)

        return None, None

    def _build_extra_metadata(
        self, request_url: str | None = None, request_method: str | None = None
    ) -> dict[str, str]:
        """Override to use GraphQL service slug."""
        extra = super()._build_extra_metadata(request_url, request_method)
        extra["service"] = self.slug
        return extra
