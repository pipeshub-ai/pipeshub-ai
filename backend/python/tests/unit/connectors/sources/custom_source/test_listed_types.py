"""``GET /connectors/registry`` lists Custom Source, before a first source exists, exactly where it is turned on.

Through the real route and registry with the real connector class.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.connectors.api import router as r
from app.connectors.core.registry.connector_registry import ConnectorRegistry
from app.connectors.sources.custom_source.connector import CustomSourceConnector
from app.connectors.sources.custom_source.model import SOURCE_TYPE
from app.core.org_context import bound_org_id, for_org
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.config_service import FakeConfigurationService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ON, OFF, UNREADABLE = "org-on", "org-off", "org-unreadable"


class _PerOrganization(FakeConfigurationService):
    settings_per_organization = True

    async def get_config(self, key: str, default: object = None, use_cache: bool = False, **kwargs: object) -> object:
        if key != PLATFORM_SETTINGS_KEY:
            return await super().get_config(key, default=default, use_cache=use_cache, **kwargs)
        await asyncio.sleep(0)  # lets another call in between, as a real store does
        if bound_org_id() == UNREADABLE:
            raise ConnectionError("the settings store is away")
        return await super().get_config(f"{bound_org_id()}{key}", default=default, use_cache=use_cache, **kwargs)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("DATA_STORE", "neo4j")
    app = FastAPI()

    @app.middleware("http")
    async def _signed_in(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        org_id = request.headers["x-org"]
        request.state.user = {"userId": "u1", "orgId": org_id, "role": "admin"}
        with for_org(org_id, job="test"):
            return await call_next(request)

    container = MagicMock()
    container.logger.return_value = logging.getLogger("listed-types")
    container.config_service.return_value = _PerOrganization({
        f"{ON}{PLATFORM_SETTINGS_KEY}": {"featureFlags": {CONFIG.ENABLE_CUSTOM_SOURCES: True}},
        f"{OFF}{PLATFORM_SETTINGS_KEY}": {"featureFlags": {CONFIG.ENABLE_CUSTOM_SOURCES: False}},
    })
    app.container = container
    registry = ConnectorRegistry(container)
    registry.register_connector(CustomSourceConnector)
    app.state.connector_registry = registry
    app.state.graph_provider = AsyncMock()
    app.include_router(r.router)
    return TestClient(app)


def _listed(client: TestClient, org_id: str, **params: str) -> tuple[list[str], dict[str, int]]:
    answer = client.get("/api/v1/connectors/registry", params=params, headers={"x-org": org_id})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["pagination"]["totalCount"] == len(body["connectors"])
    return [c["type"] for c in body["connectors"]], body["registryCountsByScope"]


def test_it_is_listed_and_counted_where_it_is_turned_on(client: TestClient) -> None:
    assert _listed(client, ON, scope="team") == ([SOURCE_TYPE], {"personal": 0, "team": 1})
    assert _listed(client, ON, search="custom source")[0] == [SOURCE_TYPE]


@pytest.mark.parametrize("org_id", [OFF, UNREADABLE])
def test_it_is_neither_listed_nor_counted_elsewhere(client: TestClient, org_id: str) -> None:
    assert _listed(client, org_id, scope="team") == ([], {"personal": 0, "team": 0})


def test_one_organizations_switch_changes_nothing_for_another(client: TestClient) -> None:
    order = [ON, OFF, ON, UNREADABLE, OFF, ON]
    assert [bool(_listed(client, org_id, scope="team")[0]) for org_id in order] == [org_id == ON for org_id in order]


async def test_calls_of_several_organizations_at_once_each_get_their_own_answer(client: TestClient) -> None:
    order = [ON, OFF, UNREADABLE] * 20
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="http://test") as together:
        answers = await asyncio.gather(*(
            together.get("/api/v1/connectors/registry", params={"scope": "team"}, headers={"x-org": org_id}) for org_id in order
        ))
    assert [a.json()["registryCountsByScope"]["team"] for a in answers] == [int(org_id == ON) for org_id in order]


def test_it_is_not_a_personal_connector(client: TestClient) -> None:
    assert _listed(client, ON, scope="personal")[0] == []


def test_it_is_not_listed_on_a_store_it_is_not_offered_on(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STORE", "arangodb")
    assert _listed(client, ON, scope="team") == ([], {"personal": 0, "team": 0})


def test_its_icon_is_a_picture_the_dashboard_has(client: TestClient) -> None:
    answer = client.get("/api/v1/connectors/registry", params={"scope": "team"}, headers={"x-org": ON})
    path = answer.json()["connectors"][0]["iconPath"]
    assert path == "/icons/connectors/customsource.svg"
    assert (Path(__file__).parents[7] / "frontend" / "public" / path.lstrip("/")).is_file()
