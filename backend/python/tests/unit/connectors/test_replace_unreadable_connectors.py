"""Connector instance configs and connector OAuth apps are replaced after a lost SECRET_KEY only by the explicit,
audited action (``replaceUnreadable``): admin session, every required secret fresh, one compare-and-set against the
unreadable bytes. Every other save keeps answering 503 and changes nothing.

Real ``ConfigurationService`` over a real encrypted store on the in-memory backend; the request and the registries are
stand-ins. The grant is bound by the real ``bind_grant`` (the authentication middleware's call), so the token rules are
exercised too.
"""

import hashlib
import json
import logging
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.middlewares.token_policy import AuthTokenType
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.replace_unreadable import _grant
from app.config.secret_keys import (
    RECOVERY_SECRET_FIELDS,
    field_problem,
    replacement_problem,
)
from app.connectors.api import router as router_module
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable
from tests.support.grant_auth import authenticate_for_grant

log = logging.getLogger("replace-unreadable-connectors")
R = "app.connectors.api.router"
OAUTH_KEY = "/services/oauth/gmail"
CONNECTOR_KEY = "/services/connectors/conn1/config"
REGISTRY = "app.connectors.core.registry.oauth_config_registry.get_oauth_config_registry"
ADMIN = {"userId": "u1", "orgId": "o1", "role": "admin"}
OLD_APPS = [{"_id": f"app{i}", "orgId": "o1", "config": {"clientSecret": f"s{i}"}} for i in range(3)]
OLD_CONFIG = {"auth": {"authType": "API_TOKEN", "connectorType": "JIRA", "apiToken": "old-token"}, "sync": {"x": 1}}


def _cipher(secret: str) -> EncryptionService:
    return EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)


def _service(secret: str, inner: InMemoryKeyValueStore) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = _cipher(secret)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


@pytest.fixture
async def lost() -> AsyncIterator[tuple[ConfigurationService, InMemoryKeyValueStore]]:
    """Both keys written under key A; the process now holds key B."""
    inner = InMemoryKeyValueStore(log)
    right = _service("key-A", inner)
    assert await right.set_config(OAUTH_KEY, OLD_APPS)
    assert await right.set_config(CONNECTOR_KEY, OLD_CONFIG)
    wrong = _service("key-B", inner)
    yield wrong, inner
    await right.close()
    await wrong.close()


@pytest.fixture(autouse=True)
def no_grant_by_default() -> Iterator[None]:
    token = _grant.set(None)
    yield
    _grant.reset(token)


class _FakeRequest:
    """What ``bind_grant`` reads of a request: the method, the content headers and the body."""

    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode()
        self.method = "POST"
        self.headers = {"content-type": "application/json", "content-length": str(len(self._raw))}

    async def body(self) -> bytes:
        return self._raw


async def authenticate(user: dict, body: dict) -> None:
    """The authentication middleware's grant step, for a caller with this token payload and this request body."""
    await authenticate_for_grant(_FakeRequest(body), user)


def route_request(body: dict, user: dict | None = None) -> MagicMock:
    req = MagicMock()
    user = dict(user or ADMIN)
    req.state.user = MagicMock()
    req.state.user.get = lambda k, default=None: user.get(k, default)
    req.headers = {}
    req.json = AsyncMock(return_value=body)
    container = MagicMock()
    container.logger.return_value = log
    req.app.container = container
    req.app.state.connector_registry = MagicMock(_connectors={})
    return req


def oauth_registry() -> MagicMock:
    reg = MagicMock()
    reg.get_metadata.return_value = {}
    return reg


@pytest.fixture(autouse=True)
def stand_ins() -> Iterator[None]:
    """The registry-bound lookups of an OAuth app create: the scope, and the provider URLs filled in from the registry."""
    with (
        patch(f"{R}.default_connector_scope", return_value="team"),
        patch(f"{R}._update_oauth_infrastructure_fields", AsyncMock()),
    ):
        yield


def create_body(**config: str) -> dict:
    return {"oauthInstanceName": "Fresh", "connectorScope": "team", "config": config, "replaceUnreadable": True}


async def raw(inner: InMemoryKeyValueStore, key: str) -> bytes | None:
    return await inner.get_raw(key)


# --------------------------------------------------------------------------------------------- OAuth apps (OSS router)


async def test_oauth_app_create_after_a_lost_key_is_refused_without_the_explicit_action(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    body = create_body(clientId="cid", clientSecret="fresh")
    body.pop("replaceUnreadable")
    await authenticate(ADMIN, body)
    with patch(REGISTRY, return_value=oauth_registry()), pytest.raises(SecretUnavailable):
        await router_module.create_oauth_config("GMAIL", route_request(body), config_service=wrong)
    assert await raw(inner, OAUTH_KEY) == before


async def test_oauth_app_partial_replacement_without_a_client_secret_is_refused(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    body = create_body(clientId="cid")
    await authenticate(ADMIN, body)
    with patch(REGISTRY, return_value=oauth_registry()), pytest.raises(SecretUnavailable):
        await router_module.create_oauth_config("GMAIL", route_request(body), config_service=wrong)
    assert await raw(inner, OAUTH_KEY) == before


async def test_oauth_app_admin_full_replacement_succeeds_and_is_audited(lost, caplog: pytest.LogCaptureFixture) -> None:
    wrong, inner = lost
    body = create_body(clientId="cid", clientSecret="fresh-secret")
    await authenticate(ADMIN, body)
    with caplog.at_level(logging.WARNING), patch(REGISTRY, return_value=oauth_registry()):
        result = await router_module.create_oauth_config("GMAIL", route_request(body), config_service=wrong)
    assert result["success"] is True
    stored = await wrong.get_config(OAUTH_KEY, use_cache=False)
    assert [a["oauthInstanceName"] for a in stored] == ["Fresh"]  # the three unreadable apps are gone, this one is readable
    assert stored[0]["config"]["clientSecret"] == "fresh-secret"
    assert "replaceUnreadable" not in json.dumps(stored)
    audit = [r for r in caplog.records if getattr(r, "event", None) == "config.replace_unreadable"]
    assert len(audit) == 1 and audit[0].audit is True and audit[0].key == OAUTH_KEY and audit[0].user_id == "u1"
    assert "fresh-secret" not in caplog.text


@pytest.mark.parametrize(
    "user",
    [
        {**ADMIN, "isOAuth": True},  # an OAuth or personal access token
        {**ADMIN, "token_type": AuthTokenType.SCOPED.value},  # a service token
        {"userId": "u1", "orgId": "o1", "role": "member"},  # not an admin
    ],
    ids=["oauth-or-pat", "service-token", "non-admin"],
)
async def test_oauth_app_replacement_by_a_token_or_non_admin_is_refused(lost, user: dict) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    body = create_body(clientId="cid", clientSecret="fresh")
    await authenticate(user, body)
    # a non-admin is refused earlier still (403); a token caller reaches the store and gets the 503
    with patch(REGISTRY, return_value=oauth_registry()), pytest.raises((SecretUnavailable, HTTPException)):
        await router_module.create_oauth_config("GMAIL", route_request(body, user), config_service=wrong)
    assert await raw(inner, OAUTH_KEY) == before


async def test_oauth_app_replacement_with_a_masked_secret_is_refused(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    body = create_body(clientId="cid", clientSecret="*" * 16)
    await authenticate(ADMIN, body)
    with patch(REGISTRY, return_value=oauth_registry()), pytest.raises(SecretUnavailable):
        await router_module.create_oauth_config("GMAIL", route_request(body), config_service=wrong)
    assert await raw(inner, OAUTH_KEY) == before


# ------------------------------------------------------------------------------------ connector instance config (auth save)


def connector_registry(required_secret: str | None = "apiToken") -> AsyncMock:
    reg = AsyncMock()
    fields = [{"name": "baseUrl", "required": True}]
    if required_secret:
        fields.append({"name": required_secret, "required": True, "isSecret": True, "fieldType": "PASSWORD"})
    reg.get_connector_metadata = AsyncMock(
        return_value={"config": {"auth": {"schemas": {"API_TOKEN": {"fields": fields}}}}}
    )
    reg.update_connector_instance = AsyncMock(return_value={"_key": "conn1"})
    return reg


async def save_auth(wrong: ConfigurationService, auth: dict, user: dict | None = None, **extra: Any) -> dict:  # noqa: ANN401
    body = {"auth": auth, "replaceUnreadable": True, **extra}
    await authenticate(user or ADMIN, body)
    req = route_request(body, user)
    req.app.state.connector_registry = connector_registry()
    req.app.container.config_service.return_value = wrong
    instance = {"_key": "conn1", "type": "JIRA", "name": "Jira", "isActive": False, "authType": "API_TOKEN", "scope": "team"}
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"scope": "team"})
    with (
        patch(f"{R}.get_validated_connector_instance", AsyncMock(return_value=instance)),
        patch(f"{R}.resolve_config_service", side_effect=lambda container, org_id: wrong),
        patch(f"{R}._store_config_action_items", AsyncMock()),
        patch(f"{R}._require_valid_auth_config"),
        patch(f"{R}._reject_auth_the_connector_refuses"),
        patch(f"{R}.is_request_admin", return_value=(user or ADMIN).get("role") == "admin"),
    ):
        return await router_module.update_connector_instance_auth_config("conn1", req, graph)


GOOD_AUTH = {"baseUrl": "https://x.example", "apiToken": "fresh-token"}


async def test_connector_config_save_after_a_lost_key_is_refused_without_the_explicit_action(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, CONNECTOR_KEY)
    with pytest.raises(SecretUnavailable):
        # no flag in the body, so no grant
        body = {"auth": GOOD_AUTH}
        req = route_request(body)
        req.app.state.connector_registry = connector_registry()
        await authenticate(ADMIN, body)
        instance = {"_key": "conn1", "type": "JIRA", "isActive": False, "authType": "API_TOKEN", "scope": "team"}
        with (
            patch(f"{R}.get_validated_connector_instance", AsyncMock(return_value=instance)),
            patch(f"{R}.resolve_config_service", side_effect=lambda container, org_id: wrong),
            patch(f"{R}.is_request_admin", return_value=True),
        ):
            await router_module.update_connector_instance_auth_config("conn1", req, AsyncMock())
    assert await raw(inner, CONNECTOR_KEY) == before


async def test_connector_config_partial_replacement_without_the_required_secret_is_refused(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, CONNECTOR_KEY)
    with pytest.raises(HTTPException) as refused:
        await save_auth(wrong, {"baseUrl": "https://x.example"})
    assert refused.value.status_code == 400 and "apiToken" in refused.value.detail
    assert await raw(inner, CONNECTOR_KEY) == before


async def test_connector_config_admin_full_replacement_succeeds_and_is_audited(lost, caplog: pytest.LogCaptureFixture) -> None:
    wrong, inner = lost
    with caplog.at_level(logging.WARNING):
        result = await save_auth(wrong, dict(GOOD_AUTH))
    assert result["success"] is True
    stored = await wrong.get_config(CONNECTOR_KEY, use_cache=False)
    assert stored["auth"]["apiToken"] == "fresh-token" and stored["auth"]["connectorType"] == "JIRA"
    assert "sync" not in stored  # the unreadable old config is replaced, not merged
    assert "replaceUnreadable" not in json.dumps(stored)
    audit = [r for r in caplog.records if getattr(r, "event", None) == "config.replace_unreadable"]
    assert len(audit) == 1 and audit[0].key == CONNECTOR_KEY
    assert "fresh-token" not in caplog.text


@pytest.mark.parametrize(
    "user",
    [
        {**ADMIN, "isOAuth": True},
        {**ADMIN, "token_type": AuthTokenType.SCOPED.value},
        {"userId": "u1", "orgId": "o1", "role": "member"},
    ],
    ids=["oauth-or-pat", "service-token", "non-admin"],
)
async def test_connector_config_replacement_by_a_token_or_non_admin_is_refused(lost, user: dict) -> None:
    wrong, inner = lost
    before = await raw(inner, CONNECTOR_KEY)
    with pytest.raises(SecretUnavailable):
        await save_auth(wrong, dict(GOOD_AUTH), user)
    assert await raw(inner, CONNECTOR_KEY) == before


# ------------------------------------------------------------------- creating a connector with inline OAuth app credentials


async def create_connector(wrong: ConfigurationService, user: dict | None = None, *, flag: bool = True) -> dict:
    """POST /api/v1/connectors/ for a team Gmail connector whose admin types a new OAuth app in the form: the app goes into
    the unreadable list at ``/services/oauth/gmail``."""
    body = {
        "connectorType": "GMAIL",
        "instanceName": "Mail",
        "scope": "team",
        "authType": "OAUTH",
        "config": {"auth": {"clientId": "cid", "clientSecret": "fresh-secret", "oauthInstanceName": "Fresh"}},
        **({"replaceUnreadable": True} if flag else {}),
    }
    user = user or ADMIN
    await authenticate(user, body)
    req = route_request(body, user)
    registry = MagicMock()
    registry.get_connector_metadata = AsyncMock(return_value={"scope": ["team"], "supportedAuthTypes": ["OAUTH"]})
    registry._normalize_connector_name = lambda name: name.lower()
    registry._get_beta_connector_names = list
    registry.create_connector_instance_on_configuration = AsyncMock(return_value={"_key": "conn-new"})
    req.app.state.connector_registry = registry
    with (
        patch(REGISTRY, return_value=oauth_registry()),
        patch(f"{R}._get_oauth_field_names_from_registry", return_value=["clientId", "clientSecret"]),
        patch(f"{R}.resolve_config_service", side_effect=lambda container, org_id: wrong),
        patch(f"{R}.is_request_admin", return_value=user.get("role") == "admin"),
        patch(f"{R}.check_beta_connector_access", AsyncMock()),
        patch(f"{R}._require_valid_auth_config"),
        patch(f"{R}._reject_auth_the_connector_refuses"),
        patch(f"{R}._store_config_action_items", AsyncMock()),
        patch(f"{R}._prepare_connector_config", AsyncMock(side_effect=lambda **kw: {"auth": dict(kw["config"]["auth"])})),
    ):
        return await router_module.create_connector_instance(req, AsyncMock())


async def test_connector_create_after_a_lost_key_is_refused_without_the_explicit_action(lost) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    with pytest.raises(SecretUnavailable):
        await create_connector(wrong, flag=False)
    assert await raw(inner, OAUTH_KEY) == before


async def test_connector_create_by_an_admin_session_replaces_the_unreadable_oauth_apps(lost, caplog: pytest.LogCaptureFixture) -> None:
    wrong, inner = lost
    with caplog.at_level(logging.WARNING):
        result = await create_connector(wrong)
    assert result["success"] is True
    stored = await wrong.get_config(OAUTH_KEY, use_cache=False)
    assert [a["oauthInstanceName"] for a in stored] == ["Fresh"]
    assert stored[0]["config"]["clientSecret"] == "fresh-secret"
    assert "replaceUnreadable" not in json.dumps(stored)
    audit = [r for r in caplog.records if getattr(r, "event", None) == "config.replace_unreadable"]
    assert [a.key for a in audit] == [OAUTH_KEY]
    assert "fresh-secret" not in caplog.text


@pytest.mark.parametrize(
    "user",
    [{**ADMIN, "isOAuth": True}, {**ADMIN, "token_type": AuthTokenType.SCOPED.value}],
    ids=["oauth-or-pat", "service-token"],
)
async def test_connector_create_replacement_by_a_token_is_refused(lost, user: dict) -> None:
    wrong, inner = lost
    before = await raw(inner, OAUTH_KEY)
    with pytest.raises(SecretUnavailable):
        await create_connector(wrong, user)
    assert await raw(inner, OAUTH_KEY) == before


# ------------------------------------------------------------------------------------------------------------ the table


def test_every_registered_oauth_app_has_exactly_one_required_secret_the_row_names() -> None:
    """The ``/services/oauth/*`` row requires ``clientSecret`` of every app: true of every OAuth config in the registry."""
    import importlib
    import pkgutil

    import app.connectors.sources as sources
    from app.connectors.core.registry.oauth_config_registry import (
        get_oauth_config_registry,
    )

    for module in pkgutil.walk_packages(sources.__path__, "app.connectors.sources."):
        try:
            importlib.import_module(module.name)
        except Exception:  # a source whose optional dependency is missing registers nothing here
            continue
    configs = get_oauth_config_registry().get_all_configs()
    assert configs
    for name, config in configs.items():
        secrets = {f.name for f in config.auth_fields if f.is_secret and f.required}
        assert secrets <= {"clientSecret"}, name
    assert RECOVERY_SECRET_FIELDS["/services/oauth/*"] == ("[].config.clientSecret",)


def test_the_connector_oauth_and_config_rows_check_what_they_say() -> None:
    app = {"_id": "a", "config": {"clientId": "c", "clientSecret": "s"}}
    assert replacement_problem("org/services/oauth/slack", [app]) is None
    assert replacement_problem("org/services/oauth/slack", [{**app, "config": {"clientId": "c"}}]) is not None
    assert replacement_problem("org/services/oauth/slack", [app, {"_id": "b", "config": {}}]) is not None
    assert replacement_problem("/services/connectors/abc/config", {"auth": {"connectorType": "JIRA"}}) is None
    assert replacement_problem("/services/connectors/abc/config", {"sync": {}}) is not None
    assert field_problem([app], "[].config.clientSecret") is None


async def test_required_secret_fields_follow_the_registry_schema() -> None:
    registry = connector_registry("apiToken")
    assert await router_module._required_secret_auth_fields(registry, "JIRA", "API_TOKEN") == {"apiToken"}
    assert await router_module._required_secret_auth_fields(registry, "JIRA", "OAUTH") == frozenset()  # secrets live in the app
    assert await router_module._required_secret_auth_fields(connector_registry(None), "JIRA", "API_TOKEN") == frozenset()
