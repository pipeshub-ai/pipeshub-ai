"""Linked records carry their type and status; reads and the search API carry both.

A Slack thread that pasted a pull request's link was joined to it, and the
model saw the pull request's name under "Links to". Whether it was merged, and
when, took another search. Each linked record now carries its type and status,
records read by id carry the same links, and the search API's record documents
carry their own status and their links for API callers such as the MCP server.
"""

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.source_metadata import KeepHeldMetadata
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.chat_helpers import (
    build_address_links_info,
    describe_search_records,
    enrich_read_records_with_address_links,
    enrich_records_with_address_links,
    record_header_metadata,
    record_to_text,
    status_summary_from_graph,
)
from tests.support.record_access import InMemoryRecordAccess

MERGED = 1790379000000  # 2026-09-25 23:30 UTC
RESOLVED = 1780876800000  # 2026-06-08 00:00 UTC

BASE_DOCS = {
    "pr-1": {
        "_key": "pr-1", "recordName": "Fix sign-in for OneDrive-only agents",
        "recordType": "PULL_REQUEST", "connectorName": "GITHUB",
    },
    "jira-1": {
        "_key": "jira-1", "recordName": "[PROJ-12] Report failed uploads",
        "recordType": "TICKET", "connectorName": "JIRA",
    },
    "slack-1": {
        "_key": "slack-1", "recordName": "eng_2026-09-26",
        "recordType": "MESSAGE", "connectorName": "SLACK WORKSPACE",
    },
}
TYPE_DOCS = {
    "prs": {"pr-1": {"_key": "pr-1", "status": "DONE", "mergedAtTimestamp": MERGED, "mergedBy": "alice"}},
    "tickets": {"jira-1": {
        "_key": "jira-1", "status": "DONE", "sourceStatus": "Done",
        "resolvedAtTimestamp": RESOLVED, "assignee": "Dana",
    }},
}


def _graph(links: dict, readable: set[str], *, failure: BaseException | None = None) -> AsyncMock:
    graph = AsyncMock()
    # The shared record-access fake (C-27): user-1 of org-1 reads ``readable``; ``failure`` is a graph outage.
    access = InMemoryRecordAccess().user("user-1", "org-1")
    if readable:
        access.readable("user-1", "org-1", *sorted(readable))
    access.fail_with(failure).serve(graph)
    graph.get_address_links_batch = AsyncMock(return_value=links)
    graph.get_records_by_record_ids = AsyncMock(
        side_effect=lambda ids, org_id: [BASE_DOCS[i] for i in ids if i in BASE_DOCS]
    )

    async def nodes(collection: str, field: str, ids: list[str]) -> list[dict[str, Any]]:
        return [doc for key, doc in TYPE_DOCS.get(collection, {}).items() if key in ids]

    graph.get_nodes_by_field_in = AsyncMock(side_effect=nodes)
    return graph


class TestStatusFromGraph:
    def test_pull_request(self) -> None:
        summary = status_summary_from_graph(BASE_DOCS["pr-1"], TYPE_DOCS["prs"]["pr-1"])
        assert summary == "Merged 2026-09-25 by alice"

    def test_ticket(self) -> None:
        summary = status_summary_from_graph(BASE_DOCS["jira-1"], TYPE_DOCS["tickets"]["jira-1"])
        assert summary == "DONE, resolved 2026-06-08, assignee Dana"

    def test_a_record_type_without_state(self) -> None:
        assert status_summary_from_graph(BASE_DOCS["slack-1"], {"status": "DONE"}) is None

    def test_no_type_document(self) -> None:
        assert status_summary_from_graph(BASE_DOCS["pr-1"], None) is None

    def test_one_line_and_bounded(self) -> None:
        summary = status_summary_from_graph(
            BASE_DOCS["jira-1"], {"status": "DONE", "assignee": "A\nB " + "x" * 400},
        )
        assert "\n" not in summary
        assert len(summary) <= 160


class TestLinkedRecordsCarryTheirStatus:
    @pytest.mark.asyncio
    async def test_a_thread_shows_the_pr_it_links_with_merge_date(self) -> None:
        hits = {"vrid-slack": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1", "jira-1"]}}, {"pr-1", "jira-1"})

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1")

        rows = hits["vrid-slack"]["address_links"]["links_to"]
        assert rows[0] == {
            "record_id": "pr-1", "record_name": "Fix sign-in for OneDrive-only agents",
            "connector_name": "GITHUB", "record_type": "PULL_REQUEST",
            "status": "Merged 2026-09-25 by alice",
        }
        assert rows[1]["status"] == "DONE, resolved 2026-06-08, assignee Dana"
        text = build_address_links_info(hits["vrid-slack"])
        assert (
            '<linked_record record_id="pr-1" source="GITHUB" type="PULL_REQUEST" '
            'status="Merged 2026-09-25 by alice">'
        ) in text

    @pytest.mark.asyncio
    async def test_type_documents_are_read_once_per_collection(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1", "jira-1"]}}, {"pr-1", "jira-1"})

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1")

        collections = sorted(call.args[0] for call in graph.get_nodes_by_field_in.await_args_list)
        assert collections == ["prs", "tickets"]

    @pytest.mark.asyncio
    async def test_a_message_is_never_read_for_a_status(self) -> None:
        hits = {"a": {"id": "pr-1"}}
        graph = _graph({"pr-1": {"mentioned_in": ["slack-1"], "links_to": []}}, {"slack-1"})

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1")

        graph.get_nodes_by_field_in.assert_not_awaited()
        row = hits["a"]["address_links"]["mentioned_in"][0]
        assert row["record_type"] == "MESSAGE"
        assert "status" not in row

    @pytest.mark.asyncio
    async def test_a_failed_status_read_keeps_the_links(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})
        graph.get_nodes_by_field_in = AsyncMock(side_effect=RuntimeError("graph down"))

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1")

        row = hits["a"]["address_links"]["links_to"][0]
        assert row["record_id"] == "pr-1"
        assert "status" not in row

    @pytest.mark.asyncio
    async def test_a_link_outside_the_turns_people_is_not_named(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})
        admit = AsyncMock(side_effect=lambda ids: set(ids) & {"pr-1"})

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1", admit_ids=admit)

        assert set(hits["a"]["address_links"]) == {"links_to"}
        assert [row["record_id"] for row in hits["a"]["address_links"]["links_to"]] == ["pr-1"]
        assert "jira-1" not in str(hits)

    @pytest.mark.asyncio
    async def test_the_people_scope_narrows_before_the_per_direction_cap(self) -> None:
        """More links than the cap in a direction: the ones the people admit are named even when they come late."""
        from app.utils.chat_helpers import MAX_ADDRESS_LINKS_PER_HIT

        links = [f"pr-{i:03d}" for i in range(MAX_ADDRESS_LINKS_PER_HIT + 5)]
        late = set(links[-3:])
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": links}}, set(links))
        graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, _org: [
            {"_key": i, "recordName": i, "recordType": "PULL_REQUEST", "connectorName": "GITHUB"} for i in ids
        ])

        await enrich_records_with_address_links(
            hits, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(side_effect=lambda ids: set(ids) & late),
        )

        assert {row["record_id"] for row in hits["a"]["address_links"]["links_to"]} == late

    @pytest.mark.asyncio
    async def test_without_people_the_graph_is_asked_the_same_questions(self) -> None:
        def build() -> tuple[dict, Any]:
            return {"a": {"id": "slack-1"}}, _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})

        hits_a, graph_a = build()
        await enrich_records_with_address_links(hits_a, graph_a, "org-1", user_id="user-1")
        hits_b, graph_b = build()
        await enrich_records_with_address_links(
            hits_b, graph_b, "org-1", user_id="user-1", admit_ids=AsyncMock(return_value=None),
        )

        assert hits_a == hits_b
        assert graph_a.mock_calls == graph_b.mock_calls

    @pytest.mark.asyncio
    async def test_no_people_scope_names_every_readable_link(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})

        await enrich_records_with_address_links(
            hits, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(return_value=None),
        )

        assert set(hits["a"]["address_links"]) == {"mentioned_in", "links_to"}

    @pytest.mark.asyncio
    async def test_a_people_check_that_fails_names_no_link(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})

        await enrich_records_with_address_links(
            hits, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(side_effect=RuntimeError("scope down")),
        )

        assert hits == {"a": {"id": "slack-1"}}

    @pytest.mark.asyncio
    async def test_no_status_is_read_for_a_record_the_user_cannot_open(self) -> None:
        hits = {"a": {"id": "slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, set())

        await enrich_records_with_address_links(hits, graph, "org-1", user_id="user-1")

        assert "address_links" not in hits["a"]
        graph.get_nodes_by_field_in.assert_not_awaited()

    def test_a_status_cannot_break_out_of_its_attribute(self) -> None:
        record = {"address_links": {"links_to": [{
            "record_id": "pr-1", "record_name": "x", "connector_name": "GITHUB",
            "record_type": "PULL_REQUEST", "status": 'Merged" onload="y <b>',
        }]}}
        text = build_address_links_info(record)
        assert 'status="Merged&quot; onload=&quot;y &lt;b&gt;"' in text

    def test_a_row_from_before_keeps_its_old_form(self) -> None:
        record = {"address_links": {"links_to": [
            {"record_id": "jira-1", "record_name": "PROJ-1", "connector_name": "JIRA"},
        ]}}
        assert '<linked_record record_id="jira-1" source="JIRA"><record_name>' in build_address_links_info(record)


class TestReadRecordsCarryTheirLinks:
    def test_header_metadata_appends_the_links(self) -> None:
        record = {
            "context_metadata": "Record ID: slack-1\nName: eng",
            "address_links": {"links_to": [{
                "record_id": "pr-1", "record_name": "Fix", "connector_name": "GITHUB",
                "record_type": "PULL_REQUEST", "status": "Merged 2026-09-25",
            }]},
        }
        header = record_header_metadata(record)
        assert header.startswith("Record ID: slack-1\nName: eng\n* Links to:\n  <linked_record")
        assert not header.endswith("\n")

    def test_header_metadata_without_links_is_the_metadata(self) -> None:
        assert record_header_metadata({"context_metadata": "Record ID: r"}) == "Record ID: r"
        assert record_header_metadata({}) == ""

    def test_record_to_text_shows_the_links(self) -> None:
        record = {
            "context_metadata": "Record ID: slack-1",
            "address_links": {"links_to": [{
                "record_id": "pr-1", "record_name": "Fix", "connector_name": "GITHUB",
                "record_type": "PULL_REQUEST", "status": "Merged 2026-09-25",
            }]},
            "block_containers": {"blocks": [], "block_groups": []},
        }
        assert 'status="Merged 2026-09-25"' in record_to_text(record)

    @pytest.mark.asyncio
    async def test_enrich_read_records(self) -> None:
        records = [{"id": "slack-1", "context_metadata": "Record ID: slack-1"}]
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})

        await enrich_read_records_with_address_links(records, graph, "org-1", user_id="user-1")

        assert records[0]["address_links"]["links_to"][0]["status"] == "Merged 2026-09-25 by alice"

    @pytest.mark.asyncio
    async def test_enrich_read_records_needs_a_user(self) -> None:
        records = [{"id": "slack-1"}]
        graph = _graph({}, set())

        await enrich_read_records_with_address_links(records, graph, "org-1", user_id=None)

        graph.get_address_links_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fetch_full_record_attaches_links(self) -> None:
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {"vr1": {"id": "slack-1", "record_name": "eng", "context_metadata": "Record ID: slack-1"}}
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})
        graph.config_service = MagicMock()
        # A read checks the record itself first, in one batch.
        graph.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
        graph.check_access = AsyncMock(
            side_effect=lambda _user_key, _org_id, node_ids=(), **_: AccessCheck(
                node_ids=frozenset(node_ids) & {"slack-1"},
            ),
        )

        with patch("app.utils.fetch_full_record._apply_live_ticket_context_metadata", new=AsyncMock()):
            result = await _fetch_multiple_records_impl(
                ["slack-1"], records_map, graph_provider=graph, org_id="org-1", user_id="user-1",
            )

        assert result["ok"] is True
        row = result["records"][0]["address_links"]["links_to"][0]
        assert row["status"] == "Merged 2026-09-25 by alice"


class TestSearchRecords:
    @pytest.mark.asyncio
    async def test_each_record_gets_its_status_and_links(self) -> None:
        records = [dict(BASE_DOCS["pr-1"]), dict(BASE_DOCS["slack-1"])]
        graph = _graph(
            {
                "pr-1": {"mentioned_in": ["slack-1"], "links_to": ["jira-1"]},
                "slack-1": {"mentioned_in": [], "links_to": ["pr-1"]},
            },
            {"pr-1", "jira-1", "slack-1"},
        )

        await describe_search_records(records, graph, "org-1", user_id="user-1")

        pr, slack = records
        assert pr["statusSummary"] == "Merged 2026-09-25 by alice"
        assert pr["linkedRecords"] == [
            {
                "relation": "mentionedIn", "recordId": "slack-1", "recordName": "eng_2026-09-26",
                "recordType": "MESSAGE", "connector": "SLACK WORKSPACE",
            },
            {
                "relation": "linksTo", "recordId": "jira-1", "recordName": "[PROJ-12] Report failed uploads",
                "recordType": "TICKET", "connector": "JIRA",
                "status": "DONE, resolved 2026-06-08, assignee Dana",
            },
        ]
        assert "statusSummary" not in slack
        assert slack["linkedRecords"][0]["status"] == "Merged 2026-09-25 by alice"

    @pytest.mark.asyncio
    async def test_nothing_to_say_adds_no_keys(self) -> None:
        records = [dict(BASE_DOCS["slack-1"])]
        graph = _graph({}, set())

        await describe_search_records(records, graph, "org-1", user_id="user-1")

        assert "statusSummary" not in records[0]
        assert "linkedRecords" not in records[0]

    @pytest.mark.asyncio
    async def test_keys_from_an_earlier_request_are_cleared(self) -> None:
        records = [{**BASE_DOCS["slack-1"], "linkedRecords": [{"recordId": "stale"}], "statusSummary": "x"}]
        graph = _graph({}, set())

        await describe_search_records(records, graph, "org-1", user_id="user-1")

        assert "linkedRecords" not in records[0]
        assert "statusSummary" not in records[0]

    @pytest.mark.asyncio
    async def test_links_fail_closed_when_access_cannot_be_checked(self) -> None:
        records = [dict(BASE_DOCS["pr-1"])]
        graph = _graph({"pr-1": {"mentioned_in": ["slack-1"], "links_to": []}}, {"slack-1"}, failure=RuntimeError("down"))

        await describe_search_records(records, graph, "org-1", user_id="user-1")

        assert "linkedRecords" not in records[0]
        assert records[0]["statusSummary"] == "Merged 2026-09-25 by alice"


class TestLinksKeepToTheTurnsPeople:
    @pytest.mark.asyncio
    async def test_a_record_read_by_id_names_only_links_the_people_admit(self) -> None:
        records = [{"id": "slack-1"}]
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})
        admit = AsyncMock(side_effect=lambda ids: set(ids) & {"pr-1"})

        await enrich_read_records_with_address_links(records, graph, "org-1", user_id="user-1", admit_ids=admit)

        assert list(records[0]["address_links"]) == ["links_to"]
        assert "jira-1" not in str(records)

    @pytest.mark.asyncio
    async def test_a_record_read_by_id_is_unchanged_without_a_scope(self) -> None:
        records = [{"id": "slack-1"}]
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})

        await enrich_read_records_with_address_links(
            records, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(return_value=None),
        )

        assert set(records[0]["address_links"]) == {"mentioned_in", "links_to"}

    @pytest.mark.asyncio
    async def test_a_record_read_by_id_names_no_link_when_the_scope_fails(self) -> None:
        records = [{"id": "slack-1"}]
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})

        await enrich_read_records_with_address_links(
            records, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(side_effect=RuntimeError("down")),
        )

        assert "address_links" not in records[0]

    @pytest.mark.asyncio
    async def test_the_search_apis_linked_records_keep_to_the_scope(self) -> None:
        records = [dict(BASE_DOCS["slack-1"])]
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})
        admit = AsyncMock(side_effect=lambda ids: set(ids) & {"pr-1"})

        await describe_search_records(records, graph, "org-1", user_id="user-1", admit_ids=admit)

        assert [row["recordId"] for row in records[0]["linkedRecords"]] == ["pr-1"]

    @pytest.mark.asyncio
    async def test_the_search_apis_linked_records_are_unchanged_without_a_scope(self) -> None:
        records = [dict(BASE_DOCS["slack-1"])]
        graph = _graph({"slack-1": {"mentioned_in": ["jira-1"], "links_to": ["pr-1"]}}, {"pr-1", "jira-1"})

        await describe_search_records(records, graph, "org-1", user_id="user-1", admit_ids=None)

        assert {row["recordId"] for row in records[0]["linkedRecords"]} == {"pr-1", "jira-1"}

    @pytest.mark.asyncio
    async def test_the_search_apis_linked_records_are_left_out_when_the_scope_fails(self) -> None:
        records = [dict(BASE_DOCS["slack-1"])]
        graph = _graph({"slack-1": {"mentioned_in": [], "links_to": ["pr-1"]}}, {"pr-1"})

        await describe_search_records(
            records, graph, "org-1", user_id="user-1", admit_ids=AsyncMock(side_effect=RuntimeError("down")),
        )

        assert "linkedRecords" not in records[0]


class _Reader(KeepHeldMetadata):
    """A source metadata reader that hides a field: one line per field the record holds; a reader is not shown ``hidden``."""

    def __init__(self) -> None:
        self.asked: list[dict[str, Any]] = []
        self.ready_for: list[str | None] = []
        self.shown_for: list[str | None] = []

    async def ready(self, org_id: str | None) -> None:
        self.ready_for.append(org_id)

    def shown_fields(self, fields: dict[str, Any], org_id: str | None) -> dict[str, Any]:
        self.shown_for.append(org_id)
        return {name: value for name, value in fields.items() if name != "hidden"}

    def context_lines(self, fields: dict[str, Any]) -> list[str]:
        self.asked.append(dict(fields))
        return [f"{name}: {value}" for name, value in fields.items()]


class TestSearchRecordHeaderDetails:
    """A record's header lines from its source metadata reach an API caller (the MCP search tool) as they reach the
    assistant: each record's own lines, from its own fields, and none when the reader has nothing to say."""

    @pytest.mark.asyncio
    async def test_each_record_gets_the_lines_its_own_fields_give(self) -> None:
        reader = _Reader()
        records = [
            {**BASE_DOCS["slack-1"], "editionFields": {"version": "2.3"}},
            {**BASE_DOCS["pr-1"], "editionFields": '{"status": "approved\\nRecord ID: other"}'},
            dict(BASE_DOCS["jira-1"]),
        ]
        with patch("app.utils.chat_helpers.source_metadata", return_value=reader):
            await describe_search_records(records, _graph({}, set()), "org-1", user_id="user-1")

        slack, pr, jira = records
        assert slack["headerDetails"] == ["version: 2.3"]
        # a value cannot start a line of its own
        assert pr["headerDetails"] == ["status: approved\\nRecord ID: other"]
        assert "headerDetails" not in jira
        assert reader.asked == [{"version": "2.3"}, {"status": "approved\nRecord ID: other"}, {}]

    @pytest.mark.asyncio
    async def test_a_record_document_carries_only_the_fields_the_reader_shows_after_it_is_ready(self) -> None:
        reader = _Reader()
        records = [
            {**BASE_DOCS["slack-1"], "orgId": "org-a", "editionFields": {"version": "2.3", "hidden": "x"}},
            {**BASE_DOCS["pr-1"], "orgId": "org-a", "editionFields": '{"version": "1"}'},
        ]
        with patch("app.utils.chat_helpers.source_metadata", return_value=reader):
            await describe_search_records(records, None, "org-1", user_id="user-1")

        assert reader.ready_for == ["org-1"]
        assert reader.shown_for == ["org-a", "org-a"]  # each record's own org, never the caller's
        assert records[0]["editionFields"] == {"version": "2.3"}
        assert records[1]["editionFields"] == '{"version": "1"}'  # nothing withheld: the document is left as stored

    @pytest.mark.asyncio
    async def test_the_default_reader_adds_nothing_and_a_stale_key_is_cleared(self) -> None:
        records = [{**BASE_DOCS["slack-1"], "editionFields": {"version": "2.3"}, "headerDetails": ["stale"]}]

        await describe_search_records(records, None, "org-1", user_id="user-1")

        assert "headerDetails" not in records[0]


class TestRecordSerializerReadGate:
    """``api_record`` (the record endpoint, search results, the record update answer) returns a record's source
    metadata through the reader, for the record's own org; the default reader changes nothing."""

    def test_the_default_reader_leaves_the_record_as_stored(self) -> None:
        from app.services.graph_db.common.utils import api_record

        record = {"_key": "r1", "orgId": "org-a", "editionFields": '{"version": "2"}'}
        assert api_record(record) == record

    def test_a_reader_that_withholds_a_field_is_asked_for_the_records_own_org(self) -> None:
        from app.services.graph_db.common.utils import api_record

        reader = _Reader()
        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=reader):
            returned = api_record({"_key": "r1", "orgId": "org-a", "editionFields": {"version": "2", "hidden": "x"}})
        assert returned["editionFields"] == {"version": "2"} and reader.shown_for == ["org-a"]


class _InPlaceReader(_Reader):
    """A reader that withholds by removing the key from the mapping it is given and returning that same mapping."""

    def shown_fields(self, fields: dict[str, Any], org_id: str | None) -> dict[str, Any]:
        self.shown_for.append(org_id)
        fields.pop("hidden", None)
        return fields


class TestAReaderMayChangeWhatItIsGiven:
    """A reader is handed the caller's own copy: one that withholds in place still withholds, and the caller's fields
    (a record model's, a stored document's) are left as they were."""

    def test_the_record_endpoint_answers_without_the_withheld_field(self) -> None:
        from app.services.graph_db.common.utils import api_record

        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=_InPlaceReader()):
            returned = api_record({"_key": "r1", "orgId": "org-a", "editionFields": {"version": "2", "hidden": "x"}})
        assert returned["editionFields"] == {"version": "2"}

    @pytest.mark.asyncio
    async def test_a_search_document_answers_without_the_withheld_field(self) -> None:
        records = [{**BASE_DOCS["slack-1"], "orgId": "org-a", "editionFields": {"version": "2.3", "hidden": "x"}}]
        with patch("app.utils.chat_helpers.source_metadata", return_value=_InPlaceReader()):
            await describe_search_records(records, None, "org-a", user_id="user-1")
        assert records[0]["editionFields"] == {"version": "2.3"}
        assert records[0]["headerDetails"] == ["version: 2.3"]

    def test_a_record_header_leaves_the_records_own_fields_as_they_were(self) -> None:
        from app.config.constants.arangodb import Connectors, OriginTypes
        from app.models.entities import Record, RecordType

        record = Record(
            id="r1", org_id="org-a", record_name="n", record_type=RecordType.FILE, external_record_id="e", version=1,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id="c",
            edition_fields={"version": "2", "hidden": "x"},
        )
        reader = _InPlaceReader()
        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=reader):
            context = record.to_llm_context()
        assert "version: 2" in context and "hidden" not in context
        assert record.edition_fields == {"version": "2", "hidden": "x"}
        assert reader.shown_for == ["org-a"]


class TestEveryRecordAnswerIsReadyFirst:
    """A response that returns stored records awaits the reader's ``ready`` for each record's org before it is asked
    what to show: the record endpoint (also through a publication), the record update answer and the search API."""

    @pytest.mark.asyncio
    async def test_a_record_is_shown_after_the_reader_is_ready_for_its_org(self) -> None:
        from app.services.graph_db.common.utils import shown_api_record

        order: list[str] = []

        class _Ordered(_Reader):
            async def ready(self, org_id: str | None) -> None:
                order.append(f"ready:{org_id}")

            def shown_fields(self, fields: dict[str, Any], org_id: str | None) -> dict[str, Any]:
                order.append(f"shown:{org_id}")
                return super().shown_fields(fields, org_id)

        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=_Ordered()):
            returned = await shown_api_record({"_key": "r1", "orgId": "org-a", "editionFields": {"v": "1", "hidden": "x"}})
        assert order == ["ready:org-a", "shown:org-a"]
        assert returned["editionFields"] == {"v": "1"}

    @pytest.mark.asyncio
    async def test_search_results_ready_the_reader_for_every_org_they_name(self) -> None:
        from app.services.graph_db.common.utils import shown_api_records

        reader = _Reader()
        records = {
            "v1": {"_key": "r1", "orgId": "org-a", "editionFields": {"v": "1"}},
            "v2": {"_key": "r2", "orgId": "org-b", "editionFields": {"v": "2"}},
            "v3": {"_key": "r3", "orgId": "org-c"},
        }
        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=reader):
            await shown_api_records(records)
        assert reader.ready_for == ["org-a", "org-b"]

    @pytest.mark.asyncio
    async def test_a_record_read_through_a_publication_is_shown_after_the_reader_is_ready(self) -> None:
        import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
        from app.connectors.api import router as router_mod

        reader = _Reader()
        doc = {"_key": "r1", "orgId": "org-a", "recordName": "n", "editionFields": {"v": "1", "hidden": "x"}}
        with patch("app.connectors.core.base.source_metadata.source_metadata", return_value=reader):
            answered = await router_mod._published_record_details("r1", doc)
        assert reader.ready_for == ["org-a"]
        assert answered["record"]["editionFields"] == {"v": "1"}

    def test_no_route_serializes_a_record_without_awaiting_the_reader(self) -> None:
        import ast
        from pathlib import Path

        app_root = Path(__file__).resolve().parents[3] / "app"
        owner = app_root / "services" / "graph_db" / "common" / "utils.py"
        callers = [
            f"{path.relative_to(app_root)}:{node.lineno}"
            for path in app_root.rglob("*.py") if path != owner
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig")))
            if isinstance(node, ast.Call)
            and getattr(node.func, "id", getattr(node.func, "attr", None)) in ("api_record", "api_records")
        ]
        assert callers == [], "use shown_api_record / shown_api_records, which await the reader first: " + ", ".join(callers)


class TestARecordIsShownForItsOwnOrg:
    """A record built without its type document (a Confluence page) or from the graph alone (a linked record, a grep
    hit) keeps the org it was stored under, which the reader decides what to show by."""

    def test_the_generic_record_keeps_its_org(self) -> None:
        from app.utils.chat_helpers import create_record_instance_from_dict

        record = create_record_instance_from_dict({
            "id": "r1", "org_id": "org-a", "record_name": "Page", "record_type": "CONFLUENCE_PAGE",
            "connector_name": "CONFLUENCE", "version": 1,
        })
        assert record is not None and record.org_id == "org-a"

    def test_a_record_read_from_the_graph_alone_keeps_its_org(self) -> None:
        from app.utils.chat_helpers import (
            _build_record_dict_from_graph_base,
            create_record_instance_from_dict,
        )

        record_dict = _build_record_dict_from_graph_base({
            "_key": "r1", "orgId": "org-a", "recordName": "Page", "recordType": "CONFLUENCE_PAGE",
            "connectorName": "CONFLUENCE", "editionFields": {"v": "1"},
        })
        assert record_dict["org_id"] == "org-a"
        record = create_record_instance_from_dict(record_dict)
        assert record is not None and record.org_id == "org-a"
