"""``POST /records/rows``: rows and counts over the documents the caller can open, for the MCP rows tool.

The tool calls this route directly with the caller's token (as the entity tools do); no Node route serves it. The
engine is ``app.modules.record_rows.engine``; this route adds identity, the connected app's limit and the timing rule:
an answer that could not be computed is one ``unavailable`` body sent exactly ``DEADLINE_SECONDS`` after the request
started, whatever failed and however early, so neither the kind of error nor its time can depend on records the
caller cannot open. While the store warms up after a restart, a typed ``warming_up`` answers at once instead (warm-up state
only, the same for every caller).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app import edition_services
from app.api.middlewares.auth import connection_limit, require_scopes
from app.api.routes.knowledge_search import _graph_provider, _user
from app.config.configuration_service import ConfigStoreUnavailable
from app.config.constants.service import OAuthScopes
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.record_rows import warm
from app.modules.record_rows.engine import (
    RowsInvalid,
    RowsRequest,
    RowsTooMany,
    compute_rows,
)
from app.modules.record_rows.ext import RowsFilterOff
from app.modules.retrieval.selection_scope import names_below_apps
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider  # noqa: TC001 - FastAPI reads the annotation
from app.utils import error_class
from app.utils.store_deadline import store_deadline

router = APIRouter(tags=["Records"])
logger = logging.getLogger(__name__)

#: Every failure answers at this many seconds from the request's start (at least 3x the slowest success at the store's
#: ``record_rows_max``). The work itself stops ``_MARGIN`` earlier.
DEADLINE_SECONDS = 15.0
_MARGIN = 0.5

UNAVAILABLE_DETAIL = "The rows could not be computed right now; try again."
TOO_MANY_DETAIL = "This asks about more documents than one answer covers; ask about fewer connectors or collections."
WARMING_UP_DETAIL = "The record store has just restarted and the rows are warming up; try again in a minute."
WARMING_UP_RETRY_SECONDS = 30
LIMITED_DETAIL = "This connection is limited to some folders or files; rows need whole connectors or collections."


def _error(status: int, kind: str, detail: str, **extra: Any) -> JSONResponse:  # noqa: ANN401
    return JSONResponse(status_code=status, content={"error": kind, "detail": detail, **extra})


async def _excluded_demo_apps(graph: IGraphDBProvider, config_service: Any, org_id: str, user_id: str) -> frozenset[str]:  # noqa: ANN401
    """The demo connectors this person switched off, as search reads them: an unreadable setting excludes nothing."""
    try:
        return await excluded_demo_connector_ids(graph, config_service, org_id, user_id)
    except ConfigStoreUnavailable:
        raise
    except Exception as exc:
        error_class.log_failure(logger, "record_rows.demo_setting_failed", exc, include_error_text=False)
        return frozenset()


@router.post("/records/rows", dependencies=[Depends(require_scopes(OAuthScopes.KB_READ))])
async def record_rows(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    started = time.monotonic()
    org_id, user_id = _user(request)
    ext = edition_services.record_rows_ext()
    try:
        body = await request.json()
    except ValueError:
        return _error(400, "invalid", "The request must be a JSON object.")
    try:
        req = RowsRequest.parse(body, ext)
    except RowsInvalid as exc:
        return _error(400, "invalid", exc.detail)
    limit = connection_limit(request.state.user)
    if limit is not None and names_below_apps(limit):
        # shortcut: a limit naming folders or files is refused, not applied; scope rows by those folders when a client needs it.
        return _error(403, "connection_limited", LIMITED_DETAIL)
    if warm.holding():
        # Before any read: process state only, so every viewer of every world gets the same answer, at once.
        response = _error(503, "warming_up", WARMING_UP_DETAIL, retryAfterSeconds=WARMING_UP_RETRY_SECONDS)
        response.headers["Retry-After"] = str(WARMING_UP_RETRY_SECONDS)
        return response
    bound = None if limit is None else [str(a) for a in limit.get("apps") or ()]
    config_service = request.app.container.config_service()
    work_until = started + DEADLINE_SECONDS - _MARGIN

    async def work() -> dict[str, Any]:
        with store_deadline(work_until):  # the demo-app read too: nothing this answer starts runs on past it
            excluded = await _excluded_demo_apps(graph_provider, config_service, org_id, user_id)
        return await compute_rows(
            graph_provider, ext, req, org_id=org_id, user_id=user_id, config_service=config_service,
            deadline=work_until, bound=bound, excluded_app_ids=excluded,
        )

    try:
        answer = await asyncio.wait_for(work(), timeout=max(work_until - time.monotonic(), 0.001))
    except RowsFilterOff as exc:
        return _error(400, exc.kind, exc.detail)
    except RowsTooMany as exc:
        return _error(422, "too_many", TOO_MANY_DETAIL, limit=exc.limit)
    except Exception as exc:
        error_class.log_failure(logger, "record_rows.unavailable", exc, include_error_text=False)
        warm.suspect_restart()  # a restarted store shows only in its start time: read it now, not at the next tick
        await asyncio.sleep(max(started + DEADLINE_SECONDS - time.monotonic(), 0.0))
        return _error(503, "unavailable", UNAVAILABLE_DETAIL)
    return JSONResponse(content=answer)
