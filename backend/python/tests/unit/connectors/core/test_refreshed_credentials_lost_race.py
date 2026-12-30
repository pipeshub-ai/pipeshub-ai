"""A refresh stores its credentials into the record as stored now: a record removed meanwhile is not created again, a newer
sign-in is not overwritten, and nothing says "stored" (or stamps the refresh time) when nothing was written. Real
``ConfigurationService``; the store changes between the read and the write of the save."""

import hashlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.core.base.token_service.oauth_service import OAuthToken
from app.connectors.core.base.token_service.refresh_store import (
    credentials_mutator,
    store_refreshed_credentials,
)
from app.connectors.core.base.token_service.token_refresh_service import (
    CredentialRemovedError,
    CredentialSaveError,
    TokenRefreshService,
)
from app.connectors.core.base.token_service.toolset_token_refresh_service import (
    ToolsetTokenRefreshService,
)
from app.utils.encryption.encryption_service import EncryptionService

log = logging.getLogger("refresh-race")
PATH = "/services/connectors/c1/config"
TOOLSET = "/services/toolsets/inst/user"
NEW = {"access_token": "at-new", "refresh_token": "rt-new"}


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


async def _seed(
    svc: ConfigurationService, key: str, refresh: str = "rt-old", **fields: object
) -> None:
    await svc.update_config(
        key,
        lambda _current: {
            "credentials": {"access_token": "at-old", "refresh_token": refresh},
            "keep": 1,
            **fields,
        },
    )  # test setup


async def _remove(svc: ConfigurationService, key: str) -> None:
    await svc.delete_config(key)


def _newer(key: str):  # noqa: ANN202
    async def change(svc: ConfigurationService) -> None:
        await svc.update_config(
            key,
            lambda current: {
                **current,
                "credentials": {"access_token": "at-n", "refresh_token": "rt-newer"},
            },
        )

    return change


def _connector_service(svc: ConfigurationService) -> TokenRefreshService:
    service = TokenRefreshService.__new__(TokenRefreshService)
    service.configuration_service = svc
    service.logger = log
    # A live connector: a refresh is never stored into a deleted or deleting one.
    service.graph_provider = MagicMock(get_document=AsyncMock(return_value={"_key": "c1"}))
    return service


class TestTheGuardedSave:
    @pytest.mark.asyncio
    async def test_the_credentials_go_into_the_record_that_holds_the_refresh_token_they_replace(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, PATH)
        assert await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "stored"
        stored = await svc.get_config(PATH, use_cache=False)
        assert stored["credentials"] == NEW and stored["keep"] == 1

    @pytest.mark.asyncio
    async def test_a_record_removed_meanwhile_is_not_created_again(self) -> None:
        svc = _service()
        await _seed(svc, PATH)
        _race(svc, PATH, lambda s: _remove(s, PATH))
        assert (
            await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "superseded"
        )
        assert await svc.get_config(PATH, default=None, use_cache=False) is None

    @pytest.mark.asyncio
    async def test_a_newer_sign_in_is_not_overwritten(self) -> None:
        svc = _service()
        await _seed(svc, PATH)
        _race(svc, PATH, _newer(PATH))
        assert (
            await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "superseded"
        )
        assert (await svc.get_config(PATH, use_cache=False))["credentials"][
            "refresh_token"
        ] == "rt-newer"

    @pytest.mark.asyncio
    async def test_credentials_an_earlier_write_of_this_refresh_stored_are_a_success(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, PATH)
        assert await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "stored"
        assert await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "already"

    @pytest.mark.asyncio
    async def test_a_store_that_refuses_the_write_is_neither_stored_nor_superseded(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, PATH)
        svc.update_config = AsyncMock(return_value=False)
        assert await store_refreshed_credentials(svc, PATH, NEW, "rt-old") == "refused"

    def test_the_mutator_declines_a_missing_or_foreign_record(self) -> None:
        from app.config.configuration_service import NO_CHANGE

        apply = credentials_mutator(NEW, "rt-old")
        assert [
            apply(v)
            for v in (
                None,
                "x",
                {},
                {"credentials": None},
                {"credentials": {"refresh_token": "other"}},
            )
        ] == [NO_CHANGE] * 5


class TestConnectorRefreshSave:
    @pytest.mark.asyncio
    async def test_a_disconnect_during_the_refresh_is_not_undone_and_the_save_fails(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, PATH)
        _race(svc, PATH, lambda s: _remove(s, PATH))
        token = OAuthToken(
            access_token="at-new",
            refresh_token="rt-new",
            expires_in=3600,
        )
        read = (await svc.get_config(PATH, use_cache=False))["credentials"]
        with pytest.raises(CredentialRemovedError):
            await _connector_service(svc)._persist_refreshed_credentials("c1", PATH, token, read)
        assert await svc.get_config(PATH, default=None, use_cache=False) is None

    @pytest.mark.asyncio
    async def test_a_newer_sign_in_is_kept_and_its_token_answered(self) -> None:
        svc = _service()
        await _seed(svc, PATH)
        _race(svc, PATH, _newer(PATH))
        token = OAuthToken(
            access_token="at-new",
            refresh_token="rt-new",
            expires_in=3600,
        )
        read = (await svc.get_config(PATH, use_cache=False))["credentials"]
        kept = await _connector_service(svc)._persist_refreshed_credentials("c1", PATH, token, read)
        assert kept.refresh_token == "rt-newer"
        assert (await svc.get_config(PATH, use_cache=False))["credentials"][
            "refresh_token"
        ] == "rt-newer"

    @pytest.mark.asyncio
    async def test_a_refresh_whose_credentials_are_already_stored_does_not_write_again(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, PATH)
        token = OAuthToken(
            access_token="at-new",
            refresh_token="rt-new",
            expires_in=3600,
        )
        service = _connector_service(svc)
        read = (await svc.get_config(PATH, use_cache=False))["credentials"]
        await service._persist_refreshed_credentials("c1", PATH, token, read)
        written = (await svc.get_config(PATH, use_cache=False))["credentials"]
        svc.set_config = AsyncMock(side_effect=AssertionError("a second write"))
        await service._persist_refreshed_credentials("c1", PATH, token, read)
        assert (await svc.get_config(PATH, use_cache=False))["credentials"] == written


async def _toolset_refresh(
    svc: ConfigurationService,
    service_cls: type[ToolsetTokenRefreshService] = ToolsetTokenRefreshService,
    module: str = "app.connectors.core.base.token_service.toolset_token_refresh_service",
) -> tuple[ToolsetTokenRefreshService, OAuthToken | CredentialSaveError | CredentialRemovedError]:
    service = service_cls(svc)
    new_token = OAuthToken(
        access_token="at-new",
        refresh_token="rt-new",
        expires_in=3600,
    )
    service._build_complete_oauth_config = AsyncMock(
        return_value={
            "clientId": "cid",
            "clientSecret": "cs",
            "tokenUrl": "https://t.example.com",
            "authorizeUrl": "",
            "redirectUri": "",
            "scopes": [],
        }
    )
    provider = AsyncMock()
    provider.refresh_access_token = AsyncMock(return_value=new_token)
    provider.close = AsyncMock()
    with (
        patch(f"{module}.get_oauth_config"),
        patch(
            "app.connectors.core.base.token_service.oauth_service.OAuthProvider",
            return_value=provider,
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        try:
            result = await service._perform_token_refresh(
                TOOLSET, "googledrive", "rt-old"
            )
        except (CredentialSaveError, CredentialRemovedError) as e:
            return service, e
    return service, result


class TestToolsetRefreshSave:
    @pytest.mark.asyncio
    async def test_an_unraced_refresh_stores_and_stamps_the_refresh_time(self) -> None:
        svc = _service()
        await _seed(svc, TOOLSET, auth={"type": "OAUTH"})
        service, result = await _toolset_refresh(svc)
        assert isinstance(result, OAuthToken) and TOOLSET in service._last_refresh_time
        assert (await svc.get_config(TOOLSET, use_cache=False))["credentials"][
            "refresh_token"
        ] == "rt-new"

    @pytest.mark.asyncio
    async def test_a_newer_grant_is_kept_and_the_refresh_time_is_not_stamped(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, TOOLSET, auth={"type": "OAUTH"})
        _race(svc, TOOLSET, _newer(TOOLSET))
        service, result = await _toolset_refresh(svc)
        # The newer grant is answered, not stored over, and this refresh is not stamped.
        assert isinstance(result, OAuthToken) and result.refresh_token == "rt-newer"
        assert TOOLSET not in service._last_refresh_time
        assert (await svc.get_config(TOOLSET, use_cache=False))["credentials"][
            "refresh_token"
        ] == "rt-newer"

    @pytest.mark.asyncio
    async def test_a_disconnect_is_not_undone_and_the_refresh_time_is_not_stamped(
        self,
    ) -> None:
        svc = _service()
        await _seed(svc, TOOLSET, auth={"type": "OAUTH"})
        _race(svc, TOOLSET, lambda s: _remove(s, TOOLSET))
        service, result = await _toolset_refresh(svc)
        assert (
            isinstance(result, CredentialRemovedError)
            and TOOLSET not in service._last_refresh_time
        )
        assert await svc.get_config(TOOLSET, default=None, use_cache=False) is None


class TestGoogleRefreshSave:
    @pytest.mark.asyncio
    async def test_a_newer_sign_in_is_kept_and_the_agreement_is_not_remembered(
        self,
    ) -> None:
        from app.connectors.sources.google.common import datasource_refresh as mod

        svc = _service()
        await _seed(svc, PATH)
        _race(svc, PATH, _newer(PATH))
        memory = mod._TokenState(
            access_token="at-new", refresh_token="rt-old", expiry=None
        )
        with patch.object(mod, "_remember_agreement") as remember:
            await mod._save_refreshed_token(
                svc,
                PATH,
                {"credentials": {"access_token": "at-old", "refresh_token": "rt-old"}},
                MagicMock(),
                memory,
                MagicMock(),
                "Drive",
            )
        remember.assert_not_called()
        assert (await svc.get_config(PATH, use_cache=False))["credentials"][
            "refresh_token"
        ] == "rt-newer"
