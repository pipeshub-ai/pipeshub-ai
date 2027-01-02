"""A record that exists but is not indexed is named as such, never as missing.

Search finds only embedded content. A pull request synced into the graph with
automatic indexing off (``AUTO_INDEX_OFF``) is invisible to it, and opening it
by id used to answer "No record found" over HTTP and "still being indexed — ask
again shortly" to the agent. A model told that names a neighbouring record or
reports that the work does not exist.

The permission rule stays exactly as for indexed records: the description is
built only after the access check passes, so a record the caller may not read
still answers like a missing one.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.actions.knowledge_graph.models import (
    LookupMatch,
    LookupResult,
    NavigationView,
    NodeRef,
)
from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.actions.knowledge_graph.views import (
    render_lookup_result,
    render_navigation_view,
)
from app.config.constants.arangodb import (
    Connectors,
    OriginTypes,
    ProgressStatus,
    RecordTypes,
)
from app.connectors.api import router as connector_router
from app.models.entities import ProjectRecord, PullRequestRecord, RecordType
from app.utils.fetch_full_record import (
    NOT_INDEXED_YET,
    STORAGE_ERROR,
    UNAVAILABLE,
    _fetch_multiple_records_impl,
)
from app.utils.not_indexed import READABLE_ON_REQUEST, not_indexed_note
from tests.support.record_access import InMemoryRecordAccess

PR_ID = "6c1d3a52-2f0e-4c8e-9d7a-3b5f0e1a2c44"
PR_URL = "https://github.com/acme/app/pull/3758"
PR_NAME = "Retry webhook deliveries with backoff"
OFF = ProgressStatus.AUTO_INDEX_OFF.value

# 2026-09-14 10:00 UTC and 2026-09-20 16:30 UTC
CREATED_MS = 1_789_380_000_000
UPDATED_MS = 1_789_921_800_000


def _doc(status: str = OFF) -> dict[str, Any]:
    return {
        "_key": PR_ID,
        "recordName": PR_NAME,
        "recordType": RecordTypes.PULL_REQUEST.value,
        "connectorName": Connectors.GITHUB.value,
        "connectorId": "gh-1",
        "externalRecordId": "3758",
        "webUrl": PR_URL,
        "virtualRecordId": "vr-pr",
        "indexingStatus": status,
        "sourceCreatedAtTimestamp": CREATED_MS,
        "sourceLastModifiedTimestamp": UPDATED_MS,
    }


def _typed_pr() -> PullRequestRecord:
    return PullRequestRecord(
        id=PR_ID,
        record_name=PR_NAME,
        record_type=RecordType.PULL_REQUEST,
        external_record_id="3758",
        version=1,
        origin=OriginTypes.CONNECTOR,
        connector_name=Connectors.GITHUB,
        connector_id="gh-1",
        weburl=PR_URL,
        indexing_status=OFF,
        source_created_at=CREATED_MS,
        source_updated_at=UPDATED_MS,
        status="DONE",
        merged_by="hubot",
    )


def _graph(*, access: bool = True, status: str = OFF, typed: Any = None) -> MagicMock:  # noqa: ANN401
    graph = MagicMock()
    graph.config_service = None
    records = InMemoryRecordAccess().user("user-1", "org-1")
    (records.readable("user-1", "org-1", PR_ID) if access else records).serve(graph)
    # The record, and its app (the link rule reads the app's type from the store).
    def _document(*a: Any, **k: Any) -> dict | None:  # noqa: ANN401
        if k.get("collection", a[1] if len(a) > 1 else None) != "apps":
            return _doc(status)
        # Only the record's own app answers.
        return {"_key": "gh-1", "type": "GitHub"} if k.get("document_key", a[0] if a else None) == "gh-1" else None
    graph.get_document = AsyncMock(side_effect=_document)
    graph.get_record_by_id = AsyncMock(return_value=typed)
    return graph


async def _resolve(graph: MagicMock, ids: list[str] | None = None) -> dict[str, Any]:
    # No blob store or endpoint lookups: nothing here has content to download.
    with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()):
        return await _fetch_multiple_records_impl(
            ids or [PR_ID], {}, graph_provider=graph, org_id="org-1", user_id="user-1",
        )


# --- Opening it by id -----------------------------------------------------------


class TestResolution:
    async def test_an_unindexed_record_comes_back_described(self) -> None:
        result = await _resolve(_graph(typed=_typed_pr()))

        assert result["unavailable_reasons"][PR_ID] == NOT_INDEXED_YET
        described = result["not_indexed_records"][PR_ID]
        assert described["status"] == OFF
        assert f"Name: {PR_NAME}" in described["context"]
        assert f"Web URL: {PR_URL}" in described["context"]
        # The typed record's own fields, so a PR says whether it was merged.
        assert "* Status: Merged" in described["context"]
        assert "Created At:" in described["context"]

    async def test_without_a_typed_record_the_document_still_names_it(self) -> None:
        result = await _resolve(_graph(typed=None))

        context = result["not_indexed_records"][PR_ID]["context"]
        assert f"Name: {PR_NAME}" in context
        assert f"Web URL: {PR_URL}" in context
        assert "Created At: 2026-09-14 10:00 UTC" in context
        assert "Last Updated At: 2026-09-20 16:30 UTC" in context

    async def test_the_lead_does_not_call_an_existing_record_unavailable(self) -> None:
        result = await _resolve(_graph(typed=_typed_pr()))

        assert result["ok"] is False
        assert "were available" not in result["error"]
        assert "indexed content" in result["error"]

    async def test_a_record_the_caller_may_not_read_is_not_described(self) -> None:
        """Same answer as a missing record, and its metadata is never loaded."""
        graph = _graph(access=False, typed=_typed_pr())

        result = await _resolve(graph)

        assert result["unavailable_reasons"][PR_ID] == UNAVAILABLE
        assert result["not_indexed_records"] == {}
        graph.get_document.assert_not_awaited()
        graph.get_record_by_id.assert_not_awaited()

    async def test_an_indexed_record_is_not_described(self) -> None:
        graph = _graph(status=ProgressStatus.COMPLETED.value)
        with patch("app.utils.fetch_full_record.get_record", AsyncMock()):
            result = await _resolve(graph)

        assert result["not_indexed_records"] == {}


class TestHttpRecordContent:
    """`GET /api/v1/records/{id}/content`, which the MCP server's
    `pipeshub_get_record_content` calls."""

    @staticmethod
    def _request() -> MagicMock:
        request = MagicMock()
        request.state.user = {"userId": "user-1", "orgId": "org-1"}
        request.app.container.logger.return_value = MagicMock()
        request.app.container.config_service.return_value = MagicMock()
        request.app.container.redis_provider = AsyncMock(return_value=None)
        return request

    async def _content(self, graph: MagicMock) -> dict[str, Any]:
        with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()), \
                patch("app.modules.demo_data.access.excluded_demo_connector_ids", AsyncMock(return_value=frozenset())):
            return await connector_router.get_record_content(
                record_id=PR_ID, request=self._request(), graph_provider=graph,
            )

    async def test_says_the_record_exists_but_is_not_indexed(self) -> None:
        body = await self._content(_graph(typed=_typed_pr()))

        content = body["content"]
        assert content != "No record found"
        assert f"Name: {PR_NAME}" in content
        assert f"Web URL: {PR_URL}" in content
        assert "Created At:" in content
        assert "exists, but its content is not indexed yet (status: AUTO_INDEX_OFF)" in content

    async def test_a_store_that_failed_is_a_retryable_503_not_no_record_found(self) -> None:
        """The reader answers a failed graph or blob read with a reason, not an exception: it is still an outage."""
        fetch = AsyncMock(return_value={
            "ok": False, "records": [], "not_indexed_records": {}, "unavailable_reasons": {PR_ID: STORAGE_ERROR},
        })
        with patch.object(connector_router, "_fetch_multiple_records_impl", fetch), pytest.raises(HTTPException) as err:
            await self._content(_graph(status=ProgressStatus.COMPLETED.value))
        assert (err.value.status_code, err.value.headers) == (503, {"Retry-After": "5"})

    async def test_a_record_that_is_not_there_still_reads_no_record_found(self) -> None:
        fetch = AsyncMock(return_value={
            "ok": False, "records": [], "not_indexed_records": {}, "unavailable_reasons": {PR_ID: UNAVAILABLE},
        })
        with patch.object(connector_router, "_fetch_multiple_records_impl", fetch):
            body = await self._content(_graph(status=ProgressStatus.COMPLETED.value))
        assert body == {"content": "No record found"}

    async def test_a_huge_record_is_cut_with_a_marker_that_says_how_to_read_on(self) -> None:
        from app.utils.render_budget import FETCH_MAX_CHARS

        graph = _graph(status=ProgressStatus.COMPLETED.value)
        record = {"id": PR_ID}
        with patch.object(connector_router, "_fetch_multiple_records_impl",
                          AsyncMock(return_value={"ok": True, "records": [record]})), \
                patch.object(connector_router, "record_to_text", return_value="x" * (FETCH_MAX_CHARS * 3)):
            body = await self._content(graph)

        assert body["truncated"] is True and body["totalChars"] == FETCH_MAX_CHARS * 3
        assert "Content truncated" in body["content"] and "startBlock" in body["content"]
        # The marker counts toward the cap, and says how much content precedes it.
        assert len(body["content"]) <= FETCH_MAX_CHARS
        shown = len(body["content"]) - len(body["content"].lstrip("x"))
        assert shown > FETCH_MAX_CHARS - 500
        assert f"showed {shown} of {FETCH_MAX_CHARS * 3} characters" in body["content"]

    async def test_a_record_being_prepared_is_described_and_marked(self) -> None:
        graph = _graph(typed=_typed_pr())
        fetch = AsyncMock(return_value={
            "ok": False,
            "not_indexed_records": {PR_ID: {"status": "QUEUED", "context": "Record ID: x", "preparing": "waiting"}},
        })
        with patch.object(connector_router, "_fetch_multiple_records_impl", fetch):
            body = await self._content(graph)

        assert body["preparing"] is True and "Content being prepared" in body["content"]

    async def test_the_fetch_asks_through_the_containers_producer(self) -> None:
        graph = _graph(status=ProgressStatus.COMPLETED.value)
        request = self._request()
        fetch = AsyncMock(return_value={"ok": False})
        with patch.object(connector_router, "_fetch_multiple_records_impl", fetch), \
                patch("app.utils.fetch_full_record.BlobStorage", MagicMock()):
            await connector_router.get_record_content(record_id=PR_ID, request=request, graph_provider=graph)

        assert fetch.await_args.kwargs["parse_now"]._producer is request.app.container.messaging_producer

    async def test_access_is_one_check_that_the_fetch_reuses(self) -> None:
        graph = _graph(status=ProgressStatus.COMPLETED.value)
        fetch = AsyncMock(return_value={"ok": False})
        with patch.object(connector_router, "_fetch_multiple_records_impl", fetch):
            await self._content(graph)

        # The shared fake records every access question it answers, whichever method asked it: one, once.
        assert graph.check_access.__self__.asked_about == [("user-1", "org-1", PR_ID)]
        assert fetch.await_args.kwargs["accessible"] == {PR_ID}

    async def test_a_record_the_caller_may_not_read_is_still_refused(self) -> None:
        graph = _graph(access=False, typed=_typed_pr())

        with pytest.raises(HTTPException) as err:
            await self._content(graph)

        assert err.value.status_code == 404
        graph.get_record_by_id.assert_not_awaited()

    async def test_a_record_that_does_not_exist_is_still_refused(self) -> None:
        """The access check finds no document and answers None, as both graph
        providers do for an unknown id; the route refuses before any fetch."""
        graph = _graph(access=False)
        graph.get_document = AsyncMock(return_value=None)

        with pytest.raises(HTTPException) as err:
            await self._content(graph)

        assert err.value.status_code == 404
        graph.get_record_by_id.assert_not_awaited()

    async def test_an_indexed_record_whose_content_will_not_load_is_not_found(self) -> None:
        """The one path to the literal: access passes, the record is indexed,
        and its stored content does not load."""
        graph = _graph(status=ProgressStatus.COMPLETED.value)
        with patch("app.utils.fetch_full_record.get_record", AsyncMock()):
            body = await self._content(graph)

        assert body == {"content": "No record found"}
        graph.get_record_by_id.assert_not_awaited()


# --- The agent's fetch_record ---------------------------------------------------


def _context(graph: MagicMock) -> SimpleNamespace:
    return SimpleNamespace(
        org_id="org-1",
        user_id="user-1",
        graph_provider=graph,
        full_records_fetched=set(),
        tool_state={},
        is_multimodal_llm=False,
        context_length=128_000,
        query="",
        retrieval_service=None,
    )


class TestFetchRecordTool:
    async def test_names_the_record_and_its_status(self) -> None:
        graph = _graph(typed=_typed_pr())
        with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()):
            output, _ = await execute_fetch_record(
                context=_context(graph), virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        message = output.error
        assert f"Name: {PR_NAME}" in message
        assert f"Web URL: {PR_URL}" in message
        assert "exists, but its content is not indexed yet (status: AUTO_INDEX_OFF)" in message
        assert "does not mean it does not exist" in message
        # AUTO_INDEX_OFF never clears by itself; "ask again shortly" was wrong.
        assert "ask again shortly" not in message

    async def test_a_pending_record_still_says_to_ask_again(self) -> None:
        graph = _graph(status=ProgressStatus.QUEUED.value, typed=None)
        with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()):
            output, _ = await execute_fetch_record(
                context=_context(graph), virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        # KN-09: a pending record is the typed index_not_ready answer, not a failure; its note is unchanged.
        assert output.success is True
        message = json.loads(output.data)["message"]
        assert "(status: QUEUED)" in message
        assert "asking again shortly may work" in message


class TestFetchRecordToolParsesOnDemand:
    @staticmethod
    def _asking(graph: MagicMock) -> tuple[SimpleNamespace, MagicMock]:
        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        context = _context(graph)
        context.config_service = config
        sender = MagicMock()
        sender.send_message = AsyncMock(return_value=True)
        return context, sender

    @staticmethod
    def _quick(wait: float):  # noqa: ANN205
        from contextlib import ExitStack

        stack = ExitStack()
        stack.enter_context(patch("app.utils.fetch_full_record._POLL_STEPS", (0.01,)))
        stack.enter_context(patch("app.utils.fetch_full_record._POLL_THEN_EVERY", 0.01))
        stack.enter_context(patch("app.utils.fetch_full_record.parse_now_wait_seconds", AsyncMock(return_value=wait)))
        stack.enter_context(patch("app.utils.fetch_full_record.BlobStorage", MagicMock()))
        return stack

    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED.value, ProgressStatus.AUTO_INDEX_OFF.value])
    async def test_a_record_that_is_not_ready_in_time_says_it_is_being_prepared(self, status: str) -> None:
        graph = _graph(status=status, typed=None)
        context, sender = self._asking(graph)

        with self._quick(0.05), patch("app.modules.pipeline.parse_now._get_producer", AsyncMock(return_value=sender)):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        sender.send_message.assert_awaited_once()
        # Not a failure: a parse can outlast many reads, and three failures in a row block the tool for the turn.
        assert output.success is True
        body = json.loads(output.data)
        assert body["status"] == "index_not_ready" and body["records"][0]["recordId"] == PR_ID
        assert body["records"][0]["waitedSeconds"] >= 0
        assert "Content being prepared" in body["message"] and f"Name: {PR_NAME}" in body["message"]
        assert "stays unindexed" not in body["message"] and "cannot be read" not in body["message"]

    async def test_a_record_that_becomes_ready_is_read_with_citations(self) -> None:
        queued = _doc(ProgressStatus.QUEUED.value) | {"contentRev": "rev-1"}
        ready = queued | {"parseNowStatus": "STORED", "parseNowRev": "rev-1"}
        graph = _graph(status=ProgressStatus.QUEUED.value, typed=None)
        graph.get_document = AsyncMock(side_effect=[queued, queued, ready])
        context, sender = self._asking(graph)
        content = {
            "id": PR_ID, "record_name": PR_NAME, "virtual_record_id": "vr-pr", "record_type": "FILE",
            "context_metadata": f"Record ID: {PR_ID}", "frontend_url": "http://x",
            "block_containers": {
                "blocks": [{"index": 0, "type": "text", "parent_index": None, "data": "Retry webhook deliveries"}],
                "block_groups": [],
            },
        }

        async def fake_get_record(vrid, mapping, *_a, **_kw) -> None:
            mapping[vrid] = content

        with self._quick(1), patch("app.modules.pipeline.parse_now._get_producer", AsyncMock(return_value=sender)), \
                patch("app.utils.fetch_full_record.get_record", side_effect=fake_get_record):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        assert output.success is True
        assert "Retry webhook deliveries" in output.data and "[ref" in output.data
        assert "being prepared" not in output.data

    async def test_a_failed_publish_is_todays_text(self) -> None:
        graph = _graph(status=ProgressStatus.QUEUED.value, typed=None)
        context, sender = self._asking(graph)
        sender.send_message = AsyncMock(return_value=False)

        with self._quick(0.05), patch("app.modules.pipeline.parse_now._get_producer", AsyncMock(return_value=sender)):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        # No parse could start, so the record reads as today's not-indexed one. The harness answers that as its typed
        # index-not-ready outcome (WP-100 KN-09), whose message carries the same words.
        assert output.success is True and '"status": "index_not_ready"' in output.data
        assert "asking again shortly may work" in output.data and "being prepared" not in output.data

    @pytest.mark.parametrize(("start_block", "wired"), [(0, True), (40, False)])
    async def test_only_the_first_page_can_start_a_parse(self, start_block: int, wired: bool) -> None:
        context, _ = self._asking(_graph())
        tool = MagicMock()
        tool.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": []})

        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool) as create:
            await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
                start_block=start_block,
            )

        assert (create.call_args.kwargs["parse_now"] is not None) is wired

    async def test_without_a_configuration_service_nothing_is_asked(self) -> None:
        tool = MagicMock()
        tool.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": []})

        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool) as create:
            await execute_fetch_record(
                context=_context(_graph()), virtual_records={}, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        assert create.call_args.kwargs["parse_now"] is None


# --- Records that never have text of their own -----------------------------------

MISSING_ID = "0a0a0a0a-0000-4000-8000-000000000000"
MILESTONE = "Spring launch"
TARGET_MS = 1_790_812_800_000  # 2026-10-01 00:00 UTC
DONE = ProgressStatus.COMPLETED.value


def _fieldless_graph(status: str = DONE, *, access: bool = True, **fields: Any) -> MagicMock:  # noqa: ANN401
    """A graph whose one record is a release (or what ``fields`` make it) that indexing stored nothing for."""
    doc = _doc(status) | {"recordName": MILESTONE, "recordType": RecordType.RELEASE.value} | fields
    typed = None
    if doc["recordType"] in (RecordType.RELEASE.value, RecordType.ITERATION.value):
        typed = ProjectRecord(
            id=PR_ID, record_name=MILESTONE, record_type=RecordType(doc["recordType"]), external_record_id="m-1",
            version=1, origin=OriginTypes.CONNECTOR, connector_name=Connectors.GITHUB, connector_id="gh-1",
            target_date=TARGET_MS,
        )
    graph = _graph(access=access, typed=typed)

    def _document(*a: Any, **k: Any) -> dict | None:  # noqa: ANN401
        key = k.get("document_key", a[0] if a else None)
        if k.get("collection", a[1] if len(a) > 1 else None) == "apps":
            return {"_key": "gh-1", "type": "GitHub"} if key == "gh-1" else None
        return dict(doc) if key == PR_ID else None
    graph.get_document = AsyncMock(side_effect=_document)
    return graph


async def _read_fieldless(graph: MagicMock, ids: list[str], records: dict[str, Any] | None = None) -> Any:  # noqa: ANN401
    # The store answers that it holds nothing: `get_record` leaves the map without an entry.
    with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()), \
            patch("app.utils.fetch_full_record.get_record", AsyncMock()):
        output, _ = await execute_fetch_record(
            context=_context(graph), virtual_records={} if records is None else records, citation_ref_mapper=None,
            record_ids=ids,
        )
    return output


class TestRecordsWithoutTextOfTheirOwn:
    @pytest.mark.parametrize("record_type", [RecordType.RELEASE.value, RecordType.ITERATION.value])
    @pytest.mark.parametrize("status", [DONE, ProgressStatus.NOT_STARTED.value, OFF])
    async def test_a_release_or_iteration_reads_as_its_fields(self, record_type: str, status: str) -> None:
        output = await _read_fieldless(_fieldless_graph(status, recordType=record_type), [PR_ID])

        assert output.success is True and output.error_code is None
        assert f"Name: {MILESTONE}" in output.data and "* Target date:" in output.data
        assert "release or iteration" in output.data
        assert "not available" not in output.data and "not indexed" not in output.data

    async def test_a_folder_reads_as_its_fields(self) -> None:
        output = await _read_fieldless(_fieldless_graph(recordType="FILE", isFile=False), [PR_ID])

        assert output.success is True
        assert f"Name: {MILESTONE}" in output.data and "it is a folder" in output.data

    async def test_one_the_turn_already_holds_as_graph_metadata_reads_the_same(self) -> None:
        graph = _fieldless_graph()
        held = {"vr-pr": {
            "id": PR_ID, "recordName": MILESTONE, "recordType": RecordType.RELEASE.value, "virtualRecordId": "vr-pr",
            "connectorId": "gh-1",
        }}

        async def nothing_stored(vrid: str, mapping: dict[str, Any], *_a: Any, **_kw: Any) -> None:  # noqa: ANN401
            mapping[vrid] = None

        with patch("app.utils.fetch_full_record.BlobStorage", MagicMock()), \
                patch("app.utils.fetch_full_record.get_record", side_effect=nothing_stored):
            output, _ = await execute_fetch_record(
                context=_context(graph), virtual_records=held, citation_ref_mapper=None, record_ids=[PR_ID],
            )

        assert output.success is True and "* Target date:" in output.data

    @pytest.mark.parametrize("typed", [None, RuntimeError("graph is away")])
    async def test_fields_that_could_not_be_loaded_are_not_called_the_whole_record(self, typed: object) -> None:
        graph = _fieldless_graph()
        graph.get_record_by_id = AsyncMock(side_effect=typed) if typed else AsyncMock(return_value=None)

        output = await _read_fieldless(graph, [PR_ID])

        assert output.success is True and MILESTONE in output.data
        assert "* Target date:" not in output.data
        assert "all it holds" not in output.data and "could not be loaded" in output.data

    async def test_a_missing_id_beside_it_is_still_said_to_be_missing(self) -> None:
        output = await _read_fieldless(_fieldless_graph(), [PR_ID, MISSING_ID])

        assert output.success is True and "* Target date:" in output.data
        assert f"'{MISSING_ID}': not available" in output.data

    async def test_one_the_caller_may_not_read_is_not_named(self) -> None:
        graph = _fieldless_graph(access=False)
        output = await _read_fieldless(graph, [PR_ID])

        assert output.success is False and output.error_code == "not_found"
        assert MILESTONE not in output.error
        graph.get_record_by_id.assert_not_awaited()

    @pytest.mark.parametrize("fields", [
        {"recordType": "FILE"},
        # Pushed with content, so it has text that should be there.
        {"connectorName": Connectors.CUSTOM_SOURCE.value, "storageDocumentId": "doc-1"},
    ])
    async def test_a_record_whose_text_is_gone_is_still_not_available(self, fields: dict[str, Any]) -> None:
        output = await _read_fieldless(_fieldless_graph(**fields), [PR_ID])

        assert output.success is False and output.error_code == "not_found"

    async def test_the_http_read_gives_the_fields_too(self) -> None:
        with patch("app.utils.fetch_full_record.get_record", AsyncMock()):
            body = await TestHttpRecordContent()._content(_fieldless_graph())

        assert "* Target date:" in body["content"] and "release or iteration" in body["content"]


# --- Lookup by identifier and navigate ------------------------------------------


def _match(status: str | None) -> LookupMatch:
    return LookupMatch(
        id=PR_ID, name=PR_NAME, record_type="PULL_REQUEST", connector_name="GITHUB",
        web_url=PR_URL, indexing_status=status, identifier_used=PR_URL,
        context_block=_typed_pr().to_llm_context(),
    )


class TestLookupView:
    def test_an_unindexed_match_says_it_exists_but_is_not_indexed(self) -> None:
        text = render_lookup_result(LookupResult(matches=[_match(OFF)], ambiguous=False, not_found_identifiers=[]))

        assert f"Name: {PR_NAME}" in text
        assert "exists, but its content is not indexed yet (status: AUTO_INDEX_OFF)" in text
        # A read parses it now, so the read is offered and nothing says it cannot be read.
        assert "fetch_record(record_ids=" in text
        assert "cannot be read" not in text
        assert "navigate(" in text

    def test_a_match_no_read_can_parse_offers_no_read(self) -> None:
        text = render_lookup_result(
            LookupResult(matches=[_match(ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value)], ambiguous=False,
                         not_found_identifiers=[])
        )

        assert "its content cannot be read" in text
        assert "fetch_record" not in text
        assert "navigate(" in text

    def test_an_indexed_match_is_unchanged(self) -> None:
        text = render_lookup_result(
            LookupResult(matches=[_match(ProgressStatus.COMPLETED.value)], ambiguous=False, not_found_identifiers=[])
        )

        assert "not indexed" not in text
        assert "fetch_record" in text


class TestNavigateView:
    def test_an_unindexed_record_node_says_so_and_offers_the_read(self) -> None:
        view = NavigationView(
            current=NodeRef(id=PR_ID, name=PR_NAME, node_type="record", sub_type="PULL_REQUEST", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None,
            web_url=PR_URL, indexing_status=OFF, connector="GITHUB",
            context_block=_typed_pr().to_llm_context(),
        )

        text = render_navigation_view(view, page=1)

        assert "exists, but its content is not indexed yet (status: AUTO_INDEX_OFF)" in text
        assert "fetch_record(record_ids=" in text
        assert "cannot be read" not in text

    def test_without_a_context_block_the_header_still_says_so(self) -> None:
        """The typed record failed to load, so only the identity header shows."""
        view = NavigationView(
            current=NodeRef(id=PR_ID, name=PR_NAME, node_type="record", sub_type="PULL_REQUEST", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None,
            web_url=PR_URL, indexing_status=OFF, connector="GITHUB",
            context_block=None,
        )

        text = render_navigation_view(view, page=1)

        assert f"URL: {PR_URL}" in text
        assert "exists, but its content is not indexed yet (status: AUTO_INDEX_OFF)" in text
        assert "Indexed:" not in text
        assert "fetch_record(record_ids=" in text

    def test_a_record_node_no_read_can_parse_offers_no_read(self) -> None:
        view = NavigationView(
            current=NodeRef(id=PR_ID, name=PR_NAME, node_type="record", sub_type="PULL_REQUEST", is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None,
            web_url=PR_URL, indexing_status=ProgressStatus.PASSWORD_PROTECTED.value, connector="GITHUB",
            context_block=_typed_pr().to_llm_context(),
        )

        text = render_navigation_view(view, page=1)

        assert "password-protected" in text
        assert "fetch_record" not in text

    def test_a_folder_node_with_indexing_off_offers_no_read(self) -> None:
        view = NavigationView(
            current=NodeRef(id=PR_ID, name="Specs", node_type="folder", sub_type=None, is_record=True),
            breadcrumbs=[], rows=[], related=[], pagination=None,
            web_url=PR_URL, indexing_status=OFF, connector="CONFLUENCE",
        )

        text = render_navigation_view(view, page=1)

        assert "it is a folder" in text
        assert "fetch_record" not in text


def test_a_password_protected_record_is_described_as_such() -> None:
    from app.utils.not_indexed import not_indexed_note

    note = not_indexed_note("PASSWORD_PROTECTED")

    assert "password-protected" in note
    assert "status: PASSWORD_PROTECTED" in note


@pytest.mark.parametrize("status", sorted(READABLE_ON_REQUEST))
def test_where_a_record_is_listed_a_status_a_read_parses_is_called_readable(status: str) -> None:
    """Told "cannot be read" in a search or lookup result, the model answered from the name or
    from memory instead of reading the record, which a read would have parsed on the spot."""
    note = not_indexed_note(status, listing=True)

    assert f"(status: {status})" in note
    assert "knowledgegraph__fetch_record" in note
    assert "cannot be read" not in note


@pytest.mark.parametrize("status", [
    ProgressStatus.PASSWORD_PROTECTED.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value,
    ProgressStatus.EMPTY.value, "FOLDER", "CHAT_CONTENT", None,
])
def test_where_a_record_is_listed_a_status_no_read_parses_still_cannot_be_read(status: str | None) -> None:
    assert "its content cannot be read" in not_indexed_note(status, listing=True)


def test_a_read_that_returned_no_content_still_says_it_cannot_be_read() -> None:
    """The read paths (fetch_record, the REST content route) keep the plain note: the read was the attempt."""
    assert "its content cannot be read" in not_indexed_note(OFF)
    assert "being prepared" in not_indexed_note(OFF, preparing="waiting", listing=True)


def test_the_note_and_the_on_demand_parse_agree_on_what_a_read_parses() -> None:
    from app.modules.pipeline.parse_now import ELIGIBLE_STATUSES

    assert ELIGIBLE_STATUSES == READABLE_ON_REQUEST


def test_a_folder_found_by_lookup_offers_no_read() -> None:
    from app.agents.actions.knowledge_graph.resolver import _record_to_match

    folder = {"id": PR_ID, "recordName": "Specs", "indexingStatus": OFF, "isFile": False}
    match = _record_to_match(folder, "Specs")
    text = render_lookup_result(LookupResult(matches=[match], ambiguous=False, not_found_identifiers=[]))

    assert "it is a folder" in text
    assert "fetch_record" not in text
