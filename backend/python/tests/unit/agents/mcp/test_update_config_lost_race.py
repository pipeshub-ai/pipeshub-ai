"""An ``update_config`` mutator computes from the value it is handed. Each test lets the stored value change between
the read and the write (a lost compare-and-set), through the real ``ConfigurationService``, and checks what the change
does with the new value: a credential the user removed is not restored, a newer grant is not overwritten, a pointer
another reset moved is not moved back."""

import hashlib
import logging
from unittest.mock import patch

import pytest

from app.agents.constants.mcp_server_constants import (
    get_mcp_credentials_path,
    get_mcp_shared_dcr_client_path,
)
from app.agents.mcp import oauth_client as oauth_client_module
from app.agents.mcp import token_refresh
from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.services.vector_db.collection_epoch import CollectionEpochs
from app.utils.encryption.encryption_service import EncryptionService
from app.utils.time_conversion import get_epoch_timestamp_in_ms

log = logging.getLogger("lost-race")
CRED = get_mcp_credentials_path("inst-1", "u1")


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
    """Right after ``update_config`` reads ``key`` the first time, ``change(svc)`` runs: the write then loses its
    compare-and-set, and ``update_config`` reads again and calls the mutator with what is stored now."""
    real = svc._read_once
    fired = {"done": False}

    async def hooked(k, default):  # noqa: ANN202
        snapshot = await real(k, default)
        if k == key and not fired["done"]:
            fired["done"] = True
            await change(svc)
        return snapshot

    svc._read_once = hooked


async def _remove(svc: ConfigurationService, key: str) -> None:
    await svc.delete_config(key)


def _grant(svc: ConfigurationService, key: str, **fields):  # noqa: ANN202
    async def replace(service: ConfigurationService) -> None:
        await service.update_config(key, lambda current: {**current, **fields})

    return replace


async def _seed(svc: ConfigurationService, key: str, value: dict) -> None:
    await svc.update_config(
        key, lambda _current: value
    )  # test setup: an unconditional create


def _record(refresh_token: str = "old") -> dict:
    return {"isAuthenticated": True, "oauthTokens": {"refreshToken": refresh_token}}


class TestRefreshedRecord:
    @pytest.mark.asyncio
    async def test_a_credential_removed_during_the_refresh_is_not_restored(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, CRED, _record())
        _race(svc, CRED, lambda s: _remove(s, CRED))
        outcome = await token_refresh._save_refreshed_record(
            svc, CRED, {"refreshToken": "fresh"}, "old"
        )
        assert outcome == "removed"
        assert await svc.get_config(CRED, default=None, use_cache=False) is None

    @pytest.mark.asyncio
    async def test_a_newer_grant_made_during_the_refresh_is_not_overwritten(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, CRED, _record())
        _race(svc, CRED, _grant(svc, CRED, oauthTokens={"refreshToken": "newer"}))
        outcome = await token_refresh._save_refreshed_record(
            svc, CRED, {"refreshToken": "fresh"}, "old"
        )
        assert outcome == "superseded"
        assert (await svc.get_config(CRED, use_cache=False))["oauthTokens"][
            "refreshToken"
        ] == "newer"

    @pytest.mark.asyncio
    async def test_an_unchanged_record_takes_the_refreshed_tokens_and_loses_its_strikes(
        self,
    ) -> None:
        svc = _service()
        await _seed(
            svc, CRED, {**_record(), token_refresh.REJECTIONS_FIELD: 2, "keep": 1}
        )
        assert (
            await token_refresh._save_refreshed_record(
                svc, CRED, {"refreshToken": "fresh"}, "old"
            )
            == "saved"
        )
        stored = await svc.get_config(CRED, use_cache=False)
        assert (
            stored["oauthTokens"] == {"refreshToken": "fresh"} and stored["keep"] == 1
        )
        assert token_refresh.REJECTIONS_FIELD not in stored


class TestCountedRejection:
    FAILURE = oauth_client_module.MCPOAuthError(
        "refused", error_code="invalid_grant", status=400
    )

    @pytest.mark.asyncio
    async def test_a_credential_removed_before_the_strike_is_written_stays_removed(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, CRED, _record())
        _race(svc, CRED, lambda s: _remove(s, CRED))
        await token_refresh._count_rejection(svc, CRED, "old", self.FAILURE)
        assert await svc.get_config(CRED, default=None, use_cache=False) is None

    @pytest.mark.asyncio
    async def test_a_newer_grant_is_not_given_the_old_grants_strike(self) -> None:
        svc = _service()
        await _seed(svc, CRED, _record())
        _race(svc, CRED, _grant(svc, CRED, oauthTokens={"refreshToken": "newer"}))
        await token_refresh._count_rejection(svc, CRED, "old", self.FAILURE)
        stored = await svc.get_config(CRED, use_cache=False)
        assert (
            stored["oauthTokens"]["refreshToken"] == "newer"
            and token_refresh.REJECTIONS_FIELD not in stored
        )

    @pytest.mark.asyncio
    async def test_a_strike_adds_to_the_count_another_process_wrote_meanwhile(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, CRED, _record())
        _race(
            svc,
            CRED,
            _grant(
                svc,
                CRED,
                **{
                    token_refresh.REJECTIONS_FIELD: 1,
                    token_refresh.LAST_REJECTED_AT_FIELD: get_epoch_timestamp_in_ms()
                    - token_refresh.STRIKE_SPACING_MS
                    - 1,
                },
            ),
        )
        await token_refresh._count_rejection(svc, CRED, "old", self.FAILURE)
        assert (await svc.get_config(CRED, use_cache=False))[
            token_refresh.REJECTIONS_FIELD
        ] == 2


class TestRetiredClient:
    SHARED = get_mcp_shared_dcr_client_path("inst-1")

    @pytest.mark.asyncio
    async def test_a_client_replaced_meanwhile_is_not_marked_rejected(self) -> None:
        svc = _service()
        await _seed(svc, self.SHARED, {"clientId": "c1"})

        async def replace(service: ConfigurationService) -> None:
            await service.update_config(
                self.SHARED, lambda _current: {"clientId": "c2"}
            )  # test setup: another process registers

        _race(svc, self.SHARED, replace)
        await token_refresh.retire_rejected_dcr_client(svc, "inst-1", "u1", "c1")
        assert await svc.get_config(self.SHARED, use_cache=False) == {"clientId": "c2"}

    @pytest.mark.asyncio
    async def test_a_client_already_retired_meanwhile_keeps_its_first_retirement_time(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, self.SHARED, {"clientId": "c1"})
        _race(
            svc,
            self.SHARED,
            _grant(svc, self.SHARED, **{token_refresh.REJECTED_AT_FIELD: 5}),
        )
        await token_refresh.retire_rejected_dcr_client(svc, "inst-1", "u1", "c1")
        assert (await svc.get_config(self.SHARED, use_cache=False))[
            token_refresh.REJECTED_AT_FIELD
        ] == 5

    @pytest.mark.asyncio
    async def test_an_unchanged_client_is_marked_rejected(self) -> None:
        svc = _service()
        await _seed(svc, self.SHARED, {"clientId": "c1"})
        await token_refresh.retire_rejected_dcr_client(svc, "inst-1", "u1", "c1")
        assert (await svc.get_config(self.SHARED, use_cache=False))[
            token_refresh.REJECTED_AT_FIELD
        ] > 0

    @pytest.mark.asyncio
    async def test_the_previous_client_is_dropped_from_the_record_as_it_is_now(
        self,
    ) -> None:
        svc = _service()
        prev = token_refresh.PREVIOUS_CLIENT_FIELD
        await _seed(svc, self.SHARED, {"clientId": "c2", prev: {"clientId": "c1"}})
        _race(svc, self.SHARED, _grant(svc, self.SHARED, note="kept"))
        await token_refresh.retire_rejected_dcr_client(svc, "inst-1", "u1", "c1")
        stored = await svc.get_config(self.SHARED, use_cache=False)
        assert prev not in stored and stored["note"] == "kept"


class TestEpochWrites:
    POINTER = None

    def _epochs(self):  # noqa: ANN202
        svc = _service()
        return CollectionEpochs(svc, log), svc

    @pytest.mark.asyncio
    async def test_a_reset_whose_pointer_another_reset_moved_fails_and_leaves_that_pointer(
        self,
    ) -> None:
        epochs, svc = self._epochs()
        await epochs.capture("c")
        pointer = epochs._pointer("c")

        async def other_reset(service: ConfigurationService) -> None:
            await service.update_config(
                pointer, lambda _current: {"token": "other-reset"}
            )  # test setup

        _race(svc, pointer, other_reset)
        with pytest.raises(RuntimeError, match="another reset moved it first"):
            await epochs.begin_reset("c")
        assert await epochs.current("c") == "other-reset"

    @pytest.mark.asyncio
    async def test_a_reset_with_no_race_moves_the_pointer(self) -> None:
        epochs, _ = self._epochs()
        before = await epochs.capture("c")
        await epochs.begin_reset("c")
        assert await epochs.current("c") != before.token

    @pytest.mark.asyncio
    async def test_a_pin_release_that_races_another_bump_still_changes_the_key_and_is_not_an_error(
        self,
    ) -> None:
        epochs, svc = self._epochs()
        key = epochs._pin_key("c", None)
        await _seed(svc, key, {"token": "first"})

        async def other_bump(service: ConfigurationService) -> None:
            await service.update_config(
                key, lambda _current: {"token": "other-bump"}
            )  # test setup

        _race(svc, key, other_bump)
        await epochs.pin_released("c", None)
        stored = await svc.get_config(key, use_cache=False)
        assert stored["token"] not in ("first",)


class TestToolsetRefresh:
    PATH = "/services/toolsets/inst/u1"

    def _write(self):  # noqa: ANN202
        from app.connectors.core.base.token_service.toolset_token_refresh_service import (
            _refreshed_toolset,
        )

        return _refreshed_toolset(
            {"credentials": {"refresh_token": "fresh"}, "updatedAt": 9}, "old"
        )

    @pytest.mark.asyncio
    async def test_a_removed_toolset_credential_is_not_restored(self) -> None:
        svc = _service()
        await _seed(svc, self.PATH, {"credentials": {"refresh_token": "old"}})
        _race(svc, self.PATH, lambda s: _remove(s, self.PATH))
        await svc.update_config(self.PATH, self._write())
        assert await svc.get_config(self.PATH, default=None, use_cache=False) is None

    @pytest.mark.asyncio
    async def test_a_newer_toolset_grant_is_not_overwritten(self) -> None:
        svc = _service()
        await _seed(svc, self.PATH, {"credentials": {"refresh_token": "old"}})
        _race(
            svc,
            self.PATH,
            _grant(svc, self.PATH, credentials={"refresh_token": "newer"}),
        )
        await svc.update_config(self.PATH, self._write())
        assert (await svc.get_config(self.PATH, use_cache=False))["credentials"][
            "refresh_token"
        ] == "newer"

    @pytest.mark.asyncio
    async def test_the_grant_this_refresh_started_from_takes_the_new_credentials(
        self,
    ) -> None:
        svc = _service()
        await _seed(
            svc, self.PATH, {"credentials": {"refresh_token": "old"}, "keep": 1}
        )
        await svc.update_config(self.PATH, self._write())
        stored = await svc.get_config(self.PATH, use_cache=False)
        assert (
            stored["credentials"] == {"refresh_token": "fresh"} and stored["keep"] == 1
        )


class TestRewrittenRecords:
    PATH = "/services/connectors/c1/config"

    @pytest.mark.asyncio
    async def test_a_migration_does_not_overwrite_a_record_saved_meanwhile(
        self,
    ) -> None:
        from app.migrations.guarded_save import save_if_unchanged

        svc = _service()
        await _seed(svc, self.PATH, {"filters": {"a": 1}})
        _race(svc, self.PATH, _grant(svc, self.PATH, saved_by="admin"))
        assert (
            await save_if_unchanged(
                svc, self.PATH, {"filters": {"a": 1}}, {"filters": {"a": 2}}
            )
            is False
        )
        assert (await svc.get_config(self.PATH, use_cache=False))["saved_by"] == "admin"

    @pytest.mark.asyncio
    async def test_a_migration_saves_a_record_that_is_still_the_one_it_read(
        self,
    ) -> None:
        from app.migrations.guarded_save import save_if_unchanged

        svc = _service()
        await _seed(svc, self.PATH, {"filters": {"a": 1}})
        assert (
            await save_if_unchanged(
                svc, self.PATH, {"filters": {"a": 1}}, {"filters": {"a": 2}}
            )
            is True
        )
        assert (await svc.get_config(self.PATH, use_cache=False))["filters"] == {"a": 2}

    @pytest.mark.asyncio
    async def test_a_connector_edit_built_from_an_older_read_is_refused_with_a_conflict(
        self,
    ) -> None:
        from app.config.configuration_service import ConfigConflict
        from app.connectors.api.router import _save_if_unchanged

        svc = _service()
        await _seed(svc, self.PATH, {"filters": {"a": 1}})
        _race(svc, self.PATH, _grant(svc, self.PATH, saved_by="admin"))
        with pytest.raises(ConfigConflict):
            await _save_if_unchanged(
                svc, self.PATH, {"filters": {"a": 1}}, {"filters": {"a": 2}}
            )
        assert (await svc.get_config(self.PATH, use_cache=False))["filters"] == {"a": 1}

    @pytest.mark.asyncio
    async def test_a_legacy_shared_credential_is_read_in_place_and_never_written_over_a_newer_one(
        self,
    ) -> None:
        from app.agents.mcp.service import (
            SHARED_CREDENTIAL_OWNER,
            legacy_shared_credential,
        )

        svc = _service()
        legacy_path = get_mcp_credentials_path("inst-1", "creator")
        shared_path = get_mcp_credentials_path("inst-1", SHARED_CREDENTIAL_OWNER)
        await _seed(svc, legacy_path, {"isAuthenticated": True, "from": "legacy"})
        await _seed(svc, shared_path, {"isAuthenticated": True, "from": "newer"})  # saved by another admin meanwhile
        with patch("app.harness.credentials.read_through.credentials_switch_on", return_value=False):
            got = await legacy_shared_credential({"_id": "inst-1", "createdBy": "creator"}, svc)
        assert got["from"] == "legacy"  # read where it is
        assert (await svc.get_config(shared_path, use_cache=False))["from"] == "newer"
        assert (await svc.get_config(legacy_path, use_cache=False))["from"] == "legacy"  # nothing moved
