"""In per-user mode a database's table keeps only its columns, so a row's page is where its values are
read. These run the real connector against a fake Notion and count its requests."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors, OriginTypes, ProgressStatus
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.notion.connector import NotionConnector
from app.connectors.sources.notion.per_user import UserConnection, acting_as
from app.connectors.sources.notion.row_properties import ROW_FORMAT, row_mark_of
from app.models.entities import RecordType, WebpageRecord
from app.services.graph_db.common.record_visibility import indexed_copy_fields
from app.sources.client.notion.notion import NotionClient, NotionRESTClientViaToken
from app.sources.external.notion.notion import NotionDataSource

_EDITED = "2026-01-02T03:04:00.000Z"
_PAGE_ID = "row-1"
_DS_ID = "ds-1"
_OTHER = "Roadmap"


_NOT_SHOWN = "Some columns are not shown here; open the page in Notion to see them."


def _text(value: str) -> dict:
    return {"type": "text", "plain_text": value, "text": {"content": value}}


def _people(count: int) -> list[dict]:
    return [{"object": "user", "id": f"u{i}"} for i in range(count)]


def _properties(**overrides: dict) -> dict:
    """As a page object sends them: in no particular order."""
    properties = {
        "Renewal date": {"id": "d", "type": "date", "date": {"start": "2027-03-01", "end": None}},
        "Name": {"id": "title", "type": "title", "title": [_text("Acme")]},
        "Severity": {"id": "s", "type": "select", "select": {"name": "Sev 2"}},
        "Head count": {"id": "n", "type": "number", "number": 40},
        "SLA breached": {"id": "c", "type": "checkbox", "checkbox": False},
        "Owner": {"id": "p", "type": "people", "people": _people(1)},
        "Notes": {"id": "t", "type": "rich_text", "rich_text": []},
        "Account": {"id": "r", "type": "relation", "relation": [{"id": "p9-page"}], "has_more": False},
        "Account tier": {"id": "o", "type": "rollup", "rollup": {
            "type": "array", "array": [{"type": "title", "title": [_text(_OTHER)]}]}},
        "Summary": {"id": "f", "type": "formula", "formula": {"type": "string", "string": f"{_OTHER} tier 1"}},
        "Sign off": {"id": "b", "type": "button", "button": {}},
    }
    properties.update(overrides)
    return properties


_SCHEMA = [
    ("Name", "title"), ("Renewal date", "date"), ("Severity", "select"), ("Head count", "number"),
    ("SLA breached", "checkbox"), ("Owner", "people"), ("Notes", "rich_text"), ("Account", "relation"),
    ("Account tier", "rollup"), ("Summary", "formula"), ("Sign off", "button"),
]


def _page(properties: dict | None = None, parent: str = "data_source_id", page_id: str = _PAGE_ID) -> dict:
    return {
        "object": "page", "id": page_id, "last_edited_time": _EDITED, "created_time": _EDITED,
        "url": f"https://notion.so/{page_id}", "parent": {"type": parent, parent: _DS_ID},
        "properties": _properties() if properties is None else properties,
    }


class _Notion:
    def __init__(self, page: dict | None = None) -> None:
        self.page = page or _page()
        self.schema = _SCHEMA
        self.property_items: list[dict] | None = None
        self.page_status = 200
        self.schema_status = 200
        self.requests: Counter = Counter()

    def answer(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.removeprefix("/v1/").split("/")
        empty = {"object": "list", "results": [], "has_more": False}
        if parts[0] == "pages" and len(parts) == 2:
            self.requests["page"] += 1
            return httpx.Response(self.page_status, json=self.page)
        if parts[0] == "pages":
            self.requests["property_item"] += 1
            if self.property_items is None:
                return httpx.Response(500, json={"message": "boom"})
            return httpx.Response(200, json={"object": "list", "results": self.property_items, "has_more": False})
        if parts[0] == "data_sources" and len(parts) == 2:
            self.requests["data_source"] += 1
            schema = {name: {"type": kind} for name, kind in self.schema}
            return httpx.Response(self.schema_status, json={"object": "data_source", "properties": schema})
        self.requests["comments" if parts[0] == "comments" else parts[0]] += 1
        return httpx.Response(200, json=empty)


def _connector(notion: _Notion, *, per_user: bool = True) -> NotionConnector:
    processor = MagicMock()
    processor.org_id = "org-1"
    for name in (
        "get_record_by_external_id", "get_user_by_source_id", "get_user_granted_records",
        "get_records_by_record_type", "add_permission_to_record", "remove_user_grants", "on_new_records",
        "get_records_by_parent",
    ):
        setattr(processor, name, AsyncMock(return_value=None))
    processor.get_records_by_parent.return_value = []
    processor.get_user_granted_records.return_value = []
    processor.get_user_by_source_id.side_effect = lambda source_user_id, **_: SimpleNamespace(
        id=f"db-{source_user_id}", full_name=f"Person {source_user_id}", email=None
    )
    processor.full_sync_running = MagicMock(return_value=False)
    connector = NotionConnector(
        logger=MagicMock(), data_entities_processor=processor, data_store_provider=MagicMock(),
        config_service=AsyncMock(), connector_id="notion-1", scope="team", created_by="admin",
    )
    client = NotionClient(NotionRESTClientViaToken("token"))
    client.get_client().client = httpx.AsyncClient(
        transport=httpx.MockTransport(notion.answer), headers=client.get_client().headers)
    connector._per_user = per_user
    connector.data_source = NotionDataSource(client)
    connector._get_fresh_datasource = AsyncMock(return_value=connector.data_source)
    connector._load_access_mode = AsyncMock(return_value=per_user)
    connector._per_user = per_user
    connector.workspace_id = "ws-1"
    return connector


def _stored(revision: str | None, record_type: RecordType = RecordType.WEBPAGE, external_id: str = _PAGE_ID,
            record_id: str = "r-1") -> SimpleNamespace:
    return SimpleNamespace(
        id=record_id, external_record_id=external_id, record_type=record_type, record_name="Acme",
        external_revision_id=revision, weburl=f"https://notion.so/{external_id}", is_placeholder=False,
        parent_external_record_id=_DS_ID, parent_record_type=None, indexing_status=None, record_group_id=None,
    )


async def _saved_revision(connector: NotionConnector, page: dict) -> str:
    rows = await connector._records_for_search_object(page, "page")
    return rows[0][0].external_revision_id


async def _saved_revision_rechecked(connector: NotionConnector, page: dict) -> str:
    rows = await connector._records_for_search_object(page, "page", recheck_comments=True)
    return rows[0][0].external_revision_id


async def _stream(connector: NotionConnector, revision: str) -> list[dict]:
    response = await connector._stream_record_once(_stored(revision))
    body = b"".join([chunk async for chunk in response.body_iterator])
    return json.loads(body)["blocks"]


async def _values(notion: _Notion) -> str:
    """The properties block of a row synced and then indexed."""
    connector = _connector(notion)
    revision = await _saved_revision(connector, notion.page)
    return (await _stream(connector, revision))[0]["data"]


class TestARowPageShowsItsValues:
    async def test_every_shown_value_is_labelled_in_column_order(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        connector._note_columns(
            {"id": _DS_ID, "properties": {n: {"type": k} for n, k in _SCHEMA}}, "data_source")
        text = (await _stream(connector, await _saved_revision(connector, notion.page)))[0]["data"]
        assert text.splitlines()[:-1] == [
            "Name: Acme", "Renewal date: 2027-03-01", "Severity: Sev 2", "Head count: 40", "SLA breached: ✗",
            "Notes: (empty)",
        ]

    async def test_other_columns_are_neither_shown_nor_named(self) -> None:
        notion = _Notion()
        text = await _values(notion)
        assert "Owner" not in text and "Person" not in text
        assert _OTHER not in text and "p9-page" not in text and "Sign off" not in text
        assert text.splitlines()[-1] == _NOT_SHOWN
        assert "Account" not in text and "Summary" not in text

    async def test_two_readers_told_different_things_get_the_same_values(self) -> None:
        other = _properties(Owner={"id": "p", "type": "people", "people": _people(3)})
        other["Account"] = {"id": "r", "type": "relation", "relation": [], "has_more": False}
        del other["Account tier"]
        assert await _values(_Notion()) == await _values(_Notion(_page(other)))

    async def test_a_cleared_row_is_read_with_its_values_before_any_sync_saw_it(self) -> None:
        # The revision is all a stored record holds: the parent Notion reports says it is a row.
        notion = _Notion()
        [first, *_] = await _stream(_connector(notion), f"{_EDITED}|view:{ROW_FORMAT}")
        assert "Name: Acme" in first["data"] and notion.requests["page"] == 1

    async def test_an_ordinary_page_that_was_not_listed_is_read_once_and_has_no_values(self) -> None:
        notion = _Notion(_page(parent="page_id"))
        assert await _stream(_connector(notion), f"{_EDITED}|view:{ROW_FORMAT}") == []
        assert notion.requests["page"] == 1 and notion.requests["data_source"] == 0

    async def test_column_names_and_values_stay_on_their_own_lines(self) -> None:
        note = {"id": "t", "type": "rich_text", "rich_text": [_text("one\nSeverity: Sev 1")]}
        forged = {"id": "x", "type": "checkbox", "checkbox": True}
        link = {"id": "y", "type": "relation", "relation": []}
        notion = _Notion(_page(_properties(Notes=note, **{"A\nOwner: nobody": forged, "B\nC": link})))
        lines = (await _values(notion)).splitlines()
        assert "Notes: one Severity: Sev 1" in lines and "A Owner: nobody: ✓" in lines
        assert lines[-1] == _NOT_SHOWN and len(lines) == 8

    @pytest.mark.parametrize(("prop", "shown"), [
        ({"type": "number", "number": 0.00001}, "0.00001"),
        ({"type": "number", "number": 2.5}, "2.5"),
        ({"type": "number", "number": 0}, "0"),
        ({"type": "rich_text", "rich_text": [_text("   ")]}, "(empty)"),
        ({"type": "date", "date": {"start": "2027-03-01T10:00:00", "end": None, "time_zone": "Asia/Kolkata"}},
         "2027-03-01T10:00:00 (Asia/Kolkata)"),
    ], ids=["small number", "number", "zero", "whitespace only", "date with a zone"])
    async def test_a_value_is_printed_as_entered(self, prop: dict, shown: str) -> None:
        notion = _Notion(_page(_properties(Extra={"id": "e", **prop})))
        assert f"Extra: {shown}" in (await _values(notion)).splitlines()

    async def test_a_column_this_token_is_not_told_about_is_not_named(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        connector._note_columns(
            {"id": _DS_ID, "properties": {n: {"type": k} for n, k in _SCHEMA}}, "data_source")
        for name in ("Account", "Account tier", "Summary", "Sign off"):
            notion.page["properties"].pop(name, None)
        text = (await _stream(connector, await _saved_revision(connector, notion.page)))[0]["data"]
        assert "Account" not in text and text.splitlines()[-1] == _NOT_SHOWN

    async def test_an_unknown_type_is_left_out(self) -> None:
        notion = _Notion(_page(_properties(Where={"id": "w", "type": "place", "place": {"name": _OTHER}})))
        text = await _values(notion)
        assert _OTHER not in text and "Where" not in text and text.splitlines()[-1] == _NOT_SHOWN

    @pytest.mark.parametrize("item", [
        {"type": "mention", "plain_text": _OTHER, "mention": {"type": "page", "page": {"id": "p9"}}},
        {"type": "mention", "plain_text": _OTHER, "mention": {"type": "database", "database": {"id": "d9"}}},
        {"type": "mention", "plain_text": "@Ann", "mention": {"type": "user", "user": {"id": "u1"}}},
        {"type": "mention", "plain_text": _OTHER},
        {"plain_text": _OTHER},
        _text("https://www.notion.so/Roadmap-0123456789abcdef0123456789abcdef"),
        _text("see acme.notion.site/Roadmap"),
        _text("notion://www.notion.so/Roadmap"),
        {**_text(_OTHER), "href": "https://notion.so/0123456789abcdef0123456789abcdef"},
        {"type": "text", "plain_text": _OTHER, "text": {"content": _OTHER,
                                                         "link": {"url": "HTTPS://NOTION.SO/x"}}},
        _text("https://www.google.com/url?q=https%3A%2F%2Fwww.notion.so%2FRoadmap"),
    ], ids=["page mention", "database mention", "person mention", "untyped mention", "item of no type",
            "address", "workspace site", "app address", "linked text", "text link", "redirect"])
    @pytest.mark.parametrize("column", ["rich_text", "title"])
    async def test_text_that_is_not_plain_typed_text_leaves_its_column_out(self, column: str, item: dict) -> None:
        name = {"rich_text": "Notes", "title": "Name"}[column]
        notion = _Notion(_page(_properties(**{name: {"id": "t", "type": column, column: [_text("see "), item]}})))
        lines = (await _values(notion)).splitlines()
        assert not any(line.startswith(f"{name}:") for line in lines)
        assert lines[-1] == _NOT_SHOWN and "Roadmap" not in "".join(lines) and "@Ann" not in "".join(lines)

    @pytest.mark.parametrize("prop", [
        {"type": "url", "url": "https://www.notion.so/Roadmap-0123456789abcdef0123456789abcdef"},
        {"type": "email", "email": "ann@acme.notion.site"},
        {"type": "phone_number", "phone_number": "notion://Roadmap"},
        {"type": "people", "people": _people(1)},
        {"type": "created_by", "created_by": {"id": "u1"}},
        {"type": "last_edited_by", "last_edited_by": {"id": "u1"}},
        {"type": "files", "files": [{"name": "Plan.pdf", "external": {"url": "https://x.test/Plan"}}]},
        {"type": "verification", "verification": {"state": "verified", "verified_by": {"id": "u1"}}},
        {"type": "relation", "relation": [{"id": "p9"}]},
        {"type": "rollup", "rollup": {"type": "number", "number": 7}},
        {"type": "formula", "formula": {"type": "string", "string": "Roadmap"}},
    ], ids=["notion url", "notion email", "notion phone", "people", "created by", "edited by", "files",
            "verification", "relation", "rollup", "formula"])
    async def test_a_value_that_is_not_shown_yet_is_left_out(self, prop: dict) -> None:
        notion = _Notion(_page(_properties(Extra={"id": "e", **prop})))
        lines = (await _values(notion)).splitlines()
        assert not any(line.startswith("Extra") for line in lines) and lines[-1] == _NOT_SHOWN
        assert "Roadmap" not in "".join(lines)

    @pytest.mark.parametrize(("prop", "shown"), [
        ({"type": "url", "url": "https://example.com/plan"}, "https://example.com/plan"),
        ({"type": "email", "email": "ann@example.com"}, "ann@example.com"),
        ({"type": "phone_number", "phone_number": "+1 555 0100"}, "+1 555 0100"),
        ({"type": "multi_select", "multi_select": [{"name": "ingest"}, {"name": "ui"}]}, "ingest, ui"),
        ({"type": "status", "status": {"name": "In progress"}}, "In progress"),
        ({"type": "unique_id", "unique_id": {"prefix": "INC", "number": 7}}, "INC-7"),
        ({"type": "created_time", "created_time": _EDITED}, _EDITED),
        ({"type": "last_edited_time", "last_edited_time": _EDITED}, _EDITED),
        ({"type": "rich_text", "rich_text": [_text("CC-42 "), {"type": "equation", "plain_text": "x^2"}]}, "CC-42 x^2"),
    ], ids=["url", "email", "phone", "multi-select", "status", "unique id", "created", "edited", "plain text"])
    async def test_a_stored_value_is_shown(self, prop: dict, shown: str) -> None:
        notion = _Notion(_page(_properties(Extra={"id": "e", **prop})))
        assert f"Extra: {shown}" in (await _values(notion)).splitlines()

    async def test_a_mention_beyond_the_first_25_items_leaves_the_column_out(self) -> None:
        notion = _Notion(_page(_properties(Notes={"id": "t", "type": "rich_text", "rich_text": [_text("a")] * 25})))
        mention = {"type": "mention", "plain_text": _OTHER, "mention": {"type": "page", "page": {"id": "p9"}}}
        notion.property_items = [
            {"object": "property_item", "type": "rich_text", "rich_text": item} for item in [_text("a")] * 25 + [mention]]
        text = await _values(notion)
        assert "Notes:" not in text and _OTHER not in text

    @pytest.mark.parametrize("prop", [
        {"type": "date", "date": {"start": None, "end": None}},
        {"type": "date", "date": {"start": None, "end": None, "time_zone": "Asia/Kolkata"}},
        {"type": "select", "select": {"name": None}},
        {"type": "status", "status": {"name": None}},
    ], ids=["date", "date with a zone", "select", "status"])
    async def test_a_value_notion_sends_as_null_is_empty(self, prop: dict) -> None:
        notion = _Notion(_page(_properties(Extra={"id": "e", **prop})))
        assert "Extra: (empty)" in (await _values(notion)).splitlines()

    @pytest.mark.parametrize("column", ["rich_text", "title"])
    async def test_text_that_cannot_be_read_past_25_items_leaves_its_column_out(self, column: str) -> None:
        # What follows may be a mention, so what was read cannot be shown either.
        name = {"rich_text": "Notes", "title": "Name"}[column]
        notion = _Notion(_page(_properties(**{name: {"id": "t", "type": column, column: [_text("a")] * 25}})))
        lines = (await _values(notion)).splitlines()
        assert notion.requests["property_item"] == 1
        assert not any(line.startswith(f"{name}:") for line in lines) and lines[-1] == _NOT_SHOWN

    async def test_a_row_that_cannot_be_read_fails_rather_than_index_without_values(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        connector._row_properties.clear()
        notion.page_status = 500
        with pytest.raises(HTTPException):
            await _stream(connector, revision)

    async def test_without_access_to_the_database_the_values_are_still_shown(self) -> None:
        notion = _Notion()
        notion.schema_status = 404
        assert "Severity: Sev 2" in await _values(notion)


class TestRequests:
    async def test_none_extra_when_the_sync_listed_the_row(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        connector._note_columns(
            {"id": _DS_ID, "properties": {n: {"type": k} for n, k in _SCHEMA}}, "data_source")
        revision = await _saved_revision(connector, notion.page)
        notion.requests.clear()
        await _stream(connector, revision)
        assert notion.requests == {"blocks": 1}

    async def test_the_next_users_walk_keeps_what_an_earlier_one_listed(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        connector.pages_sync_point = AsyncMock()
        connector.pages_sync_point.read_sync_point.return_value = None
        await connector._sync_objects_by_type("data_source")
        notion.requests.clear()
        await _stream(connector, revision)
        assert notion.requests["page"] == 0

    async def test_one_page_read_and_one_schema_read_per_database_without_the_listing(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        for attempt in (1, 2):
            connector._row_properties.clear()
            connector._sync_comments.clear()
            notion.requests.clear()
            await _stream(connector, revision)
            expected = {"page": 1, "blocks": 1, "comments": 1}  # the page's own comments, as before
            assert notion.requests == (expected | {"data_source": 1} if attempt == 1 else expected)

    async def test_an_ordinary_page_costs_nothing_extra(self) -> None:
        notion = _Notion(_page(parent="page_id"))
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        notion.requests.clear()
        assert await _stream(connector, revision) == []
        assert notion.requests == {"blocks": 1}

    async def test_a_schema_that_cannot_be_read_is_asked_for_once(self) -> None:
        notion = _Notion()
        notion.schema_status = 404
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        await _stream(connector, revision)
        connector._row_properties.clear()
        connector._sync_comments.clear()
        await _stream(connector, revision)
        assert notion.requests["data_source"] == 1

    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    async def test_a_schema_read_that_failed_for_now_is_tried_again(self, status: int) -> None:
        notion = _Notion()
        notion.schema_status = status
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        await _stream(connector, revision)
        notion.schema_status = 200
        connector._sync_comments.clear()
        text = (await _stream(connector, revision))[0]["data"]
        assert notion.requests["data_source"] == 2
        assert text.splitlines()[0] == "Name: Acme"  # the database's column order, not the page object's

    async def test_the_row_cache_is_bounded_by_size(self) -> None:
        connector = _connector(_Notion())
        size = len(json.dumps(_page()["properties"]))
        connector._ROW_CACHE_MAX_BYTES = 2 * size
        for i in range(4):
            connector._keep_row_properties(_page(page_id=f"row-{i}"), "r")
        assert list(connector._row_properties) == ["row-0", "row-1"]
        assert connector._row_properties_bytes == 2 * size

    async def test_a_cached_row_of_another_revision_is_read_again(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        revision = await _saved_revision(connector, notion.page)
        connector._row_properties[_PAGE_ID] = ("older", {}, 0)
        assert "Severity: Sev 2" in (await _stream(connector, revision))[0]["data"]
        assert notion.requests["page"] == 1


class TestTheTableSaysWhereItsRowsAre:
    async def _table(self, *, per_user: bool) -> list[dict]:
        connector = _connector(_Notion(), per_user=per_user)
        response = await connector._stream_record_once(_stored("x", RecordType.DATASOURCE, _DS_ID))
        body = b"".join([chunk async for chunk in response.body_iterator])
        return json.loads(body)

    async def test_per_user_mode_says_it_above_the_columns(self) -> None:
        container = await self._table(per_user=True)
        note, header = container["blocks"]
        assert "Each row is a separate page" in note["data"]
        assert header["data"]["cells"] == [
            "Name", "Renewal date", "Severity", "Head count", "SLA breached", "Notes"]
        group = container["block_groups"][0]
        assert group["table_metadata"]["column_names"] == header["data"]["cells"]
        assert not any(n in json.dumps(container) for n in ("Account", "Summary", "Owner", "Sign off"))
        assert container["block_groups"][0]["children"]["block_ranges"] == [{"start": 1, "end": 1}]
        assert "Each row is a separate page" in container["block_groups"][0]["data"]["table_markdown"]

    async def test_workspace_mode_is_unchanged(self) -> None:
        container = await self._table(per_user=False)
        assert "separate page" not in json.dumps(container)
        assert "Account tier" in container["blocks"][0]["data"]["cells"]


class TestWorkspaceModeIsUnchanged:
    async def test_a_row_page_gets_no_mark_and_no_values(self) -> None:
        notion = _Notion()
        connector = _connector(notion, per_user=False)
        revision = await _saved_revision(connector, notion.page)
        assert row_mark_of(revision) is None
        assert await _stream(connector, revision) == []
        assert notion.requests["page"] == 0


class TestOnlyRowsAndTablesAreMarked:
    async def test_an_ordinary_page_keeps_its_revision(self) -> None:
        notion = _Notion(_page(parent="page_id"))
        assert row_mark_of(await _saved_revision(_connector(notion), notion.page)) is None

    async def test_a_table_keeps_its_row_marker_beside_the_mark(self) -> None:
        connector = _connector(_Notion())
        data_source = {"id": _DS_ID, "object": "data_source", "last_edited_time": _EDITED,
                       "parent": {"type": "workspace"}, "title": [_text("Accounts")], "properties": {}}
        connector._get_database_parent_ref = AsyncMock(return_value=(None, None))
        rows = await connector._records_for_search_object(data_source, "data_source", rows_changed=True)
        edited, mark, changed = rows[0][0].external_revision_id.split("|")
        assert (edited, mark) == (_EDITED, f"view:{ROW_FORMAT}") and changed.startswith("rows:")


class TestAChangeIsIndexedAgain:
    async def test_the_revision_of_a_row_follows_its_edit_time_and_not_who_read_it(self) -> None:
        """Readers are told of different columns and values: the revision must not flip between them."""
        other = _properties(Owner={"id": "p", "type": "people", "people": []},
                            Severity={"id": "s", "type": "select"})
        del other["Account"]
        first, second = _Notion(), _Notion(_page(other))
        revisions = [await _saved_revision(_connector(n), n.page) for n in (first, second)]
        assert revisions[0] == revisions[1] == f"{_EDITED}|view:{ROW_FORMAT}"
        second.page["last_edited_time"] = "2026-02-01T00:00:00.000Z"
        assert await _saved_revision(_connector(second), second.page) != revisions[0]

    async def test_the_comment_digest_is_kept_beside_the_mark(self) -> None:
        notion = _Notion()
        connector = _connector(notion)
        connector._fetch_page_attachments_and_comments = AsyncMock(
            return_value=([], {_PAGE_ID: [({"id": "c1", "last_edited_time": _EDITED}, _PAGE_ID)]}))
        edited, view, comments = (await _saved_revision(connector, notion.page)).split("|")
        assert edited == _EDITED and view.startswith("view:") and comments.startswith("comments:")


class TestRecordsAlreadyIndexed:
    async def _reconcile(self, notion: _Notion, stored: list, listed: dict) -> list:
        connector = _connector(notion)
        connector._list_visible_objects = AsyncMock(side_effect=lambda kind: listed.get(kind, {}))
        connector.data_entities_processor.get_records_by_record_type.return_value = None
        connector.data_entities_processor.get_records_by_record_type.side_effect = (
            lambda _c, kind: [r for r in stored if r.record_type == kind])
        connector.data_entities_processor.get_record_by_external_id.side_effect = (
            lambda _c, external_id: next((r for r in stored if r.external_record_id == external_id), None))
        connector._save_content_records = AsyncMock()
        connector._recheck_page_comments = AsyncMock()
        connection = UserConnection(
            user_id="u1", email="a@x.com", token="t", source_user_id="n-u1", source_email="a@x.com",
            workspace_id="ws-1", connected_at=1)
        with acting_as(connection):
            await connector._reconcile_user_view(connection, SimpleNamespace(id="user-node"))
        return [
            (record.external_record_id, record.external_revision_id)
            for call in connector._save_content_records.await_args_list for record, _ in call.args[0]
        ]

    async def test_everything_saved_in_an_older_view_is_saved_once_more(self) -> None:
        notion = _Notion()
        row, plain = _page(), _page(parent="page_id", page_id="plain")
        data_source = {"id": _DS_ID, "object": "data_source", "last_edited_time": _EDITED,
                       "parent": {"type": "workspace"}, "title": [_text("Accounts")], "properties": {}}
        listed = {"page": {_PAGE_ID: row, "plain": plain}, "data_source": {_DS_ID: data_source}}
        old = [_stored(_EDITED), _stored(_EDITED, external_id="plain", record_id="r-2"),
               _stored(_EDITED, RecordType.DATASOURCE, _DS_ID, "r-3")]

        saved = dict(await self._reconcile(notion, old, listed))
        assert set(saved) == {_PAGE_ID, _DS_ID}, "an ordinary page says nothing new"
        assert all(row_mark_of(revision) for revision in saved.values())
        assert not notion.requests, "read from the listing alone"

        current = [_stored(saved[_PAGE_ID]), old[1], _stored(saved[_DS_ID], RecordType.DATASOURCE, _DS_ID, "r-3")]
        assert await self._reconcile(notion, current, listed) == []

    async def test_a_row_promoted_from_a_placeholder_is_marked(self) -> None:
        connector = _connector(_Notion())
        connector._with_user_grants = AsyncMock(side_effect=lambda rows, _c: rows)
        stub = _stored(None)
        await connector._materialize_placeholder(stub, _page())
        record, _ = connector.data_entities_processor.on_new_records.await_args.args[0][0]
        assert row_mark_of(record.external_revision_id)


class TestTheMark:
    async def test_a_newer_mark_reads_each_row_and_table_once_and_leaves_one_mark(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        notion = _Notion()
        data_source = {"id": _DS_ID, "object": "data_source", "last_edited_time": _EDITED,
                       "parent": {"type": "workspace"}, "title": [_text("Accounts")], "properties": {}}
        listed = {"page": {_PAGE_ID: _page()}, "data_source": {_DS_ID: data_source}}
        stored = [_stored(f"{_EDITED}|view:{ROW_FORMAT}"),
                  _stored(f"{_EDITED}|view:{ROW_FORMAT}", RecordType.DATASOURCE, _DS_ID, "r-3")]
        monkeypatch.setattr("app.connectors.sources.notion.connector.ROW_FORMAT", "next")
        reconcile = TestRecordsAlreadyIndexed()._reconcile

        saved = dict(await reconcile(notion, stored, listed))
        assert saved == {_PAGE_ID: f"{_EDITED}|view:next", _DS_ID: f"{_EDITED}|view:next"}

        current = [_stored(saved[_PAGE_ID]), _stored(saved[_DS_ID], RecordType.DATASOURCE, _DS_ID, "r-3")]
        assert await reconcile(notion, current, listed) == []

    async def test_a_reader_who_sees_the_row_as_an_ordinary_page_does_not_have_it_indexed_again(self) -> None:
        notion = _Notion(_page(parent="page_id"))
        connector = _connector(notion)
        marked = f"{_EDITED}|view:{ROW_FORMAT}"
        connector.data_entities_processor.get_record_by_external_id.return_value = _stored(marked)
        assert await connector._records_for_search_object(notion.page, "page", recheck_comments=True) is None
        rows = await connector._records_for_search_object(notion.page, "page")
        assert rows[0][0].external_revision_id == marked

    async def test_its_stream_still_reads_the_page_for_the_values(self) -> None:
        """A comment changed for the reader who is not told it is a row: the values are not dropped from the copy."""
        notion = _Notion(_page(parent="page_id"))
        connector = _connector(notion)
        connector.data_entities_processor.get_record_by_external_id.return_value = _stored(
            f"{_EDITED}|view:{ROW_FORMAT}")
        connector._fetch_page_attachments_and_comments = AsyncMock(
            return_value=([], {_PAGE_ID: [({"id": "c1", "last_edited_time": _EDITED}, _PAGE_ID)]}))
        revision = await _saved_revision_rechecked(connector, notion.page)
        connector._sync_comments.clear()
        notion.page = _page()  # the stream's reader is told it is a row
        assert "Severity: Sev 2" in (await _stream(connector, revision))[0]["data"]


@pytest.mark.parametrize(("before", "after"), [
    (ProgressStatus.COMPLETED, ProgressStatus.NOT_STARTED),  # published again; the old copy serves meanwhile
    (ProgressStatus.FAILED, ProgressStatus.AUTO_INDEX_OFF),
    (ProgressStatus.EMPTY, ProgressStatus.AUTO_INDEX_OFF),  # a row with no page text had no copy
])
def test_what_the_re_read_does_to_a_row_when_indexing_is_off(before: ProgressStatus, after: ProgressStatus) -> None:
    def record(revision: str, status: ProgressStatus) -> WebpageRecord:
        return WebpageRecord(
            record_name="Acme", record_type=RecordType.WEBPAGE, external_record_id=_PAGE_ID, version=1,
            origin=OriginTypes.CONNECTOR, connector_name=Connectors.NOTION, connector_id="notion-1",
            external_revision_id=revision, indexing_status=status.value)

    saved = DataSourceEntitiesProcessor._saved_indexing(
        record(f"{_EDITED}|view:{ROW_FORMAT}", ProgressStatus.AUTO_INDEX_OFF), record(_EDITED, before),
        reindex_restored=False)
    assert saved.final_status == after.value
    assert "hasIndexedCopy" not in indexed_copy_fields(saved.final_status)  # the stored flag is left as it is
