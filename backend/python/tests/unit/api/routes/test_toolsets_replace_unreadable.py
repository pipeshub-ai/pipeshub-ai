"""Toolset instances and toolset OAuth apps are replaced after a lost SECRET_KEY only by an explicit, audited, fully
fresh write by an interactive admin session. Real routes, real ``update_config``, an in-memory store whose values were
written under another key."""
from __future__ import annotations

import hashlib
import json
import logging
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.registry.toolset_registry import ToolsetRegistry
from app.api.middlewares.token_policy import AuthTokenType
from app.api.routes import toolsets
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.config.replace_unreadable import ReplaceUnreadableGrant, _grant, grant_for
from app.config.secret_keys import RECOVERY_SECRET_FIELDS
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable
from tests.unit.api.routes.test_toolsets_personal import (  # noqa: F401  (autouse fixtures of the personal-instance tests)
    _as,
    _no_refresh_service,
    _public_unless_internal,
    _roles,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

log = logging.getLogger("toolsets-replace-unreadable")
INSTANCES = "/services/toolset-instances"
GMAIL_OAUTH = "/services/oauths/toolsets/gmail"
GRANT = ReplaceUnreadableGrant(org_id="org-1", user_id="admin-1")
OLD_INSTANCES = [{"_id": "old", "orgId": "org-1", "toolsetType": "jira", "authType": "API_TOKEN",
                  "instanceName": "old", "auth": {"apiToken": "old-secret"}}]
OLD_OAUTH = [{"_id": "oa", "orgId": "org-1", "toolsetType": "gmail", "config": {"clientId": "c", "clientSecret": "old"}}]


def service(inner: InMemoryKeyValueStore, secret: str) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


@pytest.fixture
async def lost_key() -> tuple[ConfigurationService, InMemoryKeyValueStore, ConfigurationService]:
    """Instances and a Gmail OAuth app written under key A; the route's process now holds key B."""
    inner = InMemoryKeyValueStore(log)
    old = service(inner, "key-A")
    assert await old.create_config_if_absent(INSTANCES, OLD_INSTANCES)
    assert await old.create_config_if_absent(GMAIL_OAUTH, OLD_OAUTH)
    return service(inner, "key-B"), inner, old


@pytest.fixture(autouse=True)
def no_grant_by_default() -> Iterator[None]:
    token = _grant.set(None)
    yield
    _grant.reset(token)


def jira_instance(**auth: Any) -> dict[str, Any]:  # noqa: ANN401
    return {"instanceName": "Fresh Jira", "toolsetType": "jira", "authType": "API_TOKEN",
            "authConfig": {"baseUrl": "https://me.atlassian.net", **auth}}


async def create(svc: ConfigurationService, body: dict[str, Any]) -> dict[str, Any]:
    return await toolsets.create_toolset_instance(_as(svc, "admin-1", {**body, "replaceUnreadable": True}), config_service=svc)


async def raw(inner: InMemoryKeyValueStore, key: str) -> bytes | None:
    return await inner.get_raw(key)


async def test_an_admin_replace_of_unreadable_instances_succeeds_and_is_audited(lost_key, caplog) -> None:
    svc, inner, old = lost_key
    _grant.set(GRANT)
    with caplog.at_level(logging.WARNING):
        result = await create(svc, jira_instance(email="a@b.c", apiToken="fresh-token"))
    assert result["status"] == "success"
    stored = await svc.get_config(INSTANCES, use_cache=False, raise_on_error=True)
    assert [i["instanceName"] for i in stored] == ["Fresh Jira"]
    assert stored[0]["auth"]["apiToken"] == "fresh-token"
    assert "replaceUnreadable" not in json.dumps(stored)  # the flag steers the save, it is never stored
    audits = [r for r in caplog.records if getattr(r, "event", None) == "config.replace_unreadable"]
    assert len(audits) == 1 and audits[0].audit is True and audits[0].key == INSTANCES
    assert "fresh-token" not in caplog.text


async def test_a_replace_without_the_secret_is_refused_and_changes_nothing(lost_key) -> None:
    svc, inner, _ = lost_key
    before = await raw(inner, INSTANCES)
    _grant.set(GRANT)
    for secret in ({}, {"apiToken": ""}, {"apiToken": "*" * 16}):
        with pytest.raises(SecretUnavailable):
            await create(svc, jira_instance(email="a@b.c", **secret))
        assert await raw(inner, INSTANCES) == before


async def test_without_a_grant_the_save_is_refused_and_changes_nothing(lost_key) -> None:
    svc, inner, _ = lost_key
    before = await raw(inner, INSTANCES)
    with pytest.raises(HTTPException) as refused:  # no `replaceUnreadable` grant: a plain save answers 503
        await toolsets.create_toolset_instance(_as(svc, "admin-1", jira_instance(apiToken="fresh")), config_service=svc)
    assert refused.value.status_code == 503
    assert await raw(inner, INSTANCES) == before


@pytest.mark.parametrize(
    "user",
    [
        {"userId": "admin-1", "orgId": "org-1", "role": "admin", "isOAuth": True},
        {"userId": "admin-1", "orgId": "org-1", "role": "admin", "token_type": AuthTokenType.SCOPED.value},
        {"userId": "admin-1", "orgId": "org-1", "role": "member"},
    ],
    ids=["oauth-or-pat", "scoped-service-token", "not-an-admin"],
)
async def test_a_token_caller_or_non_admin_gets_no_grant_so_the_replace_is_refused(lost_key, user) -> None:
    svc, inner, _ = lost_key
    before = await raw(inner, INSTANCES)
    _grant.set(grant_for(user))
    assert _grant.get() is None
    with pytest.raises(SecretUnavailable):
        await create(svc, jira_instance(email="a@b.c", apiToken="fresh-token"))
    assert await raw(inner, INSTANCES) == before


async def test_a_toolset_oauth_app_is_replaced_only_with_its_client_secret(lost_key, caplog) -> None:
    svc, inner, _ = lost_key
    before = await raw(inner, GMAIL_OAUTH)
    _grant.set(GRANT)
    with pytest.raises(SecretUnavailable):
        await toolsets._create_or_update_toolset_oauth_config(
            "gmail", {"clientId": "new-id", "clientSecret": ""}, "App", "admin-1", "org-1", svc,
            MagicMock(get_toolset_metadata=MagicMock(return_value={"config": {"auth": {"schemas": {}}}})), "https://h",
        )
    assert await raw(inner, GMAIL_OAUTH) == before
    with caplog.at_level(logging.WARNING):
        new_id = await toolsets._create_or_update_toolset_oauth_config(
            "gmail", {"clientId": "new-id", "clientSecret": "new-secret"}, "App", "admin-1", "org-1", svc,
            MagicMock(get_toolset_metadata=MagicMock(return_value={"config": {"auth": {"schemas": {}}}})), "https://h",
        )
    assert new_id
    stored = await svc.get_config(GMAIL_OAUTH, use_cache=False, raise_on_error=True)
    assert [c["config"]["clientSecret"] for c in stored] == ["new-secret"]
    assert [r for r in caplog.records if getattr(r, "event", None) == "config.replace_unreadable"]


async def test_a_toolset_oauth_app_without_a_grant_stays_unreadable(lost_key) -> None:
    svc, inner, _ = lost_key
    before = await raw(inner, GMAIL_OAUTH)
    with pytest.raises(SecretUnavailable):
        await toolsets._create_or_update_toolset_oauth_config(
            "gmail", {"clientId": "new-id", "clientSecret": "new-secret"}, "App", "admin-1", "org-1", svc,
            MagicMock(get_toolset_metadata=MagicMock(return_value={"config": {"auth": {"schemas": {}}}})), "https://h",
        )
    assert await raw(inner, GMAIL_OAUTH) == before


def test_the_flag_is_never_part_of_a_parsed_body() -> None:
    request = MagicMock()
    parsed = toolsets._parse_request_json(request, json.dumps({"instanceName": "x", "replaceUnreadable": True}).encode())
    assert parsed == {"instanceName": "x"}


def test_the_toolset_rows_are_derived_from_the_toolset_registry() -> None:
    """Every toolset and auth type is listed; the required secret of each (type, field) group is what the registry says."""
    # The registry is a process-wide singleton: discover on a fresh one, so other tests do not see these toolsets
    # (attached toolsets decide whether the agent factory discloses tools lazily).
    saved = ToolsetRegistry._instance
    ToolsetRegistry._instance = None
    try:
        _assert_rows_match_the_registry()
    finally:
        ToolsetRegistry._instance = saved


def _assert_rows_match_the_registry() -> None:
    registry = ToolsetRegistry()
    registry.auto_discover_toolsets()
    toolsets_by_name = registry._toolsets
    types = {a.upper() for t in toolsets_by_name.values() for a in t["supported_auth_types"]} | {"NONE"}
    groups: dict[tuple[str, str], set[str]] = {}
    for name, t in toolsets_by_name.items():
        for auth_type, schema in (t["config"].get("auth", {}).get("schemas") or {}).items():
            if auth_type.upper() == "OAUTH":
                continue
            for f in schema.get("fields", []):
                if f.get("isSecret") and f.get("required"):
                    groups.setdefault((auth_type.upper(), f["name"]), set()).add(name)
    expected = {
        f"[toolsetType={'|'.join(sorted(toolsets_by_name))}]",
        f"[authType={'|'.join(sorted(types))}]",
        *(f"[authType={at},toolsetType={'|'.join(sorted(names))}].auth.{field}" for (at, field), names in groups.items()),
    }
    assert set(RECOVERY_SECRET_FIELDS["/services/toolset-instances"]) == expected
    for t in toolsets_by_name.values():  # every OAuth toolset's app carries clientSecret as a required secret
        fields = t["config"].get("auth", {}).get("schemas", {}).get("OAUTH", {}).get("fields", [])
        if fields:
            assert any(f["name"] == "clientSecret" and f.get("isSecret") and f.get("required") for f in fields)
    assert RECOVERY_SECRET_FIELDS["/services/oauths/toolsets/*"] == ("[].config.clientSecret",)
