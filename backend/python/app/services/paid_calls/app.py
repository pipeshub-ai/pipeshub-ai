"""The endpoint's FastAPI app, built from its dependencies (``paid_calls_main`` builds them; tests build their own)."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.api.validation_errors import input_free_422
from app.services.paid_calls.endpoint import EndpointDeps, build_router, error
from app.services.paid_calls.grant import GrantRejected


async def health(request: Request) -> JSONResponse:
    deps = request.app.state.paid_calls_deps
    return JSONResponse({
        "status": "healthy", "service": "paid_calls",
        "inflight_bytes": deps.admission.held, "rejected": deps.admission.rejected, "peak_bytes": deps.admission.peak,
    })


async def grant_rejected(_request: Request, exc: GrantRejected) -> JSONResponse:
    return error(exc.status, exc.reason, "The grant was refused", reason=exc.reason)


def build_app(deps: EndpointDeps) -> FastAPI:
    app = FastAPI(
        title="PipesHub Paid Calls", version="1.0.0", exception_handlers={RequestValidationError: input_free_422},
    )
    app.state.paid_calls_deps = deps

    app.add_exception_handler(GrantRejected, grant_rejected)
    app.add_api_route("/health", health, methods=["GET"])

    app.include_router(build_router())
    return app
