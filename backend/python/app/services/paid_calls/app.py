"""The endpoint's FastAPI app, built from its dependencies (``paid_calls_main`` builds them; tests build their own)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers

from app.api.middlewares.body_limit import BodyLimitMiddleware
from app.api.validation_errors import input_free_422
from app.services.paid_calls.admission import MAX_REQUEST_BYTES
from app.services.paid_calls.endpoint import (
    API_PREFIX,
    OCR_PAGE_PATH,
    EndpointDeps,
    build_router,
    error,
)
from app.services.paid_calls.grant import (
    GRANT_HEADER,
    GrantRejected,
    decode_grant,
    read_claims,
)
from app.services.paid_calls.table_sites import MAX_VARIABLE_CHARS

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

#: Opening and closing a run send a handful of short fields.
MAX_RUN_BODY_BYTES = 1 << 20
#: The largest table call ``check_variables`` accepts: a character takes at most 6 bytes in JSON (an escaped control
#: character), plus room for the keys and the quotes and commas of the lists.
MAX_TABLE_BODY_BYTES = 6 * MAX_VARIABLE_CHARS + (1 << 20)


class GrantFirstMiddleware:
    """Refuses a paid call without a valid grant before its body is read. Raw ASGI: FastAPI reads the whole body before
    it runs ``require_grant``. The plan check stays there, and so does the grant the routes use."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and scope.get("path", "").startswith(f"{API_PREFIX}/"):
            # Read per request: the service sets the dependencies in its lifespan, after the app is built.
            deps: EndpointDeps = scope["app"].state.paid_calls_deps
            token = Headers(scope=scope).get(GRANT_HEADER)
            try:
                if not token:
                    raise GrantRejected("missing_grant", 401)
                read_claims(decode_grant(token, await deps.secret()))
            except GrantRejected as exc:
                await _refusal(exc)(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def health(request: Request) -> JSONResponse:
    deps = request.app.state.paid_calls_deps
    return JSONResponse({
        "status": "healthy", "service": "paid_calls",
        "inflight_bytes": deps.admission.held, "rejected": deps.admission.rejected, "peak_bytes": deps.admission.peak,
    })


def _refusal(exc: GrantRejected) -> JSONResponse:
    return error(exc.status, exc.reason, "The grant was refused", reason=exc.reason)


async def grant_rejected(_request: Request, exc: GrantRejected) -> JSONResponse:
    return _refusal(exc)


def build_app(deps: EndpointDeps) -> FastAPI:
    app = FastAPI(
        title="PipesHub Paid Calls", version="1.0.0", exception_handlers={RequestValidationError: input_free_422},
    )
    app.state.paid_calls_deps = deps

    app.add_exception_handler(GrantRejected, grant_rejected)
    app.add_api_route("/health", health, methods=["GET"])

    app.include_router(build_router())
    app.add_middleware(BodyLimitMiddleware, limits={
        OCR_PAGE_PATH: MAX_REQUEST_BYTES,
        f"{API_PREFIX}/runs": MAX_RUN_BODY_BYTES,
        f"{API_PREFIX}/runs/close": MAX_RUN_BODY_BYTES,
        f"{API_PREFIX}/table/call": MAX_TABLE_BODY_BYTES,
    })
    # Added last, so it is the outer one: a caller without a grant is refused before the size is looked at.
    app.add_middleware(GrantFirstMiddleware)
    return app
