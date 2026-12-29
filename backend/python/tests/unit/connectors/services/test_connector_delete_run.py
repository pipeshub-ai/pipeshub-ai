"""One run of a connector's delete: what it stops, records, deletes, sends and says, on the in-memory stores of
``connector_delete_world``. Where it may stop, and that it always ends: ``test_connector_delete_stops``."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.connectors.core.base.data_processor.storage_cleanup import StorageReleaseResult
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync.task_manager import connector_delete_task_manager
from app.connectors.services import (
    event_service,
    paid_results_cleanup,
    storage_release,
)
from app.connectors.services.storage_release import record_pending_storage_release
from app.connectors.sources.local_repo import store
from app.connectors.sources.local_repo.cleanup import remove_mirror
from app.connectors.sources.localKB.handlers.delete_lease import lease_key
from app.core.org_context import current_or_system, for_org
from app.edition_services import EventService
from app.modules.indexing import replay_set
from app.utils.error_class import classify_error
from app.utils.store_deadline import store_timeout
from tests.support.connector_delete_world import (
    CONNECTOR,
    CREDENTIALS,
    MINUTE_MS,
    ORG,
    USER,
    World,
    install,
    runs_end,
)
from tests.support.eventually import until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

ENTITY_NOTE, STORAGE_NOTE, LATE_NOTE = (
    f"/services/{what}/pending/{ORG}/{CONNECTOR}/" for what in ("entityCleanup", "storageRelease", "lateWriteSweep")
)
PAYLOAD = {"orgId": ORG, "connectorId": CONNECTOR}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install(World(), monkeypatch)


def _service(world: World, **kwargs: object) -> EventService:
    return EventService(MagicMock(), world.container, world.graph, **kwargs)


async def _handle(service: EventService, action: str = "delete", **payload: object) -> bool:
    with for_org(ORG, job="test"):
        return await service.process_event(f"drive.{action}", {**PAYLOAD, **payload})


def _notes(world: World, prefix: str) -> list[dict[str, Any]]:
    return [value for key, (value, _) in world.values.items() if key.startswith(prefix)]


class TestTheEventIsAcknowledgedAtOnce:
    @pytest.mark.parametrize("payload", [{"orgId": ORG}, {"connectorId": CONNECTOR}, {}])
    async def test_an_event_that_names_no_connector_or_org_is_refused(self, world: World, payload: dict[str, str]) -> None:
        assert await _service(world)._handle_delete("drive", payload) is False

    async def test_a_long_delete_holds_up_neither_the_queue_nor_another_connectors_delete(self, world: World) -> None:
        """Awaited inline it kept every later event of the queue waiting, and past the broker's limits it ran twice."""
        assert await world.ask()
        done, started = asyncio.Event(), []

        async def slow(connector_id: str, **_: object) -> dict[str, object]:
            started.append(connector_id)
            if connector_id == CONNECTOR:
                await done.wait()
            return {"success": False, "error": "x"}

        read = world.graph.get_document

        async def also_c2(key: str, collection: str, **kwargs: object) -> dict[str, object] | None:
            return {**(world.app or {}), "id": "c-2", "_key": "c-2"} if key == "c-2" else await read(key, collection, **kwargs)

        world.graph.delete_connector_instance, world.graph.get_document = slow, also_c2
        service = _service(world)
        assert await asyncio.wait_for(_handle(service), 5) is True
        assert await until(lambda: started == [CONNECTOR])
        assert await asyncio.wait_for(_handle(service), 5) is True  # handed out again, as brokers do with one left open
        assert await asyncio.wait_for(_handle(service, connectorId="c-2"), 5) is True
        assert await until(lambda: "c-2" in started)
        assert started.count(CONNECTOR) == 1
        done.set()
        await runs_end()

    @pytest.mark.parametrize("action", ["init", "start", "resync", "reindex"])
    async def test_an_event_sent_before_the_delete_does_not_start_work_beside_it(self, world: World, action: str) -> None:
        """The delete held the queue before, so such an event was handled when the connector was gone."""
        assert await world.ask()
        deleting = asyncio.Event()

        async def never_ends(**_: object) -> dict[str, object]:
            deleting.set()
            await asyncio.Event().wait()
            return {}

        world.graph.delete_connector_instance = never_ends
        service = _service(world)
        await _handle(service)
        await asyncio.wait_for(deleting.wait(), 5)
        with patch.object(service, "_ensure_connector", new_callable=AsyncMock) as built, \
                patch.object(service, "_build_init_connector", new_callable=AsyncMock) as built_by_init:
            assert await _handle(service, action, recordId="r1") is True
        built.assert_not_awaited()
        built_by_init.assert_not_awaited()
        await connector_delete_task_manager.cancel_all()

    async def test_an_event_that_comes_once_the_connector_is_back_is_handled(self, world: World) -> None:
        """The run still tells people and settles its record; the connector is in use again, so the event is a new one."""
        world.refusals = 3
        assert await world.ask()
        back, go_on = asyncio.Event(), asyncio.Event()

        async def queues(*_: object) -> None:
            back.set()
            await go_on.wait()

        with patch.object(EventService, "_queue_parked_records", side_effect=queues), \
                patch.object(EventService, "_handle_start_sync", new_callable=AsyncMock, return_value=True) as started:
            await _handle(_service(world))
            await asyncio.wait_for(back.wait(), 5)
            assert world.app["status"] is None
            assert await _handle(_service(world), "start") is True
            started.assert_awaited_once()
            go_on.set()
            await runs_end()
        assert world.untouched() and world.owed() == [] and not event_service._restored_here

    async def test_an_event_that_comes_while_the_run_gives_its_lease_back_is_handled(
        self, world: World, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The last thing a run does, with the connector back and its record settled."""
        world.refusals = 3
        assert await world.ask()
        back, go_on, hold = asyncio.Event(), asyncio.Event(), event_service.hold_delete_lease

        @contextlib.asynccontextmanager
        async def slow_to_give_back(*args: object, **kwargs: object) -> AsyncIterator[bool]:
            async with hold(*args, **kwargs) as ours:
                yield ours
                back.set()
                await go_on.wait()

        monkeypatch.setattr(event_service, "hold_delete_lease", slow_to_give_back)
        with patch.object(EventService, "_handle_start_sync", new_callable=AsyncMock, return_value=True) as started:
            await _handle(_service(world))
            await asyncio.wait_for(back.wait(), 5)
            assert world.untouched() and world.owed() == []
            assert await _handle(_service(world), "start") is True
            started.assert_awaited_once()
            go_on.set()
            await runs_end()
        assert not event_service._restored_here

    async def test_deletes_take_turns_by_org_first_so_one_org_never_takes_them_all(self) -> None:
        running: list[str] = []
        most: dict[str, int] = {}
        go_on = asyncio.Event()

        async def delete(org_id: str) -> None:
            async with event_service._delete_turn(org_id):
                running.append(org_id)
                most[org_id] = max(most.get(org_id, 0), running.count(org_id))
                most["all"] = max(most.get("all", 0), len(running))
                await go_on.wait()
                running.remove(org_id)

        with patch.object(event_service, "_delete_turns", asyncio.Semaphore(event_service._DELETES_AT_ONCE)):
            deletes = [asyncio.create_task(delete(org)) for org in ("erased",) * 6 + ("other",)]
            for _ in range(20):
                await asyncio.sleep(0)
            assert sorted(running) == ["erased", "erased", "other"]
            go_on.set()
            await asyncio.gather(*deletes)
        assert most == {"erased": event_service._DELETES_PER_ORG, "other": 1, "all": event_service._DELETES_AT_ONCE}


class TestOneRunAtATime:
    async def test_the_lease_is_held_from_the_first_row_to_the_last_file_and_then_given_back(self, world: World) -> None:
        await world.delete()
        lease = [i for i, step in enumerate(world.steps) if step.startswith("settings: deleteLease")]
        assert [world.steps[i] for i in lease] == ["settings: deleteLease", "settings: deleteLease removed"]
        assert lease[0] < world.steps.index("graph: records deleted") < world.steps.index("files released") < lease[1]
        assert world.gone()

    async def test_a_run_that_finds_the_lease_held_changes_nothing(self, world: World) -> None:
        """Another replica is at it, or a process that died a moment ago: the storage-release loop looks again."""
        world.refusals = 3
        assert await world.ask()
        await world.settings.set_config(lease_key(CONNECTOR), {"owner": "another replica"}, ttl_seconds=120)
        steps = len(world.steps)
        world.queue = [e for e in world.queue if e[0] == "sync-events"]
        await world.consume()
        await runs_end()
        assert world.steps[steps:] == [] and world.graph_deletes == 0 and world.app["status"] == "DELETING"
        assert world.values[lease_key(CONNECTOR)][0] == {"owner": "another replica"}

    async def test_a_run_whose_record_another_one_settled_neither_deletes_nor_puts_back(self, world: World) -> None:
        """The record, not the lease, decides between the two: the other run is putting the connector back."""
        assert await world.ask()
        listed = world.graph.get_records_by_status

        async def meanwhile(*args: object, **kwargs: object) -> list[object]:
            [key] = world.owed()
            world.values[key] = ({**world.values[key][0], "state": storage_release.PUT_BACK}, None)
            return await listed(*args, **kwargs)

        world.graph.get_records_by_status = meanwhile
        with patch.object(event_service, "_DELETE_TRY_WAITS_S", ()):
            await world.consume()
            await runs_end()
        assert world.graph_deletes == 0 and world.told == []
        await world.live()  # the next run ends what the other one began
        assert world.untouched() and world.told == ["Sales could not be removed"]

    async def test_a_run_whose_lease_ran_out_does_not_put_back_what_another_one_deletes(self, world: World) -> None:
        """The settings store did not answer it for two minutes, so the storage-release loop started a second run, which begins
        to delete while the first one's delete is refused."""
        world.refusals = 1
        assert await world.ask()
        refused = world.graph.delete_connector_instance

        async def meanwhile(*args: object, **kwargs: object) -> dict[str, object]:
            intent = await storage_release.read_pending_storage_release(world.settings, ORG, CONNECTOR)
            assert await storage_release.set_storage_release_state(
                world.settings, intent, storage_release.DELETE_BEGUN, expected=(storage_release.DELETE_BEGUN,), begunBy="the second run")
            return await refused(*args, **kwargs)

        world.graph.delete_connector_instance = meanwhile
        with patch.object(event_service, "_DELETE_TRY_WAITS_S", ()):
            await world.consume()
            await runs_end()
        assert world.graph_deletes == 1 and world.app["status"] == "DELETING" and world.told == []
        await world.live()
        assert world.gone()


class TestWhatIsStoppedFirst:
    async def test_the_token_refresh_and_reindexes_are_stopped(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        stopped: list[str] = []
        monkeypatch.setattr(EventService, "_cancel_token_refresh", lambda _self, connector_id: stopped.append(f"refresh {connector_id}"))
        reindexes = MagicMock(cancel_by_prefix=AsyncMock(side_effect=lambda prefix: stopped.append(prefix)))
        monkeypatch.setattr(event_service, "reindex_task_manager", reindexes)
        coordinator = MagicMock(cancel_and_wait=AsyncMock(side_effect=lambda c: stopped.append(f"sync {c}")), request_stop=AsyncMock(side_effect=lambda c: stopped.append(f"sync elsewhere {c}")))
        monkeypatch.setattr(event_service, "get_coordinator", lambda: coordinator)
        await world.delete()
        assert stopped == [f"sync {CONNECTOR}", f"reindex:{CONNECTOR}:", f"sync elsewhere {CONNECTOR}", f"refresh {CONNECTOR}"]
        assert world.gone()

    async def test_a_sync_here_that_does_not_stop_does_not_hold_the_delete(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        released = asyncio.Event()

        async def never_ends(_connector: str) -> None:
            await released.wait()

        # Its lease is here: it is one sync, and gets one wait.
        coordinator = MagicMock(cancel_and_wait=never_ends, request_stop=AsyncMock(return_value=True), is_running=AsyncMock(return_value=True))
        monkeypatch.setattr(event_service, "get_coordinator", lambda: coordinator)
        monkeypatch.setattr(event_service, "stop_wait_sec", lambda _logger: 0.01)
        reindexes = MagicMock(cancel_by_prefix=AsyncMock())
        monkeypatch.setattr(event_service, "reindex_task_manager", reindexes)
        try:
            await asyncio.wait_for(world.delete(), 5)
            reindexes.cancel_by_prefix.assert_awaited_once_with(f"reindex:{CONNECTOR}:")
            coordinator.request_stop.assert_awaited_once_with(CONNECTOR)
            coordinator.is_running.assert_not_awaited()
        finally:
            released.set()
        assert world.gone()

    @pytest.mark.parametrize("here", [True, False])
    async def test_a_sync_that_goes_on_gets_its_wait_and_the_log_says_where_it_ran(
        self, monkeypatch: pytest.MonkeyPatch, here: bool,
    ) -> None:
        coordinator = MagicMock(request_stop=AsyncMock(return_value=True), is_running=AsyncMock(return_value=True), is_running_here=MagicMock(return_value=here))
        monkeypatch.setattr(event_service, "get_coordinator", lambda: coordinator)
        monkeypatch.setattr(event_service, "stop_wait_sec", lambda _logger: 0.01)
        service = EventService(MagicMock(), MagicMock(), MagicMock())
        # A reindex here can be what held the first wait, so a sync elsewhere still gets its own.
        assert await service._await_sync_stop(CONNECTOR, waited_here=not here) is False
        coordinator.is_running.assert_awaited()
        warning = service.logger.warning.call_args.args
        assert ("in this process" if here else "on another process") in warning[0] % warning[1:]

    async def test_every_statement_of_a_run_has_a_limit(self, world: World) -> None:
        limits: list[float | None] = []
        cleared = world.graph.update_nodes_if
        world.app["status"] = None

        async def seen(*args: object, **kwargs: object) -> object:
            limits.append(store_timeout(None))
            return await cleared(*args, **kwargs)

        assert await world.ask()
        world.app["status"] = "SYNCING"  # a starting sync wrote over the mark: the run sets it again
        world.graph.update_nodes_if = seen
        await world.consume()
        await runs_end()
        assert limits and set(limits) == {300.0}

    async def test_a_try_that_failed_is_logged_with_the_stores_class(self, world: World) -> None:
        world.graph.delete_connector_instance = AsyncMock(return_value={"success": False, "partial": True, "error": "x", "error_class": "timeout"})
        run = event_service._DeleteRun(ORG, CONNECTOR, "Drive", {"orgId": ORG, "connectorId": CONNECTOR})
        assert await world.ask()
        with pytest.raises(RuntimeError) as failed:
            await _service(world)._try_delete(run)
        assert classify_error(failed.value) == "timeout"

    def test_a_token_refresh_that_cannot_be_cancelled_does_not_stop_the_delete(self) -> None:
        service = EventService(MagicMock(), MagicMock(), MagicMock())
        refresh = MagicMock(cancel_connector_refresh=MagicMock(side_effect=RuntimeError("boom")))
        for refresh_service in (refresh, None):
            startup = MagicMock(get_token_refresh_service=MagicMock(return_value=refresh_service))
            with patch("app.connectors.core.base.token_service.startup_service.startup_service", startup):
                service._cancel_token_refresh(CONNECTOR)
        refresh.cancel_connector_refresh.assert_called_once_with(CONNECTOR)

    @pytest.mark.parametrize("owed", [True, None])
    async def test_an_owed_resync_is_cleared_and_only_when_there_is_one(self, world: World, owed: bool | None) -> None:
        """A put-back keeps the app, and an older strict ArangoDB schema refuses an app that carries the field."""
        if owed:
            world.app[ConnectorStateKeys.PENDING_RESYNC] = owed
        cleared: list[dict[str, Any]] = []
        world.graph.update_node = AsyncMock(side_effect=lambda _key, _collection, updates: cleared.append(updates))
        await world.delete()
        assert cleared == ([{ConnectorStateKeys.PENDING_RESYNC: False}] if owed else [])


class TestTheCacheMark:
    """A mark on the cache's volume tells a fetch on another replica to stop. A connector that is put back loses it."""

    @staticmethod
    async def _delete(world: World, marks: object) -> None:
        assert await world.ask()
        await _handle(_service(world, cache_marks=marks))
        await runs_end()

    async def test_a_delete_leaves_the_mark_and_writes_it_before_the_rows_go(self, world: World) -> None:
        marks = MagicMock(write_delete_marks=AsyncMock(), clear_delete_marks=AsyncMock())
        rows_then: list[int] = []
        marks.write_delete_marks.side_effect = lambda *_: rows_then.append(len(world.records))
        await self._delete(world, marks)
        marks.write_delete_marks.assert_awaited_once_with(ORG, CONNECTOR)
        marks.clear_delete_marks.assert_not_awaited()
        assert world.gone() and rows_then == [3]

    async def test_a_put_back_clears_it(self, world: World) -> None:
        marks = MagicMock(write_delete_marks=AsyncMock(), clear_delete_marks=AsyncMock())
        world.refusals = 3
        await self._delete(world, marks)
        assert world.untouched()
        marks.clear_delete_marks.assert_awaited_once_with(ORG, CONNECTOR)

    @pytest.mark.parametrize("refusals", [0, 3])
    async def test_a_cache_that_cannot_be_reached_fails_neither(self, world: World, refusals: int) -> None:
        marks = MagicMock(
            write_delete_marks=AsyncMock(side_effect=OSError("read-only volume")), clear_delete_marks=AsyncMock(side_effect=OSError("stale file handle")),
        )
        world.refusals = refusals
        await self._delete(world, marks)
        assert world.untouched() if refusals else world.gone()

    @pytest.mark.parametrize("running", [False, True, RuntimeError("no answer")])
    async def test_the_cache_goes_after_the_rows_unless_a_sync_did_not_stop(
        self, world: World, monkeypatch: pytest.MonkeyPatch, running: bool | Exception,
    ) -> None:
        """A sync that goes on learns from the mark alone that it must stop fetching."""
        coordinator = MagicMock(cancel_and_wait=AsyncMock(), request_stop=AsyncMock(return_value=False), is_running=AsyncMock(side_effect=[running]))
        monkeypatch.setattr(event_service, "get_coordinator", lambda: coordinator)
        rows_then: list[int] = []
        marks = MagicMock(write_delete_marks=AsyncMock(), remove_deleted=AsyncMock(side_effect=lambda *_: rows_then.append(len(world.records))))
        await self._delete(world, marks)
        assert world.gone() and rows_then == ([0] if running is False else [])

    async def test_a_cache_that_cannot_be_removed_does_not_fail_the_delete(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        coordinator = MagicMock(cancel_and_wait=AsyncMock(), request_stop=AsyncMock(return_value=False), is_running=AsyncMock(return_value=False))
        monkeypatch.setattr(event_service, "get_coordinator", lambda: coordinator)
        marks = MagicMock(write_delete_marks=AsyncMock(), remove_deleted=AsyncMock(side_effect=OSError("stale file handle")))
        await self._delete(world, marks)
        marks.remove_deleted.assert_awaited_once_with(ORG, CONNECTOR)
        assert world.gone()

    async def test_a_delete_refused_for_another_org_leaves_no_mark(self, world: World) -> None:
        marks = MagicMock(write_delete_marks=AsyncMock())
        world.app |= {"orgId": "org-2", "status": "DELETING"}
        await _handle(_service(world, cache_marks=marks))
        await runs_end()
        marks.write_delete_marks.assert_not_awaited()


class TestWhatIsRecordedFirst:
    @pytest.mark.parametrize("begun_by_an_earlier_version", [False, True])
    async def test_every_cleanup_is_owed_before_a_row_goes(self, world: World, begun_by_an_earlier_version: bool) -> None:
        """Also when an earlier version recorded only what storage owes, without a state, and stopped there."""
        owed: list[bool] = []
        delete = world.graph.delete_connector_instance

        async def watched(**kwargs: str) -> dict[str, Any]:
            owed.append(all(_notes(world, prefix) for prefix in (ENTITY_NOTE, STORAGE_NOTE, LATE_NOTE)))
            return await delete(**kwargs)

        world.graph.delete_connector_instance = watched
        if begun_by_an_earlier_version:
            world.app["status"] = "DELETING"
            await record_pending_storage_release(world.settings, org_id=ORG, connector_id=CONNECTOR, now_ms=world.now)
            await _handle(_service(world))
            await runs_end()
        else:
            await world.delete()
        assert owed == [True] and world.gone()
        # Late links carry a record group and no connector, and the groups go with the delete.
        [late] = _notes(world, LATE_NOTE)
        assert late["recordGroupIds"] == ["g1"]

    @pytest.mark.parametrize("earlier", [storage_release.DELETE_BEGUN, storage_release.ROWS_GONE])
    async def test_a_second_request_owes_every_cleanup_again(self, world: World, earlier: str) -> None:
        """What the first run recorded is long settled, say because the graph came back from a backup."""
        await record_pending_storage_release(
            world.settings, org_id=ORG, connector_id=CONNECTOR, state=earlier, begunBy="the first run", now_ms=world.now - 60 * MINUTE_MS,
        )
        await world.delete()
        assert world.gone() and len(_notes(world, ENTITY_NOTE)) == len(_notes(world, LATE_NOTE)) == 1

    async def test_the_tries_of_a_run_and_the_runs_after_it_add_no_records(self, world: World) -> None:
        world.part_ways = 5
        await world.delete()
        await world.live()
        assert world.graph_deletes == 6 and world.gone()
        assert len(_notes(world, ENTITY_NOTE)) == len(_notes(world, LATE_NOTE)) == 1

    @pytest.mark.parametrize("unreadable", ["get_nodes_by_filters", "get_records_by_status"])
    async def test_nothing_is_deleted_while_what_must_be_recorded_cannot_be_read(self, world: World, unreadable: str) -> None:
        setattr(world.graph, unreadable, AsyncMock(side_effect=ConnectionError("graph down")))
        await world.delete()
        assert world.graph_deletes == 0 and world.untouched()

    async def test_nothing_is_deleted_while_the_settings_store_refuses_writes(self, world: World) -> None:
        assert await world.ask()
        world.settings.refuses_writes = True
        await world.consume()
        await runs_end()
        assert world.graph_deletes == 0 and world.app["status"] == "DELETING"
        world.settings.refuses_writes = False
        await world.live()
        assert world.gone()

    async def test_the_request_records_what_the_notices_need(self, world: World) -> None:
        assert await world.ask()
        assert {
            "initiatedBy": USER, "connectorName": "Sales", "connectorType": "Drive", "scope": "team",
            "previousIsActive": True, "state": storage_release.ASKED,
        }.items() <= world.note().items()


class TestWhoseConnectorItIs:
    async def test_an_event_that_names_another_orgs_connector_changes_nothing(self, world: World) -> None:
        world.app |= {"orgId": "org-2", "status": "DELETING"}
        await _handle(_service(world))
        await runs_end()
        assert [s for s in world.steps if "deleteLease" not in s] == [] and world.graph_deletes == 0

    @pytest.mark.parametrize(("links", "goes"), [([ORG, "org-2"], False), (["org-2"], False), ([ORG], True), ([], True)])
    async def test_one_that_names_no_org_goes_only_when_no_other_org_links_it(self, world: World, links: list[str], goes: bool) -> None:
        del world.app["orgId"]
        assert await world.ask()
        world.links = links
        await _handle(_service(world))
        await runs_end()
        assert world.gone() if goes else world.graph_deletes == 0 and len(world.records) == 3

    async def test_one_whose_links_cannot_be_read_is_not_deleted(self, world: World) -> None:
        del world.app["orgId"]
        world.graph.get_edges_to_node = AsyncMock(side_effect=ConnectionError("graph down"))
        await world.delete()
        assert world.graph_deletes == 0 and world.untouched()

    async def test_an_id_only_another_org_holds_changes_nothing_where_reads_are_scoped_by_org(self, world: World) -> None:
        async def scoped(*_a: object, **_k: object) -> dict[str, Any] | None:
            return {"_key": CONNECTOR, "orgId": "org-2"} if current_or_system().kind == "system" else None

        world.graph.get_document = scoped
        await _handle(_service(world))
        await runs_end()
        assert [s for s in world.steps if "deleteLease" not in s] == [] and world.graph_deletes == 0

    async def test_a_delete_that_stopped_after_the_rows_ends_and_leaves_the_other_orgs_credentials(self, world: World) -> None:
        """Credentials are keyed by the connector alone, and its id is another org's too."""
        assert await world.ask()
        world.records.clear()
        world.groups.clear()

        async def scoped(*_a: object, **_k: object) -> dict[str, Any] | None:
            return {"_key": CONNECTOR, "orgId": "org-2"} if current_or_system().kind == "system" else None

        world.graph.get_document = scoped
        await _handle(_service(world))
        await runs_end()
        assert world.sent() == ["deleteConnectorEmbeddings", "deleteConnectorEntities"] and not world.stored_files
        assert CREDENTIALS in world.settings.stored() and world.owed() == []


class TestWhatIsSentAfterwards:
    async def test_points_with_membership_are_found_by_the_connector(self, world: World) -> None:
        await world.delete()
        assert world.sent() == ["deleteConnectorEmbeddings", "deleteConnectorEntities"]
        # The groups are gone from the graph, so they travel in the event.
        assert [e["payload"]["recordGroupIds"] for e in world.cleanup_events] == [["g1"], ["g1"]]

    async def test_older_points_are_named_one_by_one(self, world: World) -> None:
        world.answer |= {"vector_membership_backfilled": False, "virtual_record_ids": ["v1", "v2"]}
        await world.delete()
        assert world.sent() == ["bulkDeleteRecords", "deleteConnectorEntities"]

    @pytest.mark.parametrize("flags", [
        {"vectorMembershipBackfilled": True}, {}, {"vectorMembershipBackfilled": True, "vectorMembershipBackfillExhausted": True},
    ])
    async def test_a_delete_whose_answer_was_lost_is_cleaned_up_after_without_it(self, world: World, flags: dict[str, bool]) -> None:
        world.app.pop("vectorMembershipBackfilled")
        world.app |= flags
        delete = world.graph.delete_connector_instance

        async def lost(**kwargs: str) -> dict[str, Any]:
            await delete(**kwargs)
            return {"success": False, "error": "reply lost"}

        world.graph.delete_connector_instance = lost
        assert await world.ask()
        service = _service(world)
        await _handle(service)
        await runs_end()
        assert world.gone() and world.told == []
        assert [e["payload"] for e in world.cleanup_events] == [
            {"orgId": ORG, "connectorId": CONNECTOR, "connectorName": "Drive", "recordGroupIds": groups} for groups in ([], None)
        ]
        persist = "Connector predates the membership arrays; its untagged embeddings may persist"
        said = [c.args[0] for c in service.logger.error.call_args_list]
        assert said == ([] if flags == {"vectorMembershipBackfilled": True} else [persist])

    async def test_an_error_after_the_rows_are_gone_puts_nothing_back(self, world: World) -> None:
        with patch.object(event_service, "build_connector_cleanup_events", side_effect=RuntimeError("after the graph delete")):
            await world.delete()
        assert world.gone() and world.told == [] and world.graph_deletes == 1

    async def test_a_broker_that_is_down_does_not_stop_the_rest(self, world: World) -> None:
        """The late-write sweep sends the events again."""
        assert await world.ask()
        world.queue = [e for e in world.queue if e[0] == "sync-events"]
        world.broker.down = True
        await world.consume()
        await runs_end()
        assert world.app is None and world.sent() == [] and not world.stored_files and world.owed() == []

    @pytest.mark.parametrize("fails", [False, True])
    async def test_the_lane_is_freed_and_the_editions_hook_runs_after_the_events(self, world: World, fails: bool) -> None:
        """Freed after them, so they still go to the lane the connector's earlier events are on."""
        order: list[str] = []

        async def hook(*ids: str) -> None:
            order.append(f"hook {ids}, {len(world.sent())} sent")
            if fails:
                raise RuntimeError("down")

        async def free(_logger: object, connector_id: str) -> None:
            order.append(f"lane {connector_id}, {len(world.sent())} sent")

        with patch("app.edition_services.connector_deleted_hook", return_value=hook), \
                patch.object(event_service, "free_lane_of_deleted_connector", free), \
                patch.object(event_service, "notify_connector_deleted", new_callable=AsyncMock) as caches:
            await world.delete()
        assert order == [f"lane {CONNECTOR}, 2 sent", f"hook ('{ORG}', '{CONNECTOR}'), 2 sent"] and world.gone()
        caches.assert_awaited_once_with(CONNECTOR, ORG)

    async def test_a_delete_that_is_not_through_sends_nothing_and_keeps_lane_and_caches(self, world: World) -> None:
        world.part_ways = 3
        hook = AsyncMock()
        with patch("app.edition_services.connector_deleted_hook", return_value=hook), \
                patch.object(event_service, "free_lane_of_deleted_connector", new_callable=AsyncMock) as free, \
                patch.object(event_service, "notify_connector_deleted", new_callable=AsyncMock) as caches:
            await world.delete()
        assert world.app["status"] == "DELETING" and world.sent() == [] and world.stored_files
        for call in (hook, free, caches):
            call.assert_not_awaited()


class TestTextAndOutputsOfTheRecords:
    async def test_the_records_are_recorded_before_they_go_and_settled_after_the_cleanup_events(self, world: World) -> None:
        """Settling asks Node and can take hours, so nothing waits for it."""
        order: list[str] = []
        with patch.object(event_service, "record_redaction_intent", AsyncMock(side_effect=lambda *_a, **k: order.append(f"record {k['record_ids']}") or ["k1"])), \
                patch.object(event_service, "settle_after_delete", AsyncMock(side_effect=lambda *a: order.append(f"settle {a[3]}, {len(world.sent())} events sent"))):
            await world.delete()
        assert order == ["record ['r1', 'r2', 'r3']", "settle ['k1'], 2 events sent"]

    async def test_a_run_that_deleted_part_of_them_settles_that_part(self, world: World) -> None:
        world.part_ways = 3
        with patch.object(event_service, "record_redaction_intent", AsyncMock(return_value=["k1"])), \
                patch.object(event_service, "settle_after_delete", new_callable=AsyncMock) as settle:
            await world.delete()
        settle.assert_awaited_once()
        assert settle.await_args.args[3] == ["k1"]

    async def test_a_connector_that_was_put_back_takes_events_again_while_its_text_is_checked(self, world: World) -> None:
        """The check asks for every record it had; a sync asked for meanwhile was dropped as one of a connector being deleted."""
        world.refusals = 3
        checked = asyncio.Event()

        async def check(*_args: object) -> None:
            await checked.wait()

        with patch.object(event_service, "settle_after_delete", check), \
                patch.object(EventService, "_handle_start_sync", AsyncMock(return_value=True)) as start:
            assert await world.ask()
            await world.consume()
            assert await until(lambda: not event_service.delete_runs_here(ORG, CONNECTOR)) and world.app["status"] is None
            assert await _handle(_service(world), "start") is True
            start.assert_awaited_once()
            checked.set()
            await runs_end()

    async def test_the_records_replay_sets_are_gone_before_the_records(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing can list the records after, and nothing else removes a set before it expires."""
        redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
        monkeypatch.setattr(paid_results_cleanup, "_replay_redis", AsyncMock(return_value=redis))
        for record_id in ("r1", "r2", "other"):
            await replay_set.record_delivery(redis, record_id, event_id="e1", delivery_id=None, flags="", completed_at_ms=1)
        left: list[str] = []
        delete = world.graph.delete_connector_instance

        async def watched(**kwargs: str) -> dict[str, Any]:
            left.extend(sorted(await redis.keys("messaging:indexed:*")))
            return await delete(**kwargs)

        world.graph.delete_connector_instance = watched
        await world.delete()
        assert left == [replay_set.hash_key("other"), replay_set.order_key("other")]

    async def test_a_run_that_finds_the_rows_gone_takes_over_what_an_earlier_one_recorded(self, world: World) -> None:
        assert await world.ask()
        world.records.clear()
        world.groups.clear()
        world.app = None
        with patch.object(event_service, "record_redaction_intent", AsyncMock(return_value=["of the run before"])) as record, \
                patch.object(event_service, "settle_after_delete", new_callable=AsyncMock) as settle:
            await world.consume()
            await runs_end()
        assert record.await_args.kwargs == {"org_id": ORG, "connector_id": CONNECTOR, "record_ids": []}
        assert settle.await_args.args[3] == ["of the run before"]


class TestStoredFilesAndCredentials:
    async def test_credentials_go_through_the_orgs_own_service_and_records_through_the_shared_one(self, world: World) -> None:
        org_settings = AsyncMock(list_keys_in_directory=AsyncMock(return_value=[]), get_config=AsyncMock(return_value=None))
        with patch.object(EventService, "_config_service_for", return_value=org_settings) as config_for, \
                patch.object(event_service, "release_connector_storage", new_callable=AsyncMock) as release:
            await world.delete()
        config_for.assert_called_with(ORG)
        assert release.await_args.kwargs["org_config_service"] is org_settings
        assert release.await_args.args[2] is world.settings

    async def test_a_release_that_does_not_finish_stays_owed_and_is_retried_by_the_loop(self, world: World) -> None:
        release = world.files.release_connector_storage
        world.files.release_connector_storage = AsyncMock(return_value=StorageReleaseResult(completed=False))
        await world.delete()
        assert world.app is None and world.stored_files
        assert (world.note()["state"], world.note()["attempts"]) == (storage_release.ROWS_GONE, 1)

        world.files.release_connector_storage = release
        deletes = world.graph_deletes
        await world.live()
        assert world.gone() and world.owed() == [] and world.graph_deletes == deletes
        assert world.told == ["Sales removed"]  # it needed a retry

    async def test_a_release_that_raises_stays_owed(self, world: World) -> None:
        world.files.release_connector_storage = AsyncMock(side_effect=RuntimeError("storage down"))
        await world.delete()
        assert world.app is None and world.note()["attempts"] == 1


class TestPushedFilesOfALocalRepository:
    KEY = "repo-key-0001"

    @pytest.fixture
    def repository(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> World:
        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        world = install(World(connector_type=store.LOCAL_REPO_CONNECTOR_NAME), monkeypatch)
        monkeypatch.setattr(event_service, "remove_mirror", remove_mirror)
        world.values[CREDENTIALS] = ({"sync": {"customValues": {store.REPO_KEY: self.KEY}}}, None)
        return world

    @staticmethod
    def _repo(org: str, user: str, key: str, connector: str) -> store.Repo:
        repo = store.Repo(org, user, key)
        repo.save_meta(name="shop", connectorId=connector)
        repo.store([{"path": "a.py", "sha256": hashlib.sha256(b"x").hexdigest(), "content": "x"}])
        return repo

    async def test_they_go_with_the_connector_and_nobody_elses_do(self, repository: World) -> None:
        mine, other = self._repo(ORG, USER, self.KEY, CONNECTOR), self._repo(ORG, USER, "repo-key-0002", "c-2")
        await repository.delete()
        assert repository.app is None and not mine.dir.exists() and other.exists()

    @pytest.mark.parametrize("config", [{"sync": {"customValues": {}}}, {}])
    async def test_without_an_owner_or_a_key_they_are_found_by_the_connector_id(self, repository: World, config: dict[str, Any]) -> None:
        repository.values[CREDENTIALS] = (config, None)
        repository.app.pop("createdBy")
        mine, theirs, elsewhere = (self._repo(ORG, USER, self.KEY, CONNECTOR), self._repo(ORG, "u-2", self.KEY, "c-2"),
                                   self._repo("org-2", USER, self.KEY, CONNECTOR))
        await repository.delete()
        assert not mine.exists() and theirs.exists() and elsewhere.exists()

    async def test_the_files_of_a_repository_registered_again_stay(self, repository: World) -> None:
        again = self._repo(ORG, USER, self.KEY, "c-new")
        await repository.delete()
        assert repository.app is None and again.exists()

    async def test_a_connector_of_another_type_never_touches_them(self, world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv(store.BASE_ENV, str(tmp_path))
        monkeypatch.setattr(event_service, "remove_mirror", remove_mirror)
        repo = self._repo(ORG, USER, self.KEY, CONNECTOR)
        await world.delete()
        assert world.app is None and repo.exists()

    async def test_a_connector_that_is_put_back_still_has_them(self, repository: World) -> None:
        repo = self._repo(ORG, USER, self.KEY, CONNECTOR)
        repository.refusals = 3
        await repository.delete()
        assert repository.untouched() and repository.told == ["Sales could not be removed"]
        assert [f for f in repo.dir.rglob("*") if f.is_file() and f.read_bytes() == b"x"]

    async def test_files_that_cannot_be_removed_stay_owed_until_they_can(self, repository: World) -> None:
        repo = self._repo(ORG, USER, self.KEY, CONNECTOR)
        with patch.object(store.shutil, "rmtree", side_effect=PermissionError("denied")):
            await repository.delete()
        assert repository.app is None and repo.dir.exists() and repository.note()["attempts"] == 1
        await repository.live()
        assert not repo.dir.exists() and repository.owed() == []


class TestWhatPeopleAreTold:
    async def test_a_quick_delete_says_nothing_more_than_the_page_shows(self, world: World) -> None:
        await world.delete()
        assert world.gone() and world.told == []

    async def test_a_delete_that_keeps_failing_is_reported_once_and_then_its_end(self, world: World) -> None:
        world.part_ways = 4 * 3
        await world.delete()
        await world.live()
        assert world.gone()
        assert world.told == ["Removing Sales is taking longer than expected", "Sales removed"]
