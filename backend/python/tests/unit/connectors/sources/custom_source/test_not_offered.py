"""Custom sources are offered on Neo4j and PostgreSQL. On any other graph store the flag counts as off whatever is stored,
and every way in answers ``not_supported_yet``; what exists can still be read, revoked and deleted."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import custom_source_stores
from app.connectors.sources.custom_source import contract
from app.connectors.sources.custom_source.router import ingest_router
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import (
    PLATFORM_SETTINGS_KEY,
    is_custom_sources_enabled,
)
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from tests.unit.connectors.sources.custom_source.test_admin_router import (
    world as admin_world,
)
from tests.unit.connectors.sources.custom_source.test_credential_routes import (
    CREDENTIALS,
    NEW,
    send,
    source,
)
from tests.unit.connectors.sources.custom_source.test_push_callers import bound, session
from tests.unit.connectors.sources.custom_source.test_router import World, world
from tests.unit.connectors.sources.custom_source.test_source_type import (
    body,
    create_request,
    post,
)

__all__ = ["admin_world", "bound", "source", "world"]  # fixtures

APP = Path(custom_source_stores.__file__).parents[1]
MESSAGE = "Custom sources are not supported on ArangoDB yet."
REFUSED = {"reasonCode": "not_supported_yet", "message": MESSAGE}
OFF = [None, "arangodb", "ArangoDB", "", "arango", "mongodb", "neo4j2", "neo4j "]
CHANGES = [("PUT", "/settings"), ("POST", "/reopen"), ("POST", "/held-emails/confirm")]


def named(monkeypatch: pytest.MonkeyPatch, store: str | None) -> None:
    if store is None:
        monkeypatch.delenv("DATA_STORE")
    else:
        monkeypatch.setenv("DATA_STORE", store)


@pytest.fixture(params=OFF, ids=str)
def elsewhere(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    named(monkeypatch, request.param)


@pytest.mark.parametrize(("store", "offered"), [*((s, False) for s in OFF), ("neo4j", True), ("NEO4J", True), ("postgres", True)])
async def test_the_stored_flag_counts_only_on_a_store_they_are_offered_on(
    monkeypatch: pytest.MonkeyPatch, world: World, store: str | None, offered: bool,
) -> None:
    named(monkeypatch, store)
    assert await is_custom_sources_enabled(world.config) is offered


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize(
    ("method", "path"),
    [*sorted({(m, r.path.partition("/ingest")[2]) for r in ingest_router.routes for m in r.methods}), ("POST", "/nothing-here")],
)
async def test_every_push_route_refuses(elsewhere: None, world: World, method: str, path: str, flag: bool) -> None:
    world.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = flag
    answer = await world.send(method, path.replace("{", "").replace("}", ""), content=b"{}")
    assert (answer.status_code, answer.json()) == (409, {"detail": REFUSED})
    assert (world.bound, world.writer.calls) == ([], [])


@pytest.mark.parametrize("flag", [True, False])
async def test_no_credential_is_bound_and_the_ones_there_are_can_be_read_and_revoked(
    monkeypatch: pytest.MonkeyPatch, source: World, flag: bool,
) -> None:
    admin = session("admin")
    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", admin)).status_code == 200
    named(monkeypatch, "arangodb")
    source.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = flag

    answer = await send("PUT", f"{CREDENTIALS}/another", admin)
    assert (answer.status_code, answer.json()["detail"]) == (409, REFUSED)
    assert (await send("GET", CREDENTIALS, admin)).json() == {"clientIds": [NEW]}
    assert (await send("DELETE", f"{CREDENTIALS}/{NEW}", admin)).status_code == 204
    assert source.graph.apps[0]["ingestCredentials"] == []


async def test_who_may_not_bind_is_told_that_and_no_more(elsewhere: None, source: World) -> None:
    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", "")).status_code == 401


@pytest.mark.parametrize(("method", "path"), CHANGES)
def test_an_admin_changes_nothing_and_still_reads(elsewhere: None, admin_world: MagicMock, method: str, path: str) -> None:
    for admin_world.flag.return_value in (True, False):
        answer = admin_world.call(method, path, {}, headers={"if-match": '"none"'})
        assert (answer.status_code, answer.json()["detail"]) == (409, REFUSED)
    assert admin_world.call("GET", "/settings").status_code == 200


@pytest.mark.parametrize("flag", [True, False])
async def test_no_source_is_made(elsewhere: None, monkeypatch: pytest.MonkeyPatch, flag: bool) -> None:
    from app.connectors.api import router as routes

    request = create_request(body())
    seen: list = []
    refuse = routes.refuse_where_not_offered

    def noted() -> None:
        try:
            refuse()
        except Exception as e:
            seen.append(e.detail)
            raise

    monkeypatch.setattr(routes, "refuse_where_not_offered", noted)
    assert (await post(request, flag=flag), seen) == (409, [REFUSED])
    request.app.state.connector_registry.create_connector_instance_on_configuration.assert_not_awaited()


def test_the_code_is_final_for_a_client() -> None:
    assert contract.REQUEST_CODES["not_supported_yet"] == (409, False)


# ---------------------------------------------------------------- nothing an installation sets opens it


def test_the_stores_are_written_in_the_code_and_nothing_in_the_product_changes_them() -> None:
    assert custom_source_stores.STORES == {"neo4j", "postgres"}
    written = [
        node for node in ast.walk(ast.parse(Path(custom_source_stores.__file__).read_bytes()))
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "STORES" for t in node.targets)
    ]
    assert [ast.unparse(n.value) for n in written] == ["frozenset({'neo4j', 'postgres'})"]
    others = [
        str(path.relative_to(APP)) for path in APP.rglob("*.py")
        if path != Path(custom_source_stores.__file__) and "custom_source_stores" in (text := path.read_text("utf-8", "replace")) and (
            "custom_source_stores.STORES" in text or "import STORES" in text or "    STORES,\n" in text)
    ]
    assert others == []


async def test_no_setting_and_no_environment_variable_opens_them(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every variable the product reads by name set to something that says yes, and every setting."""
    quoted = re.compile(r"""["']([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)["']""")
    names = {name for path in APP.rglob("*.py") for name in quoted.findall(path.read_text("utf-8", "replace"))} - {"DATA_STORE"}
    assert "ENABLE_CUSTOM_SOURCES" in names
    assert len(names) > 300
    for value in ("true", "neo4j"):
        for name in names:
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("DATA_STORE", "arangodb")
        yes = MagicMock(get_config=AsyncMock(return_value={"featureFlags": dict.fromkeys(names, True), "arangodb": True}))
        assert custom_source_stores.offered_here() is False
        assert await is_custom_sources_enabled(yes) is False
        assert ArangoHTTPProvider(MagicMock(), MagicMock()).takes_custom_sources() is False
