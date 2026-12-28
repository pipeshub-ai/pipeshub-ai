"""Connector delete: what else it stops, and what it leaves for the reconciler."""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.connectors.services import event_service
from app.connectors.services.event_service import EventService
from app.connectors.services.storage_release import _connector_finisher
from app.connectors.sources.localKB.handlers.delete_lease import (
    FINISHER_OWNER,
    lease_key,
)
from app.modules.indexing import replay_set

MODULE = "app.connectors.services.event_service"


def _service(result: dict) -> EventService:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"id": "c1", "status": "DELETING", "type": "WEB"})
    graph.update_node = AsyncMock()
    graph.batch_upsert_nodes = AsyncMock()
    graph.delete_connector_instance = AsyncMock(return_value=result)
    container = MagicMock()
    container.messaging_producer = AsyncMock()
    container.config_service = MagicMock(return_value=AsyncMock())
    svc = EventService(MagicMock(spec=logging.Logger), container, graph)
    svc._release_storage = AsyncMock()
    return svc


async def _delete(svc: EventService, refresh_service: object, redis: object = None) -> bool:
    redis = redis or fakeredis.aioredis.FakeRedis(decode_responses=True)
    startup = MagicMock()
    startup.get_token_refresh_service = MagicMock(return_value=refresh_service)
    with patch(f"{MODULE}.get_coordinator", return_value=MagicMock(cancel_and_wait=AsyncMock())), \
            patch(f"{MODULE}.reindex_task_manager") as rtm, \
            patch(f"{MODULE}.build_connector_cleanup_events", return_value=[]), \
            patch(f"{MODULE}.free_lane_of_deleted_connector", AsyncMock()), \
            patch("app.connectors.core.base.token_service.startup_service.startup_service", startup), \
            patch("app.connectors.services.paid_results_cleanup.redis_from_config_service", AsyncMock(return_value=redis)):
        rtm.cancel_by_prefix = AsyncMock()
        return await svc._handle_delete("web", {"orgId": "o1", "connectorId": "c1"})


class TestDeleteOfAnAppThatNamesNoOrg:
    @pytest.mark.parametrize(("links", "deleted"), [(["o1", "o2"], False), (["o2"], False), (["o1"], True), ([], True)])
    @pytest.mark.asyncio
    async def test_it_goes_only_when_no_other_org_links_it(self, links: list[str], deleted: bool) -> None:
        svc = _service({"success": True})
        svc.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "type": "WEB", "status": "DELETING"})
        svc.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])

        assert await _delete(svc, None) is deleted

        assert svc.graph_provider.delete_connector_instance.await_count == int(deleted)
        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_it_stays_when_its_links_cannot_be_read(self) -> None:
        svc = _service({"success": True})
        svc.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "type": "WEB", "status": "DELETING"})
        svc.graph_provider.get_edges_to_node = AsyncMock(side_effect=RuntimeError("down"))

        assert await _delete(svc, None) is False

        svc.graph_provider.delete_connector_instance.assert_not_awaited()


class TestDeleteStopsTheTokenRefresh:
    @pytest.mark.asyncio
    async def test_delete_cancels_refresh_task(self) -> None:
        svc = _service({"success": True})
        refresh_service = MagicMock()

        assert await _delete(svc, refresh_service) is True

        refresh_service.cancel_connector_refresh.assert_called_once_with("c1")

    @pytest.mark.asyncio
    async def test_delete_runs_without_a_refresh_service(self) -> None:
        svc = _service({"success": True})
        assert await _delete(svc, None) is True

    @pytest.mark.asyncio
    async def test_a_failing_cancel_does_not_stop_the_delete(self) -> None:
        svc = _service({"success": True})
        refresh_service = MagicMock()
        refresh_service.cancel_connector_refresh = MagicMock(side_effect=RuntimeError("boom"))

        assert await _delete(svc, refresh_service) is True
        svc.graph_provider.delete_connector_instance.assert_awaited_once()


class TestConnectorDeletedHook:
    @pytest.mark.asyncio
    async def test_hook_called_after_success(self) -> None:
        svc = _service({"success": True})
        hook = AsyncMock()

        with patch("app.edition_services.connector_deleted_hook", return_value=hook) as factory:
            assert await _delete(svc, MagicMock()) is True

        factory.assert_called_once_with(svc.app_container)
        hook.assert_awaited_once_with("o1", "c1")

    @pytest.mark.asyncio
    async def test_hook_failure_does_not_fail_the_delete(self) -> None:
        svc = _service({"success": True})

        with patch("app.edition_services.connector_deleted_hook", return_value=AsyncMock(side_effect=RuntimeError("down"))):
            assert await _delete(svc, MagicMock()) is True

    @pytest.mark.asyncio
    async def test_no_hook_on_a_partial_delete(self) -> None:
        svc = _service({"success": False, "partial": True, "error": "x"})
        hook = AsyncMock()

        with patch("app.edition_services.connector_deleted_hook", return_value=hook):
            assert await _delete(svc, MagicMock()) is False

        hook.assert_not_awaited()


class Leases:
    """The two lease calls of a settings store, on one dict."""

    def __init__(self, config: AsyncMock) -> None:
        self.kv: dict[str, dict] = {}
        config.create_config_if_absent, config.set_config = self.create, self.put
        config.get_config, config.delete_config = self.read, self.drop

    async def create(self, key: str, value: dict, **_k: object) -> bool:
        return self.kv.setdefault(key, value) is value

    async def put(self, key: str, value: dict, **_k: object) -> bool:
        self.kv[key] = value
        return True

    async def read(self, key: str, default: object = None, **_k: object) -> object:
        return self.kv.get(key, default)

    async def drop(self, key: str) -> bool:
        return self.kv.pop(key, None) is not None


class TestAFailedDeleteAndTheFinisher:
    """A delete that fails before it removed anything puts the connector back. The storage-release loop's finisher must not
    delete the connector in that moment: its records and grants would be gone from a connector shown as active."""

    @staticmethod
    def _finisher(svc: EventService) -> object:
        return _connector_finisher(MagicMock(), svc.graph_provider, AsyncMock(), None, svc.app_container.config_service.return_value)

    @pytest.mark.asyncio
    async def test_the_finisher_deletes_nothing_while_the_connector_is_put_back(self) -> None:
        svc = _service({"success": False, "error": "refused"})
        Leases(svc.app_container.config_service.return_value)
        finish, answers = self._finisher(svc), []

        async def put_back(*_a: object, **_k: object) -> None:
            answers.append(await finish("o1", "c1"))  # the loop's turn comes here: the graph still says DELETING

        svc.graph_provider.batch_upsert_nodes = put_back
        assert await _delete(svc, MagicMock()) is True
        assert answers == [{"success": False}]
        svc.graph_provider.delete_connector_instance.assert_awaited_once()  # the event's own, no second one

    @pytest.mark.asyncio
    async def test_the_event_neither_deletes_nor_puts_back_under_the_finisher(self) -> None:
        svc = _service({"success": False, "error": "refused"})
        leases = Leases(svc.app_container.config_service.return_value)
        leases.kv[lease_key("c1")] = {"owner": f"{FINISHER_OWNER}1"}

        assert await _delete(svc, MagicMock()) is False
        svc.graph_provider.delete_connector_instance.assert_not_awaited()
        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()
        assert lease_key("c1") in leases.kv

    @pytest.mark.asyncio
    async def test_a_delete_that_cannot_read_the_holder_still_gets_finished(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The holder may be a delete event that died before it recorded an intent, and this event's redeliveries end too."""
        svc = _service({"success": True})
        config = svc.app_container.config_service.return_value
        Leases(config).kv[lease_key("c1")] = {"owner": "connector-delete:dead"}
        config.get_config = AsyncMock(side_effect=ConnectionError("kv down"))
        recorded = AsyncMock()
        monkeypatch.setattr(f"{MODULE}.read_pending_storage_release", AsyncMock(side_effect=[ConnectionError("kv down"), None]))
        others = {n: AsyncMock() for n in ("record_pending_entity_cleanup", "record_pending_late_write_sweep")}
        for name, stub in (others | {"record_pending_storage_release": recorded}).items():
            monkeypatch.setattr(f"{MODULE}.{name}", stub)
        monkeypatch.setattr(f"{MODULE}._OWED_DELETE_RETRY_SECONDS", (0.0, 0.0))

        assert await _delete(svc, None) is False
        svc.graph_provider.delete_connector_instance.assert_not_awaited()
        await asyncio.gather(*event_service._storage_release_tasks)
        recorded.assert_awaited_once()
        for stub in others.values():
            stub.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_delete_without_a_lease_does_not_put_back_what_the_finisher_is_deleting(self) -> None:
        """The store did not take the lease, so the finisher could start beside this delete."""
        svc = _service({"success": False, "partial": False, "error": "read failed"})
        config = svc.app_container.config_service.return_value
        leases = Leases(config)
        config.create_config_if_absent = AsyncMock(side_effect=RuntimeError("kv down"))
        leases.kv[lease_key("c1")] = {"owner": f"{FINISHER_OWNER}1"}
        with patch(f"{MODULE}.record_pending_entity_cleanup", AsyncMock()), \
                patch(f"{MODULE}.record_pending_storage_release", AsyncMock()), \
                patch(f"{MODULE}.record_pending_late_write_sweep", AsyncMock()):
            assert await _delete(svc, None) is False
        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_lease_goes_once_the_connector_is_back(self) -> None:
        svc = _service({"success": False, "error": "refused"})
        leases = Leases(svc.app_container.config_service.return_value)
        assert await _delete(svc, MagicMock()) is True
        svc.graph_provider.batch_upsert_nodes.assert_awaited_once()
        assert lease_key("c1") not in leases.kv


class TestDeletedConnectorLeavesNoCacheEntries:
    @pytest.mark.asyncio
    async def test_cache_entries_and_epoch_are_dropped_after_success(self) -> None:
        notify = AsyncMock()
        with patch(f"{MODULE}.notify_connector_deleted", notify):
            assert await _delete(_service({"success": True}), MagicMock()) is True
        notify.assert_awaited_once_with("c1", "o1")

    @pytest.mark.asyncio
    async def test_kept_on_a_partial_delete(self) -> None:
        notify = AsyncMock()
        with patch(f"{MODULE}.notify_connector_deleted", notify):
            assert await _delete(_service({"success": False, "partial": True, "error": "x"}), MagicMock()) is False
        notify.assert_not_awaited()


class TestDeleteLease:
    """While the delete runs, the storage-release loop must see it and neither start a second copy nor finish one that is
    about to be put back."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [{"success": True}, {"success": False, "partial": True, "error": "x"}])
    async def test_the_lease_is_held_from_the_intent_until_the_graph_delete_ends(self, result: dict) -> None:
        svc = _service(result)
        held: list[bool] = []
        leases: set[str] = set()
        config = svc.app_container.config_service.return_value

        async def take(key: str, *_a: object, **_k: object) -> bool:
            leases.add(key)
            return True

        async def drop(key: str) -> bool:
            leases.discard(key)
            return True

        async def delete(**_k: object) -> dict:
            held.append(lease_key("c1") in leases)
            return result

        async def record(*_a: object, **_k: object) -> None:
            held.append(lease_key("c1") in leases)

        config.create_config_if_absent, config.delete_config = take, drop
        svc.graph_provider.delete_connector_instance = delete

        with patch(f"{MODULE}.record_pending_storage_release", record):
            assert await _delete(svc, MagicMock()) is result["success"]
        assert held == [True, True] and lease_key("c1") not in leases


class TestPartialDelete:
    @pytest.mark.asyncio
    async def test_partial_result_stays_deleting(self) -> None:
        svc = _service({"success": False, "partial": True, "error": "server gone"})

        assert await _delete(svc, MagicMock()) is False

        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_failure_before_deleting_started_reverts(self) -> None:
        svc = _service({"success": False, "partial": False, "error": "read failed"})

        assert await _delete(svc, MagicMock()) is True

        (nodes, _), _ = svc.graph_provider.batch_upsert_nodes.await_args
        assert nodes[0]["status"] is None


class TestConversationTextGoesWithTheConnector:
    @pytest.mark.parametrize(
        "result", [{"success": True}, {"success": False, "partial": True, "error": "server gone"}],
    )
    @pytest.mark.asyncio
    async def test_the_listed_records_are_recorded_before_the_graph_delete_and_settled_after_whatever_the_outcome(
        self, result: dict,
    ) -> None:
        from types import SimpleNamespace

        svc = _service(result)
        order: list[str] = []
        svc.graph_provider.get_records_by_status = AsyncMock(return_value=[SimpleNamespace(id="r1"), SimpleNamespace(id="r2")])
        svc.graph_provider.get_existing_keys = AsyncMock(return_value=set())
        delete = svc.graph_provider.delete_connector_instance
        svc.graph_provider.delete_connector_instance = AsyncMock(side_effect=lambda **k: order.append("graph") or delete.return_value)
        record = AsyncMock(side_effect=lambda *_a, **k: order.append("record") or ["k1"])
        settle = AsyncMock(side_effect=lambda *_a, **_k: order.append("settle"))

        with patch(f"{MODULE}.record_redaction_intent", record), patch(f"{MODULE}.settle_after_delete", settle):
            await _delete(svc, None)

        assert order == ["record", "graph", "settle"]
        assert record.await_args.kwargs == {"org_id": "o1", "connector_id": "c1", "record_ids": ["r1", "r2"]}
        assert settle.await_args.args[3] == ["k1"]

    @pytest.mark.asyncio
    async def test_a_delete_whose_records_cannot_be_listed_or_recorded_does_not_start(self) -> None:
        from types import SimpleNamespace

        from app.connectors.services.conversation_redaction_intents import (
            RedactionIntentError,
        )

        svc = _service({"success": True})
        svc.graph_provider.get_records_by_status = AsyncMock(side_effect=ConnectionError("graph down"))
        assert await _delete(svc, None) is True  # put back
        svc.graph_provider.delete_connector_instance.assert_not_awaited()

        svc = _service({"success": True})
        svc.graph_provider.get_records_by_status = AsyncMock(return_value=[SimpleNamespace(id="r1")])
        with patch(f"{MODULE}.record_redaction_intent", AsyncMock(side_effect=RedactionIntentError("kv down"))):
            assert await _delete(svc, None) is True
        svc.graph_provider.delete_connector_instance.assert_not_awaited()


class TestReplaySetGoesWithTheConnector:
    @pytest.mark.asyncio
    async def test_the_records_replay_sets_are_gone_before_the_graph_delete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        monkeypatch.setenv("PAID_CACHE_WRITE", "off")
        redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        for record_id in ("r1", "r2", "other"):
            await replay_set.record_delivery(redis, record_id, event_id="e1", delivery_id=None, flags="", completed_at_ms=1)
        svc = _service({"success": True})
        svc.graph_provider.get_records_by_status = AsyncMock(return_value=[SimpleNamespace(id="r1"), SimpleNamespace(id="r2")])
        left_at_graph_delete: list[str] = []

        async def delete(**_k: object) -> dict:
            left_at_graph_delete.extend(sorted(await redis.keys("messaging:indexed:*")))
            return {"success": True}

        svc.graph_provider.delete_connector_instance = delete
        assert await _delete(svc, None, redis) is True

        assert left_at_graph_delete == [replay_set.hash_key("other"), replay_set.order_key("other")]

        # A redelivery of the delete lists the same records again: nothing left to remove, nothing fails.
        assert await _delete(svc, None, redis) is True
        assert await redis.exists(replay_set.hash_key("other")) == 1


class TestDeleteNotices:
    @staticmethod
    async def _delete_as(svc: EventService, user: str) -> bool:
        startup = MagicMock(get_token_refresh_service=MagicMock(return_value=None))
        with patch(f"{MODULE}.get_coordinator", return_value=MagicMock(cancel_and_wait=AsyncMock())), \
                patch(f"{MODULE}.reindex_task_manager") as rtm, \
                patch(f"{MODULE}.build_connector_cleanup_events", return_value=[]), \
                patch(f"{MODULE}.free_lane_of_deleted_connector", AsyncMock()), \
                patch("app.connectors.core.base.token_service.startup_service.startup_service", startup), \
                patch("app.connectors.services.paid_results_cleanup.redis_from_config_service",
                      AsyncMock(return_value=fakeredis.aioredis.FakeRedis(decode_responses=True))):
            rtm.cancel_by_prefix = AsyncMock()
            return await svc._handle_delete("web", {"orgId": "o1", "connectorId": "c1", "initiatedBy": user})

    @pytest.mark.asyncio
    async def test_the_intent_carries_what_the_notices_need(self) -> None:
        svc = _service({"success": True})
        svc.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "name": "Docs", "type": "WEB", "scope": "team"})
        record = AsyncMock()
        with patch(f"{MODULE}.record_pending_storage_release", record):
            assert await self._delete_as(svc, "u1") is True

        assert {
            "initiatedBy": "u1", "connectorName": "Docs", "connectorType": "WEB", "scope": "team",
        }.items() <= record.await_args.kwargs.items()

    @pytest.mark.asyncio
    async def test_a_reverted_delete_tells_whoever_asked(self) -> None:
        svc = _service({"success": False, "partial": False, "error": "read failed"})
        svc.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "orgId": "o1", "name": "Docs", "type": "WEB", "scope": "team"})
        sent: list[dict] = []

        async def publish(message: dict) -> bool:
            signed = message.get("payload")
            sent.append(signed["notification"] if isinstance(signed, dict) and "notification" in signed else message)
            return True

        svc.app_container.kafka_service = MagicMock(return_value=MagicMock(publish_notification=publish))

        assert await self._delete_as(svc, "u1") is True

        [notice] = sent
        assert (notice["orgId"], notice["severity"], notice["recipientUserIds"]) == ("o1", "error", ["u1"])


class TestSourceRemoval:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["delete", "owed"])
    async def test_the_removal_is_recorded_before_the_storage_release(self, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
        """The finisher of the storage release removes the graph rows."""
        recorded: list[str] = []

        def note(name: str) -> AsyncMock:
            async def record(*_args: object, **_kwargs: object) -> None:
                recorded.append(name)

            return AsyncMock(side_effect=record)

        for name in ("record_source_removal", *INTENTS):
            monkeypatch.setattr(f"{MODULE}.{name}", note(name))
        monkeypatch.setattr(f"{MODULE}.read_pending_storage_release", AsyncMock(return_value=None))
        monkeypatch.setattr(f"{MODULE}._OWED_DELETE_RETRY_SECONDS", (0.0,))
        svc = _service({"success": True})
        source = {"id": "c1", "orgId": "o1", "status": "DELETING", "type": "Custom Source"}
        svc.graph_provider.get_document = AsyncMock(return_value=source)

        if path == "delete":
            assert await _delete(svc, None) is True
        else:
            await svc._record_owed_delete("customsource", "o1", "c1", None)

        assert recorded.index("record_source_removal") < recorded.index("record_pending_storage_release"), recorded

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("stored", "named", "skipped"), [
        ("Google Drive", "customsource", False), ("Custom Source", "googledrive", True), (None, "customsource", True),
    ], ids=["the-stored-type-decides", "pushed-whatever-the-event-says", "nothing-read"])
    async def test_a_sync_is_skipped_by_the_stored_type(self, stored: str | None, named: str, skipped: bool) -> None:
        svc = _service({"success": True})
        doc = None if stored is None else {"id": "c1", "orgId": "o1", "type": stored, "isActive": False}
        svc._connector_for_org = AsyncMock(return_value=(doc, True))
        svc._drop_queued_intent = AsyncMock()

        await svc._start_sync_with_lease(named, {"orgId": "o1", "connectorId": "c1"}, MagicMock(), MagicMock())

        said = " ".join(str(c.args[0]) for c in [*svc.logger.info.call_args_list, *svc.logger.warning.call_args_list])
        assert ("content is pushed into it" in said) is skipped, said
        assert ("connector is disabled" in said) is not skipped, said

    @pytest.mark.asyncio
    async def test_the_removal_of_a_source_is_recorded_before_its_graph_is_deleted(self) -> None:
        svc = _service({"success": True})
        source = {"id": "c1", "orgId": "o1", "status": "DELETING", "type": "Custom Source"}
        svc.graph_provider.get_document = AsyncMock(return_value=source)
        graph_deleted_when_recorded: list[bool] = []

        async def record(_config: object, **_kwargs: object) -> None:
            graph_deleted_when_recorded.append(svc.graph_provider.delete_connector_instance.await_count > 0)

        with patch(f"{MODULE}.record_source_removal", AsyncMock(side_effect=record)) as recorded:
            assert await _delete(svc, None) is True

        assert graph_deleted_when_recorded == [False]
        assert recorded.await_args.kwargs == {"org_id": "o1", "connector_id": "c1", "connector": source}


INTENTS = ("record_pending_entity_cleanup", "record_pending_storage_release", "record_pending_late_write_sweep")


class TestADeleteThatMayHaveRemovedSomething:
    """A connector that lost part of its data is never shown as active again, and never left DELETING with nobody to finish it."""

    @staticmethod
    def _intents(monkeypatch: pytest.MonkeyPatch, *, earlier: list, fail: str | None = None) -> dict[str, AsyncMock]:
        """``earlier``: what each read of the storage-release intent answers. ``fail``: the intent the store refuses."""
        monkeypatch.setattr(f"{MODULE}.read_pending_storage_release", AsyncMock(side_effect=earlier))
        stubs = {name: AsyncMock(side_effect=RuntimeError("kv down") if name == fail else None) for name in INTENTS}
        for name, stub in stubs.items():
            monkeypatch.setattr(f"{MODULE}.{name}", stub)
        return stubs

    @pytest.mark.asyncio
    async def test_an_earlier_attempt_nobody_can_ask_about_is_not_put_back_and_its_delete_is_owed(self, monkeypatch) -> None:
        stubs = self._intents(
            monkeypatch, earlier=[ConnectionError("kv down"), ConnectionError("kv down"), None], fail="record_pending_entity_cleanup",
        )
        stubs["record_pending_entity_cleanup"].side_effect = [RuntimeError("kv down"), None]  # it answers again later
        monkeypatch.setattr(f"{MODULE}._OWED_DELETE_RETRY_SECONDS", (0.0,))
        svc = _service({"success": True})

        assert await _delete(svc, None) is False
        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()
        svc.graph_provider.delete_connector_instance.assert_not_awaited()

        await asyncio.gather(*event_service._storage_release_tasks)
        stubs["record_pending_storage_release"].assert_awaited_once()
        assert stubs["record_pending_storage_release"].await_args.kwargs["connector_id"] == "c1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("app", "links", "recorded"), [
        ({"orgId": "o1"}, [], 1), ({}, ["o1"], 1), ({}, [], 1), ({"orgId": "o2"}, [], 0), ({}, ["o2"], 0), ({}, ["o1", "o2"], 0),
    ], ids=["named", "linked", "nobodys", "someone_elses", "someone_else_links_it", "both_link_it"])
    async def test_an_owed_delete_is_recorded_and_a_connector_held_by_someone_else_is_left_alone(
        self, monkeypatch: pytest.MonkeyPatch, app: dict, links: list[str], recorded: int,
    ) -> None:
        stubs = self._intents(monkeypatch, earlier=[None])
        monkeypatch.setattr(f"{MODULE}._OWED_DELETE_RETRY_SECONDS", (0.0,))
        svc = _service({"success": True})
        svc.graph_provider.get_document = AsyncMock(return_value={"id": "c1", "type": "WEB", "status": "DELETING", **app})
        svc.graph_provider.get_edges_to_node = AsyncMock(return_value=[{"from_id": org} for org in links])

        await svc._record_owed_delete("web", "o1", "c1", None)

        assert {name: stub.await_count for name, stub in stubs.items()} == dict.fromkeys(INTENTS, recorded)

    @pytest.mark.asyncio
    async def test_a_store_that_answers_again_and_knows_no_earlier_attempt_lets_it_be_put_back(self, monkeypatch) -> None:
        self._intents(monkeypatch, earlier=[ConnectionError("kv down"), None, None], fail="record_pending_entity_cleanup")
        svc = _service({"success": True})

        assert await _delete(svc, None) is True
        (nodes, _), _ = svc.graph_provider.batch_upsert_nodes.await_args
        assert nodes[0]["status"] is None

    @staticmethod
    async def _delete_local_repo(svc: EventService, remove_mirror: AsyncMock) -> bool:
        with patch(f"{MODULE}.get_coordinator", return_value=None), patch(f"{MODULE}.remove_mirror", remove_mirror), \
                patch(f"{MODULE}.reindex_task_manager", MagicMock(cancel_by_prefix=AsyncMock())):
            return await svc._handle_delete(
                "localrepository", {"orgId": "o1", "connectorId": "c1", "connectorType": "Local Repository"},
            )

    @pytest.mark.asyncio
    async def test_the_pushed_files_stay_until_the_intents_are_recorded(self, monkeypatch) -> None:
        self._intents(monkeypatch, earlier=[None, None], fail="record_pending_entity_cleanup")
        svc, removed = _service({"success": True}), AsyncMock(return_value=True)

        assert await self._delete_local_repo(svc, removed) is True
        removed.assert_not_awaited()
        svc.graph_provider.batch_upsert_nodes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_connector_whose_pushed_files_went_is_not_put_back(self, monkeypatch) -> None:
        self._intents(monkeypatch, earlier=[None])
        monkeypatch.setattr(f"{MODULE}.connector_record_ids", AsyncMock(side_effect=ConnectionError("graph down")))
        svc, removed = _service({"success": True}), AsyncMock(return_value=True)

        assert await self._delete_local_repo(svc, removed) is False
        removed.assert_awaited_once()
        svc.graph_provider.batch_upsert_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_put_back_the_store_refuses_keeps_the_intent(self, monkeypatch) -> None:
        self._intents(monkeypatch, earlier=[None, {"connectorId": "c1"}])
        clear = AsyncMock(return_value=True)
        monkeypatch.setattr(f"{MODULE}.clear_pending_storage_release", clear)
        svc = _service({"success": False, "partial": False, "error": "refused"})
        svc.graph_provider.batch_upsert_nodes = AsyncMock(return_value=False)

        assert await _delete(svc, None) is False
        clear.assert_not_awaited()
