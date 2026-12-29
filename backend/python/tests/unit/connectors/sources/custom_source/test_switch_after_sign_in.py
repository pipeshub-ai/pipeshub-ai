"""``ENABLE_CUSTOM_SOURCES`` is asked once the push token is verified, with its organization bound, and never of settings
kept per organization before anyone signed in."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares import auth as auth_module
from app.api.middlewares.caller_role import CallerRole, CallerRoleStatus
from app.api.middlewares.service_auth import install_service_auth
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source.router import install_ingest_routes
from app.core.org_context import bound_org_id
from app.services.featureflag.config.config import CONFIG
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.config_service import FakeConfigurationService
from tests.unit.api.test_ingest_scope import (
    JWT_SECRET,
    ORG,
    SCOPED_SECRET,
    push_token,
)

OTHER = "org-b"
_UNKNOWN_BELOW_INGEST = "/api/v1/connectors/s1/ingest/nothing"


@pytest.fixture(autouse=True)
def _node_says_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_STORE", "neo4j")
    role = CallerRole(CallerRoleStatus.VALID, "admin")
    monkeypatch.setattr(auth_module, "fetch_caller_role", AsyncMock(return_value=role))


class _PerOrganization(FakeConfigurationService):
    """Settings in which each organization has its own, and nothing can be read while none is bound."""

    settings_per_organization = True

    async def get_config(self, key: str, default: object = None, use_cache: bool = False, **kwargs: object) -> object:
        if key != PLATFORM_SETTINGS_KEY:
            return await super().get_config(key, default=default, use_cache=use_cache, **kwargs)
        org_id = bound_org_id()
        assert org_id is not None, "the switch was read before anyone signed in"
        return await super().get_config(f"{org_id}{key}", default=default, use_cache=use_cache, **kwargs)


def _service(on_for: str) -> TestClient:
    """The push routes as the connectors service mounts them, over settings in which one organization turned them on."""
    store = _PerOrganization(
        {
            config_node_constants.SECRET_KEYS.value: {"jwtSecret": JWT_SECRET, "scopedJwtSecret": SCOPED_SECRET},
            f"{on_for}{PLATFORM_SETTINGS_KEY}": {"featureFlags": {CONFIG.ENABLE_CUSTOM_SOURCES: True}},
        },
    )
    app = FastAPI()
    container = MagicMock()
    container.config_service.return_value = store
    app.container = container
    install_service_auth(app, [])
    install_ingest_routes(app)
    return TestClient(app, raise_server_exceptions=False)


def _status(client: TestClient, token: str | None) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(_UNKNOWN_BELOW_INGEST, headers=headers, json={}).status_code


def test_a_push_token_is_taken_only_where_its_own_organization_turned_the_routes_on() -> None:
    # 404 for a path no route takes is what a service whose push routes are open to the token answers.
    assert _status(_service(on_for=ORG), push_token()) == 404
    assert _status(_service(on_for=OTHER), push_token()) == 401


def test_a_caller_without_a_token_is_answered_the_same_either_way() -> None:
    assert _status(_service(on_for=ORG), None) == 401
    assert _status(_service(on_for=OTHER), None) == 401


@pytest.mark.parametrize("token", [push_token(), None], ids=["push token", "no token"])
def test_a_push_writes_no_error(token: str | None, caplog: pytest.LogCaptureFixture) -> None:
    client = _service(on_for=ORG)
    with caplog.at_level(logging.ERROR):
        _status(client, token)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
