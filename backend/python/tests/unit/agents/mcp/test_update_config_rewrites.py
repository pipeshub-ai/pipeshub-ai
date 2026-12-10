"""Rewrites that used to write a whole record built from an earlier read: each is now made on the value ``update_config``
hands over (a collection manifest, a learned model mode, step-up scopes, an intent), refused as stale (a personal toolset
edit), or made only under the lease just refreshed (a migration's progress, the trash purge's state)."""

import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    ConfigurationService,
    update_config_changed,
)
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("rewrites")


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


def _race(svc: ConfigurationService, key: str, change) -> None:
    real = svc._read_once
    fired = {"done": False}

    async def hooked(k, default):  # noqa: ANN202
        snapshot = await real(k, default)
        if k == key and not fired["done"]:
            fired["done"] = True
            await change(svc)
        return snapshot

    svc._read_once = hooked


def _race_after_listing(svc: ConfigurationService, change) -> None:
    """Run ``change`` once, just after the manifest lists its entries: the writer then acts on what it listed."""
    real = svc.list_keys_in_directory
    fired = {"done": False}

    async def hooked(directory: str) -> list[str]:
        keys = await real(directory)
        if not fired["done"]:
            fired["done"] = True
            await change(svc)
        return keys

    svc.list_keys_in_directory = hooked


async def _set(svc: ConfigurationService, key: str, value: object) -> None:
    await svc.update_config(
        key, lambda _current: value
    )  # test setup: an unconditional create


@pytest.mark.asyncio
async def test_a_collection_recorded_by_another_process_survives_a_record() -> None:
    from app.services.vector_db.collection_manifest import (
        MANIFEST_CONFIG_KEY,
        CollectionManifestStore,
        ManagedCollection,
    )

    svc = _service()
    a, b = CollectionManifestStore(svc, log), CollectionManifestStore(svc, log)
    e1 = ManagedCollection("c1", "t", 4, "s")
    e2 = ManagedCollection("c2", "t", 4, "s")

    async def other_process(_service: ConfigurationService) -> None:
        await b.record(e2)

    _race_after_listing(svc, other_process)
    await a.record(e1)
    # One key per collection: read the entries as a fresh store would.
    listed = await CollectionManifestStore(svc, log).list(fresh=True)
    assert sorted(e.name for e in listed) == [
        "c1",
        "c2",
    ]


@pytest.mark.asyncio
async def test_a_collection_forgotten_by_another_process_does_not_come_back() -> None:
    from app.services.vector_db.collection_manifest import (
        MANIFEST_CONFIG_KEY,
        CollectionManifestStore,
        ManagedCollection,
    )

    svc = _service()
    a, b = CollectionManifestStore(svc, log), CollectionManifestStore(svc, log)
    await a.record(ManagedCollection("c1", "t", 4, "s"))
    await a.record(ManagedCollection("c2", "t", 4, "s"))

    async def other_process(_service: ConfigurationService) -> None:
        await b.forget("c1")

    _race_after_listing(svc, other_process)
    await a.record(ManagedCollection("c3", "t", 4, "s"))
    # One key per collection: read the entries as a fresh store would.
    listed = await CollectionManifestStore(svc, log).list(fresh=True)
    assert sorted(e.name for e in listed) == [
        "c2",
        "c3",
    ]


@pytest.mark.asyncio
async def test_a_record_of_a_collection_already_managed_as_another_type_is_refused() -> (
    None
):
    from app.services.vector_db.collection_manifest import (
        CollectionManifestStore,
        ManagedCollection,
        ManifestConflictError,
    )

    svc = _service()
    store = CollectionManifestStore(svc, log)
    await store.record(ManagedCollection("c1", "t", 4, "s"))
    with pytest.raises(ManifestConflictError):
        await store.record(ManagedCollection("c1", "other", 4, "s"))


@pytest.mark.asyncio
async def test_a_reschedule_does_not_write_back_an_intent_the_cleanup_cleared() -> None:
    from app.connectors.services.connector_intents import ConnectorIntentStore

    svc = _service()
    store = ConnectorIntentStore("/services/intents/", RuntimeError, "cleanup")
    await store.record(svc, org_id="o", connector_id="c1", now_ms=1)
    intent = (await store.list(svc))[0]
    [entry] = intent["_keys"]

    async def cleared(service: ConfigurationService) -> None:
        await store.clear(service, intent)

    _race(svc, entry, cleared)
    assert await store.reschedule(svc, intent, next_attempt_at=5) is False
    assert await svc.get_config(entry, default=None, use_cache=False) is None


@pytest.mark.asyncio
async def test_a_reschedule_counts_an_attempt_on_the_stored_intent() -> None:
    from app.connectors.services.connector_intents import ConnectorIntentStore

    svc = _service()
    store = ConnectorIntentStore("/services/intents/", RuntimeError, "cleanup")
    await store.record(svc, org_id="o", connector_id="c1", now_ms=1)
    intent = (await store.list(svc))[0]
    assert await store.reschedule(svc, intent, next_attempt_at=5) is True
    stored = await svc.get_config(intent["_keys"][0], use_cache=False)
    assert (stored["attempts"], stored["nextAttemptAt"]) == (1, 5)


@pytest.mark.asyncio
async def test_a_learned_mode_keeps_the_modes_another_replica_learned() -> None:
    from app.config.constants.service import config_node_constants
    from app.utils.llm_api_mode_store import LLMApiModeStore

    svc = _service()
    key = config_node_constants.AI_MODEL_API_MODES.value
    store = LLMApiModeStore(svc)

    async def other_replica(service: ConfigurationService) -> None:
        await service.update_config(
            key,
            lambda current: {
                **(current or {}),
                "k2": {"m2": {"mode": "chat", "learnedAt": 1.0}},
            },
        )

    _race(svc, key, other_replica)
    await store.record("k1", "m1", "responses")
    stored = await svc.get_config(key, use_cache=False)
    assert (
        stored["k1"]["m1"]["mode"] == "responses"
        and stored["k2"]["m2"]["mode"] == "chat"
    )


@pytest.mark.asyncio
async def test_step_up_scopes_saved_meanwhile_are_kept() -> None:
    from app.agents.constants.mcp_server_constants import get_mcp_step_up_scopes_path
    from app.agents.mcp import step_up

    svc = _service()
    path = get_mcp_step_up_scopes_path("i1", "u1")

    async def other_request(service: ConfigurationService) -> None:
        await service.update_config(
            path, lambda _current: {"scopes": ["other"], "updatedAt": 1}
        )

    _race(svc, path, other_request)
    with (
        patch.object(
            step_up, "insufficient_scope", return_value=SimpleNamespace(challenge="x")
        ),
        patch.object(
            step_up,
            "challenge_scopes",
            return_value=["new"],
        ),
    ):
        await step_up.remember_needed_scopes(
            svc, {"_id": "i1", "authMode": "oauth"}, "u1", RuntimeError("403")
        )
    assert (await svc.get_config(path, use_cache=False))["scopes"] == ["other", "new"]


@pytest.mark.asyncio
async def test_a_personal_toolset_edit_built_from_an_older_record_is_refused() -> None:
    from app.agents import toolset_store

    svc = _service()
    instance = {
        "_id": "t1",
        "orgId": "o",
        "createdBy": "u",
        "instanceName": "a",
        "scope": "personal",
    }
    assert await toolset_store.save_personal_instance(svc, instance)
    path = toolset_store.personal_instance_path(instance)

    async def other_edit(service: ConfigurationService) -> None:
        await service.update_config(
            path, lambda current: {**current, "instanceName": "other"}
        )

    _race(svc, path, other_edit)
    with pytest.raises(ConfigConflict):
        await toolset_store.save_personal_instance(
            svc, {**instance, "instanceName": "mine"}, replaces=instance
        )
    assert (await svc.get_config(path, use_cache=False))["instanceName"] == "other"


@pytest.mark.asyncio
async def test_update_config_changed_says_whether_anything_was_written() -> None:
    svc = _service()
    await _set(svc, "/k", {"a": 1})
    assert (
        await update_config_changed(svc, "/k", lambda current: {**current, "a": 2})
        is True
    )
    assert await update_config_changed(svc, "/k", lambda _current: NO_CHANGE) is False  # noqa: the mutator declines on purpose
    assert (await svc.get_config("/k", use_cache=False))["a"] == 2


def test_a_malformed_switch_off_record_reads_as_zero_so_the_next_one_replaces_it() -> (
    None
):
    from app.services.permissions.generation import _recorded_generation

    assert [
        _recorded_generation(v)
        for v in (
            {"generation": 7},
            {"generation": "x"},
            None,
            "x",
            {"generation": None},
            {"generation": True},
            {"generation": -3},
        )
    ] == [7, 0, 0, 0, 0, 0, 0]


@pytest.mark.asyncio
async def test_a_trash_purge_that_lost_its_lease_saves_nothing() -> None:
    from app.connectors.services.trash_purge import (
        PurgeState,
        TrashPurgeError,
        TrashPurger,
    )

    purger = TrashPurger.__new__(TrashPurger)
    purger.lock = SimpleNamespace(refresh=AsyncMock(return_value=False))
    purger.config_service = MagicMock(update_config=AsyncMock(return_value=True))
    with pytest.raises(TrashPurgeError):
        await purger._save_state(PurgeState())
    with pytest.raises(TrashPurgeError):
        await purger._save_outbox("k", "o", {})
    purger.config_service.update_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_flat_storage_migration_that_lost_its_lease_saves_no_progress() -> None:
    from app.connectors.services.flat_storage_migration import FlatStorageMigration

    migration = FlatStorageMigration.__new__(FlatStorageMigration)
    migration.logger = log
    migration.lock = SimpleNamespace(refresh=AsyncMock(return_value=False))
    migration.config_service = MagicMock(update_config=AsyncMock(return_value=True))
    assert await migration._finish_pass("o", {"failed": 0}) is False
    migration.config_service.update_config.assert_not_awaited()


# ---- OAuth refresh credentials, instance saves, step-up progress, intents, deauth logs ----


def _oauth_creds(refresh: str, access: str = "a"):  # noqa: ANN202
    from app.agents.mcp.models import OAuthTokens
    from app.agents.openapi.models import ApiToolsetCredentials

    return ApiToolsetCredentials(
        oauth=OAuthTokens(access_token=access, refresh_token=refresh)
    )


@pytest.mark.asyncio
async def test_a_refresh_does_not_restore_a_credential_removed_meanwhile() -> None:
    from app.agents.openapi.store import ApiToolsetStore

    svc = _service()
    store = ApiToolsetStore(svc)
    await store.save_credentials("i1", "u1", _oauth_creds("old"))
    path = (
        "/services/api-toolsets/credentials"  # located through the store, not by path
    )

    async def removed(service: ConfigurationService) -> None:
        await store.delete_credentials("i1", "u1")

    from app.agents.constants.api_toolset_constants import get_credentials_path

    _race(svc, get_credentials_path("i1", "u1"), removed)
    held = _oauth_creds("old").oauth
    assert (
        await store.save_credentials(
            "i1", "u1", _oauth_creds("fresh", "b"), replaces=held
        )
        is False
    )
    assert await store.get_credentials("i1", "u1") is None
    del path


@pytest.mark.asyncio
async def test_a_refresh_does_not_overwrite_a_newer_sign_in() -> None:
    from app.agents.constants.api_toolset_constants import get_credentials_path
    from app.agents.openapi.store import ApiToolsetStore

    svc = _service()
    store = ApiToolsetStore(svc)
    await store.save_credentials("i1", "u1", _oauth_creds("old"))

    async def newer(service: ConfigurationService) -> None:
        await store.save_credentials("i1", "u1", _oauth_creds("newer", "c"))

    _race(svc, get_credentials_path("i1", "u1"), newer)
    assert (
        await store.save_credentials(
            "i1", "u1", _oauth_creds("fresh", "b"), replaces=_oauth_creds("old").oauth
        )
        is False
    )
    assert (await store.get_credentials("i1", "u1")).oauth.refresh_token == "newer"


@pytest.mark.asyncio
async def test_a_refresh_saves_over_the_tokens_it_started_from() -> None:
    from app.agents.openapi.store import ApiToolsetStore

    svc = _service()
    store = ApiToolsetStore(svc)
    await store.save_credentials("i1", "u1", _oauth_creds("old"))
    assert (
        await store.save_credentials(
            "i1", "u1", _oauth_creds("fresh", "b"), replaces=_oauth_creds("old").oauth
        )
        is True
    )
    assert (await store.get_credentials("i1", "u1")).oauth.refresh_token == "fresh"


@pytest.mark.asyncio
async def test_an_api_toolset_edit_built_from_an_older_record_is_refused() -> None:
    from app.agents.constants.api_toolset_constants import get_instance_path
    from app.agents.openapi.store import ApiToolsetStore
    from tests.unit.agents.openapi.test_store import _instance

    svc = _service()
    store = ApiToolsetStore(svc)
    first = _instance("i1", "org-1")
    await store.save_instance(first)

    async def other_edit(service: ConfigurationService) -> None:
        await store.save_instance(first.model_copy(update={"name": "other"}))

    _race(svc, get_instance_path("i1"), other_edit)
    with pytest.raises(ConfigConflict):
        await store.save_instance(
            first.model_copy(update={"name": "mine"}), replaces=first
        )
    assert (await store.get_instance(first.org_id, "i1")).name == "other"


@pytest.mark.asyncio
async def test_an_mcp_instance_edit_built_from_an_older_record_is_refused() -> None:
    from app.api.routes.mcp_servers import _save_record

    svc = _service()
    path = "/services/mcp/instances/i1"
    await _set(svc, path, {"_id": "i1", "updatedAt": 1, "name": "a"})

    async def other_edit(service: ConfigurationService) -> None:
        await service.update_config(
            path, lambda current: {**current, "updatedAt": 2, "name": "other"}
        )

    _race(svc, path, other_edit)
    with pytest.raises(ConfigConflict):
        await _save_record(
            svc,
            path,
            {"_id": "i1", "updatedAt": 3, "name": "mine"},
            edited_from={"_id": "i1", "updatedAt": 1, "name": "a"},
        )
    assert (await svc.get_config(path, use_cache=False))["name"] == "other"


@pytest.mark.asyncio
async def test_service_account_progress_is_not_recorded_for_lists_staged_meanwhile() -> (
    None
):
    from app.migrations.service_account_kind_migration import (
        ServiceAccountKindMigrationService,
    )

    svc = _service()
    migration = ServiceAccountKindMigrationService.__new__(
        ServiceAccountKindMigrationService
    )
    migration.logger = log
    migration.config_service = svc
    migration._read_state = lambda: svc.get_config(
        migration.MIGRATION_FLAG_KEY, default=None, use_cache=False
    )
    key = migration.MIGRATION_FLAG_KEY
    await _set(svc, key, {"userIds": ["u1"], "disabledUserIds": []})

    async def restaged(service: ConfigurationService) -> None:
        await service.update_config(
            key, lambda current: {**current, "userIds": ["u1", "u2"]}
        )

    _race(svc, key, restaged)
    await migration._record_progress(["u1"], set(), {"u1"})
    assert "stampedUserIds" not in await svc.get_config(key, use_cache=False)


@pytest.mark.asyncio
async def test_a_reschedule_writes_only_its_own_keys_and_the_ones_it_names() -> None:
    from app.connectors.services.connector_intents import ConnectorIntentStore

    svc = _service()
    store = ConnectorIntentStore("/services/intents/", RuntimeError, "cleanup")
    await store.record(svc, org_id="o", connector_id="c1", now_ms=1)
    stale = {
        **(await store.list(svc))[0],
        "orgId": "forged",
        "extra": "stale",
    }  # the caller's copy has drifted
    await store.reschedule(svc, stale, next_attempt_at=5, fields={"lastFoundAt": 9})
    stored = await svc.get_config(stale["_keys"][0], use_cache=False)
    assert (
        stored["orgId"],
        "extra" in stored,
        stored["lastFoundAt"],
        stored["attempts"],
    ) == ("o", False, 9, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module",
    [
        "app.connectors.core.base.token_service.mcp_token_refresh_service",
        "app.connectors.core.base.token_service.toolset_token_refresh_service",
    ],
)
async def test_a_deauth_for_a_credential_that_was_removed_is_not_an_error_line(
    module: str, caplog: pytest.LogCaptureFixture
) -> None:
    import importlib

    mod = importlib.import_module(module)
    cls = getattr(mod, "MCPTokenRefreshService", None) or getattr(
        mod, "ToolsetTokenRefreshService"
    )
    svc = _service()
    path = "/services/toolsets/x/u"
    await _set(svc, path, {"isAuthenticated": True})
    service = cls.__new__(cls)
    service.configuration_service = svc
    service.logger = logging.getLogger("deauth-removed")
    service._invalid_refresh_failures = {}
    service._refresh_tasks = {}

    async def removed(s: ConfigurationService) -> None:
        await s.delete_config(path)

    _race(svc, path, removed)
    caplog.set_level(logging.DEBUG, logger="deauth-removed")
    method = getattr(service, "_mark_toolset_unauthenticated", None)
    if method is None:
        pytest.skip(
            "the MCP service decides in _handle_refresh_token_invalid, covered by the toolset case"
        )
    await method(path)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
