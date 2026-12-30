"""A connector route that refuses a locked or deleting connector (``require_connector_not_locked``) answers 409, so the
published OpenAPI operation for it lists 409. A route added with the dependency and not documented fails here."""
from __future__ import annotations

import copy
import re

import pytest

from app.connectors.api.router import require_connector_not_locked, router
from tests.support.openapi_spec import openapi_spec


def _spec_path(path: str) -> str:
    """The route's path as the spec writes it: under the /api/v1 server, its parameters in camelCase."""
    def camel(m: re.Match[str]) -> str:
        head, *rest = m.group(1).split("_")
        return "{" + head + "".join(p.title() for p in rest) + "}"

    return re.sub(r"\{([a-z_]+)\}", camel, path.removeprefix("/api/v1"))


def _locked_routes() -> list[tuple[str, str]]:
    out = []
    for route in router.routes:
        if require_connector_not_locked in [d.dependency for d in getattr(route, "dependencies", [])]:
            out += [(method.lower(), route.path) for method in route.methods]
    return out


def test_every_route_that_refuses_a_locked_connector_documents_409() -> None:
    paths = openapi_spec()["paths"]
    routes = _locked_routes()
    assert routes, "no route declares require_connector_not_locked: the dependency was renamed"
    undocumented = [
        f"{method.upper()} {path}" for method, path in routes
        if "409" not in (paths.get(_spec_path(path), {}).get(method) or {}).get("responses", {})
    ]
    assert undocumented == []


@pytest.mark.parametrize("drop", ["operation", "path"])
def test_a_locked_route_missing_from_the_spec_fails_the_check(drop: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A route the spec does not publish at all is undocumented too, not skipped."""
    method, path = _locked_routes()[0]
    spec = copy.deepcopy(openapi_spec())
    if drop == "path":
        del spec["paths"][_spec_path(path)]
    else:
        del spec["paths"][_spec_path(path)][method]
    monkeypatch.setattr(f"{__name__}.openapi_spec", lambda: spec)
    with pytest.raises(AssertionError, match=f"{method.upper()} {re.escape(path)}"):
        test_every_route_that_refuses_a_locked_connector_documents_409()
