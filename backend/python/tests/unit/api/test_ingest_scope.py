"""A token holding ``connector:ingest`` is refused by every service that accepts a person's or an OAuth token,
except on a route marked for it.

The routes are walked from each service's own ``app`` object, so one added to a main is probed without anyone
listing it here.
"""

from __future__ import annotations

import importlib
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from fastapi import Depends, FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.routing import Mount, WebSocketRoute

# The service mains load the edition seams before any router.
import app.edition_config  # noqa: F401
from app.api.middlewares import auth as auth_module
from app.api.middlewares.auth import authMiddleware, require_scopes
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.ingest_scope import INGEST_SCOPE, accepts_ingest_token
from app.api.middlewares.service_auth import install_service_auth
from app.config.constants.service import OAuthScopes, config_node_constants
from app.connectors.sources.custom_source.router import install_ingest_routes
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.config_service import FakeConfigurationService
from tests.support.edition_defaults import unauthenticated_routes_of_this_build

JWT_SECRET = "ingest-scope-jwt-secret-0123456789abcdef"
SCOPED_SECRET = "ingest-scope-scoped-secret-0123456789ab"
ORG = "64b0000000000000000000a1"

# Every service that reads a person's or an OAuth token. (The embedding server takes its own server key only.)
SERVICES = [
    "app.connectors_main",
    "app.query_main",
    "app.kh_read_main",
    "app.indexing_main",
    "app.parsing_main",
    "app.extraction_main",
    "app.docling_main",
]

# Routes that authenticate nobody. A route added without sign-in fails here until it is reviewed and listed.
_DOCS = {"GET /openapi.json", "GET /docs", "GET /docs/oauth2-redirect", "GET /redoc"}
PUBLIC: dict[str, set[str]] = {
    "app.connectors_main": {
        "GET /health",
        "GET /health/graph-db",
        "GET /health/vector-db",
        # A connect link from an email: the link token in the body is the credential.
        "POST /api/v1/connectors/user-access/link/info",
        "POST /api/v1/connectors/user-access/link/authorize",
        "POST /api/v1/connectors/user-access/link/complete",
        "POST /api/v1/connectors/user-access/link/opt-out",
    },
    "app.query_main": {"GET /health"},
    "app.kh_read_main": {"GET /health"},
    "app.indexing_main": _DOCS | {"GET /health"},
    "app.parsing_main": _DOCS | {"GET /health", "GET /health/live", "GET /health/ready", "GET /metrics"},
    "app.extraction_main": _DOCS | {"GET /health"},
    "app.docling_main": _DOCS | {"GET /health"},
}


_INGEST = "/api/v1/connectors/{connectorId}/ingest"
# The routes that take a push token. Each binds the caller to one source itself before it does anything.
MARKED: dict[str, set[str]] = {
    "app.connectors_main": {
        f"GET {_INGEST}",
        f"GET {_INGEST}/problems",
        f"GET {_INGEST}/schema",
        f"GET {_INGEST}/sessions/{{sessionId}}",
        f"PUT {_INGEST}/schema",
        f"POST {_INGEST}/sessions",
        f"POST {_INGEST}/sessions/{{sessionId}}/abort",
        f"POST {_INGEST}/sessions/{{sessionId}}/complete",
        f"POST {_INGEST}/access/changes",
        f"POST {_INGEST}/containers",
        f"POST {_INGEST}/delete",
        f"POST {_INGEST}/groups",
        f"POST {_INGEST}/items",
        f"POST {_INGEST}/items/access",
        f"POST {_INGEST}/status",
        f"POST {_INGEST}/uploads",
        f"POST {_INGEST}/uploads/abort",
        f"POST {_INGEST}/uploads/complete",
    },
}


def push_token(*extra: str) -> str:
    return jwt.encode(
        {
            "userId": "ingest-client",
            "client_id": "ingest-client",
            "orgId": ORG,
            "iss": "https://issuer.invalid",
            "tokenType": "oauth",
            "scope": " ".join([INGEST_SCOPE, *extra]),
            "exp": 4_000_000_000,
        },
        JWT_SECRET,
        algorithm="HS256",
    )


EVERY_OTHER_SCOPE = [scope.value for scope in OAuthScopes]


class _Config(FakeConfigurationService):
    def __init__(self, *, custom_sources: bool = True) -> None:
        super().__init__(
            {config_node_constants.SECRET_KEYS.value: {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET}},
            flags={CONFIG.ENABLE_CUSTOM_SOURCES: custom_sources},
        )


def _container(config: object) -> MagicMock:
    container = MagicMock()
    container.config_service.return_value = config
    return container


@pytest.fixture(autouse=True)
def _node_says_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STORE", "neo4j")     # where custom sources are offered
    """Node confirming every OAuth token, so that only the scope stands between the token and a route."""
    monkeypatch.setattr(auth_module, "fetch_caller_role", AsyncMock(return_value=CallerRole(CallerRoleStatus.VALID, "admin")))


def _routes(app, prefix: str = "") -> list[tuple[str, str]]:
    found = []
    for route in app.routes:
        if isinstance(route, Mount):
            found += _routes(route.app, prefix + route.path)
            continue
        methods = ["WEBSOCKET"] if isinstance(route, WebSocketRoute) else sorted(set(route.methods or ()) - {"HEAD"})
        found += [(method, prefix + route.path) for method in methods]
    return found


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "aaaaaaaaaaaaaaaaaaaaaaaa", path)


def _status(client: TestClient, method: str, path: str, token: str | None) -> int | str:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if method == "WEBSOCKET":
        try:
            with client.websocket_connect(_concrete(path), headers=headers):
                return "accepted"
        except Exception as e:
            return getattr(e, "status_code", None) or f"closed {getattr(e, 'code', type(e).__name__)}"
    try:
        return client.request(method, _concrete(path), headers=headers, json={}).status_code
    except Exception as e:
        return type(e).__name__


@pytest.mark.timeout(300)
@pytest.mark.parametrize("module", SERVICES)
def test_a_push_token_opens_no_route_of_the_service(module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    main = importlib.import_module(module)
    service = main.app
    # The query app starts its stores on the first request that reaches a route; there are none here.
    if start := getattr(main, "get_initialized_container", None):
        monkeypatch.setitem(service.dependency_overrides, start, lambda: None)
    mounted = [route.app for route in service.routes if isinstance(route, Mount)]
    for application in (service, *mounted):
        monkeypatch.setattr(application, "container", _container(_Config()), raising=False)
    if start_up := getattr(main, "service_start", None):
        monkeypatch.setattr(start_up, "ready", True)  # until its start is done it answers every route 503
    client = TestClient(service, raise_server_exceptions=False)
    public = PUBLIC.get(module, set())
    marked = MARKED.get(module, set())
    assert marked == {
        f"{method} {route.path}" for route in service.routes
        if getattr(getattr(route, "endpoint", None), "__accepts_ingest_token__", False)
        for method in route.methods
    }
    routes = _routes(service)
    assert routes, f"no routes found on {module}"
    # What this build answers without a sign-in besides PUBLIC: a push token must make no difference there.
    unauthenticated = unauthenticated_routes_of_this_build().get(module, frozenset())
    assert unauthenticated <= {f"{method} {path}" for method, path in routes}, "listed as open but not mounted"
    for method, path in (key.split(" ", 1) for key in sorted(unauthenticated)):
        for token in (None, push_token(), push_token(*EVERY_OTHER_SCOPE)):
            assert _status(client, method, path, token) == 200, f"{method} {path}"

    open_routes = []
    for scopes in ([], EVERY_OTHER_SCOPE):
        token = push_token(*scopes)
        for method, path in routes:
            key = f"{method} {path}"
            # Not called: with no sign-in there is no token to read, and several reach for live stores.
            if key in public or key in marked or key in unauthenticated:
                continue
            status = _status(client, method, path, token)
            if status != 401 and not str(status).startswith("closed"):
                open_routes.append(f"{key} -> {status}")
    print("OPEN", module, open_routes)
    assert open_routes == []
    assert public <= {f"{m} {p}" for m, p in routes}, "a listed public route is gone"


def _marked_app(config: object, *, per_route: bool) -> FastAPI:
    """A push route beside an ordinary one, authenticated the two ways the services do it."""
    dependencies = [Depends(authMiddleware)] if per_route else []
    app = FastAPI()
    app.container = _container(config)
    if not per_route:
        install_service_auth(app, [])
    token_policy = [*dependencies, Depends(require_scopes(OAuthScopes.KB_WRITE))] if per_route else []

    @app.post("/push/{source_id}", dependencies=dependencies)
    @accepts_ingest_token
    async def push(source_id: str, request: Request) -> dict:
        return {"org": request.state.user["orgId"]}

    @app.get("/push/{source_id}", dependencies=dependencies)
    async def read(source_id: str) -> dict:
        return {}

    @app.post("/other", dependencies=token_policy or dependencies)
    async def other() -> dict:
        return {}

    @app.websocket("/push/{source_id}")
    async def socket(websocket: WebSocket) -> None:
        await websocket.accept()

    return app


@pytest.mark.parametrize("per_route", [False, True], ids=["middleware", "dependency"])
def test_only_the_marked_route_takes_a_push_token(per_route: bool) -> None:
    client = TestClient(_marked_app(_Config(), per_route=per_route), raise_server_exceptions=False)
    token = push_token()

    assert _status(client, "POST", "/push/s1", token) == 200
    assert _status(client, "GET", "/push/s1", token) == 401
    assert _status(client, "POST", "/other", push_token(*EVERY_OTHER_SCOPE)) == 401
    assert _status(client, "POST", "/nowhere", token) in (401, 404)
    if not per_route:
        assert _status(client, "WEBSOCKET", "/push/s1", token) != "accepted"


_ONE_SOURCE = "/api/v1/connectors/s1"


def _push_service(*, enabled: bool) -> TestClient:
    """The push routes as the connectors service mounts them: authentication, then their gate outside it."""
    app = FastAPI()
    app.container = _container(_Config(custom_sources=enabled))
    install_service_auth(app, [])
    install_ingest_routes(app)
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", f"{_ONE_SOURCE}/ingest/nothing"), ("DELETE", f"{_ONE_SOURCE}/ingest/items"),
     ("POST", f"{_ONE_SOURCE}/ingest/items/")],
    ids=["unknown-path", "wrong-method", "trailing-slash"],
)
def test_a_push_token_on_a_path_below_ingest_that_no_route_takes_gets_404(method: str, path: str) -> None:
    on, off = _push_service(enabled=True), _push_service(enabled=False)

    assert _status(on, method, path, push_token()) == 404
    assert _status(on, method, path, "not-a-token") == 401
    assert _status(off, method, path, push_token()) == 401


def test_a_marked_route_counts_as_unmarked_while_custom_sources_are_off() -> None:
    client = TestClient(_marked_app(_Config(custom_sources=False), per_route=False))
    assert _status(client, "POST", "/push/s1", push_token()) == 401


@pytest.mark.parametrize("failure", [ConnectionError, RuntimeError], ids=["unreachable", "other"])
@pytest.mark.parametrize("per_route", [False, True], ids=["middleware", "dependency"])
def test_a_flag_that_cannot_be_read_is_a_503_to_send_again_and_never_a_401(
    failure: type[Exception], per_route: bool,
) -> None:
    """A 401 would tell a source that its credential is dead."""
    class Unreadable(_Config):
        async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
            if key == PLATFORM_SETTINGS_KEY:
                raise failure("the store gave no answer")
            return await super().get_config(key, *args, **kwargs)

    client = TestClient(_marked_app(Unreadable(), per_route=per_route), raise_server_exceptions=False)
    answer = client.post("/push/s1", headers={"Authorization": f"Bearer {push_token()}"})

    assert answer.status_code == 503, answer.text
    assert answer.headers["Retry-After"] == "1"
    assert answer.json()["detail"]["reasonCode"] == "server_busy"
    # A route that takes no push token does not ask, and refuses the token as before.
    assert _status(client, "POST", "/other", push_token(*EVERY_OTHER_SCOPE)) == 401


async def test_the_shared_token_check_refuses_it_by_default() -> None:
    """``isJwtTokenValid`` is what every authMiddleware calls, so a request with no route is refused too."""
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/x",
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {push_token()}".encode())],
            "app": SimpleNamespace(container=_container(_Config())),
        }
    )
    with pytest.raises(auth_module.AuthRejected) as refused:
        await auth_module.isJwtTokenValid(request)
    assert refused.value.status_code == 401
