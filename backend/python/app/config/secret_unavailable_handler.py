"""One answer for a secret that is stored but cannot be read: 503 ``CONFIG_UNREADABLE``, and no write. A store that
can't be reached is 503 too, also when a route turned it into a 500."""

import inspect
import logging

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config.configuration_service import ConfigConflict, ConfigStoreUnavailable
from app.config.constants.http_status_code import HttpStatusCode
from app.utils.encryption.encryption_service import SecretUnavailable

CONFIG_UNREADABLE = "CONFIG_UNREADABLE"
CONFIG_CONFLICT = "CONFIG_CONFLICT"
_CHAIN_LIMIT = 10

logger = logging.getLogger(__name__)


def store_outage_behind(exc: StarletteHTTPException) -> ConfigStoreUnavailable | None:
    """The ``ConfigStoreUnavailable`` a route's 500 was raised from or while handling, if any.

    Many routes end in ``except Exception: raise HTTPException(500, ...)``. When the exception they caught was the
    store being unreachable, the truthful answer is the 503 it carries, not a server error. Only a 500 is re-read: a
    status a route chose on purpose (a 4xx, a 502) is kept.
    """
    if isinstance(exc, ConfigStoreUnavailable):
        return None
    if exc.status_code != HttpStatusCode.INTERNAL_SERVER_ERROR.value:
        return None
    cause = exc.__cause__ or exc.__context__
    for _ in range(_CHAIN_LIMIT):
        if cause is None:
            return None
        if isinstance(cause, ConfigStoreUnavailable):
            return cause
        cause = cause.__cause__ or cause.__context__
    return None


def install(app: FastAPI) -> None:
    previous = app.exception_handlers.get(StarletteHTTPException, http_exception_handler)

    async def on_http(request: Request, exc: StarletteHTTPException) -> Response:
        # The handlers installed before this one (request logging, the edition's) still answer, with the 503 in place
        # of the 500, so the request log records the outage under its own class.
        outage = store_outage_behind(exc)
        response = previous(request, exc if outage is None else outage)
        return await response if inspect.isawaitable(response) else response

    async def on_unreadable(request: Request, exc: SecretUnavailable) -> JSONResponse:
        # The reason names a class of failure; the key is a path, never a value.
        # ConfigurationService has already logged this key once per interval; a request must not add a line per read.
        logger.debug("Stored configuration is unreadable (key=%s, reason=%s)", exc.key, exc.reason)
        return JSONResponse(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            content={
                "detail": {
                    "code": CONFIG_UNREADABLE,
                    "message": "Stored configuration cannot be read. Nothing was changed. "
                    "Check that SECRET_KEY matches the one the data was written with.",
                }
            },
        )

    async def on_conflict(request: Request, exc: ConfigConflict) -> JSONResponse:
        return JSONResponse(
            status_code=HttpStatusCode.CONFLICT.value,
            content={
                "detail": {
                    "code": CONFIG_CONFLICT,
                    "message": "The configuration was changed by someone else. Nothing was changed; try again.",
                }
            },
        )

    app.add_exception_handler(SecretUnavailable, on_unreadable)
    app.add_exception_handler(ConfigConflict, on_conflict)
    app.add_exception_handler(StarletteHTTPException, on_http)
