"""Optional shared-secret API authentication for the OpenAI-compatible host.

Disabled by default (OSS loopback). Set ``PANTRY_API_KEY`` (or pass
``--api-key`` to ``pantry serve``) to require ``Authorization: Bearer …``
or ``X-API-Key`` on API routes. Static UI and ``/v1/health`` stay open.

Clients that should send the same secret: dashboard key icon (localStorage),
macOS menu bar (inherits serve-process env), CLI / MCP (``PANTRY_API_KEY``),
and pantry-app Settings.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Callable, Iterable
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

# Paths that remain reachable without a key (local dashboard + probes).
PUBLIC_PREFIXES: tuple[str, ...] = (
    "/",
    "/dashboard",
    "/fonts",
    "/favicon",
    "/v1/health",
)


def configured_api_key() -> str | None:
    key = os.environ.get("PANTRY_API_KEY", "").strip()
    return key or None


def auth_required() -> bool:
    return configured_api_key() is not None


def extract_api_key(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    header = request.headers.get("x-api-key") or request.headers.get("x-pantry-key")
    if header and header.strip():
        return header.strip()
    # Query param is convenient for EventSource / browser tools; discouraged for LAN.
    q = request.query_params.get("api_key")
    if q and q.strip():
        return q.strip()
    return None


def key_matches(provided: str | None, expected: str) -> bool:
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def is_public_path(path: str, *, extra_public: Iterable[str] = ()) -> bool:
    p = path or "/"
    for prefix in (*PUBLIC_PREFIXES, *extra_public):
        if prefix == "/":
            if p == "/":
                return True
            continue
        if p == prefix or p.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


class ApiKeyMiddleware(BaseHTTPMiddleware):
    """Reject unauthenticated API calls when ``PANTRY_API_KEY`` is set."""

    def __init__(
        self,
        app: Any,
        *,
        api_key: str | None = None,
        extra_public: Iterable[str] = (),
    ) -> None:
        super().__init__(app)
        self.api_key = (api_key or configured_api_key() or "").strip() or None
        self.extra_public = tuple(extra_public)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        if not self.api_key:
            return await call_next(request)
        if request.method.upper() == "OPTIONS":
            return await call_next(request)
        if is_public_path(request.url.path, extra_public=self.extra_public):
            return await call_next(request)
        provided = extract_api_key(request)
        if not key_matches(provided, self.api_key):
            return JSONResponse(
                status_code=401,
                content={
                    "error": {
                        "type": "unauthorized",
                        "message": "missing or invalid API key "
                        "(set Authorization: Bearer <PANTRY_API_KEY> or X-API-Key)",
                    }
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)
