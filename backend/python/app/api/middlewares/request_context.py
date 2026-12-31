"""Per-request trace context middleware, which also starts each request with no org bound.

Raw ASGI (not ``BaseHTTPMiddleware``) so the contextvar set here propagates into
the endpoint — ``BaseHTTPMiddleware`` runs the app in a separate task and breaks
that. Register it outermost so even auth-middleware logs carry the id.
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.core.org_context import fresh_request
from app.utils.logger import create_logger
from app.utils.request_context import (
    HEADER_ADMITTED_IN,
    HEADER_CHANNEL,
    HEADER_REQUEST_ID,
    new_anon_root,
    reset_admitted_in,
    reset_context,
    sanitize_root_id,
    set_admitted_in,
    set_context,
)

logger = create_logger(__name__)

Scope = Dict[str, Any]
Receive = Callable[[], Awaitable[Dict[str, Any]]]
Send = Callable[[Dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


def _header(headers: List[Tuple[bytes, bytes]], name: str) -> Optional[str]:
    target = name.encode("latin-1").lower()
    for key, value in headers:
        if key.lower() == target:
            return value.decode("latin-1")
    return None


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        # Before auth, which binds the token's org and refuses when another is already bound.
        with fresh_request():
            await self._serve(scope, receive, send)

    async def _serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        # A websocket connection too: auth writes the org into the trace context in place (set_context_org),
        # so an inherited one would be changed for the earlier request.
        headers: List[Tuple[bytes, bytes]] = scope.get("headers") or []
        raw_id = _header(headers, HEADER_REQUEST_ID)
        sanitized = sanitize_root_id(raw_id)
        root_id = sanitized or new_anon_root()

        token = set_context(root_id, _header(headers, HEADER_CHANNEL))
        # Set by an upstream service that already admitted this parse under a memory brake.
        admitted_token = set_admitted_in(sanitize_root_id(_header(headers, HEADER_ADMITTED_IN)))
        try:
            if raw_id and sanitized != raw_id:
                logger.debug(
                    "Sanitized client-supplied x-request-id (raw_len=%d, result=%s)",
                    len(raw_id),
                    sanitized or "(empty, regenerated)",
                )
            await self.app(scope, receive, send)
        finally:
            reset_admitted_in(admitted_token)
            reset_context(token)
