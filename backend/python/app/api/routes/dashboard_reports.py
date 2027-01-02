"""``POST /dashboard-reports`` keeps what the tiles of a dashboard show the person asking, now, as a report of theirs, and
``GET /dashboard-reports/{id}`` shows a report to one person with the names they may see.

Like the tile routes this is no public API: the saved dashboards and the page are its only callers. Making one needs the
switch, reading one does not: a report that was made stays readable. Who may read it the artifact registry says, never this
route. A token that is limited to some sources gets neither: a report is not counted for a part of what a person can open.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.api.connection_limit import refuse_any_connection_limit
from app.api.middlewares.auth import require_scopes
from app.api.middlewares.request_log import leave_out_duration, mark_request_failure
from app.api.routes.dashboard_tiles import (
    _body,
    _definition,
    _limits,
    _Refused,
    _Who,
    _zone,
    refusal_of,
    served,
)
from app.api.routes.knowledge_search import _graph_provider
from app.config.constants.service import OAuthScopes
from app.exceptions.graph_db_exceptions import (
    GraphQueryError,
    PermissionVerificationUnavailableError,
)
from app.modules.dashboards.evaluator import names_a_key
from app.modules.dashboards.opened import NoSuchReport, ReportClosed, open_report
from app.modules.dashboards.report import (
    RecordsChanged,
    ReportsOff,
    TooManySources,
    UnknownReport,
    make_report,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.interface.graph_db_provider import (
    IGraphDBProvider,  # noqa: TC001 - FastAPI reads the annotation
)

if TYPE_CHECKING:
    from typing import Any

logger = logging.getLogger(__name__)

_READS: Final = [Depends(require_scopes(OAuthScopes.KB_READ)), Depends(refuse_any_connection_limit)]
# The switch first, as for the tiles: without it there is nothing to have a scope for.
_MAKES: Final = [Depends(served), *_READS]
_UNAVAILABLE: Final = (GraphQueryError, PermissionVerificationUnavailableError)
router = APIRouter(tags=["Dashboards"])


@router.post("/dashboard-reports", dependencies=_MAKES)
async def make(request: Request, graph_provider: IGraphDBProvider = Depends(_graph_provider)) -> JSONResponse:
    try:
        who = _Who(request, graph_provider, await _limits(request.app))
        body = await _body(request, "report")
        definition = _definition(body)
        if names_a_key(definition):
            leave_out_duration(request)
        report = await make_report(
            definition, who.viewer(_zone(body)), who.limits, org_id=who.org_id, user_id=who.user_id, graph=graph_provider,
            blobs=_blobs(request, graph_provider), config_service=request.app.container.config_service())
    except ReportsOff:
        return _Refused(404, "not_found").response()
    except TooManySources:
        return _Refused(409, "too_many_records").response()
    except RecordsChanged:
        return _Refused(409, "records_changed").response()
    except Exception as exc:
        return _refused(request, exc)
    return JSONResponse({"id": report.artifact_id, "onlyForMaker": list(report.only_for_maker)}, 201)


@router.get("/dashboard-reports/{artifact_id}", dependencies=_READS)
async def show(request: Request, artifact_id: str, graph_provider: IGraphDBProvider = Depends(_graph_provider)) -> JSONResponse:
    # The names in it are looked up without a limit of the tiles: nothing is counted.
    who = _Who(request, graph_provider, None)
    leave_out_duration(request)
    try:
        # The zone takes no part: a report says in which it was made.
        shown = await open_report(
            artifact_id, who.viewer("UTC"), org_id=who.org_id, user_id=who.user_id, graph=graph_provider,
            blobs=_blobs(request, graph_provider))
    except NoSuchReport:
        return _Refused(404, "not_found").response()
    except ReportClosed as exc:
        return _Refused(403, "report_closed", own=exc.own, sharedBy=exc.shared_by, sharedAt=exc.shared_at).response()
    except UnknownReport:
        return _Refused(409, "newer_version").response()
    except Exception as exc:
        return _refused(request, exc)
    return JSONResponse(shown)


def _refused(request: Request, exc: Exception) -> JSONResponse:
    if isinstance(exc, _UNAVAILABLE):
        mark_request_failure(request, exc, include_error_text=False)
        return _Refused(503, "unavailable").response()
    if (refusal := refusal_of(request, exc)) is None:
        raise exc
    return refusal


def _blobs(request: Request, graph: IGraphDBProvider) -> Any:  # noqa: ANN401 - BlobStorage
    return BlobStorage(logger, request.app.container.config_service(), graph)


__all__ = ["router"]
