"""stop() cancels the loops that start() runs in the background, and lets a refresh save the token it was issued."""

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.configuration_service import ConfigurationService
from app.config.providers.encrypted_store import EncryptedKeyValueStore
from app.config.providers.in_memory_store import InMemoryKeyValueStore
from app.connectors.core.base.token_service import oauth_service, refresh_store
from app.connectors.core.base.token_service.oauth_service import OAuthToken
from app.connectors.core.base.token_service.token_refresh_service import (
    TokenRefreshService,
    connector_refresh_lock_key,
)
from app.connectors.core.base.token_service.toolset_token_refresh_service import (
    ToolsetTokenRefreshService,
    toolset_refresh_lock_key,
)
from app.utils.encryption.encryption_service import EncryptionService


def _park(service, names: list[str]) -> dict[str, asyncio.Event]:
    """Replace each loop with one that waits until it is cancelled, and record the cancellation."""
    cancelled = {name: asyncio.Event() for name in names}

    def parked(name: str) -> Callable[[], Awaitable[None]]:
        async def run() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled[name].set()
                raise

        return run

    for name in names:
        setattr(service, name, parked(name))
    return cancelled


@pytest.mark.parametrize(
    ("make", "loops"),
    [
        (
            lambda: TokenRefreshService(MagicMock(), MagicMock()),
            ["_refresh_all_tokens", "_periodic_refresh_check"],
        ),
        (
            lambda: ToolsetTokenRefreshService(MagicMock()),
            ["_refresh_all_tokens", "_periodic_refresh_check", "_cleanup_old_locks"],
        ),
    ],
    ids=["connector", "toolset"],
)
async def test_stop_cancels_background_loops(make, loops) -> None:
    service = make()
    cancelled = _park(service, loops)

    await service.start(wait_for_initial_refresh=False)
    await asyncio.sleep(0)  # let the loops reach their first await
    await service.stop()

    await asyncio.wait_for(
        asyncio.gather(*(e.wait() for e in cancelled.values())), timeout=1
    )
    assert service._background_tasks == []


NEW = OAuthToken(access_token="at-new", refresh_token="rt-new", expires_in=3600)
CONNECTOR = "/services/connectors/c1/config"
TOOLSET = "/services/toolsets/inst/user"


class _Provider:
    """Spends the refresh token at once and answers only when told to, as a provider does whose answer is on its way."""

    def __init__(self) -> None:
        self.spent = asyncio.Event()
        self.answer = asyncio.Event()
        self.closed = False

    async def refresh_access_token(self, refresh_token: str, *, persist: bool) -> OAuthToken:
        assert (refresh_token, persist) == ("rt-old", False)
        self.spent.set()
        await self.answer.wait()
        return NEW

    async def close(self) -> None:
        self.closed = True


def _config_service() -> ConfigurationService:
    log = logging.getLogger("refresh-stop")
    kv = EncryptedKeyValueStore.__new__(EncryptedKeyValueStore)
    kv.logger = log
    kv.encryption_service = EncryptionService("aes-256-gcm", hashlib.sha256(b"k").hexdigest(), log)
    kv.store = InMemoryKeyValueStore(log)
    with (
        patch.dict("os.environ", {"SECRET_KEY": "k", "PIPESHUB_HARDENED": "false"}),
        patch.object(ConfigurationService, "_start_watch"),
    ):
        return ConfigurationService(log, kv)


@pytest.fixture(params=["connector", "toolset"])
async def scanning(request, monkeypatch):  # noqa: ANN201
    """A service whose scans refresh one sign-in, with its provider and config store."""
    config = _config_service()
    path = CONNECTOR if request.param == "connector" else TOOLSET
    await config.update_config(
        path, lambda _: {"credentials": {"access_token": "at-old", "refresh_token": "rt-old"}, "auth": {"type": "OAUTH"}}
    )
    provider = _Provider()
    monkeypatch.setattr(oauth_service, "OAuthProvider", lambda **_: provider)
    if request.param == "connector":
        graph = MagicMock(get_document=AsyncMock(return_value={"_key": "c1", "status": "ACTIVE"}))
        service = TokenRefreshService(config, graph)
        refresh, lock_key = lambda: service._perform_token_refresh("c1", "GITLAB", "rt-old"), connector_refresh_lock_key("c1")
    else:
        service = ToolsetTokenRefreshService(config)
        refresh, lock_key = lambda: service._perform_token_refresh(path, "gmail", "rt-old"), toolset_refresh_lock_key(path)
    service._build_complete_oauth_config = AsyncMock(
        return_value={"tokenUrl": "https://gitlab.com/oauth/token", "clientId": "id", "clientSecret": "s"}
    )
    after = []

    async def scan() -> None:
        await refresh()
        after.append("the scan went on")

    service._refresh_all_tokens = scan
    return SimpleNamespace(service=service, provider=provider, config=config, path=path, lock_key=lock_key, after=after)


async def test_stop_lets_a_scan_save_the_token_the_provider_already_issued(scanning) -> None:
    await scanning.service.start(wait_for_initial_refresh=False)
    await asyncio.wait_for(scanning.provider.spent.wait(), 5)

    stopping = asyncio.create_task(scanning.service.stop())
    await asyncio.sleep(0.05)
    assert not stopping.done()
    # Still locked: another process would spend the old token, which is all that is stored.
    assert await scanning.config.get_config(scanning.lock_key, use_cache=False)

    scanning.provider.answer.set()
    await asyncio.wait_for(stopping, 5)
    stored = await scanning.config.get_config(scanning.path, use_cache=False)
    assert stored["credentials"]["refresh_token"] == "rt-new"
    assert await scanning.config.get_config(scanning.lock_key, default=None, use_cache=False) is None
    assert scanning.provider.closed
    assert scanning.after == []
    assert scanning.service._refresh_tasks == {}


async def test_stop_gives_up_on_a_provider_that_never_answers(scanning, monkeypatch, caplog) -> None:
    monkeypatch.setattr(refresh_store, "STOP_WAIT_SECONDS", 0.05)
    await scanning.service.start(wait_for_initial_refresh=False)
    await asyncio.wait_for(scanning.provider.spent.wait(), 5)

    await asyncio.wait_for(scanning.service.stop(), 5)

    assert [r.count for r in caplog.records if r.getMessage() == "credential_refresh.stop_timeout"] == [1]
    scanning.provider.answer.set()  # so the refresh ends inside the test


async def test_stop_does_not_start_an_exchange_that_was_waiting_for_the_lock(scanning) -> None:
    assert await scanning.config.create_config_if_absent(scanning.lock_key, {"owner": "another process"}, ttl_seconds=60)
    await scanning.service.start(wait_for_initial_refresh=False)
    await asyncio.sleep(0.05)

    await asyncio.wait_for(scanning.service.stop(), 5)

    assert not scanning.provider.spent.is_set()


async def test_a_second_cancel_does_not_cut_the_save_short() -> None:
    answer, saved = asyncio.Event(), []

    async def exchange_and_save() -> None:
        await answer.wait()
        saved.append(True)

    caller = asyncio.create_task(refresh_store.finish_before_cancel(exchange_and_save()))
    for _ in range(3):
        await asyncio.sleep(0)
        caller.cancel()
    await asyncio.sleep(0.01)
    assert not caller.done()
    answer.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert saved == [True]
