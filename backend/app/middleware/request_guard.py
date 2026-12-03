"""Request guard: a bearer precheck on uploads and a body cap on everything.

Pure ASGI (no ``BaseHTTPMiddleware``), so it sees the raw request stream and
can refuse a request before any of its body is read. B1b of the security plan;
design and review record: ``audit/2026-12-03_b1b_upload_guard_design.md``.

WHY
---
FastAPI reads a request body BEFORE it resolves dependencies, auth included.
Every JSON route and ``/checks/upload`` therefore read and parsed whatever
anyone sent, of any size, before asking who they were, and nothing capped the
size: Cloudflare's 100 MB limit was the only bound. Two checks close that:

1. **Bearer precheck** (``bearer_paths``, POST only). A request with no usable
   ``Authorization: Bearer`` header gets 401 without the app being called. It
   mirrors ``fastapi.security.HTTPBearer`` exactly. A presence check alone is
   NOT the fix for unauthenticated parsing: a forged bearer passes it. The real
   fix is that the upload route authenticates before it parses (``checks.py``)
   and that Sentry no longer reads request bodies (``main.build_sentry_options``,
   ``max_request_body_size="never"``). This precheck is the cheap outer filter.
2. **Body cap**, per path, with a default for every other route. A declared
   ``Content-Length`` over the cap gets 413 before the app is called. Chunked
   bodies carry no length, so ``receive`` is also wrapped to count bytes as
   they stream; on overflow it raises, the app's own reply (FastAPI turns the
   error into a 400, the MCP SDK into a 500) is discarded, and the guard sends
   the 413 itself. The decision rests on the overflow FLAG, never on the
   exception's type: on ``/mcp`` the error arrives wrapped in an
   ``ExceptionGroup``, and BaseHTTPMiddleware layers re-raise it.

ORDERING (main.py)
------------------
Registered AFTER SlowAPI and BEFORE the app-level ``CORSMiddleware``, so it
sits INSIDE CORS (last added = outermost). That matters twice: CORS answers
browser preflights itself, which carry no ``Authorization``, so they never
reach this guard; and this guard's own 401/413 pass out through CORS and pick
up ``Access-Control-Allow-Origin``, so the web app can read them. Registered
outside CORS, every cross-origin upload from the web app would break.
Guard: ``tests/unit/test_request_guard.py``.
"""

from __future__ import annotations

import json
import logging
from typing import Dict, Iterable, Optional, Tuple

from fastapi.security.utils import get_authorization_scheme_param
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.correlation import get_correlation_id
from app.core.exceptions import _build_error_response

logger = logging.getLogger(__name__)


class RequestBodyTooLarge(Exception):
    """Raised from ``receive`` once a streamed body passes its cap."""


def _has_bearer(authorization: Optional[str]) -> bool:
    """True when ``HTTPBearer`` would accept the header's SHAPE (the token
    itself is checked later, by the route's auth dependency)."""
    scheme, credentials = get_authorization_scheme_param(authorization)
    return bool(authorization and scheme and credentials) and scheme.lower() == "bearer"


def _declared_length(headers: Headers) -> Optional[int]:
    """The ``Content-Length`` as an int, or None when absent or unparsable
    (then the stream count alone decides)."""
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def _megabytes(limit: int) -> str:
    mb = limit / (1024 * 1024)
    return f"{mb:g}" if mb == int(mb) else f"{mb:.1f}"


class RequestGuardMiddleware:
    """See the module docstring."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        default_limit: int,
        path_limits: Optional[Dict[str, Tuple[int, str]]] = None,
        bearer_paths: Iterable[str] = (),
    ) -> None:
        self.app = app
        self.default_limit = default_limit
        # path -> (byte limit, the 413 message users see on that path)
        self.path_limits = dict(path_limits or {})
        self.bearer_paths = frozenset(bearer_paths)

    def _limit_for(self, path: str) -> Tuple[int, str]:
        if path in self.path_limits:
            return self.path_limits[path]
        return (
            self.default_limit,
            f"Request body too large. Maximum is {_megabytes(self.default_limit)} MB.",
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "")
        headers = Headers(scope=scope)

        if (
            method == "POST"
            and path in self.bearer_paths
            and not _has_bearer(headers.get("authorization"))
        ):
            _log_refusal(method, path, "no_bearer")
            await _send_error(
                send,
                401,
                "Not authenticated",
                "UNAUTHORIZED",
                extra_headers=[(b"www-authenticate", b"Bearer")],
            )
            return

        limit, too_large_message = self._limit_for(path)
        declared = _declared_length(headers)
        if declared is not None and declared > limit:
            _log_refusal(method, path, "declared_length", limit=limit, size=declared)
            await _send_error(send, 413, too_large_message, "HTTP_413")
            return

        received = 0
        overflow = False
        app_started = False

        async def guarded_receive() -> Message:
            nonlocal received, overflow
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    overflow = True
                    raise RequestBodyTooLarge()
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal app_started
            if overflow:
                # The app's reply to a refused body (FastAPI's 400, the MCP
                # SDK's 500, or the tail of a response it had begun) is dropped.
                return
            if message["type"] == "http.response.start":
                app_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except Exception:
            if not overflow or app_started:
                raise
        else:
            if not overflow:
                return
            if app_started:
                # A response was already under way and its tail was dropped:
                # make the server abort the connection rather than end it as
                # if the response were complete. (No route reads its body
                # after starting a response today.)
                raise RequestBodyTooLarge()

        _log_refusal(method, path, "streamed_length", limit=limit, size=received)
        # The client may still be streaming. Without "close" the server keeps
        # the connection open and discards bytes for as long as the client
        # sends (measured on uvicorn 0.27 + httptools, design review D6).
        await _send_error(
            send,
            413,
            too_large_message,
            "HTTP_413",
            extra_headers=[(b"connection", b"close")],
        )


def _log_refusal(
    method: str,
    path: str,
    reason: str,
    *,
    limit: Optional[int] = None,
    size: Optional[int] = None,
) -> None:
    # Method, path, reason and sizes only: never headers or body.
    logger.warning(
        "[REQUEST GUARD] refused %s %s reason=%s limit=%s bytes=%s",
        method,
        path,
        reason,
        limit,
        size,
    )


async def _send_error(
    send: Send,
    status: int,
    message: str,
    error_code: str,
    extra_headers: Iterable[Tuple[bytes, bytes]] = (),
) -> None:
    """The app's standard error envelope (app.core.exceptions)."""
    body = json.dumps(
        _build_error_response(
            status_code=status,
            message=message,
            error_code=error_code,
            request_id=get_correlation_id(),
        )
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *extra_headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
