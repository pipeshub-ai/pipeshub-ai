"""The Taskade connector against a fake Taskade API: what a sync writes, what it streams, and how it fails."""

import asyncio
import logging

import httpx
import pytest
from fastapi import HTTPException
from taskade_behaviour_fakes import (
    CREATOR_EMAIL,
    TOKEN,
    FakeConfigService,
    FakeProcessor,
    FakeTaskade,
    build_connector,
)

from app.config.constants.arangodb import Connectors, MimeTypes, ProgressStatus
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.error.stream_errors import is_source_outage
from app.connectors.sources.taskade.connector import (
    TaskadeConnector,
    TaskadeSourceError,
)
from app.models.entities import RecordGroupType, RecordType
from app.services.notification.types import NotificationType

ROADMAP = (
    "# Roadmap\n\n"
    "- Plan Q1\n\n"
    "  Budget is fixed.\n  Ask finance first.\n\n"
    "  - [x] Hire 2 engineers\n"
    "  - Café menu für Montag\n"
    "- Ship docs\n"
)


def _raise_connect_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


async def _body(response) -> str:
    chunks = [chunk async for chunk in response.body_iterator]
    return b"".join(chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in chunks).decode()


class TestFirstSync:
    @pytest.mark.asyncio
    async def test_writes_the_workspace_tree_and_one_markdown_record_per_project(
        self, connector: TaskadeConnector, processor: FakeProcessor
    ) -> None:
        assert await connector.init() is True
        await connector.run_sync()

        assert set(processor.groups) == {"ws1", "f2"}
        workspace, folder = processor.groups["ws1"], processor.groups["f2"]
        assert workspace.name == "Team" and workspace.parent_external_group_id is None
        assert folder.name == "Marketing" and folder.parent_external_group_id == "ws1"
        for group in (workspace, folder):
            assert group.group_type == RecordGroupType.PROJECT
            assert group.inherit_permissions is True
        assert processor.group_grants == {"ws1": [], "f2": []}

        roadmap, launch = processor.records["p1"], processor.records["p2"]
        assert roadmap.record_name == "Roadmap"
        assert roadmap.external_record_group_id == "ws1"  # the home folder has the workspace's id
        assert launch.external_record_group_id == "f2"
        assert roadmap.record_type == RecordType.FILE
        assert roadmap.connector_name == Connectors.TASKADE
        assert roadmap.mime_type == MimeTypes.MARKDOWN.value and roadmap.extension == "md"
        assert roadmap.weburl == "https://www.taskade.com/d/p1"
        assert roadmap.version == 0 and roadmap.inherit_permissions is True
        assert roadmap.size_in_bytes == len(ROADMAP.encode("utf-8"))
        assert processor.record_grants == {"p1": [], "p2": []}

        assert [user.email for user in processor.app_users] == [CREATOR_EMAIL]
        assert [user.email for user in processor.withdrawn] == ["someone@else.com"]
        assert connector.full_sync_coverage().complete is True

    @pytest.mark.asyncio
    async def test_streams_the_tasks_and_notes_as_markdown(self, connector: TaskadeConnector,
                                                           processor: FakeProcessor) -> None:
        await connector.init()
        await connector.run_sync()

        response = await connector.stream_record(processor.records["p1"])

        assert await _body(response) == ROADMAP
        launch = await _body(await connector.stream_record(processor.records["p2"]))
        assert launch == "# Launch plan\n\n- Write the post\n\n  Draft is in review.\n"

    @pytest.mark.asyncio
    async def test_reads_every_page_of_tasks(self, connector: TaskadeConnector, processor: FakeProcessor,
                                             taskade: FakeTaskade) -> None:
        taskade.page_size = 2
        await connector.init()
        await connector.run_sync()

        assert taskade.paths().count("projects/p1/tasks") == 3
        assert "- Ship docs" in await _body(await connector.stream_record(processor.records["p1"]))

    @pytest.mark.asyncio
    async def test_a_project_listed_in_two_folders_is_written_once(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        taskade.projects["f2"].append({"id": "p1", "name": "Roadmap"})
        await connector.init()
        await connector.run_sync()

        assert processor.record_writes.count("p1") == 1

    @pytest.mark.asyncio
    async def test_manual_indexing_keeps_records_out_of_the_index(
        self, connector: TaskadeConnector, processor: FakeProcessor, config: FakeConfigService
    ) -> None:
        config.config["filters"] = {"indexing": {"values": {"enable_manual_sync": {"operator": "is", "value": True, "type": "boolean"}}}}
        await connector.init()
        await connector.run_sync()

        assert processor.records["p1"].indexing_status == ProgressStatus.AUTO_INDEX_OFF.value


    @pytest.mark.asyncio
    async def test_a_moved_project_shows_in_its_new_folder_and_is_not_indexed_again(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        await connector.init()
        await connector.run_sync()
        revision = processor.records["p1"].external_revision_id

        taskade.projects["f2"].append(taskade.projects["ws1"].pop(0))
        await connector.run_sync()

        moved = processor.records["p1"]
        assert moved.external_record_group_id == "f2"
        assert moved.external_revision_id == revision

    @pytest.mark.asyncio
    async def test_an_empty_project_is_its_title(self, connector: TaskadeConnector, processor: FakeProcessor,
                                                 taskade: FakeTaskade) -> None:
        taskade.projects["ws1"].append({"id": "p9", "name": "Empty"})
        taskade.tasks["p9"] = [{"id": "r9", "text": "Empty"}]
        await connector.init()
        await connector.run_sync()

        assert await _body(await connector.stream_record(processor.records["p9"])) == "# Empty\n"


class TestNotes:
    @pytest.mark.asyncio
    async def test_one_note_request_per_task_and_none_when_turned_off(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade,
        config: FakeConfigService,
    ) -> None:
        await connector.init()
        await connector.run_sync()
        assert sum(path.endswith("/note") for path in taskade.paths()) == 7

        config.config["sync"]["include_task_notes"] = "false"
        taskade.requests.clear()
        await connector.run_sync()
        assert not any(path.endswith("/note") for path in taskade.paths())
        assert "Budget" not in await _body(await connector.stream_record(processor.records["p1"]))


class TestRevisions:
    @pytest.mark.asyncio
    async def test_the_revision_moves_with_the_content_and_not_with_a_rename(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        await connector.init()
        await connector.run_sync()
        first = processor.records["p1"].external_revision_id

        await connector.run_sync()
        assert processor.records["p1"].external_revision_id == first

        taskade.projects["ws1"][0]["name"] = "Roadmap 2027"
        taskade.tasks["p1"][0]["text"] = "Roadmap 2027"
        await connector.run_sync()
        assert processor.records["p1"].record_name == "Roadmap 2027"
        assert processor.records["p1"].external_revision_id == first

        launch = processor.records["p2"].external_revision_id
        taskade.notes["p1/t4"] = "New note"
        await connector.run_sync()
        assert processor.records["p1"].external_revision_id != first
        assert processor.records["p2"].external_revision_id == launch


class TestWorkspaceFilter:
    @pytest.fixture
    def two_workspaces(self, taskade: FakeTaskade) -> FakeTaskade:
        taskade.workspaces.append({"id": "ws2", "name": "Private"})
        taskade.folders["ws2"] = [{"id": "ws2", "name": "Home"}]
        taskade.projects["ws2"] = [{"id": "p3", "name": "Diary"}]
        taskade.tasks["p3"] = [{"id": "r3", "text": "Diary"}]
        return taskade

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("operator", "expected"), [("in", {"p3"}), ("not_in", {"p1", "p2"})])
    async def test_in_and_not_in(self, two_workspaces: FakeTaskade, processor: FakeProcessor,
                                 config: FakeConfigService, operator: str, expected: set[str]) -> None:
        config.config["filters"] = {"sync": {"values": {"space_ids": {"operator": operator, "value": ["ws2"], "type": "list"}}}}
        connector = build_connector(processor, config)
        await connector.init()
        await connector.run_sync()

        assert set(processor.records) == expected

    @pytest.mark.asyncio
    async def test_filter_options_list_the_workspaces(self, two_workspaces: FakeTaskade,
                                                      connector: TaskadeConnector) -> None:
        await connector.init()
        options = await connector.get_filter_options("space_ids", page=1, limit=1)
        assert [(o.id, o.label) for o in options.options] == [("ws1", "Team")] and options.has_more is True

        searched = await connector.get_filter_options("space_ids", search="priv")
        assert [o.id for o in searched.options] == ["ws2"] and searched.has_more is False

        with pytest.raises(ValueError):
            await connector.get_filter_options("folders")


class TestSourceErrors:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404, 500])
    async def test_a_folder_that_cannot_be_read_is_skipped_and_the_run_is_incomplete(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade, status: int
    ) -> None:
        taskade.status["folders/f2/projects"] = status
        await connector.init()
        await connector.run_sync()

        assert set(processor.records) == {"p1"}
        assert connector.full_sync_coverage().complete is False
        notice = connector.notify.await_args.kwargs
        assert notice["type"] == NotificationType.CONNECTOR_RECORD_GROUP_SYNC_ERROR
        assert "folder f2" in notice["message"]

    @pytest.mark.asyncio
    async def test_a_project_that_cannot_be_read_keeps_what_is_stored(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade, caplog
    ) -> None:
        taskade.status["projects/p2/tasks"] = 502
        await connector.init()
        with caplog.at_level(logging.WARNING):
            await connector.run_sync()

        assert set(processor.records) == {"p1"}
        assert connector.full_sync_coverage().complete is False
        assert "ERROR: ERROR from Taskade (HTTP 502)" in caplog.text
        assert "project p2" in caplog.text
        assert TOKEN not in caplog.text

    @pytest.mark.asyncio
    async def test_a_task_page_that_says_more_but_gives_no_cursor_keeps_what_is_stored(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        taskade.bodies["projects/p2/tasks"] = {"ok": True, "items": [{"id": "r2", "text": "Launch plan"}],
                                               "hasMore": True, "nextCursor": None}
        await connector.init()
        await connector.run_sync()

        assert set(processor.records) == {"p1"}
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_an_entry_without_an_id_fails_its_listing_and_a_null_entry_is_skipped(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        taskade.bodies["folders/f2/projects"] = {"ok": True, "items": [{"id": "p2", "name": "Launch plan"}, {"name": "x"}]}
        taskade.bodies["folders/ws1/projects"] = {"ok": True, "items": [None, {"id": "p1", "name": "Roadmap"}]}
        await connector.init()
        await connector.run_sync()

        assert set(processor.records) == {"p1"}
        assert connector.full_sync_coverage().complete is False
        assert "folder f2" in connector._skipped

    @pytest.mark.asyncio
    async def test_a_network_failure_on_a_project_keeps_what_is_stored(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade, monkeypatch
    ) -> None:
        real = taskade.handler

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/projects/p2/tasks"):
                return _raise_connect_error(request)
            return real(request)

        monkeypatch.setattr(taskade, "handler", handler)
        await connector.init()
        await connector.run_sync()

        assert set(processor.records) == {"p1"}
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.asyncio
    async def test_settings_that_cannot_be_read_stop_the_sync(
        self, connector: TaskadeConnector, processor: FakeProcessor, config: FakeConfigService
    ) -> None:
        await connector.init()
        config.fail = True

        with pytest.raises(RuntimeError, match="store unavailable"):
            await connector.run_sync()
        assert processor.records == {}

    @pytest.mark.asyncio
    async def test_the_client_is_kept_until_the_token_changes(
        self, connector: TaskadeConnector, config: FakeConfigService
    ) -> None:
        await connector.init()
        first = connector.client
        await connector.run_sync()
        assert connector.client is first

        config.config["auth"]["apiToken"] = "tskdp_rotated"
        await connector.test_connection_and_access()
        with pytest.raises(ConnectorInitError):
            await connector.run_sync()
        assert connector.client is not first and connector._retired_clients == [first]

        await connector.cleanup()
        assert connector.client is None and connector._retired_clients == []

    @pytest.mark.asyncio
    async def test_a_listing_that_is_not_a_list_is_not_read_as_empty(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        taskade.bodies["workspaces"] = {"ok": True}
        await connector.init()

        with pytest.raises(TaskadeSourceError):
            await connector.run_sync()
        assert processor.records == {}

    @pytest.mark.asyncio
    async def test_a_rejected_token_stops_the_sync_and_tells_the_user(
        self, taskade: FakeTaskade, processor: FakeProcessor, caplog
    ) -> None:
        connector = build_connector(processor, FakeConfigService(token="tskdp_revoked"))
        await connector.init()
        with caplog.at_level(logging.DEBUG), pytest.raises(ConnectorInitError, match="HTTP 401"):
            await connector.run_sync()

        assert processor.records == {}
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR
        assert "tskdp_revoked" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_token_revoked_mid_sync_stops_the_sync(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        taskade.status["projects/p1/tasks"] = 401
        await connector.init()

        with pytest.raises(ConnectorInitError):
            await connector.run_sync()
        assert connector.notify.await_args.kwargs["type"] == NotificationType.CONNECTOR_AUTH_ERROR

    @pytest.mark.asyncio
    async def test_a_missing_token_is_an_init_error(self, taskade: FakeTaskade, processor: FakeProcessor) -> None:
        connector = build_connector(processor, FakeConfigService(token=" "))
        with pytest.raises(ConnectorInitError, match="personal access token is not set"):
            await connector.init()


class TestStream:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "expected"), [(404, 404), (401, 409), (429, 429)])
    async def test_source_failures_map_to_what_the_user_sees(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade,
        config: FakeConfigService, status: int, expected: int,
    ) -> None:
        await connector.init()
        await connector.run_sync()
        taskade.status["projects/p1/tasks"] = status
        restarted = build_connector(processor, config)
        await restarted.init()

        with pytest.raises(HTTPException) as raised:
            await restarted.stream_record(processor.records["p1"])
        assert raised.value.status_code == expected

    @pytest.mark.asyncio
    async def test_a_transport_failure_maps_to_an_outage(
        self, processor: FakeProcessor, config: FakeConfigService, taskade: FakeTaskade, monkeypatch
    ) -> None:
        connector = build_connector(processor, config)
        await connector.init()
        await connector.run_sync()
        restarted = build_connector(processor, config)
        await restarted.init()
        monkeypatch.setattr(taskade, "handler", _raise_connect_error)

        with pytest.raises(HTTPException) as raised:
            await restarted.stream_record(processor.records["p1"])
        assert raised.value.status_code in (502, 504)

    @pytest.mark.asyncio
    async def test_indexing_streams_what_the_sync_built_without_reading_again(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        await connector.init()
        await connector.run_sync()
        taskade.requests.clear()

        assert await _body(await connector.stream_record(processor.records["p1"])) == ROADMAP
        assert taskade.requests == []

        changed = processor.records["p1"].model_copy(update={"external_revision_id": "other"})
        assert await _body(await connector.stream_record(changed)) == ROADMAP
        assert "projects/p1/tasks" in taskade.paths()

    @pytest.mark.asyncio
    async def test_a_restarted_instance_reads_the_saved_notes_setting(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade,
        config: FakeConfigService,
    ) -> None:
        await connector.init()
        await connector.run_sync()
        config.config["sync"]["include_task_notes"] = False
        restarted = build_connector(processor, config)
        await restarted.init()
        taskade.requests.clear()

        body = await _body(await restarted.stream_record(processor.records["p1"]))
        assert "Budget" not in body
        assert not any(path.endswith("/note") for path in taskade.paths())

    @pytest.mark.asyncio
    async def test_reindex_requeues_the_records_and_reads_them_as_they_are_now(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        await connector.init()
        await connector.run_sync()
        taskade.notes["p1/t4"] = "Edited after the sync"
        await connector.reindex_records([processor.records["p1"]])

        assert processor.reindexed == [processor.records["p1"]]
        assert "Edited after the sync" in await _body(await connector.stream_record(processor.records["p1"]))

    @pytest.mark.asyncio
    async def test_a_reindex_asked_for_while_a_sync_reads_the_project_is_read_after_it(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade, monkeypatch
    ) -> None:
        real, ask = taskade.handler, {"next": False}

        async def handler(request: httpx.Request) -> httpx.Response:
            response = real(request)
            if ask["next"] and request.url.path.endswith("/projects/p1/tasks/t4/note"):
                ask["next"] = False
                taskade.notes["p1/t1"] = "Edited while the sync read the project"
                await connector.reindex_records([processor.records["p1"]])
            return response

        monkeypatch.setattr(taskade, "handler", handler)
        await connector.init()
        await connector.run_sync()
        ask["next"] = True
        await connector.run_sync()

        assert ask["next"] is False
        body = await _body(await connector.stream_record(processor.records["p1"]))
        assert "Edited while the sync read the project" in body

    @pytest.mark.asyncio
    async def test_a_live_read_that_outlasts_its_download_serves_the_retry(
        self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade, config: FakeConfigService
    ) -> None:
        await connector.init()
        await connector.run_sync()
        restarted = build_connector(processor, config)
        await restarted.init()
        taskade.requests.clear()

        both = await asyncio.gather(*(restarted.stream_record(processor.records["p1"]) for _ in range(2)))
        assert [await _body(response) for response in both] == [ROADMAP, ROADMAP]
        assert await _body(await restarted.stream_record(processor.records["p1"])) == ROADMAP
        assert taskade.paths().count("projects/p1/tasks") == 1

    @pytest.fixture
    async def indexed_from_an_edit(self, connector: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade,
                                   config: FakeConfigService) -> TaskadeConnector:
        """A restarted instance whose index of p1 was built from an edit made after the sync."""
        await connector.init()
        await connector.run_sync()
        restarted = build_connector(processor, config)
        await restarted.init()
        taskade.notes["p1/t4"] = "Edited after the sync"
        assert "Edited after the sync" in await _body(await restarted.stream_record(processor.records["p1"]))
        for record in processor.records.values():
            record.indexing_status = ProgressStatus.COMPLETED.value
        return restarted

    @pytest.mark.asyncio
    async def test_an_edit_undone_before_the_next_sync_does_not_stay_in_the_index(
        self, indexed_from_an_edit: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        revision = processor.records["p1"].external_revision_id
        del taskade.notes["p1/t4"]
        await indexed_from_an_edit.run_sync()

        assert processor.records["p1"].external_revision_id == revision
        assert [record.external_record_id for record in processor.reindexed] == ["p1"]
        assert await _body(await indexed_from_an_edit.stream_record(processor.records["p1"])) == ROADMAP

        await indexed_from_an_edit.run_sync()
        assert len(processor.reindexed) == 1

    @pytest.mark.asyncio
    async def test_an_edit_that_stays_is_indexed_once_by_its_new_revision(
        self, indexed_from_an_edit: TaskadeConnector, processor: FakeProcessor
    ) -> None:
        revision = processor.records["p1"].external_revision_id
        await indexed_from_an_edit.run_sync()

        assert processor.records["p1"].external_revision_id != revision
        assert processor.reindexed == []

    @pytest.mark.asyncio
    async def test_a_project_still_being_indexed_is_settled_by_a_later_sync(
        self, indexed_from_an_edit: TaskadeConnector, processor: FakeProcessor, taskade: FakeTaskade
    ) -> None:
        del taskade.notes["p1/t4"]
        processor.records["p1"].indexing_status = ProgressStatus.IN_PROGRESS.value
        await indexed_from_an_edit.run_sync()
        assert processor.reindexed == []

        processor.records["p1"].indexing_status = ProgressStatus.COMPLETED.value
        await indexed_from_an_edit.run_sync()
        assert [record.external_record_id for record in processor.reindexed] == ["p1"]

    def test_the_kept_content_is_bounded_by_size(self, connector: TaskadeConnector, monkeypatch) -> None:
        from app.connectors.sources.taskade import connector as module

        monkeypatch.setattr(module, "_CACHE_TOTAL_BYTES", 10)
        connector._remember("a", "r1", "12345", 0)
        connector._remember("b", "r2", "12345", 0)
        connector._remember("c", "r3", "12345", 0)
        assert list(connector._content_cache) == ["b", "c"] and connector._cache_bytes == 10
        connector._remember("b", "r4", "123", 0)
        assert list(connector._content_cache) == ["c", "b"] and connector._cache_bytes == 8


class TestConnectionChecks:
    @pytest.mark.asyncio
    async def test_saved_token(self, connector: TaskadeConnector, taskade: FakeTaskade) -> None:
        await connector.init()
        assert await connector.test_connection_and_access() is True

        taskade.status["workspaces"] = 401
        with pytest.raises(ConnectorInitError, match="rejected the personal access token"):
            await connector.test_connection_and_access()

        taskade.status["workspaces"] = 503
        with pytest.raises(TaskadeSourceError) as raised:
            await connector.test_connection_and_access()
        assert raised.value.status_code == 503 and is_source_outage(raised.value)

    @pytest.mark.asyncio
    async def test_typed_token(self, taskade: FakeTaskade) -> None:
        logger = logging.getLogger("test.taskade")
        missing = await TaskadeConnector.check_connection({"apiToken": " "}, logger)
        assert missing.success is False

        good = await TaskadeConnector.check_connection({"apiToken": TOKEN}, logger)
        assert good.success is True and "1 workspace" in good.message

        bad = await TaskadeConnector.check_connection({"apiToken": "tskdp_wrong"}, logger)
        assert bad.success is False and "HTTP 401" in bad.message
