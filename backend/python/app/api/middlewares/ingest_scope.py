"""The push scope, ``connector:ingest``: a token that holds it is refused everywhere but on marked routes."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import HTTPException
from starlette.routing import Match

from app.config.constants.http_status_code import HttpStatusCode
from app.core.org_context import for_org
from app.services.featureflag.platform_settings import is_custom_sources_enabled

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from fastapi import Request

logger = logging.getLogger(__name__)

INGEST_SCOPE = "connector:ingest"
_MARK = "__accepts_ingest_token__"
SWITCH_IN_SCOPE = "custom_sources_enabled"
_Endpoint = TypeVar("_Endpoint", bound="Callable[..., Any]")
_INGEST_PATH = re.compile(r"/api/v1/connectors/[^/]+/ingest(?:/.*)?\Z")


def accepts_ingest_token(endpoint: _Endpoint) -> _Endpoint:
    """Mark a push route. With ``ENABLE_CUSTOM_SOURCES`` off the route counts as unmarked."""
    setattr(endpoint, _MARK, True)
    return endpoint


def carries_ingest_scope(claims: Mapping[str, object]) -> bool:
    return INGEST_SCOPE in str(claims.get("scope") or "").split()


async def _switch_on(request: Request, org_id: str | None) -> bool:
    """The switch for the organization. One that cannot be read is a 503 to send again, never "off": a source told its
    token cannot push would give its credential up."""
    if not org_id:
        return False
    try:
        with for_org(org_id, job="push_switch"):
            return await is_custom_sources_enabled(
                request.app.container.config_service(), on_unreadable="raise",
            ) is True
    except Exception as e:
        logger.warning("Could not check whether the route is open to pushed items: %s", type(e).__name__)
        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value,
            detail={"reasonCode": "server_busy", "message": "The server is busy. Send the request again later."},
            headers={"Retry-After": "1"},
        ) from None


async def weigh_push_switch(request: Request, org_id: str | None) -> None:
    """Whether the push routes are on for the caller's organization, told to the routes that match only while they are.
    Asked once the token is verified: before that nobody's settings can be read."""
    if not _INGEST_PATH.match(request.scope.get("path", "")):
        return
    request.scope[SWITCH_IN_SCOPE] = await _switch_on(request, org_id)


async def route_accepts_ingest(request: Request, org_id: str | None) -> bool:
    """Whether the route this request will reach takes a push token. Authentication runs before routing, so the
    route is found as Starlette's router finds it: the first full match. Anything unknown is a no."""
    try:
        await weigh_push_switch(request, org_id)
        for route in request.app.router.routes:
            match, _ = route.matches(request.scope)
            if match is Match.FULL:
                if getattr(getattr(route, "endpoint", None), _MARK, False) is not True:
                    return False
                return await _switch_on(request, org_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Could not check whether the route is open to pushed items: %s", type(e).__name__)
    return False


async def unknown_ingest_path(request: Request) -> bool:
    """Whether this is a path below ``.../ingest`` that no route takes with this method, in a service whose push routes
    are on: a push token gets 404 there, since 401 would tell its holder to replace a credential that works."""
    try:
        if not _INGEST_PATH.match(request.scope.get("path", "")):
            return False
        routes = request.app.router.routes
        if any(route.matches(request.scope)[0] is Match.FULL for route in routes):
            return False
        if not any(getattr(getattr(route, "endpoint", None), _MARK, False) is True for route in routes):
            return False
        return request.scope.get(SWITCH_IN_SCOPE) is True     # weighed for the token's organization
    except Exception as e:
        logger.warning("Could not check whether the path is a push path: %s", type(e).__name__)
    return False
