"""
HTTP request middleware with structured logging.

Adds:
- Unique Request ID for tracking
- Structured logging with structlog
- Response time measurement
- Custom response headers
"""

import base64
import hmac
import time
import uuid
from typing import Callable

import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.adapters.logger_adapter import configure_structlog
from app.core.handlers import create_error_response, generic_handler
from app.settings import settings
from app.core.rate_limit import get_client_ip
from app.utils.email import mask_email

# Configure structlog in the module
configure_structlog()
logger = structlog.get_logger(__name__)

# Parameters that must never appear in logs in plain text
_SENSITIVE_PARAMS = frozenset(
    {
        "token",
        "key",
        "api_key",
        "email",
        "password",
        "secret",
        "auth",
        "access_token",
        "refresh_token",
    }
)


def _sanitize_query(query: str) -> str | None:
    """Redacts sensitive query parameters before logging.

    Example:
        '?token=abc&page=1' → 'token=[REDACTED]&page=1'
    """
    if not query:
        return None
    from urllib.parse import parse_qsl, urlencode

    parts = parse_qsl(query, keep_blank_values=True)
    sanitized = [
        (k, "[REDACTED]" if k.lower() in _SENSITIVE_PARAMS else v) for k, v in parts
    ]
    return urlencode(sanitized) if sanitized else None


def _get_loggable_identity(request: Request) -> str:
    identity = getattr(request.state, "identity", None)
    if not identity:
        return "ip"

    if identity.startswith("email:"):
        return f"email:{mask_email(identity.split(':', 1)[1])}"

    return identity


def _is_metrics_auth_valid(authorization_header: str | None) -> bool:
    if not authorization_header or not authorization_header.startswith("Basic "):
        return False

    try:
        encoded_credentials = authorization_header.split(" ", 1)[1]
        decoded = base64.b64decode(encoded_credentials).decode("utf-8")
        username, password = decoded.split(":", 1)
    except Exception:
        return False

    return hmac.compare_digest(
        username.encode("utf-8"),
        settings.metrics_basic_auth_username.encode("utf-8"),
    ) and hmac.compare_digest(
        password.encode("utf-8"),
        settings.metrics_basic_auth_password.encode("utf-8"),
    )


def _get_trace_id() -> str:
    """
    Extracts trace_id from active span in OpenTelemetry.

    Returns empty string if OTel is not configured or if there is no active span
    (e.g., during unit tests).
    """
    try:
        from opentelemetry import trace

        span = trace.get_current_span()
        ctx = span.get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x")
    except Exception:
        pass
    return ""


class RequestMiddleware(BaseHTTPMiddleware):
    """
    Middleware to process all HTTP requests.

    Features:
        - Generates unique request_id (UUID4)
        - Adds request_id to structlog context
        - Measures response time
        - Logs method, path, status, and duration
        - Adds headers: X-Request-ID, X-Response-Time
    """

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(
        self,
        request: Request,
        call_next: Callable,
    ) -> Response:
        """
        Processes request and adds metadata.

        Args:
            request: Received HTTP request.
            call_next: Next handler in the chain.

        Returns:
            Response: Response with additional headers.
        """
        # Generate unique ID for tracking
        request_id = str(uuid.uuid4())

        # Add request_id to request state
        request.state.request_id = request_id

        # Add request_id to structlog context
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )

        # Start timestamp
        start_time = time.time()

        # Log received request
        logger.info(
            "request_received",
            query=_sanitize_query(request.url.query),
            client_ip=get_client_ip(request),
            identity=_get_loggable_identity(request),
        )

        # Process request
        try:
            response = await call_next(request)
        except Exception as exc:
            # Log error and re-raise for handlers to catch
            logger.error(
                "request_processing_error",
                error=str(exc),
                error_type=type(exc).__name__,
                exc_info=True,
            )
            raise

        # Calculate response time
        duration_ms = (time.time() - start_time) * 1000

        # Add custom headers
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"

        # Propagate OpenTelemetry trace_id (link with Jaeger/Grafana Tempo)
        trace_id = _get_trace_id()
        if trace_id:
            response.headers["X-Trace-ID"] = trace_id
            # Enrich log with trace_id to correlate logs + traces
            structlog.contextvars.bind_contextvars(trace_id=trace_id)

        # Log sent response
        logger.info(
            "response_sent",
            status_code=response.status_code,
            duration_ms=round(duration_ms, 2),
        )

        # Clear context
        structlog.contextvars.clear_contextvars()

        return response


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """
    Middleware to add security headers to all responses.
    Reflects protections configured in vercel.json for the backend.
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        response = await call_next(request)

        # Security Headers
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        # HSTS only makes sense over HTTPS; sending it on plain HTTP causes
        # browser loops in local development and is a misconfiguration (OWASP A05).
        if settings.is_production or request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )

        if not (
            request.url.path.startswith("/docs")
            or request.url.path.startswith("/redoc")
        ):
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
            )

        return response


class MetricsAccessMiddleware(BaseHTTPMiddleware):
    """Restricts /metrics in production (and configured staging) using basic auth."""

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        requires_auth = settings.is_production or (
            settings.environment == "staging" and settings.metrics_basic_auth_enabled
        )
        if request.url.path != "/metrics" or not requires_auth:
            return await call_next(request)

        if _is_metrics_auth_valid(request.headers.get("authorization")):
            return await call_next(request)

        logger.warning(
            "metrics_access_denied",
            client_ip=get_client_ip(request),
        )
        return Response(
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="metrics"'},
        )


_MAX_BODY_BYTES = 16 * 1024  # 16 KB


class _PayloadTooLargeError(Exception):
    """Raised when a streamed request body exceeds the configured limit."""


class BodySizeLimitMiddleware:
    """Pure ASGI middleware that rejects oversized POST bodies with HTTP 413."""

    def __init__(self, app: ASGIApp, max_bytes: int = _MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.max_bytes:
                    response = create_error_response(
                        code="PAYLOAD_TOO_LARGE",
                        message="Request body exceeds 16 KB limit.",
                        status_code=413,
                        trace_id=getattr(request.state, "request_id", None),
                    )
                    await response(scope, receive, send)
                    return
            except ValueError:
                pass

        received_bytes = 0

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_bytes:
                    raise _PayloadTooLargeError()
            return message

        try:
            await self.app(scope, limited_receive, send)
        except _PayloadTooLargeError:
            response = create_error_response(
                code="PAYLOAD_TOO_LARGE",
                message="Request body exceeds 16 KB limit.",
                status_code=413,
                trace_id=getattr(request.state, "request_id", None),
            )
            await response(scope, receive, send)


class UnhandledExceptionMiddleware:
    """Inner ASGI middleware ensuring 500s still traverse CORS and security headers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            response = await generic_handler(Request(scope), exc)
            await response(scope, receive, send)
