"""From a source to a bound push client, through the connectors app with the real authentication."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from app import connectors_main
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.unit.connectors.sources.custom_source.test_push_callers import (
    bound,
    session,
    token,
)
from tests.unit.connectors.sources.custom_source.test_router import (
    ORG,
    SOURCE,
    World,
    world,
)

__all__ = ["bound", "world"]  # fixtures

CREDENTIALS = f"/api/v1/connectors/{SOURCE}/ingest-admin/credentials"
NEW = "ingest-new"


@pytest.fixture
def source(bound: World, monkeypatch: pytest.MonkeyPatch) -> World:
    """A source as creation leaves it: no credential yet."""
    bound.graph.apps[0].pop("ingestCredentials")

    async def update_node_fields_if_match(key: str, collection: str, updates: dict, expected: dict) -> bool:
        assert collection == "apps"
        app = next(a for a in bound.graph.apps if a["id"] == key)
        if any(app.get(f) != v for f, v in expected.items()):
            return False
        app.update(updates)
        return True

    bound.graph.update_node_fields_if_match = update_node_fields_if_match

    async def get_connector_instance(*, connector_id: str, **_: object) -> dict | None:
        return next((dict(a) for a in bound.graph.apps if a["id"] == connector_id), None)

    monkeypatch.setattr(connectors_main.app.state, "connector_registry",
                        SimpleNamespace(get_connector_instance=get_connector_instance), raising=False)
    return bound


async def send(method: str, path: str, bearer: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=connectors_main.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.request(method, path, headers={"Authorization": f"Bearer {bearer}"} if bearer else {})


async def push_status(world: World, client: str) -> int:
    return (await world.send("GET", "", auth=token(client))).status_code


async def test_a_client_pushes_once_bound_and_not_after_it_is_replaced_or_removed(source: World) -> None:
    admin = session("admin")
    assert await push_status(source, NEW) == 404

    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", admin)).json() == {"replaced": []}
    assert await push_status(source, NEW) == 200
    assert (await send("GET", CREDENTIALS, admin)).json() == {"clientIds": [NEW]}

    assert (await send("PUT", f"{CREDENTIALS}/ingest-next", admin)).json() == {"replaced": [NEW]}
    assert await push_status(source, NEW) == 404

    assert (await send("DELETE", f"{CREDENTIALS}/ingest-next", admin)).status_code == 204
    assert (await send("DELETE", f"{CREDENTIALS}/ingest-next", admin)).status_code == 204
    assert await push_status(source, "ingest-next") == 404


@pytest.mark.parametrize(
    ("bearer", "status"),
    [
        (session("member"), 404),
        (token(NEW), 401),  # refused by authentication: no other route takes the push scope
        (token("pat-" + ORG, user="u1", scope="connector:write"), 403),
        ("", 401),
    ],
    ids=["member", "push-client", "personal-token", "nobody"],
)
@pytest.mark.parametrize(("method", "path"), [("GET", ""), ("PUT", f"/{NEW}"), ("DELETE", f"/{NEW}")])
async def test_only_an_admin_signed_in_reads_or_binds(
    source: World, method: str, path: str, bearer: str, status: int,
) -> None:
    assert (await send(method, CREDENTIALS + path, bearer)).status_code == status
    assert "ingestCredentials" not in source.graph.apps[0]


async def test_a_source_that_is_being_deleted_keeps_its_credential(source: World) -> None:
    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", session("admin"))).status_code == 200
    source.graph.apps[0]["status"] = "DELETING"

    assert (await send("DELETE", f"{CREDENTIALS}/{NEW}", session("admin"))).status_code == 409
    assert source.graph.apps[0]["ingestCredentials"] == [NEW]


async def test_with_custom_sources_off_no_credential_is_bound(source: World) -> None:
    source.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = False

    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", session("admin"))).status_code == 404
    assert "ingestCredentials" not in source.graph.apps[0]


async def test_with_custom_sources_off_an_admin_still_reads_and_revokes(source: World) -> None:
    assert (await send("PUT", f"{CREDENTIALS}/{NEW}", session("admin"))).status_code == 200
    source.config._nodes[PLATFORM_SETTINGS_KEY]["featureFlags"][CONFIG.ENABLE_CUSTOM_SOURCES] = False

    listed = await send("GET", CREDENTIALS, session("admin"))
    assert (listed.status_code, listed.json()) == (200, {"clientIds": [NEW]})
    assert (await send("DELETE", f"{CREDENTIALS}/{NEW}", session("admin"))).status_code == 204
    assert source.graph.apps[0]["ingestCredentials"] == []
