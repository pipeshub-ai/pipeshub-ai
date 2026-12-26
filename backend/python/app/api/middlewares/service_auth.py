"""The connectors service's request authentication, shared with the Knowledge Hub read service so the two cannot drift."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from app.api.middlewares.request_log import mark_request_failure
from app.api.middlewares.websocket_auth import AuthenticateWebSockets
from app.edition_config import authMiddleware

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from fastapi import FastAPI
    from starlette.responses import Response


def install_service_auth(app: FastAPI, open_paths: Collection[str]) -> Callable[[Request, Callable[[Request], Awaitable[Response]]], Awaitable[Response]]:
    """Authenticate every HTTP request and websocket connection except on ``open_paths`` (exact paths). Returns the HTTP middleware."""

    async def authenticate_requests(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.url.path in open_paths:
            return await call_next(request)
        try:
            authenticated_request = await authMiddleware(request)
        except HTTPException as exc:
            mark_request_failure(request, exc)
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)
        # A route's exception is logged and answered by http.request.end (request_log).
        return await call_next(authenticated_request)

    app.middleware("http")(authenticate_requests)
    app.add_middleware(AuthenticateWebSockets, authenticate=authMiddleware, is_open=lambda path: path in open_paths)
    return authenticate_requests
