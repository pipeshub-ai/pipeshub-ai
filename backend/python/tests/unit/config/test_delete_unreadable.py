"""An unreadable per-instance record with no replace path (an MCP server instance, keyed by a server-generated id) may
be deleted only as an explicit, audited admin action: the replace-unreadable grant (interactive admin session and
``replaceUnreadable: true``), one compare-and-delete against the unreadable bytes, an audit event. Anything else keeps
answering 503 and deletes nothing."""

import hashlib
import json
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_instance_path,
    get_mcp_oauth_client_config_path,
    get_mcp_oauth_state_path,
    get_mcp_user_instance_path,
)
from app.api.middlewares.token_policy import AuthTokenType
from app.api.routes import mcp_servers
from app.config.configuration_service import ConfigConflict, ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore, KeyData
from app.config.replace_unreadable import ReplaceUnreadableGrant, _grant
from app.config.secret_keys import deletion_allowed
from app.utils.encryption.encryption_service import EncryptionService, SecretUnavailable
from tests.support.grant_auth import authenticate_for_grant

log = logging.getLogger("delete-unreadable")
ORG = "org1"
GRANT = ReplaceUnreadableGrant(org_id=ORG, user_id="admin1")
ORG_INSTANCE = get_mcp_instance_path("i-org")
PERSONAL_INSTANCE = get_mcp_user_instance_path(ORG, "u2", "i-pers")
READABLE_INSTANCE = get_mcp_instance_path("i-ok")
CREDENTIAL = get_mcp_credentials_path("i-org", "u2")
OAUTH_CLIENT = get_mcp_oauth_client_config_path("i-org")
SIGN_IN_STATE = get_mcp_oauth_state_path("state-1")


def service(inner: InMemoryKeyValueStore, secret: str) -> ConfigurationService:
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(secret.encode()).hexdigest(), log)
    kv.store = inner
    with patch.dict("os.environ", {"SECRET_KEY": secret, "PIPESHUB_HARDENED": "false"}), patch.object(ConfigurationService, "_start_watch"):
        return ConfigurationService(log, kv)


@pytest.fixture
async def lost_key() -> tuple[ConfigurationService, InMemoryKeyValueStore]:
    """MCP records written under key A (and one under key B), read by a process that now holds key B."""
    inner = InMemoryKeyValueStore(log)
    old = service(inner, "key-A")
    for key, value in (
        (ORG_INSTANCE, {"_id": "i-org", "orgId": ORG, "name": "Org server"}),
        (PERSONAL_INSTANCE, {"_id": "i-pers", "orgId": ORG, "scope": "personal", "createdBy": "u2"}),
        (CREDENTIAL, {"apiToken": "user-token"}),
        (OAUTH_CLIENT, {"clientSecret": "app-secret"}),
        (SIGN_IN_STATE, {"instanceId": "i-other"}),
    ):
        assert await old.create_config_if_absent(key, value)
    new = service(inner, "key-B")
    assert await new.create_config_if_absent(READABLE_INSTANCE, {"_id": "i-ok", "orgId": ORG})
    return new, inner


@pytest.fixture(autouse=True)
def no_grant_by_default() -> Iterator[None]:
    token = _grant.set(None)
    yield
    _grant.reset(token)


def snapshot(inner: InMemoryKeyValueStore) -> dict[str, object]:
    return {key: data.value for key, data in inner.store.items()}


# ---- the primitive -----------------------------------------------------------------------------------------------


def test_only_mcp_instance_records_are_deletable_while_unreadable() -> None:
    assert deletion_allowed(ORG_INSTANCE)
    assert deletion_allowed(PERSONAL_INSTANCE)
    assert deletion_allowed(f"{ORG}{ORG_INSTANCE}")  # an org-scoped key is judged by its unscoped path
    for key in ("/services/smtp", "/services/aiModels", CREDENTIAL, OAUTH_CLIENT, "/services/mcp/instances/", "/services/mcp/instances/a/b"):
        assert not deletion_allowed(key), key


async def test_without_the_grant_an_unreadable_record_is_an_error_and_nothing_is_deleted(lost_key) -> None:
    svc, inner = lost_key
    before = snapshot(inner)
    with pytest.raises(SecretUnavailable):
        await svc.delete_unreadable_config(ORG_INSTANCE)
    assert snapshot(inner) == before


async def test_with_the_grant_a_key_that_is_not_listed_is_never_deleted(lost_key) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    before = snapshot(inner)
    with pytest.raises(SecretUnavailable):
        await svc.delete_unreadable_config(CREDENTIAL)
    assert snapshot(inner) == before


async def test_an_admin_deletes_an_unreadable_record_once_and_it_is_audited(lost_key, caplog) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    with caplog.at_level(logging.WARNING, logger="delete-unreadable"):
        assert await svc.delete_unreadable_config(ORG_INSTANCE) is True
    assert ORG_INSTANCE not in inner.store
    events = [r for r in caplog.records if getattr(r, "audit", False)]
    assert [(e.event, e.key, e.org_id, e.user_id) for e in events] == [("config.delete_unreadable", ORG_INSTANCE, ORG, "admin1")]
    assert events[0].reason == "tag_failure"
    assert "Org server" not in caplog.text


async def test_what_the_impact_names_goes_into_the_audit_event(lost_key, caplog) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    agents = [{"id": "a1", "name": "Sales bot"}]

    async def impact() -> dict:
        return {"referencing_agents": agents}

    with caplog.at_level(logging.WARNING, logger="delete-unreadable"):
        assert await svc.delete_unreadable_config(ORG_INSTANCE, impact=impact) is True
    [event] = [r for r in caplog.records if getattr(r, "event", None) == "config.delete_unreadable"]
    assert event.referencing_agents == agents and event.key == ORG_INSTANCE
    assert "Sales bot" in event.getMessage()


async def test_an_impact_that_fails_deletes_nothing(lost_key) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    before = snapshot(inner)

    async def impact() -> dict:
        raise ConnectionError("graph down")

    with pytest.raises(ConnectionError):
        await svc.delete_unreadable_config(ORG_INSTANCE, impact=impact)
    assert snapshot(inner) == before


async def test_a_readable_record_never_asks_for_its_impact(lost_key) -> None:
    svc, _ = lost_key
    _grant.set(GRANT)
    calls: list[str] = []

    async def impact() -> dict:
        calls.append("asked")
        return {}

    assert await svc.delete_unreadable_config(READABLE_INSTANCE, impact=impact) is False
    assert calls == []


async def test_a_readable_or_missing_record_is_left_to_the_ordinary_delete(lost_key) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    before = snapshot(inner)
    assert await svc.delete_unreadable_config(READABLE_INSTANCE) is False
    assert await svc.delete_unreadable_config(get_mcp_instance_path("never-stored")) is False
    assert snapshot(inner) == before


async def test_a_concurrent_change_is_a_conflict_and_the_new_value_is_kept(lost_key) -> None:
    svc, inner = lost_key
    _grant.set(GRANT)
    real_get_raw = inner.get_raw
    calls = 0

    async def raced_get_raw(key: str) -> bytes | None:
        nonlocal calls
        raw = await real_get_raw(key)
        calls += 1
        if calls == 1:
            # The failed read saw the old bytes; a save under the right key lands right after it.
            inner.store[key] = KeyData(await _ciphertext_of(saved), None)
        return raw

    saved = {"_id": "i-org", "orgId": ORG, "name": "saved meanwhile"}
    with patch.object(inner, "get_raw", raced_get_raw), pytest.raises(ConfigConflict):
        await svc.delete_unreadable_config(ORG_INSTANCE)
    assert await svc.get_config(ORG_INSTANCE, use_cache=False) == saved


async def test_a_replacement_never_overwrites_a_value_saved_after_the_failed_read(lost_key) -> None:
    """Same rule for a replacement: the bytes it swaps against are the ones judged unreadable, not a re-read."""
    svc, inner = lost_key
    smtp = "/services/smtp"
    assert await service(inner, "key-A").create_config_if_absent(smtp, {"host": "old", "fromEmail": "a@b.c"})
    _grant.set(GRANT)
    saved = {"host": "saved-meanwhile", "fromEmail": "x@y.z"}
    real_get_raw = inner.get_raw
    calls = 0

    async def raced_get_raw(key: str) -> bytes | None:
        nonlocal calls
        raw = await real_get_raw(key)
        calls += 1
        if calls == 1:
            # The failed read saw the old bytes; the operator's save under the right key lands right after it.
            inner.store[key] = KeyData(await _ciphertext_of(saved), None)
        return raw

    with patch.object(inner, "get_raw", raced_get_raw), pytest.raises(ConfigConflict):
        await svc.update_config(smtp, lambda _c: {"host": "fresh", "fromEmail": "f@g.h", "password": "p"}, default={})
    assert await svc.get_config(smtp, use_cache=False) == saved


async def _ciphertext_of(value: dict) -> str:
    """What the key-B process stores for ``value``."""
    probe = InMemoryKeyValueStore(log)
    await service(probe, "key-B").create_config_if_absent("/services/probe", value)
    return probe.store["/services/probe"].value


# ---- the route: POST /api/v1/mcp-servers/instances/delete-unreadable ------------------------------------------------

ADMIN_SESSION = {"userId": "admin1", "orgId": ORG, "role": "admin"}


class AgentsGraph:
    """The graph's answer to "which agents of this org use this MCP instance", per (org, instance)."""

    def __init__(self, usage: dict[tuple[str, str], list[dict[str, str]]] | None = None, fail: bool = False) -> None:
        self.usage = usage or {}
        self.fail = fail
        self.asked: list[tuple[str, str]] = []

    async def get_agents_using_mcp_instance(self, instance_id: str, org_id: str) -> list[dict[str, str]]:
        self.asked.append((instance_id, org_id))
        if self.fail:
            raise ConnectionError("graph down")
        return list(self.usage.get((org_id, instance_id), []))


async def call_route(svc: ConfigurationService, user: dict, body: dict, graph: AgentsGraph | None = None) -> dict:
    """The route as the auth middleware leaves it: ``request.state.user`` set and ``bind_grant`` run on the real body."""
    raw = json.dumps(body).encode()

    async def receive() -> dict:
        return {"type": "http.request", "body": raw, "more_body": False}

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/mcp-servers/instances/delete-unreadable",
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())],
            "query_string": b"",
            "app": SimpleNamespace(state=SimpleNamespace(config_service=svc, graph_provider=graph or AgentsGraph())),
        },
        receive,
    )
    request.state.user = user
    await authenticate_for_grant(request, user)
    return await mcp_servers.delete_unreadable_instances(request)


@pytest.mark.parametrize(
    ("user", "body"),
    [
        pytest.param({**ADMIN_SESSION, "token_type": AuthTokenType.SCOPED.value}, {"replaceUnreadable": True}, id="service-token"),
        pytest.param({**ADMIN_SESSION, "isOAuth": True}, {"replaceUnreadable": True}, id="oauth-or-pat"),
        pytest.param({**ADMIN_SESSION, "role": "user"}, {"replaceUnreadable": True}, id="non-admin"),
        pytest.param(ADMIN_SESSION, {}, id="no-flag"),
        pytest.param(ADMIN_SESSION, {"replaceUnreadable": "true"}, id="flag-not-boolean"),
    ],
)
async def test_the_route_refuses_without_the_grant_and_deletes_nothing(lost_key, user, body) -> None:
    svc, inner = lost_key
    before = snapshot(inner)
    with pytest.raises(HTTPException) as refused:
        await call_route(svc, user, body)
    assert refused.value.status_code == 403
    assert snapshot(inner) == before


async def test_an_admin_session_deletes_every_unreadable_instance_and_what_hangs_off_it(lost_key, caplog) -> None:
    svc, inner = lost_key
    with caplog.at_level(logging.WARNING, logger="delete-unreadable"):
        result = await call_route(svc, ADMIN_SESSION, {"replaceUnreadable": True})
    assert result == {
        "success": True,
        "deleted": [{"instanceId": "i-org", "referencingAgents": []}, {"instanceId": "i-pers", "referencingAgents": []}],
    }
    left = set(inner.store)
    assert {ORG_INSTANCE, PERSONAL_INSTANCE, CREDENTIAL, OAUTH_CLIENT}.isdisjoint(left)
    # The readable instance stays, and a sign-in state nobody can read is left to expire.
    assert {READABLE_INSTANCE, SIGN_IN_STATE} <= left
    audited = sorted(r.key for r in caplog.records if getattr(r, "event", None) == "config.delete_unreadable")
    assert audited == sorted([ORG_INSTANCE, PERSONAL_INSTANCE])


async def test_the_route_answers_409_when_a_record_changes_meanwhile(lost_key) -> None:
    svc, inner = lost_key
    real = inner.compare_and_delete

    async def lose_the_race(key: str, expected_raw: bytes) -> bool:
        inner.store[key] = KeyData({"_id": key.rsplit("/", 1)[-1], "orgId": ORG}, None)
        return await real(key, expected_raw)

    with patch.object(inner, "compare_and_delete", lose_the_race), pytest.raises(ConfigConflict) as conflict:
        await call_route(svc, ADMIN_SESSION, {"replaceUnreadable": True})
    assert conflict.value.status_code == 409
    assert ORG_INSTANCE in inner.store


async def test_the_answer_and_the_audit_name_the_org_agents_that_used_each_deleted_server(lost_key, caplog) -> None:
    svc, inner = lost_key
    graph = AgentsGraph({
        (ORG, "i-org"): [{"id": "a1", "name": "Sales bot"}, {"id": "a2", "name": "Support bot"}],
        (ORG, "i-pers"): [{"id": "a3", "name": "My bot"}],
        ("org2", "i-org"): [{"id": "x9", "name": "Another org's bot"}],
    })
    # A body that names another org changes nothing: the org is the verified caller's.
    with caplog.at_level(logging.WARNING, logger="delete-unreadable"):
        result = await call_route(svc, ADMIN_SESSION, {"replaceUnreadable": True, "orgId": "org2"}, graph)
    assert result["deleted"] == [
        {"instanceId": "i-org", "referencingAgents": [{"id": "a1", "name": "Sales bot"}, {"id": "a2", "name": "Support bot"}]},
        {"instanceId": "i-pers", "referencingAgents": [{"id": "a3", "name": "My bot"}]},
    ]
    assert {org for _, org in graph.asked} == {ORG}
    # A readable instance is never looked up: it is not deleted.
    assert ("i-ok", ORG) not in graph.asked
    audited = {r.key: r.referencing_agents for r in caplog.records if getattr(r, "event", None) == "config.delete_unreadable"}
    assert audited == {
        ORG_INSTANCE: [{"id": "a1", "name": "Sales bot"}, {"id": "a2", "name": "Support bot"}],
        PERSONAL_INSTANCE: [{"id": "a3", "name": "My bot"}],
    }
    assert "Another org's bot" not in caplog.text


async def test_when_the_agents_cannot_be_listed_the_record_is_kept(lost_key) -> None:
    svc, inner = lost_key
    before = snapshot(inner)
    with pytest.raises(HTTPException) as failed:
        await call_route(svc, ADMIN_SESSION, {"replaceUnreadable": True}, AgentsGraph(fail=True))
    assert failed.value.status_code == 500
    assert snapshot(inner) == before
