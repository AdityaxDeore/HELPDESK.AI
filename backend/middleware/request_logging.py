"""
Structured Request/Response Logging Middleware (Issue #3390).

Logs every request/response cycle as a single structured JSON log line via
backend.logger's JSONFormatter, replacing the scattered print() statements
used throughout individual handlers for this purpose.

Usage in main.py - ordering matters (see add_request_logging_middleware()
docstring below):

    from backend.middleware.request_logging import add_request_logging_middleware
    from backend.middleware.request_id import add_request_id_middleware
    add_request_logging_middleware(app)
    add_request_id_middleware(app)
"""

import logging
import time

from fastapi import FastAPI, Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from backend.middleware.request_id import get_request_id

logger = logging.getLogger("backend.request")


def _client_ip(request: Request) -> str:
    """
    Prefer a proxy-forwarded IP if present (common behind nginx/load
    balancers/CDNs), falling back to the direct connection IP.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Emits one structured JSON log entry per request, containing the metadata
    called for in Issue #3390: HTTP method, path, status code, latency,
    client IP, and a correlation/request ID.

    Deliberately does NOT log headers, query params, or body content, since
    those routinely carry credentials/PII (Authorization headers, tokens,
    cookies, form data, API keys) - omitting them entirely is safer than
    maintaining a masking list that could miss something.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        start = time.perf_counter()
        request_id = get_request_id(request)
        client_ip = _client_ip(request)

        try:
            response = await call_next(request)
        except Exception:
            duration_ms = round((time.perf_counter() - start) * 1000, 2)
            logger.exception(
                "Unhandled exception during request",
                extra={"context": {
                    "request_id": request_id,
                    "method": request.method,
                    "path": request.url.path,
                    "client_ip": client_ip,
                    "latency_ms": duration_ms,
                    "status_code": 500,
                }},
            )
            raise

        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        log_level = logging.WARNING if response.status_code >= 400 else logging.INFO
        logger.log(
            log_level,
            "request handled",
            extra={"context": {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "latency_ms": duration_ms,
                "client_ip": client_ip,
            }},
        )
        response.headers["X-Response-Time-Ms"] = str(duration_ms)
        return response


def add_request_logging_middleware(app: FastAPI) -> None:
    """
    Attach RequestLoggingMiddleware to the FastAPI app.

    IMPORTANT ordering: call this BEFORE add_request_id_middleware(app).
    Starlette wraps middleware so the LAST one added ends up OUTERMOST
    (runs first on the way in, last on the way out) - RequestIDMiddleware
    needs to run first so request.state.request_id is already set by the
    time this middleware reads it via get_request_id().
    """
    app.add_middleware(RequestLoggingMiddleware)
