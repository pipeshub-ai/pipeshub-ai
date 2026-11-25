"""OAuth app records survive a decrypt failure.

The replay: three OAuth apps are stored; the stored value becomes unreadable (the process was started with a
different SECRET_KEY); an admin creates a fourth app. Before the fix the unreadable value read as an empty list, the
new app was appended to it, and the three were overwritten by ``['new']``. Now every read-modify-write of the app
list raises ``SecretUnavailable`` (503 CONFIG_UNREADABLE) and the stored bytes are unchanged.

Real ``ConfigurationService`` and real ``EncryptedKeyValueStore`` over the in-memory backend; only the request
and the registry are stand-ins.
"""

import hashlib
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config.configuration_service import ConfigConflict, ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.secret_unavailable_handler import install
from app.connectors.api import router as router_module
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable

log = logging.getLogger("oauth-rmw-unreadable")
CONNECTOR = "GMAIL"
PATH = f"/services/oauth/{CONNECTOR.lower()}"
REGISTRY = "app.connectors.core.registry.oauth_config_registry.get_oauth_config_registry"
THREE_APPS = [
    {"_id": f"app{i}", "oauthInstanceName": f"App {i}", "orgId": "o1", "config": {"clientSecret": f"s{i}"}}
    for i in range(3)
]


def _cipher(secret: str) -> EncryptionService:
    return EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)


def _service(secret: str, inner: InMemoryKeyValueStore) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = _cipher(secret)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}):
        return ConfigurationService(log, kv)


@pytest.fixture
async def stores() -> AsyncIterator[tuple[ConfigurationService, ConfigurationService, InMemoryKeyValueStore, bytes | None]]:
    """The same stored apps, read by a service holding the right key and one holding a wrong key."""
    inner = InMemoryKeyValueStore(log)
    right = _service("right", inner)
    assert await right.set_config(PATH, THREE_APPS)
    wrong = _service("wrong", inner)
    raw = await inner.get_raw(PATH)
    yield right, wrong, inner, raw
    await right.close()
    await wrong.close()


def _request(body: dict | None = None, *, admin: bool = True) -> MagicMock:
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "o1", "role": "admin" if admin else "member"}
    req.headers = {}
    req.json = AsyncMock(return_value=body or {})
    container = MagicMock()
    container.logger.return_value = log
    req.app.container = container
    req.app.state.connector_registry = MagicMock(_connectors={})
    return req


def _registry() -> MagicMock:
    reg = MagicMock()
    reg.get_metadata.return_value = {}
    return reg


async def test_the_replay_create_oauth_config_leaves_three_apps_and_answers_unreadable(stores) -> None:
    _, wrong, inner, raw = stores
    body = {"oauthInstanceName": "Fourth", "connectorScope": "team", "config": {"clientId": "cid", "clientSecret": "cs"}}
    with patch(REGISTRY, return_value=_registry()):
        with pytest.raises(SecretUnavailable):
            await router_module.create_oauth_config(CONNECTOR, _request(body), config_service=wrong)
    assert await inner.get_raw(PATH) == raw
    right = _service("right", inner)
    assert [a["_id"] for a in await right.get_config(PATH, use_cache=False)] == ["app0", "app1", "app2"]


async def test_update_and_delete_leave_the_stored_bytes_alone(stores) -> None:
    _, wrong, inner, raw = stores
    with pytest.raises(SecretUnavailable):
        await router_module.update_oauth_config(
            CONNECTOR, "app1", _request({"oauthInstanceName": "Renamed"}), config_service=wrong
        )
    with pytest.raises(SecretUnavailable):
        await router_module.delete_oauth_config(CONNECTOR, "app1", _request(), config_service=wrong)
    assert await inner.get_raw(PATH) == raw


async def test_the_shared_create_or_update_helper_raises_rather_than_returning_none(stores) -> None:
    _, wrong, inner, raw = stores
    with pytest.raises(SecretUnavailable):
        await router_module._create_or_update_oauth_config(
            CONNECTOR,
            {"clientId": "c", "clientSecret": "s"},
            "Auto",
            "u1",
            "o1",
            is_admin=True,
            config_service=wrong,
            base_url="",
        )
    assert await inner.get_raw(PATH) == raw


async def test_undoing_a_connector_save_cannot_overwrite_an_unreadable_list(stores) -> None:
    _, wrong, inner, raw = stores
    await router_module._remove_oauth_app("app1", CONNECTOR, wrong, log)
    await router_module._restore_oauth_app({"_id": "app1", "oauthInstanceName": "Old"}, CONNECTOR, wrong, log)
    assert await inner.get_raw(PATH) == raw


async def test_reading_apps_for_a_change_is_an_error_not_an_empty_list(stores) -> None:
    _, wrong, _, _ = stores
    with pytest.raises(SecretUnavailable):
        await router_module._read_oauth_configs_for_update(CONNECTOR, wrong)


async def test_a_concurrent_writer_between_read_and_save_is_a_conflict_not_a_lost_update(stores) -> None:
    right, _, inner, _ = stores
    configs, snapshot = await router_module._read_oauth_configs_for_update(CONNECTOR, right)
    await right.update_config(PATH, lambda _current: [*THREE_APPS, {"_id": "other-writer"}])  # lands after our read
    with pytest.raises(ConfigConflict):
        await right.write_config_if_unchanged(PATH, snapshot, [*configs, {"_id": "ours"}])
    ids = [a["_id"] for a in await right.get_config(PATH, use_cache=False)]
    assert ids == ["app0", "app1", "app2", "other-writer"]


async def test_the_http_answer_is_503_config_unreadable_with_no_secret_in_it() -> None:
    app = FastAPI()
    install(app)

    @app.post("/boom")
    async def boom() -> None:
        raise SecretUnavailable("/services/oauth/gmail", "tag_failure")

    @app.post("/race")
    async def race() -> None:
        raise ConfigConflict("/services/oauth/gmail")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/boom")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "CONFIG_UNREADABLE"
    assert "tag_failure" not in response.text and "oauth" not in response.text
    assert client.post("/race").status_code == 409
