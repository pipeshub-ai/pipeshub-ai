"""The data explorer's routes: an org admin's read-only, time-boxed view of the org's raw graph.

Mounted only while ``DATA_EXPLORER_ENABLED`` is on. Every route refuses service tokens and callers the edition does not let in (``check_data_explorer_access``: here any org admin), and accepts an
OAuth or personal token only with the ``data_explorer:read`` scope, and refuses a token limited to some connections (the explorer
shows the whole org). Every read also needs an explorer session (``X-Data-Explorer-Session``)
that the same admin asked for, with a reason, in the last minutes; without one a read answers 412 (not 401: the
login itself is fine, and a 401 would send the browser to renew it). One audit line per request; no value or search text is logged.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from app.api.connection_limit import refuse_any_connection_limit
from app.api.middlewares.admin_gate import require_data_explorer_caller
from app.api.middlewares.auth import deny_service_tokens, require_scopes
from app.config.constants.service import OAuthScopes, config_node_constants
from app.core import org_context
from app.modules.data_explorer import session as sessions
from app.modules.data_explorer.models import (  # noqa: TC001 -- FastAPI reads the annotations at runtime
    ExpandRequest,
    NodeRequest,
    SearchRequest,
    SessionRequest,
)
from app.modules.data_explorer.service import (
    BadCursor,
    DataExplorerService,
    SecretField,
)
from app.modules.data_explorer.settings import (
    COUNT_CAP,
    NEIGHBOURS_MAX,
    READ_TIMEOUT_S,
    REASONS,
    SEARCH_MAX,
    SESSION_DEFAULT_MINUTES,
    session_max_minutes,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

SESSION_HEADER = "X-Data-Explorer-Session"
NO_STORE = {"Cache-Control": "private, no-store"}
SESSION_REQUIRED = "Start an explorer session first."
UNAVAILABLE = "The store did not answer. Try again."
TOO_SLOW = "The read took too long. Narrow it with a filter."
NOT_FOUND = "No node with that id in this collection."
SECRET_FIELD = "This field holds secrets and cannot be searched."

router = APIRouter(
    prefix="/data-explorer",
    dependencies=[Depends(deny_service_tokens), Depends(require_scopes(OAuthScopes.DATA_EXPLORER_READ)),
                  Depends(require_data_explorer_caller), Depends(refuse_any_connection_limit)],
)


def _who() -> tuple[str, str]:
    ctx = org_context.current()
    return ctx.org_id or "", ctx.user_id or ""


async def _jwt_secret(request: Request) -> str:
    keys = await request.app.container.config_service().get_config(
        config_node_constants.SECRET_KEYS.value, use_cache=True, raise_on_error=True)
    secret = (keys or {}).get("jwtSecret")
    if not secret:
        raise HTTPException(503, UNAVAILABLE)
    return secret


def _audit(event: str, **fields: Any) -> None:  # noqa: ANN401
    logger.info(event, extra=fields)


@router.get("/status")
async def status() -> JSONResponse:
    return JSONResponse({
        "enabled": True,
        "reasons": list(REASONS),
        "session": {"defaultMinutes": SESSION_DEFAULT_MINUTES, "maxMinutes": session_max_minutes()},
        "limits": {"countCap": COUNT_CAP, "searchMax": SEARCH_MAX, "neighboursMax": NEIGHBOURS_MAX},
    }, headers=NO_STORE)


@router.post("/session")
async def start_session(request: Request, body: SessionRequest) -> JSONResponse:
    org_id, user_id = _who()
    minutes = min(body.minutes or SESSION_DEFAULT_MINUTES, session_max_minutes())
    token, grant = sessions.issue(await _jwt_secret(request), org_id=org_id, user_id=user_id, minutes=minutes, reason=body.reason)
    _audit("data_explorer.session.start", org_id=org_id, user_id=user_id, session_id=grant.session_id, reason=grant.reason,
           minutes=minutes)
    return JSONResponse({"token": token, "expiresAt": grant.expires_at * 1000, "sessionId": grant.session_id}, headers=NO_STORE)


async def _read(request: Request, operation: str, call: Callable[[DataExplorerService], Awaitable[dict[str, Any] | None]],
                **fields: Any) -> JSONResponse:  # noqa: ANN401
    org_id, user_id = _who()
    try:
        grant = sessions.verify(await _jwt_secret(request), request.headers.get(SESSION_HEADER), org_id=org_id, user_id=user_id)
    except sessions.SessionRefused:
        _audit("data_explorer.refused", org_id=org_id, user_id=user_id, operation=operation, reason="session")
        raise HTTPException(412, SESSION_REQUIRED, headers=NO_STORE) from None
    started, outcome, payload = time.perf_counter(), "ok", None
    try:
        service = DataExplorerService(await request.app.container.graph_provider(), org_id)
        payload = await asyncio.wait_for(call(service), READ_TIMEOUT_S)
        if payload is None:
            outcome = "not_found"
            raise HTTPException(404, NOT_FOUND, headers=NO_STORE)
        return JSONResponse(payload, headers=NO_STORE)
    except HTTPException:
        raise
    except SecretField:
        outcome = "secret_field"
        raise HTTPException(400, SECRET_FIELD, headers=NO_STORE) from None
    except (BadCursor, ValueError):
        outcome = "bad_request"
        raise HTTPException(400, "Invalid request.", headers=NO_STORE) from None
    except TimeoutError:
        outcome = "timeout"
        raise HTTPException(422, TOO_SLOW, headers=NO_STORE) from None
    except Exception as exc:  # a store error: never answered as an empty graph
        outcome = "unavailable"
        logger.error("data_explorer.read_failed", extra={"operation": operation, "error_class": type(exc).__name__})
        raise HTTPException(503, UNAVAILABLE, headers=NO_STORE) from None
    finally:
        _audit("data_explorer.read", org_id=org_id, user_id=user_id, session_id=grant.session_id, operation=operation, outcome=outcome,
               duration_ms=round((time.perf_counter() - started) * 1000),
               nodes=len((payload or {}).get("nodes", ())) if isinstance(payload, dict) else 0, **fields)


@router.post("/graph/schema")
async def graph_schema(request: Request) -> JSONResponse:
    return await _read(request, "graph.schema", lambda s: s.schema())


@router.post("/graph/search")
async def graph_search(request: Request, body: SearchRequest) -> JSONResponse:
    return await _read(request, "graph.search", lambda s: s.search(body), collection=body.collection,
                       filter_field=body.filter.field if body.filter else None)


@router.post("/graph/node")
async def graph_node(request: Request, body: NodeRequest) -> JSONResponse:
    return await _read(request, "graph.node", lambda s: s.node(body), collection=body.collection)


@router.post("/graph/expand")
async def graph_expand(request: Request, body: ExpandRequest) -> JSONResponse:
    return await _read(request, "graph.expand", lambda s: s.expand(body), collection=body.collection,
                       edge_collection=body.edgeCollection, direction=body.direction)
