"""The graph explorer's reads: find a node, expand its neighbours, and revalidate nodes a client kept.

Every node and edge in a response went through ``VisibilityPolicy``. The scope
is the source's own (``code:read`` for code), checked per request because it
depends on the body. Nothing here is stored by a client or a proxy. Both
sources are refused while the Labs switch for the graph is off.
"""
from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app import platform_events
from app.agents.actions.code_graph.ops import RecordAccess
from app.api.connection_limit import groups_outside_limit, ids_outside_connection
from app.api.middlewares.auth import (
    connection_limit,
    deny_service_tokens,
    is_request_admin,
    require_scopes,
)
from app.api.routes.code_graph import (
    RETRY_AFTER_S,
    _caller,  # the code-graph routes' own reading of the caller
    _target,  # and of the repo a request names, with its connected-app limit
)
from app.modules.graph_view.models import (
    AccessPathRequest,
    ExpandRequest,
    KnowledgeSearchRequest,
    PathRequest,
    ResolveRequest,
    RevalidateRequest,
)
from app.modules.graph_view.policy import VisibilityPolicy
from app.modules.graph_view.policy_knowledge import KnowledgeVisibilityPolicy
from app.modules.graph_view.service import NOT_FOUND, GraphViewError, GraphViewService
from app.modules.graph_view.sources.code import CodeSource
from app.modules.graph_view.sources.knowledge import KnowledgeSource, bind_admin
from app.services.featureflag.platform_settings import is_knowledge_graph_view_enabled
from app.utils.entity_vector_store import load_entity_vector_store
from app.utils.error_class import log_failure
from app.utils.request_deadline import graph_view_deadline_seconds
from app.utils.store_deadline import bounded

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

NO_STORE = {"Cache-Control": "private, no-store"}
UNAVAILABLE = "Graph unavailable."
GRAPH_OFF = "The graph is turned off. An administrator can turn on Knowledge and Code Graphs in Labs."


class _NoStoreRoute(APIRoute):
    """Every answer from this router, refusals and validation errors included, carries ``NO_STORE``."""

    def get_route_handler(self) -> Callable[[Request], Awaitable[Any]]:
        handler = super().get_route_handler()

        async def no_store(request: Request) -> Any:  # noqa: ANN401
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                response = JSONResponse(
                    {"detail": [{"loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]}, status_code=422,
                )
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
            response.headers.update(NO_STORE)
            return response

        return no_store


router = APIRouter(prefix="/graph", route_class=_NoStoreRoute, dependencies=[Depends(deny_service_tokens)])

_Body = ExpandRequest | PathRequest | ResolveRequest | RevalidateRequest | AccessPathRequest | KnowledgeSearchRequest


async def _service(
    request: Request, body: _Body,
) -> tuple[GraphViewService, RecordAccess, VisibilityPolicy | KnowledgeVisibilityPolicy]:
    graph_provider = await request.app.container.graph_provider()
    org_id, user_id = _caller(request)
    admin = is_request_admin(request)
    entity_store = None
    if isinstance(body, KnowledgeSearchRequest):
        entity_store = await load_entity_vector_store(request.app.container, logger, org_id)
    service = GraphViewService({
        "code": CodeSource(graph_provider, org_id, user_id),
        "knowledge": bind_admin(
            KnowledgeSource(graph_provider, org_id, user_id, entity_store=entity_store), is_admin=admin),
    })
    await require_scopes(service.scope_for(body.source))(request)
    if not await is_knowledge_graph_view_enabled(request.app.container.config_service()):
        raise HTTPException(403, GRAPH_OFF)
    access = RecordAccess(graph_provider, org_id, user_id)
    if body.source == "knowledge":
        # Without a connected app's limit there is nothing to narrow, so no group is read for it.
        limited = connection_limit(request.state.user) is not None
        policy: VisibilityPolicy | KnowledgeVisibilityPolicy = KnowledgeVisibilityPolicy(
            graph_provider, org_id, user_id, is_org_admin=admin,
            outside_limit=lambda ids: ids_outside_connection(request, graph_provider, org_id, user_id, ids),
            groups_outside=(
                lambda groups: groups_outside_limit(request, graph_provider, org_id, user_id, groups)
            ) if limited else None,
        )
    else:
        policy = VisibilityPolicy(
            graph_provider, org_id, access, include_tests=getattr(body, "includeTests", False),
            outside_limit=lambda ids: ids_outside_connection(request, graph_provider, org_id, user_id, ids),
            groups_outside=lambda groups: groups_outside_limit(request, graph_provider, org_id, user_id, groups),
        )
    return service, access, policy


async def _run(
    request: Request, operation: str, body: _Body,
    call: Callable[..., Awaitable[dict[str, Any]]],
) -> JSONResponse:
    started, outcome, items = time.perf_counter(), "ok", {}
    seconds, guard = graph_view_deadline_seconds(), None
    try:
        async with bounded(seconds) as guard:
            service, access, policy = await _service(request, body)
            payload = await call(service, access, policy)
        items = {"nodes": len(payload.get("nodes", ())), "edges": len(payload.get("edges", ())),
                 "ids": len(payload.get("visible", ()))}
        return JSONResponse(payload)
    except GraphViewError as exc:
        outcome = "not_found" if exc.status == 404 else "bad_request"
        raise HTTPException(exc.status, exc.detail) from None
    except HTTPException as exc:
        if exc.status_code == 503:  # the connection-limit check could not answer: unavailable, not refused, and retried
            outcome = "unavailable"
            exc.headers = {**(exc.headers or {}), "Retry-After": str(RETRY_AFTER_S)}
        else:
            outcome = "refused"
        raise
    except Exception as exc:  # EntityAccessError, PermissionVerificationUnavailableError, a store error
        # Never an empty graph: "could not check" and "nothing there" need opposite handling.
        # The class only: a store's message can carry ids or query text.
        outcome = "unavailable"
        if isinstance(exc, TimeoutError) and guard is not None and guard.expired():
            # A hung store never raises: only the deadline ends the wait.
            log_failure(logger, "graph_view.deadline_exceeded", exc, include_error_text=False, operation=operation,
                        deadline_s=seconds)
        else:
            logger.error("graph view %s failed: %s", operation, type(exc).__name__)
        raise HTTPException(503, UNAVAILABLE, headers={"Retry-After": str(RETRY_AFTER_S)}) from None
    finally:
        platform_events.emit(
            "graph_view.request.completed",
            operation=operation, outcome=outcome, duration_seconds=time.perf_counter() - started,
            node_count=items.get("nodes", 0), edge_count=items.get("edges", 0), id_count=items.get("ids", 0),
        )


@router.post("/expand")
async def expand(request: Request, body: ExpandRequest) -> JSONResponse:
    return await _run(request, "expand", body, lambda s, access, policy: s.expand(body, access=access, policy=policy))


def _matching_repos(body: bytes) -> str:
    """A 409's words for the person at the graph view: which repositories share the name.

    The agent tool's message ends "Call again with `repo` set to one of them", which a person
    cannot act on; the view's own notice already says to choose one in the search box.
    """
    names = [str(n) for n in json.loads(body).get("repos") or []]
    return f"Matching repositories: {', '.join(names)}." if names else "More than one repository has that name."


@router.post("/resolve")
async def resolve(request: Request, body: ResolveRequest) -> JSONResponse:
    async def call(service: GraphViewService, access: RecordAccess, policy: VisibilityPolicy) -> dict[str, Any]:
        if body.source == "knowledge":
            return await service.resolve(body, "", "", access=access, policy=policy)
        graph_provider = await request.app.container.graph_provider()
        org_id, user_id = _caller(request)
        repo = await _target(request, graph_provider, org_id, user_id, body.repo, body.recordId)
        if isinstance(repo, JSONResponse):
            # An ambiguous repo names only repos the caller can read; every other refusal is one answer.
            if repo.status_code == 409:
                raise GraphViewError(409, _matching_repos(repo.body))
            raise GraphViewError(404, NOT_FOUND)
        return await service.resolve(body, repo.connector_id, repo.group_id, access=access, policy=policy)

    return await _run(request, "resolve", body, call)


@router.post("/path")
async def path(request: Request, body: PathRequest) -> JSONResponse:
    return await _run(request, "path", body, lambda s, access, policy: s.path(body, access=access, policy=policy))


@router.post("/revalidate")
async def revalidate(request: Request, body: RevalidateRequest) -> JSONResponse:
    return await _run(request, "revalidate", body, lambda s, access, policy: s.revalidate(body, policy=policy))


@router.post("/access-path")
async def access_path(request: Request, body: AccessPathRequest) -> JSONResponse:
    return await _run(request, "access_path", body, lambda s, access, policy: s.access_path(body, policy=policy))


@router.post("/search")
async def search(request: Request, body: KnowledgeSearchRequest) -> JSONResponse:
    return await _run(request, "search", body, lambda s, access, policy: s.search(body, policy=policy))
