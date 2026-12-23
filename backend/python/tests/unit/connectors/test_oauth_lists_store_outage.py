"""An OAuth app list (and the lookups the flows make) that cannot reach the settings store answers 503
(``ConfigStoreUnavailable``), never "no apps". Reading an empty list on an outage made an admin page show no apps to
sign in with, and a flow answer "app not found". Real ``ConfigurationService`` over a store whose read fails.
"""

import hashlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes import toolsets
from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.api import connector_resolvers, router
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("oauth-lists-store-outage")
APPS = [{"_id": "a1", "orgId": "org1", "name": "App"}]


def _service() -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService(
        "aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log
    )
    kv.store = InMemoryKeyValueStore(log)
    with (
        patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}),
        patch.object(ConfigurationService, "_start_watch"),
    ):
        return ConfigurationService(log, kv)


def _down(svc: ConfigurationService):  # noqa: ANN202
    return patch.object(
        type(svc.store.store),
        "get_key",
        new_callable=AsyncMock,
        side_effect=ConnectionError("connection refused"),
    )


async def _seeded(path: str) -> ConfigurationService:
    svc = _service()
    assert await svc.set_config(path, APPS)
    return svc


async def test_the_connector_app_list_reads_what_is_stored_and_empty_when_nothing_is() -> (
    None
):
    svc = await _seeded(router._get_oauth_config_path("jira"))
    assert await router._get_oauth_configs_from_etcd("jira", svc) == APPS
    assert await router._get_oauth_configs_from_etcd("slack", svc) == []


async def test_the_connector_app_list_is_503_when_the_store_cannot_be_reached() -> None:
    svc = await _seeded(router._get_oauth_config_path("jira"))
    with _down(svc), pytest.raises(ConfigStoreUnavailable) as exc:
        await router._get_oauth_configs_from_etcd("jira", svc)
    assert exc.value.status_code == 503


async def test_the_admin_app_catalog_is_503_when_the_store_cannot_be_reached() -> None:
    svc = await _seeded(router._get_oauth_config_path("jira"))
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "org1", "role": "admin"}
    request.app.container.logger = MagicMock(return_value=log)
    with patch(
        "app.connectors.core.registry.oauth_config_registry.get_oauth_config_registry"
    ) as registry:
        registry.return_value.get_oauth_connectors.return_value = ["jira"]
        listed = await router.get_all_oauth_configs(
            request, page=1, limit=20, search=None, config_service=svc
        )
        assert [c["_id"] for c in listed["oauthConfigs"]] == ["a1"]
        with _down(svc), pytest.raises(ConfigStoreUnavailable) as exc:
            await router.get_all_oauth_configs(
                request, page=1, limit=20, search=None, config_service=svc
            )
    assert exc.value.status_code == 503


async def test_the_toolset_app_list_is_503_when_the_store_cannot_be_reached() -> None:
    svc = await _seeded("/services/oauths/toolsets/jira")
    assert await toolsets._get_oauth_configs_for_type("jira", svc) == APPS
    with _down(svc), pytest.raises(ConfigStoreUnavailable):
        await toolsets._get_oauth_configs_for_type("jira", svc)


async def test_the_app_lookups_of_a_flow_are_503_when_the_store_cannot_be_reached() -> (
    None
):
    svc = await _seeded("/services/oauths/jira")
    assert [
        c["_id"]
        for c in await connector_resolvers.resolve_oauth_configs(
            None, "/services/oauths/jira", "org1", svc
        )
    ] == ["a1"]
    with _down(svc):
        with pytest.raises(ConfigStoreUnavailable):
            await connector_resolvers.resolve_oauth_configs(
                None, "/services/oauths/jira", "org1", svc
            )
        with pytest.raises(ConfigStoreUnavailable):
            await connector_resolvers.resolve_oauth_config(
                None, "/services/oauths/jira", "org1", "a1", svc
            )
        with pytest.raises(ConfigStoreUnavailable):
            await connector_resolvers.resolve_shared_oauth_config_for_flow(
                {},
                "a1",
                "org1",
                "/services/oauths/jira",
                svc,
            )
