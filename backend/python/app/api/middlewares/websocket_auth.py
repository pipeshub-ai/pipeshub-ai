"""Credential check for websocket connections, which the services' HTTP auth gates never see."""

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request, status
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocketClose


class AuthenticateWebSockets:
    """Runs the service's HTTP credential check on a websocket connection outside its open paths.

    ``@app.middleware("http")`` and query's ``AuthenticateRequests`` handle only HTTP, so without this a websocket
    route would be open by default. A refused connection is closed before it is accepted, which the server answers
    with HTTP 403. Each service passes its own check and open-path rule, so websockets and HTTP stay in step.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        authenticate: Callable[[Request], Awaitable[Request]],
        is_open: Callable[[str], bool],
    ) -> None:
        self.app = app
        self.authenticate = authenticate
        self.is_open = is_open

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            connection = HTTPConnection(scope)
            if not self.is_open(connection.url.path):
                try:
                    # The check reads only headers, app, url and state, which a websocket connection has too.
                    _ = await self.authenticate(connection)  # pyright: ignore[reportArgumentType]
                except HTTPException:
                    await WebSocketClose(status.WS_1008_POLICY_VIOLATION)(scope, receive, send)
                    return
        await self.app(scope, receive, send)
