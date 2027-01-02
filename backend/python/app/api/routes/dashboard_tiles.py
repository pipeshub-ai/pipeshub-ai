"""``POST /dashboard-tiles/evaluate`` and ``/describe``: the tiles of a dashboard for the person asking, now.

The definition comes with the request and may be anybody's: it only says what to count, and everything is counted as the
person the token was issued to. So the route checks the switch, the scope and the person itself, counts its limits itself
and trusts nothing of the body but the definition's own contract. Not a public API: the page and the saved dashboards are
its only callers, and it may change in any release.

A place in the limits is given back after the answer was sent (``Answer.sent`` as the response's background task), never
when the work ended.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from app.api.middlewares.auth import connection_limit, require_scopes
from app.api.middlewares.request_log import leave_out_duration, mark_request_failure
from app.api.routes.knowledge_search import _graph_provider, _user
from app.config.constants.service import OAuthScopes
from app.modules.dashboards import availability
from app.modules.dashboards.contract import (
    MAX_BYTES,
    Definition,
    DefinitionRefused,
    check_draft,
    read_stored,
)
from app.modules.dashboards.describe import NamesUnread
from app.modules.dashboards.evaluator import (
    Asked,
    AskedWrongly,
    answer,
    answer_description,
    names_a_key,
)
from app.modules.dashboards.generated.enums import TIME_ZONES
from app.modules.dashboards.limits import (
    KEYED_SECONDS,
    Limits,
    LimitsUnavailable,
    OverLimit,
)
from app.modules.dashboards.viewer import Viewer
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.services.graph_db.interface.graph_db_provider import (
    IGraphDBProvider,  # noqa: TC001 - FastAPI reads the annotation
)
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.utils import clock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from fastapi import FastAPI

    from app.modules.dashboards.evaluator import Answer

logger = logging.getLogger(__name__)

# The largest draft the contract reads, and room for what is asked beside it.
MAX_BODY_BYTES: Final = 4 * MAX_BYTES + 32_768
_PARTS: Final = {
    "evaluate": {"definition", "draft", "timezone", "dashboardId", "tiles", "pageMarks", "followUp", "askedByPerson"},
    "describe": {"definition", "draft", "timezone"},
    # dashboard_reports.py: a stored definition alone
    "report": {"definition", "timezone"},
}
_SAID: Final = {
    "bad_request": "This is not a request for dashboard tiles.",
    "definition_refused": "This dashboard says something that is not understood.",
    "unknown_time_zone": "This time zone is not known.",
    "unknown_tile": "This dashboard has no such tile.",
    "ask_apart": "Tiles that name a person, a container or a record are asked for one query at a time.",
    "page_mark_refused": "This page mark is not one of this table. Start again from its first page.",
    "too_large": "This dashboard is too large.",
    "too_many_requests": "Too many dashboard requests at once. Try again in a moment.",
    "unavailable": "The dashboard could not be read right now. Try again.",
    "not_found": "Report not found.",
    "too_many_records": "This dashboard counts more records than a report can hold.",
    "records_changed": "A record in it changed while the report was made. Try again.",
    "report_closed": "You can't open this report now.",
    "newer_version": "This report was made by a newer version of PipesHub.",
}
_LIMITS: Final = "dashboard_limits"


async def served(request: Request) -> None:
    """While dashboards are off, for everybody or for this organisation, these addresses do not exist: the answer is the
    framework's own for an unknown one."""
    if not await availability.dashboards_on(request.app.container.config_service()):
        raise HTTPException(status_code=404)


# The switch comes first: a caller without the scope must not learn that there is something to have a scope for.
_CHECKS = [Depends(served), Depends(require_scopes(OAuthScopes.KB_READ))]
router = APIRouter(tags=["Dashboards"])


class _Refused(Exception):
    def __init__(self, status: int, code: str, headers: dict[str, str] | None = None, **details: Any) -> None:  # noqa: ANN401
        super().__init__(code)
        self.status, self.code, self.headers, self.details = status, code, headers, details

    def response(self) -> JSONResponse:
        return JSONResponse(
            {"detail": _SAID[self.code], "details": {"reasonCode": self.code, **self.details}}, self.status, self.headers)


@router.post("/dashboard-tiles/evaluate", dependencies=_CHECKS)
async def evaluate(request: Request, graph_provider: IGraphDBProvider = Depends(_graph_provider)) -> JSONResponse:
    async def made(started: float, who: _Who) -> Answer:
        body = await _body(request, "evaluate")
        asked = _asked(_definition(body), body)
        if asked.keyed is not None:
            leave_out_duration(request)
        return await answer(asked, who.viewer(_zone(body)), who.limits, org_id=who.org_id, user_id=who.user_id, started=started)

    return await _answered(request, graph_provider, made)


@router.post("/dashboard-tiles/describe", dependencies=_CHECKS)
async def describe(request: Request, graph_provider: IGraphDBProvider = Depends(_graph_provider)) -> JSONResponse:
    async def made(started: float, who: _Who) -> Answer:
        body = await _body(request, "describe")
        definition = _definition(body)
        if names_a_key(definition):
            leave_out_duration(request)
        return await answer_description(
            definition, who.viewer(_zone(body)), who.limits, org_id=who.org_id, user_id=who.user_id, started=started,
            draft=body.get("draft", False))

    return await _answered(request, graph_provider, made)


class _Who:
    """The person of a request, from its token alone."""

    def __init__(self, request: Request, graph: IGraphDBProvider, limits: Limits | None) -> None:
        self.org_id, self.user_id = _user(request)
        self._limits = limits
        self._request, self._graph = request, graph

    @property
    def limits(self) -> Limits:
        if self._limits is None:
            raise LimitsUnavailable
        return self._limits

    def viewer(self, zone: str) -> Callable[[], Awaitable[Viewer]]:
        return lambda: Viewer.of_request(
            org_id=self.org_id, user_id=self.user_id, connection_limit=connection_limit(self._request.state.user),
            graph=self._graph, config_service=self._request.app.container.config_service(), zone=zone)


async def _answered(
    request: Request, graph: IGraphDBProvider, made: Callable[[float, _Who], Awaitable[Answer]],
) -> JSONResponse:
    started = clock.monotonic()
    try:
        got = await made(started, _Who(request, graph, await _limits(request.app)))
    except Exception as exc:
        if (refusal := refusal_of(request, exc)) is None:
            raise
        return refusal
    try:
        return JSONResponse(got.body, background=BackgroundTask(got.sent))
    except ValueError as exc:  # something a store holds that JSON cannot say
        await got.sent()
        mark_request_failure(request, exc, include_error_text=False)
        return _Refused(503, "unavailable").response()


def refusal_of(request: Request, exc: Exception) -> JSONResponse | None:
    """The answer to a request that could not be counted; None for an error that is no refusal."""
    match exc:
        case _Refused():
            return exc.response()
        case DefinitionRefused():
            return _Refused(400, "definition_refused", refusal={
                "code": exc.refusal.code, "path": exc.refusal.path, "use": exc.refusal.use}).response()
        case AskedWrongly():
            return _Refused(400, exc.code).response()
        case OverLimit():
            return _Refused(429, "too_many_requests", {"Retry-After": str(exc.retry_after)}).response()
        case LimitsUnavailable() | NamesUnread() | EntityAccessError():
            mark_request_failure(request, exc, include_error_text=False)
            return _Refused(503, "unavailable").response()
    return None


async def _body(request: Request, route: str) -> dict[str, Any]:
    """The body, read only as far as it may be long, with no part that is not known."""
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise _Refused(413, "too_large")
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        raise _Refused(400, "bad_request") from None
    if not isinstance(body, dict) or "definition" not in body or set(body) - _PARTS[route]:
        raise _Refused(400, "bad_request")
    for name in ("draft", "followUp", "askedByPerson"):
        if not isinstance(body.get(name, False), bool):
            raise _Refused(400, "bad_request")
    return body


def _zone(body: dict[str, Any]) -> str:
    zone = body.get("timezone")
    if not isinstance(zone, str) or zone not in TIME_ZONES:
        raise _Refused(400, "unknown_time_zone")
    return zone


def _definition(body: dict[str, Any]) -> Definition:
    raw = body["definition"]
    if not body.get("draft", False):
        return read_stored(raw)
    # Which ids a dashboard gave is for whoever saves it to know; here an id only says which tile an answer is for.
    tiles = raw.get("tiles") if isinstance(raw, dict) else None
    ids = {t["id"] for t in tiles if isinstance(t, dict) and isinstance(t.get("id"), str)} if isinstance(tiles, list) else ()
    return check_draft(raw, issued=frozenset(ids))


def _asked(definition: Definition, body: dict[str, Any]) -> Asked:
    tiles, marks, dashboard = body.get("tiles"), body.get("pageMarks", []), body.get("dashboardId")
    if (not isinstance(tiles, list) or not all(map(_is_ref, tiles)) or not isinstance(marks, list)
            or not isinstance(dashboard, str | None) or len(dashboard or "") > 200 or not _is_text(dashboard or "")):
        raise _Refused(400, "bad_request")
    if not all(isinstance(m, dict) and set(m) == {"tile", "mark"} and _is_ref(m["tile"]) and isinstance(m["mark"], str)
               for m in marks) or len({m["tile"] for m in marks}) != len(marks):
        raise _Refused(400, "bad_request")
    return Asked(definition, tuple(tiles), {m["tile"]: m["mark"] for m in marks}, dashboard=dashboard,
                 follow_up=body.get("followUp", False), by_person=body.get("askedByPerson", False),
                 draft=body.get("draft", False))


def _is_text(value: str) -> bool:
    """Half of a character is no text: it cannot be written anywhere again."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


def _is_ref(ref: object) -> bool:
    return isinstance(ref, str | int) and not isinstance(ref, bool)


async def _limits(app: FastAPI) -> Limits:
    """The process's handle on the shared counts, opened by the first request that needs it."""
    held = getattr(app.state, _LIMITS, None)
    if held is None:
        try:
            async with asyncio.timeout(KEYED_SECONDS):
                leases = MessagingFactory.create_lease_manager(
                    logger, await MessagingUtils._get_redis_config(app.container))
                await leases.initialize()
        except Exception as exc:
            raise LimitsUnavailable from exc
        held = getattr(app.state, _LIMITS, None)
        if held is None:
            held = (leases, Limits(leases))
            setattr(app.state, _LIMITS, held)
        else:  # another request was opening it too
            await leases.cleanup()
    return held[1]


async def close_dashboard_limits(app: FastAPI) -> None:
    held = getattr(app.state, _LIMITS, None)
    if held is not None:
        setattr(app.state, _LIMITS, None)
        await held[0].cleanup()


__all__ = ["MAX_BODY_BYTES", "close_dashboard_limits", "refusal_of", "router", "served"]
