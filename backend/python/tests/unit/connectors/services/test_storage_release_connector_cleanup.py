"""What the storage release cleans besides blobs: metadata schemas and the permission epoch."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.storage_release import (
    list_pending_storage_releases,
    record_pending_storage_release,
    release_connector_storage,
)

from .test_storage_release_finisher import KB, ORG, Config

NOW = 10 * 24 * 60 * 60 * 1000
SCHEMAS = f"/services/connectors/{KB}/metadataSchemas"
OTHER_SCHEMAS = "/services/connectors/kb2/metadataSchemas"


def _helper(completed: bool = True) -> SimpleNamespace:
    return SimpleNamespace(release_connector_storage=AsyncMock(return_value=SimpleNamespace(completed=completed)))


async def _config_with_schemas() -> Config:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=NOW)
    for key in (f"{SCHEMAS}/1", f"{SCHEMAS}/latest", f"{SCHEMAS}/byHash/abc", f"{OTHER_SCHEMAS}/1"):
        config.kv[key] = {"orgId": ORG, "version": 1}
    return config


class TestReleaseDeletesMetadataSchemas:
    @pytest.mark.asyncio
    async def test_release_deletes_metadata_schemas_for_kb(self) -> None:
        config = await _config_with_schemas()

        done = await release_connector_storage(MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, now_ms=lambda: NOW)

        assert done is True
        assert not [k for k in config.kv if k.startswith(SCHEMAS)]
        assert f"{OTHER_SCHEMAS}/1" in config.kv
        assert await list_pending_storage_releases(config) == []

    @pytest.mark.asyncio
    async def test_release_deletes_metadata_schemas_for_connector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        config = await _config_with_schemas()
        credentials = AsyncMock(return_value=True)
        monkeypatch.setattr(storage_release, "delete_connector_credentials", credentials)

        done = await release_connector_storage(
            MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, org_config_service=Config(), now_ms=lambda: NOW,
        )

        assert done is True
        credentials.assert_awaited_once()
        assert not [k for k in config.kv if k.startswith(SCHEMAS)]

    @pytest.mark.asyncio
    async def test_schema_delete_failure_keeps_intent(self) -> None:
        config = await _config_with_schemas()
        list_keys = config.list_keys_in_directory

        async def schemas_unlistable(directory: str) -> list[str]:
            if directory.startswith(SCHEMAS):
                raise ConnectionError("kv down")
            return await list_keys(directory)

        config.list_keys_in_directory = schemas_unlistable

        done = await release_connector_storage(MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, now_ms=lambda: NOW)

        assert done is False
        (intent,) = await list_pending_storage_releases(config)
        assert intent["attempts"] == 1

    @pytest.mark.asyncio
    async def test_schema_key_that_stays_keeps_intent(self) -> None:
        config = await _config_with_schemas()
        delete = config.delete_config

        async def schemas_stay(key: str) -> bool:
            return False if key.startswith(SCHEMAS) else await delete(key)

        config.delete_config = schemas_stay

        done = await release_connector_storage(MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, now_ms=lambda: NOW)

        assert done is False
        assert len(await list_pending_storage_releases(config)) == 1


class TestReleaseRetiresThePermissionEpoch:
    @pytest.mark.asyncio
    async def test_a_store_that_cannot_retire_the_epoch_keeps_the_intent_and_the_next_release_retires_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The delete retires the epoch best-effort; a store failure there or here keeps the intent, so the reconciler retries until the counter has its TTL."""
        config = await _config_with_schemas()
        retire = AsyncMock(side_effect=[False, True])
        monkeypatch.setattr(storage_release, "retire_connector_epoch", retire)

        assert await release_connector_storage(MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, now_ms=lambda: NOW) is False
        assert len(await list_pending_storage_releases(config)) == 1
        assert await release_connector_storage(MagicMock(), _helper(), config, org_id=ORG, connector_id=KB, now_ms=lambda: NOW) is True
        assert await list_pending_storage_releases(config) == []
        assert [c.args for c in retire.await_args_list] == [(KB, ORG), (KB, ORG)]
