"""Deleting a toolset instance must not answer success while any of its stored sign-ins may still be there (API1-S7).

Driven through the real toolsets router (TestClient) over a config store that fails some deletes the way
``ConfigurationService`` reports them:

- ``refused``: ``delete_config`` answers False and the key is still stored (the service swallowed a store error);
- ``unreachable``: ``delete_config`` answers False and the read that would confirm the key is gone raises;
- ``list_fails``: listing the instance's sign-ins raises (an etcd range that timed out).

Only USER's sign-in fails in the first two modes, so the agent's can still go. On main the DELETE answers 200 and
the instance is gone from the list while USER's sign-in stays stored, where no route, no erasure and no later delete
reaches it, and the background token refresher still treats it as a live sign-in. The fix answers 503 with
Retry-After and keeps the instance, so the same DELETE sent again finishes the job.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from dependency_injector import providers
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import app.edition_config  # noqa: F401 - binds the routes in the order their circular imports need
from app.agents import toolset_store
from app.api.routes import toolsets as routes
from app.config.configuration_service import ConfigKeyNotDeletedError
from app.connectors.core.base.token_service.toolset_token_refresh_service import (
    ToolsetTokenRefreshService,
)
from app.core.org_context import OrgContext, bind
from app.edition_containers import ConnectorAppContainer
from app.harness.credentials import legacy_records as legacy_records_module
from app.harness.credentials.binding_writer import BindingRow, BindingWriteFailed
from app.harness.credentials.legacy_records import LegacyCredentialRecords
from app.utils.env_flags import CONTROL_PLANE_CREDENTIALS
from tests.support.in_memory_config import InMemoryConfigService
from tests.unit.harness.credentials.binding_support import FakeBindingWriter

ORG, USER, AGENT = "65f0a1b2c3d4e5f6a7b8c9d0", "65f0a1b2c3d4e5f6a7b8c9d1", "agent-key-7"
ORG_INST = "11111111-1111-4111-8111-111111111111"
OWN_INST = "22222222-2222-4222-8222-222222222222"
INSTANCES = "/services/toolset-instances"
OWN_RECORD = f"/services/toolset-user-instances/{ORG}/{USER}/{OWN_INST}"
OWN_POINTER = f"/services/toolset-personal-owners/{OWN_INST}"
SIGN_INS = "/services/toolsets/"


def sign_in(instance_id: str, owner: str) -> str:
    return f"{SIGN_INS}{instance_id}/{owner}"


def rules(instance_id: str) -> str:
    return f"/services/toolset-tool-rules/{instance_id}"


class FlakyStore(InMemoryConfigService):
    """The config store, failing as ``ConfigurationService`` reports it: ``mode`` picks how, ``failing`` which keys."""

    def __init__(self) -> None:
        super().__init__()
        self.mode: str | None = None
        self.failing: set[str] = set()

    def heal(self) -> None:
        self.mode, self.failing = None, set()

    async def delete_config(self, key: str) -> bool:
        if self.mode in ("refused", "unreachable") and key in self.failing:
            return False  # the key stays
        return await super().delete_config(key)

    async def set_config(self, key: str, value: Any, **kw: Any) -> bool:  # noqa: ANN401
        if self.mode in ("answer_lost", "answer_lost_unreadable") and key in self.failing:
            await super().set_config(key, value, **kw)
            return False  # the write landed, its answer did not
        if self.mode == "not_saved" and key in self.failing:
            return False
        return await super().set_config(key, value, **kw)

    async def get_config(self, key: str, default: Any = None, use_cache: bool = True, **kw: Any) -> Any:  # noqa: ANN401
        if self.mode == "answer_lost_unreadable" and key in self.failing and not use_cache:
            raise ConnectionError("store unreachable")
        if self.mode == "unreachable" and key in self.failing and kw.get("raise_on_error"):
            raise ConnectionError("store unreachable")
        return await super().get_config(key, default, use_cache, **kw)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        if self.mode == "list_fails" and directory.startswith(SIGN_INS):
            raise ConnectionError("store unreachable")
        return await super().list_keys_in_directory(directory)

    def under(self, prefix: str) -> list[str]:
        return sorted(k for k in self.values if k.startswith(prefix))


def _record(instance_id: str, owner: str) -> dict[str, Any]:
    return {
        "isAuthenticated": True, "toolsetType": "jira", "orgId": ORG, "instanceId": instance_id, "oauthConfigId": "oc-1",
        "auth": {}, "credentials": {"access_token": f"access-{owner}", "refresh_token": f"refresh-{owner}"},
    }


def _seed(store: FlakyStore) -> None:
    store.values[INSTANCES] = [{
        "_id": ORG_INST, "orgId": ORG, "instanceName": "Jira", "toolsetType": "jira", "authType": "OAUTH",
        "oauthConfigId": "oc-1", "createdBy": USER,
    }]
    store.values[OWN_RECORD] = {
        "_id": OWN_INST, "orgId": ORG, "createdBy": USER, "scope": "personal", "instanceName": "My Jira",
        "toolsetType": "jira", "authType": "OAUTH", "auth": {"clientId": "c", "clientSecret": "s"},
    }
    store.values[OWN_POINTER] = {"orgId": ORG, "userId": USER}
    for instance_id in (ORG_INST, OWN_INST):
        store.values[sign_in(instance_id, USER)] = _record(instance_id, USER)
        store.values[rules(instance_id)] = {"rules": {}}
    store.values[sign_in(ORG_INST, AGENT)] = _record(ORG_INST, AGENT)


@pytest.fixture
def store() -> FlakyStore:
    store = FlakyStore()
    _seed(store)
    return store


@pytest.fixture
def graph() -> MagicMock:
    return MagicMock(check_toolset_instance_in_use=AsyncMock(return_value=[]))


@pytest.fixture
def refresher() -> MagicMock:
    return MagicMock(cancel_refresh_tasks_for_instance=MagicMock(return_value=0))


@pytest.fixture
def client(
    store: FlakyStore, graph: MagicMock, refresher: MagicMock, monkeypatch: pytest.MonkeyPatch,
) -> TestClient:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    monkeypatch.setattr(routes, "_check_user_is_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "sync_capabilities", AsyncMock(return_value=False))
    monkeypatch.setattr(toolset_store, "_refresh_service", lambda: refresher)
    container = ConnectorAppContainer()
    container.config_service.override(providers.Object(store))
    container.wire(modules=[routes])
    app = FastAPI()
    app.state.graph_provider = graph

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:  # noqa: ANN401
        request.state.user = {"userId": USER, "orgId": ORG}
        with bind(OrgContext(ORG, USER, "user", "jwt", "req-api1-s7")):
            return await call_next(request)

    app.include_router(routes.router)
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        container.unwire()


def _listed(store: FlakyStore) -> list[str]:
    return [i["_id"] for i in store.values.get(INSTANCES, [])]


def _exists(store: FlakyStore, instance_id: str) -> bool:
    return instance_id in _listed(store) if instance_id == ORG_INST else OWN_RECORD in store.values


def _fail(store: FlakyStore, mode: str, instance_id: str) -> None:
    store.mode, store.failing = mode, {sign_in(instance_id, USER)}


MODES = ["refused", "unreachable", "list_fails"]
KINDS = [ORG_INST, OWN_INST]
KIND_IDS = ["org_instance", "personal_instance"]


# --- the bug: a delete answers success and leaves a sign-in behind ------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
def test_a_delete_that_cannot_remove_every_sign_in_is_refused_and_can_be_sent_again(
    client: TestClient, store: FlakyStore, mode: str, instance_id: str,
) -> None:
    _fail(store, mode, instance_id)

    first = client.delete(f"/api/v1/toolsets/instances/{instance_id}")

    left = store.under(f"{SIGN_INS}{instance_id}/")
    # Never: a success answer with the instance gone and a sign-in still stored.
    assert not (first.status_code == 200 and not _exists(store, instance_id) and left), (
        f"the delete answered success and left stored sign-ins that nothing can reach: {left}"
    )
    assert first.status_code == 503, first.text
    assert first.headers.get("Retry-After") == "5"
    assert _exists(store, instance_id), "the instance stays, so the delete can be sent again"
    assert rules(instance_id) in store.values, "its tool rules stay with it"
    if mode != "list_fails":
        assert left == [sign_in(instance_id, USER)], "every other sign-in is still removed"

    store.heal()
    second = client.delete(f"/api/v1/toolsets/instances/{instance_id}")

    assert second.status_code == 200, second.text
    assert not _exists(store, instance_id)
    assert store.under(f"{SIGN_INS}{instance_id}/") == []


@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
async def test_after_a_failed_delete_the_refresher_only_keeps_sign_ins_of_existing_instances(
    client: TestClient, store: FlakyStore, instance_id: str,
) -> None:
    _fail(store, "refused", instance_id)
    client.delete(f"/api/v1/toolsets/instances/{instance_id}")
    store.heal()

    refresher = ToolsetTokenRefreshService(store)  # type: ignore[arg-type]
    refreshed: list[str] = []

    async def record(config_path: str, _toolset_type: str) -> None:
        refreshed.append(config_path)

    refresher._refresh_toolset_token = record  # type: ignore[method-assign]
    await refresher._refresh_all_tokens_internal()

    orphans = [p for p in refreshed if not _exists(store, p.split("/")[3])]
    assert orphans == [], f"the refresher keeps a deleted instance's sign-in alive: {orphans}"


@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
async def test_after_a_failed_delete_erasing_the_user_leaves_none_of_their_sign_ins(
    client: TestClient, store: FlakyStore, instance_id: str,
) -> None:
    _fail(store, "refused", instance_id)
    client.delete(f"/api/v1/toolsets/instances/{instance_id}")
    store.heal()

    await toolset_store.erase_user_toolset_data(store, ORG, USER)  # type: ignore[arg-type]

    left = [k for k in store.under(SIGN_INS) if k.endswith(f"/{USER}")]
    assert left == [], f"the user's erasure cannot reach a deleted instance's sign-in: {left}"


def test_a_list_save_whose_answer_was_lost_finishes_the_delete(client: TestClient, store: FlakyStore) -> None:
    store.mode, store.failing = "answer_lost", {INSTANCES}

    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    assert resp.status_code == 200, resp.text
    assert ORG_INST not in _listed(store)
    assert rules(ORG_INST) not in store.values, "its tool rules go too, so no retry has to find them"
    assert store.under(f"{SIGN_INS}{ORG_INST}/") == []


def test_a_list_save_that_did_not_land_keeps_the_instance(client: TestClient, store: FlakyStore) -> None:
    store.mode, store.failing = "not_saved", {INSTANCES}

    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    assert resp.status_code == 503, resp.text  # not confirmed: the delete is sent again
    assert ORG_INST in _listed(store)
    assert rules(ORG_INST) in store.values


def test_a_lost_list_save_answer_that_cannot_be_read_back_is_an_outage(client: TestClient, store: FlakyStore) -> None:
    store.mode, store.failing = "answer_lost_unreadable", {INSTANCES}

    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    # Known limit: the save landed, so the instance is gone, and its rules stay until a later cleanup.
    assert resp.status_code == 503, resp.text
    assert resp.headers.get("Retry-After") == "5"


# --- guards: what must keep working (pass on main) -----------------------------------------------------------------


def test_a_healthy_org_instance_delete_removes_every_sign_in_and_its_rules(
    client: TestClient, store: FlakyStore, refresher: MagicMock,
) -> None:
    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    assert resp.status_code == 200, resp.text
    refresher.cancel_refresh_tasks_for_instance.assert_called_once_with(ORG_INST)
    assert resp.json()["deletedCredentialsCount"] == 2
    assert ORG_INST not in _listed(store)
    assert store.under(f"{SIGN_INS}{ORG_INST}/") == []
    assert rules(ORG_INST) not in store.values
    assert OWN_RECORD in store.values and sign_in(OWN_INST, USER) in store.values, "another instance is untouched"


def test_a_healthy_personal_instance_delete_removes_its_sign_in_record_rules_and_pointer(
    client: TestClient, store: FlakyStore, refresher: MagicMock,
) -> None:
    resp = client.delete(f"/api/v1/toolsets/instances/{OWN_INST}")

    assert resp.status_code == 200, resp.text
    refresher.cancel_refresh_tasks_for_instance.assert_called_once_with(OWN_INST)
    assert resp.json()["deletedCredentialsCount"] == 1
    assert [k for k in (OWN_RECORD, OWN_POINTER, rules(OWN_INST), sign_in(OWN_INST, USER)) if k in store.values] == []
    assert ORG_INST in _listed(store) and store.under(f"{SIGN_INS}{ORG_INST}/") != []


@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
def test_an_instance_an_agent_uses_is_kept_with_every_sign_in(
    client: TestClient, store: FlakyStore, graph: MagicMock, instance_id: str,
) -> None:
    graph.check_toolset_instance_in_use.return_value = ["Support agent"]
    before = store.under(f"{SIGN_INS}{instance_id}/")

    resp = client.delete(f"/api/v1/toolsets/instances/{instance_id}")

    assert resp.status_code == 409, resp.text
    assert _exists(store, instance_id)
    assert store.under(f"{SIGN_INS}{instance_id}/") == before


def test_a_key_nested_under_a_sign_in_is_left_alone_and_does_not_block_the_delete(
    client: TestClient, store: FlakyStore,
) -> None:
    nested = f"{sign_in(ORG_INST, USER)}/extra"
    store.values[nested] = {"x": 1}

    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    assert resp.status_code == 200, resp.text
    assert resp.json()["deletedCredentialsCount"] == 2, "only the instance's own sign-ins are counted"
    assert store.under(f"{SIGN_INS}{ORG_INST}/") == [nested]


# --- CONTROL_PLANE_CREDENTIALS on: a sign-in is its owner's binding, held by Node's binder -------------------------


class _BinderDown(FakeBindingWriter):
    """Node's binder, saving sign-ins but answering no revoke: unreachable, or an error status."""

    def __init__(self, config: Any, failure: Exception) -> None:  # noqa: ANN401
        super().__init__(config)
        self.failure = failure

    async def revoke_owner(self, *_: object, **__: object) -> BindingRow | None:
        raise self.failure

    async def revoke_installation(self, *_: object, **__: object) -> list[BindingRow]:
        raise self.failure


async def _bound(
    store: FlakyStore, monkeypatch: pytest.MonkeyPatch, instance_id: str, binder: FakeBindingWriter | None = None,
) -> FakeBindingWriter:
    """USER signed in to ``instance_id`` with the switch on: a binding, and no old-path record."""
    monkeypatch.setenv(CONTROL_PLANE_CREDENTIALS, "true")
    store.values.pop(sign_in(instance_id, USER), None)
    binder = binder or FakeBindingWriter(store)  # type: ignore[arg-type]

    async def node() -> FakeBindingWriter:
        return binder

    seam = LegacyCredentialRecords(store, node)  # type: ignore[arg-type]
    monkeypatch.setattr(legacy_records_module, "legacy_records", lambda _config: seam)
    monkeypatch.setattr(routes, "legacy_records", lambda _config: seam)
    assert await seam.save("toolset", ORG, instance_id, USER, _record(instance_id, USER), user_id=USER)
    return binder


@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
async def test_with_bindings_on_a_delete_ends_every_binding_made_on_the_instance(
    client: TestClient, store: FlakyStore, monkeypatch: pytest.MonkeyPatch, instance_id: str,
) -> None:
    binder = await _bound(store, monkeypatch, instance_id)
    assert (binder.find(ORG, instance_id, f"user:{USER}") or {}).get("status") == "active"
    saved = len(binder.audited)

    resp = client.delete(f"/api/v1/toolsets/instances/{instance_id}")

    assert resp.status_code == 200, resp.text
    assert (binder.find(ORG, instance_id, f"user:{USER}") or {}).get("status") == "revoked", (
        "the instance is gone but its binding is still active"
    )
    assert [who for *_, who in binder.audited[saved:]] == [f"user:{USER}"], "the revoke is recorded as the caller's"


@pytest.mark.parametrize(
    "failure",
    [httpx.ConnectError("node unreachable"), BindingWriteFailed("POST revoke: 503", 503)],
    ids=["binder_unreachable", "binder_answers_503"],
)
@pytest.mark.parametrize("instance_id", KINDS, ids=KIND_IDS)
async def test_with_bindings_on_a_delete_the_binder_cannot_confirm_is_refused(
    client: TestClient, store: FlakyStore, monkeypatch: pytest.MonkeyPatch, instance_id: str, failure: Exception,
) -> None:
    await _bound(store, monkeypatch, instance_id, _BinderDown(store, failure))

    resp = client.delete(f"/api/v1/toolsets/instances/{instance_id}")

    assert resp.status_code == 503, resp.text
    assert _exists(store, instance_id)


def test_with_bindings_off_a_delete_never_calls_the_binder(
    client: TestClient, store: FlakyStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binder = FakeBindingWriter(store)  # type: ignore[arg-type]

    async def node() -> FakeBindingWriter:
        return binder

    seam = LegacyCredentialRecords(store, node)  # type: ignore[arg-type]
    monkeypatch.setattr(legacy_records_module, "legacy_records", lambda _config: seam)
    monkeypatch.setattr(routes, "legacy_records", lambda _config: seam)

    resp = client.delete(f"/api/v1/toolsets/instances/{ORG_INST}")

    assert resp.status_code == 200, resp.text
    assert binder.calls == []


# --- the shared helper, directly -----------------------------------------------------------------------------------


async def test_the_sign_in_delete_counts_what_went(store: FlakyStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    monkeypatch.setattr(toolset_store, "_refresh_service", lambda: None)

    deleted = await toolset_store.delete_instance_credentials(store, store.values[INSTANCES][0])  # type: ignore[arg-type]

    assert deleted == 2
    assert store.under(f"{SIGN_INS}{ORG_INST}/") == []


async def test_the_sign_in_delete_tries_every_key_before_it_raises(
    store: FlakyStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(CONTROL_PLANE_CREDENTIALS, raising=False)
    monkeypatch.setattr(toolset_store, "_refresh_service", lambda: None)
    first, *rest = await store.list_keys_in_directory(f"{SIGN_INS}{ORG_INST}/")
    store.mode, store.failing = "refused", {first}

    with pytest.raises(ConfigKeyNotDeletedError):
        await toolset_store.delete_instance_credentials(store, store.values[INSTANCES][0])  # type: ignore[arg-type]

    assert rest and store.under(f"{SIGN_INS}{ORG_INST}/") == [first], "the keys after the failed one still go"
