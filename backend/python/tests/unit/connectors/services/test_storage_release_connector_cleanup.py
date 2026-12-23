"""What the storage release and the connector finisher clean besides blobs: metadata schemas, and the edition's hook."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.storage_release import (
    list_pending_storage_releases,
    record_pending_storage_release,
    release_connector_storage,
)

from .test_storage_release_finisher import (
    DELETING_CONNECTOR,
    KB,
    ORG,
    Config,
    finisher_with,
)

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


class TestConnectorFinisherHook:
    @pytest.mark.asyncio
    async def test_finisher_calls_on_deleted_after_events(self, monkeypatch: pytest.MonkeyPatch) -> None:
        order: list[str] = []
        _, graph, kafka = finisher_with(monkeypatch, {"success": True, "connector_name": "DRIVE", "virtual_record_ids": []})
        kafka.publish_event = AsyncMock(side_effect=lambda *_a: order.append("event") or True)
        monkeypatch.setattr(storage_release, "free_lane_of_deleted_connector", AsyncMock(side_effect=lambda *_a: order.append("lane")))
        hook = AsyncMock(side_effect=lambda *_a: order.append("hook"))
        finish = storage_release._connector_finisher(MagicMock(), graph, kafka, hook)

        assert await finish(ORG, KB) == {"success": True}

        hook.assert_awaited_once_with(ORG, KB)
        assert order[-1] == "hook" and "event" in order and order.index("lane") < order.index("hook")

    @pytest.mark.asyncio
    async def test_on_deleted_failure_still_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, graph, kafka = finisher_with(monkeypatch, {"success": True, "virtual_record_ids": []})
        logger = MagicMock()
        finish = storage_release._connector_finisher(logger, graph, kafka, AsyncMock(side_effect=RuntimeError("broker down")))

        assert await finish(ORG, KB) == {"success": True}
        assert "connector_deleted_hook failed" in logger.warning.call_args.args[0]

    @pytest.mark.asyncio
    async def test_hook_runs_for_an_app_already_gone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, graph, kafka = finisher_with(monkeypatch, {"success": False, "error": "not found"}, gone=True)
        hook = AsyncMock()
        finish = storage_release._connector_finisher(MagicMock(), graph, kafka, hook)

        assert await finish(ORG, KB) == {"success": True}
        hook.assert_awaited_once_with(ORG, KB)

    @pytest.mark.asyncio
    async def test_no_hook_when_the_graph_delete_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, graph, kafka = finisher_with(monkeypatch, {"success": False, "partial": True, "error": "x"})
        graph.get_document = AsyncMock(return_value=DELETING_CONNECTOR)
        hook = AsyncMock()
        finish = storage_release._connector_finisher(MagicMock(), graph, kafka, hook)

        assert await finish(ORG, KB) == {"success": False}
        hook.assert_not_awaited()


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


class TestConnectorFinisherForgetsTheReplaySets:
    @pytest.mark.asyncio
    async def test_the_records_are_listed_before_the_graph_delete_and_their_stored_results_purged_after(self, monkeypatch: pytest.MonkeyPatch) -> None:
        order: list[str] = []
        _, graph, kafka = finisher_with(monkeypatch, {"success": True, "virtual_record_ids": []})
        delete = graph.delete_connector_instance
        graph.delete_connector_instance = AsyncMock(side_effect=lambda **k: order.append("graph") or delete.return_value)
        config = MagicMock()

        async def listed(g: object, c: object, *_a: object, **_k: object) -> list[str]:
            assert (g, c) == (graph, config)
            order.append("listed")
            return ["r1"]

        monkeypatch.setattr(storage_release, "connector_record_ids", listed)
        purge = AsyncMock()
        monkeypatch.setattr(storage_release, "purge_paid_results", purge)

        assert await storage_release._connector_finisher(MagicMock(), graph, kafka, None, config)(ORG, KB) == {"success": True}

        assert order == ["listed", "graph"]
        purge.assert_awaited_once_with(config, ANY, ORG, ["r1"])


    @pytest.mark.asyncio
    async def test_a_finish_that_stops_part_way_purges_the_results_of_what_it_did_delete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _, graph, kafka = finisher_with(monkeypatch, {"success": False, "partial": True, "error": "x"})
        graph.get_document = AsyncMock(return_value=DELETING_CONNECTOR)
        config = MagicMock()
        monkeypatch.setattr(storage_release, "connector_record_ids", AsyncMock(return_value=["r1", "r2"]))
        of_gone = AsyncMock()
        monkeypatch.setattr(storage_release, "purge_paid_results_of_gone", of_gone)

        assert await storage_release._connector_finisher(MagicMock(), graph, kafka, None, config)(ORG, KB) == {"success": False}

        of_gone.assert_awaited_once_with(graph, config, ANY, ORG, ["r1", "r2"])

class TestConnectorFinisherRedactsTheConversations:
    @pytest.mark.parametrize("result", [{"success": True, "virtual_record_ids": []}, {"success": False, "partial": True, "error": "x"}])
    @pytest.mark.asyncio
    async def test_the_listed_records_are_recorded_before_the_graph_delete_and_settled_after(self, monkeypatch: pytest.MonkeyPatch, result: dict) -> None:
        order: list[str] = []
        _, graph, kafka = finisher_with(monkeypatch, result)
        graph.get_document = AsyncMock(return_value=DELETING_CONNECTOR)
        delete = graph.delete_connector_instance
        graph.delete_connector_instance = AsyncMock(side_effect=lambda **k: order.append("graph") or delete.return_value)
        monkeypatch.setattr(storage_release, "connector_record_ids", AsyncMock(return_value=["r1", "r2"]))
        monkeypatch.setattr(storage_release, "purge_paid_results", AsyncMock())
        monkeypatch.setattr(storage_release, "purge_paid_results_of_gone", AsyncMock())
        record = AsyncMock(side_effect=lambda *_a, **k: order.append("record") or ["k1"])
        settle = AsyncMock(side_effect=lambda *_a, **_k: order.append("settle"))
        monkeypatch.setattr(storage_release, "record_redaction_intent", record)
        monkeypatch.setattr(storage_release, "settle_after_delete", settle)

        await storage_release._connector_finisher(MagicMock(), graph, kafka, None, MagicMock())(ORG, KB)

        assert order == ["record", "graph", "settle"]
        assert record.await_args.kwargs["record_ids"] == ["r1", "r2"]
