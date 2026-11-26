"""The connector's vendor grant is revoked before its credentials are deleted, and a failed revoke blocks nothing."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.connectors.services import storage_release
from app.connectors.services.storage_release import delete_connector_credentials

from .test_storage_release_finisher import Config

if TYPE_CHECKING:
    import pytest

KEY = "/services/connectors/c1/config"


def _config() -> Config:
    config = Config()
    config.kv[KEY] = {"auth": {"connectorType": "Drive"}, "credentials": {"refresh_token": "rt"}}
    return config


async def test_delete_connector_credentials_revokes_before_config_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    seen: list[bool] = []
    revoke = AsyncMock(side_effect=lambda cs, cid, logger: seen.append(KEY in config.kv))
    monkeypatch.setattr(storage_release, "revoke_connector_grant", revoke)

    assert await delete_connector_credentials(MagicMock(), config, "c1") is True

    revoke.assert_awaited_once()
    assert seen == [True]
    assert KEY not in config.kv


async def test_revoke_failure_does_not_block_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.setattr(storage_release, "list_connections", AsyncMock(side_effect=RuntimeError("kv down")))
    # The stored auth has no client, so building the vendor sign-in fails: the revoke fails, the delete goes on.

    assert await delete_connector_credentials(MagicMock(), config, "c1") is True
    assert KEY not in config.kv
