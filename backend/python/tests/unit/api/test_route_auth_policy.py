"""Every mounted API route must declare which bearer-token classes it admits.

The auth middleware accepts service tokens for a small set of internal flows; a
route only admits one when its dependency opts in. These tests fail when a route
has no token policy at all, or when the set of routes reachable with a service
token changes without this file being reviewed. They also fail when a service
main that authenticates bearer tokens (query, connectors, Knowledge Hub read)
imports a router missing from ``_ROUTERS``, serves a route no test here checks, or
when a reviewed table names a route that does not exist.
"""

import importlib
from collections.abc import Callable, Iterable

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Mount, Route

# The service mains load the edition seams before any router; app.edition_config and
# app.api.routes.search import each other, so importing a router first would fail.
import app.edition_config  # noqa: F401
from app.api.middlewares.auth import (
    AUTH_POLICY_ATTR,
    AuthPolicy,
    deny_service_tokens,
    require_scopes,
    require_service_token,
)
from app.config.constants.service import OAuthScopes
from app.edition import KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES

# Every router the mains in _SKIPS_TOKEN_AUTH import, mounted or behind a switch;
# test_every_router_a_service_imports_is_listed keeps this complete. EE routers are
# None in CE; the EE build must run these tests against its own routers too.
_ROUTERS = {
    "search": ("app.api.routes.search", "router"),
    "chatbot": ("app.api.routes.chatbot", "router"),
    "speech": ("app.api.routes.speech", "router"),
    "agent": ("app.api.routes.agent", "router"),
    "skills": ("app.api.routes.skills", "router"),
    "toolsets": ("app.api.routes.toolsets", "router"),
    "health": ("app.api.routes.health", "router"),
    "record_access": ("app.api.routes.record_access", "router"),
    "dashboard_reports": ("app.api.routes.dashboard_reports", "router"),
    "dashboard_tiles": ("app.api.routes.dashboard_tiles", "router"),
    "record_rows": ("app.api.routes.record_rows", "router"),
    "control_plane_drivers": ("app.api.routes.control_plane_drivers", "router"),
    "ai_models_registry": ("app.api.routes.ai_models_registry", "router"),
    "code_graph": ("app.api.routes.code_graph", "router"),
    "graph_view": ("app.api.routes.graph_view", "router"),
    "entity": ("app.api.routes.entity", "router"),
    "knowledge_search": ("app.api.routes.knowledge_search", "router"),
    "entity_tools": ("app.api.routes.entity_tools", "router"),
    "mcp_servers": ("app.api.routes.mcp_servers", "router"),
    "api_toolsets": ("app.api.routes.api_toolsets", "router"),
    "kb": ("app.connectors.sources.localKB.api.kb_router", "kb_router"),
    "knowledge_hub": (
        "app.connectors.sources.localKB.api.knowledge_hub_router",
        "knowledge_hub_router",
    ),
    "connectors": ("app.connectors.api.router", "router"),
    "artifacts": ("app.connectors.api.artifacts_router", "artifacts_router"),
    "parsing": ("app.api.routes.parsing", "router"),
    "extraction": ("app.api.routes.extraction", "router"),
    "records": ("app.api.routes.records", "router"),
    "data_explorer": ("app.api.routes.data_explorer", "router"),
    "harness": ("app.api.routes.harness", "router"),
    "knowledge_publications": ("app.api.routes.knowledge_publications", "router"),
    "openai_models": ("app.api.routes.openai_models", "router"),
    "demo_data": ("app.modules.demo_data.router", "demo_data_router"),
    "coding_sessions": ("app.api.routes.coding_sessions", "router"),
    "local_repos": ("app.api.routes.local_repos", "router"),
    "kb_push": ("app.connectors.sources.localKB.api.kb_router", "kb_push_router"),
    "permission_explain": (
        "app.connectors.api.permission_explain_router",
        "permission_explain_router",
    ),
    "user_access": ("app.connectors.api.user_access_router", "user_access_router"),
    "citation_verification": ("app.api.routes.citation_verification", "router"),
    "custom_source": ("app.connectors.sources.custom_source.router", "ingest_router"),
    "custom_source_admin": ("app.connectors.sources.custom_source.admin_router", "router"),
}

# Router routes the middleware never authenticates (the main's EXCLUDE_PATHS), so a
# token policy there would answer 401. Each checks its own credential.
_TOKEN_FREE_ROUTES = {
    # The emailed connect link: its hashed, expiring link token.
    ("user_access", "POST", "/api/v1/connectors/user-access/link/info"),
    ("user_access", "POST", "/api/v1/connectors/user-access/link/authorize"),
    ("user_access", "POST", "/api/v1/connectors/user-access/link/complete"),
    ("user_access", "POST", "/api/v1/connectors/user-access/link/opt-out"),
    # The harness worker: require_worker_credential on the router.
    ("harness", "POST", "/runs/{run_id}/claim"),
}

# Routes declared on the app itself that the middleware never authenticates.
_TOKEN_FREE_APP_ROUTES = {
    # Liveness and store-connectivity probes, for monitoring and Node's health route.
    ("app.query_main", "GET", "/health"),
    ("app.connectors_main", "GET", "/health"),
    ("app.connectors_main", "GET", "/health/graph-db"),
    ("app.connectors_main", "GET", "/health/vector-db"),
    ("app.kh_read_main", "GET", "/health"),
}

# Each main that authenticates bearer tokens, with its rule for skipping that:
# AuthenticateRequests (query, prefix match) and install_service_auth (connectors and
# Knowledge Hub read, exact match).
_SKIPS_TOKEN_AUTH = {
    "app.query_main": lambda module, path: module._is_open(path),
    "app.connectors_main": lambda module, path: path in module.EXCLUDE_PATHS,
    "app.kh_read_main": lambda module, path: path in module.OPEN_PATHS,
}

# Every route that admits a service token, with the scopes it admits. A route declared
# on an app itself is keyed by its main, e.g. ("app.connectors_main", "GET", path).
_SERVICE_TOKEN_ROUTES = {
    # Node's agent-erasure sweeper (H5): an agent's tombstone, before it erases the agent's memories.
    ("agent", "GET", "/{agent_id}/internal/deletion"): {"agent:erase"},
    # WP-51: the usage report and budget notices name agents by key, for the token's org only.
    ("agent", "POST", "/internal/names"): {"agent:names"},
    # MEM-V2-CIT-3b: Node's citation checks, for the token's org only.
    ("citation_verification", "POST", "/citations/internal/verify"): {"citation:verify"},
    ("citation_verification", "POST", "/citations/internal/locate-blocks"): {"citation:verify"},
    # Node's control plane (CPD-7): one org's legacy capability facts for its migration and sync.
    ("control_plane_drivers", "GET", "/legacy/capabilities"): {"capabilities:read"},
    ("control_plane_drivers", "GET", "/directory/users/{userId}/teams"): {"directory:read"},
    # Node's classification approver routing (OWD-15): whether a team of the token's org has an admin besides the
    # requester. A count only, org from the token.
    ("control_plane_drivers", "GET", "/directory/teams/{teamId}/owners"): {"directory:read"},
    ("agent", "GET", "/{agent_id}/readiness"): {"conversation:create"},
    ("chatbot", "POST", "/chat/attachments/upload"): {"conversation:create"},
    ("chatbot", "POST", "/chat/attachments/permissions"): {"conversation:permissions"},
    ("chatbot", "DELETE", "/chat/attachments/permissions"): {"conversation:permissions"},
    ("chatbot", "POST", "/chat/artifacts/permissions"): {"conversation:permissions"},
    ("chatbot", "DELETE", "/chat/artifacts/permissions"): {"conversation:permissions"},
    # Node's erasure job (E7): a deleted conversation's artifacts, discarded drafts.
    ("chatbot", "POST", "/chat/artifacts/erase"): {"conversation:erase"},
    # ...and a record delete's artifacts: those made from the record, or by a run that read it, lose their content.
    ("chatbot", "POST", "/chat/artifacts/redact"): {"conversation:erase"},
    # ...and the chat attachments its messages carried (QA15-F4).
    ("chatbot", "POST", "/chat/attachments/erase"): {"conversation:erase"},
    # Node's unsent-upload collector (CLEANUP-G5): the token's org's uploads waiting for a message, and marking
    # those a message carries as sent. Org from the token, never the body.
    ("chatbot", "POST", "/chat/attachments/unsent"): {"conversation:erase"},
    ("chatbot", "POST", "/chat/attachments/sent"): {"conversation:erase"},
    # Node's org erasure (CLEANUP-G1): one page of the token's org's uploads, artifacts and
    # skill drafts; the body names no org.
    ("chatbot", "POST", "/chat/org/erase"): {"conversation:erase"},
    # ...and how many entries the memory index still holds for that org.
    ("chatbot", "POST", "/chat/org/memory-entries"): {"conversation:erase"},
    # Node's session erasure step `traces` (CLEANUP-OPIK): a conversation's traces in Opik, ids checked against
    # the token's org's conversation and runs.
    ("chatbot", "POST", "/chat/traces/erase"): {"conversation:erase"},
    # "Continue privately" (SS3): a conversation's artifact versions copied into the forker's copy.
    ("chatbot", "POST", "/chat/artifacts/copy"): {"conversation:fork"},
    ("chatbot", "POST", "/chat/records/access"): {"conversation:permissions"},
    (
        "connectors",
        "GET",
        "/api/v1/{org_id}/{user_id}/{connector}/record/{record_id}/signedUrl",
    ): {"connector:signedUrl"},
    ("connectors", "GET", "/api/v1/internal/stream/record/{record_id}/"): {"connector:signedUrl"},
    ("connectors", "GET", "/api/v1/index/{org_id}/{connector}/record/{record_id}"): {
        "connector:signedUrl"
    },
    ("connectors", "GET", "/api/v1/internal/records/{record_id}/content"): {"record:content"},
    ("connectors", "GET", "/api/v1/connectors/internal/all-scheduled"): {"fetch:config"},
    ("parsing", "POST", "/api/v1/parse"): {"document:parse"},
    ("parsing", "GET", "/api/v1/parse/providers"): {"document:parse"},
    ("extraction", "POST", "/api/v1/extract/classify"): {"document:classify"},
    ("entity", "PATCH", "/api/v1/entity/user/email"): {"entity:user:write"},
    ("entity", "POST", "/api/v1/entity/internal/push-door/close"): {"push_door:close"},
    # Node user and org deletion (C-14): a deleted principal's personal toolset and MCP instances.
    ("entity", "POST", "/api/v1/entity/internal/personal-instances/erase"): {"principal:erase"},
    # Node's check of project files: takes away what a project doesn't give, never adds.
    ("entity", "POST", "/api/v1/entity/internal/project-access/limit"): {"principal:erase"},
    # Node's projects: grants on a project's files. The caller, when it names one, has to own the collection.
    ("kb", "POST", "/api/v1/kb/{kb_id}/permissions"): {"project-files:grant"},
    ("kb", "DELETE", "/api/v1/kb/{kb_id}/permissions"): {"project-files:grant"},
    # Node user deletion and restore: the person's own access to project files, org from the token.
    ("entity", "POST", "/api/v1/entity/internal/project-access/end"): {"principal:erase"},
    ("entity", "POST", "/api/v1/entity/internal/project-access/give-back"): {"principal:erase"},
    ("entity", "POST", "/api/v1/entity/internal/user-node"): {"entity:user:ensure"},
    # Node opening a project: what the stored project gives teams that already have access to its files.
    ("kb", "POST", "/api/v1/kb/{kb_id}/internal/team-level"): {"project-files:level"},
    # Node's memory reconciliation (memory v2 CHAT-3): the org's chat-record nodes in memory's own graph collection.
    ("entity", "GET", "/api/v1/entity/internal/memory/chat-nodes"): {"memory:graph"},
    ("entity", "POST", "/api/v1/entity/internal/memory/chat-nodes"): {"memory:graph"},
    ("extraction", "POST", "/api/v1/extract/entities"): {"document:classify"},
}
# The knowledge hub's two browse routes admit the edition's browse scopes; none here (app/edition.py).
_SERVICE_TOKEN_ROUTES.update(
    {
        ("knowledge_hub", "GET", path): set(KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES)
        for path in ("/api/v1/knowledge-hub/nodes", "/api/v1/knowledge-hub/nodes/{parent_type}/{parent_id}")
        if KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES
    }
)


def _mounted_routes() -> list[tuple[str, APIRoute]]:
    routes = []
    for name, (module, attr) in _ROUTERS.items():
        router = getattr(importlib.import_module(module), attr)
        routes.extend((name, route) for route in router.routes if isinstance(route, APIRoute))
    return routes


def _policies(route: APIRoute) -> list[AuthPolicy]:
    found = []
    pending = [route.dependant]
    while pending:
        dependant = pending.pop()
        policy = getattr(dependant.call, AUTH_POLICY_ATTR, None)
        if policy is not None:
            found.append(policy)
        pending.extend(dependant.dependencies)
    return found


def _methods(route: APIRoute) -> list[str]:
    return sorted(route.methods or ())


def _listed(owner: str, route: APIRoute, table: set[tuple[str, str, str]]) -> bool:
    """Every method is in the table: a reviewed GET says nothing of a POST at its path."""
    methods = _methods(route)
    return bool(methods) and all((owner, method, route.path) in table for method in methods)


def _service_scopes(route: APIRoute) -> set[str]:
    return set().union(*(policy.service_scopes for policy in _policies(route)))


_ROUTES = _mounted_routes()


@pytest.mark.parametrize(
    ("router_name", "route"),
    _ROUTES,
    ids=[f"{name}:{'/'.join(_methods(route))}:{route.path}" for name, route in _ROUTES],
)
def test_every_route_declares_a_token_policy(router_name: str, route: APIRoute) -> None:
    if _listed(router_name, route, _TOKEN_FREE_ROUTES):
        assert not _policies(route), f"{route.path} is listed as token-free but has a token policy"
        return
    assert _policies(route), (
        f"{router_name} {_methods(route)} {route.path} has no require_scopes, "
        "require_service_token or deny_service_tokens dependency"
    )


def test_inventoried_routers_hold_a_flat_list_of_routes():
    for name, (module, attr) in _ROUTERS.items():
        router = getattr(importlib.import_module(module), attr)
        for route in router.routes:
            assert isinstance(route, APIRoute), (
                f"{name} router holds {route!r}; _mounted_routes() only collects APIRoute, "
                "so it and any routes under it would go unchecked"
            )


def test_service_token_routes_match_the_reviewed_list():
    admitted = {}
    for name, route in _ROUTES:
        scopes = _service_scopes(route)
        if scopes:
            for method in _methods(route):
                admitted[(name, method, route.path)] = scopes
    # Routes declared on an app are compared in test_every_route_a_service_serves_is_checked.
    assert admitted == {key: scopes for key, scopes in _SERVICE_TOKEN_ROUTES.items() if key[0] in _ROUTERS}


def _is_service_only(owner: str, path: str) -> bool:
    """Built for service callers, so it must not also accept session/OAuth tokens."""
    return owner in {"parsing", "extraction"} or ("/internal/" in path and not path.endswith("/service-account"))


def _rejects_user_tokens(route: APIRoute) -> bool:
    return any(policy.kind == "service" for policy in _policies(route))


def test_internal_service_routes_reject_user_tokens():
    for name, route in _ROUTES:
        for method in _methods(route):
            if (name, method, route.path) in _SERVICE_TOKEN_ROUTES and _is_service_only(name, route.path):
                assert _rejects_user_tokens(route), route.path


# The mains are imported inside these tests, so collecting this file stays light.
@pytest.mark.parametrize("main", sorted(_SKIPS_TOKEN_AUTH))
def test_every_router_a_service_imports_is_listed(main: str) -> None:
    module = importlib.import_module(main)
    listed = {id(getattr(importlib.import_module(m), a)) for m, a in _ROUTERS.values()}
    missing = sorted(
        name
        for name, value in vars(module).items()
        if isinstance(value, APIRouter) and id(value) not in listed
    )
    assert not missing, f"{main} imports routers missing from _ROUTERS: {missing}"


def _is_docs_route(app: FastAPI, route: BaseRoute) -> bool:
    """FastAPI's own docs pages; anything else served at their paths is not."""
    docs = {app.openapi_url, app.docs_url, app.swagger_ui_oauth2_redirect_url, app.redoc_url}
    return type(route) is Route and route.path in docs and route.endpoint.__module__ == "fastapi.applications"


def _walked_as(served: APIRoute) -> tuple[str, APIRoute] | None:
    """The route of a listed router that ``served`` was included from. include_router copies a
    route under a prefix and keeps its endpoint, methods and token policies; the same endpoint
    registered another way is another route, which no router test checked."""
    policies = _policies(served)
    return next(
        (
            (name, route)
            for name, route in _ROUTES
            if route.endpoint is served.endpoint
            and route.methods == served.methods
            and served.path.endswith(route.path)
            and all(policy in policies for policy in _policies(route))
        ),
        None,
    )


def _served_route_problems(main: str, app: FastAPI, routes: Iterable[BaseRoute]) -> list[str]:
    module = importlib.import_module(main)
    problems = []
    admitted = {}
    for route in routes:
        if not isinstance(route, APIRoute):
            if not _is_docs_route(app, route):
                problems.append(
                    f"not an APIRoute, so no test checks it; serve it from a router in _ROUTERS: {route!r}"
                )
            continue
        where = f"{_methods(route)} {route.path} ({route.endpoint.__module__})"
        skipped = _SKIPS_TOKEN_AUTH[main](module, route.path)
        walked = _walked_as(route)
        free = _listed(main, route, _TOKEN_FREE_APP_ROUTES) or (
            walked is not None and _listed(*walked, _TOKEN_FREE_ROUTES)
        )
        if skipped and not free:
            problems.append(
                "the middleware skips it but it is not in _TOKEN_FREE_ROUTES (router route) "
                f"or _TOKEN_FREE_APP_ROUTES (app route), for every method: {where}"
            )
        elif free and not skipped:
            problems.append(
                "listed in _TOKEN_FREE_ROUTES or _TOKEN_FREE_APP_ROUTES but the middleware "
                f"authenticates it; drop the entry or add the path to the main's skip list: {where}"
            )
        elif free and _policies(route):
            problems.append(
                "the middleware skips it, so its token policy finds no caller and answers 401; "
                f"drop the policy, or the path from the main's skip list: {where}"
            )
        elif skipped or walked:
            continue
        elif route.endpoint.__module__ != main or not _policies(route):
            problems.append(
                "no test checks its token policy; add its router to _ROUTERS, "
                f"or give the app route a token policy: {where}"
            )
        elif any(policy.kind == "service" or policy.service_scopes for policy in _policies(route)):
            admitted.update({(main, method, route.path): _service_scopes(route) for method in _methods(route)})
            if _is_service_only(main, route.path) and not _rejects_user_tokens(route):
                problems.append(f"an internal route that also accepts user tokens; use require_service_token: {where}")
    reviewed = {key: scopes for key, scopes in _SERVICE_TOKEN_ROUTES.items() if key[0] == main}
    if admitted != reviewed:
        problems.append(
            f"the app's own routes admit service tokens as {admitted}, but _SERVICE_TOKEN_ROUTES has {reviewed}"
        )
    return problems


@pytest.mark.parametrize("main", sorted(_SKIPS_TOKEN_AUTH))
def test_every_route_a_service_serves_is_checked(main: str) -> None:
    """A served route is skipped by the middleware exactly when it is reviewed token-free;
    every other one is walked through _ROUTERS, or declared in the main with a policy (and,
    exactly when that policy admits a service token, listed in _SERVICE_TOKEN_ROUTES)."""
    app = importlib.import_module(main).app
    problems = _served_route_problems(main, app, app.routes)
    assert not problems, f"{main}: {problems}"


def _planted(kind: str, app: FastAPI) -> BaseRoute:
    listed = next(route for name, route in _ROUTES if name == "openai_models")
    health = next(route for route in app.routes if route.path == "/health")
    return {
        "a method nobody reviewed on a token-free path": lambda: APIRoute(
            "/health", health.endpoint, methods=["GET", "POST"]
        ),
        "a token policy on a token-free route": lambda: APIRoute(
            "/health", health.endpoint, methods=["GET"], dependencies=[Depends(deny_service_tokens)]
        ),
        "a mount at a docs path": lambda: Mount("/docs", app=FastAPI()),
        "a page of ours at a docs path": lambda: Route("/docs", health.endpoint),
        "a listed router's endpoint under another path, without its policy": lambda: APIRoute(
            "/api/v1/models-alias", listed.endpoint, methods=sorted(listed.methods)
        ),
        "a listed router's endpoint at its own path, without its policy": lambda: APIRoute(
            f"/v1{listed.path}", listed.endpoint, methods=sorted(listed.methods)
        ),
    }[kind]()


@pytest.mark.parametrize(
    "kind",
    [
        "a method nobody reviewed on a token-free path",
        "a token policy on a token-free route",
        "a mount at a docs path",
        "a page of ours at a docs path",
        "a listed router's endpoint under another path, without its policy",
        "a listed router's endpoint at its own path, without its policy",
    ],
)
def test_an_unreviewed_route_is_reported(kind: str) -> None:
    app = importlib.import_module("app.query_main").app
    assert len(_served_route_problems("app.query_main", app, [*app.routes, _planted(kind, app)])) == 1


@pytest.mark.parametrize(
    ("dependency", "reported"),
    [
        (require_scopes(OAuthScopes.CONFIG_READ, service_scopes={"config:read"}), 1),
        (require_service_token("config:read"), 0),
    ],
    ids=["also admits users", "service only"],
)
def test_an_internal_app_route_must_reject_user_tokens(
    monkeypatch: pytest.MonkeyPatch, dependency: Callable[..., object], reported: int
) -> None:
    app = importlib.import_module("app.query_main").app
    path = "/api/v1/internal/example"
    health = next(route for route in app.routes if route.path == "/health")
    planted = APIRoute(path, health.endpoint, methods=["GET"], dependencies=[Depends(dependency)])
    monkeypatch.setitem(_SERVICE_TOKEN_ROUTES, ("app.query_main", "GET", path), {"config:read"})
    assert len(_served_route_problems("app.query_main", app, [*app.routes, planted])) == reported


def test_a_reviewed_service_admission_the_app_route_no_longer_makes_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = importlib.import_module("app.connectors_main").app
    monkeypatch.setitem(
        _SERVICE_TOKEN_ROUTES, ("app.connectors_main", "GET", "/health/vector-db/memory"), {"config:read"}
    )
    assert len(_served_route_problems("app.connectors_main", app, app.routes)) == 1


def test_every_reviewed_entry_names_a_route() -> None:
    """A stale entry would pre-approve whatever route later lands at its path."""
    known = {(name, method, route.path) for name, route in _ROUTES for method in _methods(route)}
    for main in _SKIPS_TOKEN_AUTH:
        app = importlib.import_module(main).app
        known |= {
            (main, method, route.path)
            for route in app.routes
            if isinstance(route, APIRoute)
            for method in _methods(route)
        }
    stale = sorted((_TOKEN_FREE_ROUTES | _TOKEN_FREE_APP_ROUTES | set(_SERVICE_TOKEN_ROUTES)) - known)
    assert not stale, f"_TOKEN_FREE_ROUTES, _TOKEN_FREE_APP_ROUTES or _SERVICE_TOKEN_ROUTES name no route: {stale}"
