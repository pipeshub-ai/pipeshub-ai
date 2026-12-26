"""A record's content names only the linked items its reader can open, wherever a connector repeats their names."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.responses import Response, StreamingResponse

import app.edition_config  # noqa: F401  (binds the edition seams before the router loads)
from app.api import connection_limit
from app.config.constants.arangodb import Connectors
from app.connectors.api import router
from app.connectors.api.linked_items import with_openable_links
from app.connectors.sources.notion.block_parser import NotionBlockParser
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.blocks import (
    Block,
    BlockComment,
    BlockGroup,
    BlockGroupChildren,
    BlocksContainer,
    BlockSubType,
    BlockType,
    ChildRecord,
    ChildType,
    CommentAttachment,
    DataFormat,
    GroupSubType,
    GroupType,
    TableRowMetadata,
)
from app.models.entities import RecordType

BLOCKS = "application/blocks"
# id -> name. Nothing of a closed one may be left in an answer.
OPEN = {"id-open": "Open item", "id-open-2": "Second open item"}
CLOSED = {"id-closed": "Harbour ledger", "id-gone": "Quarry survey"}


def child(record_id: str) -> ChildRecord:
    return ChildRecord(child_type=ChildType.RECORD, child_id=record_id, child_name={**OPEN, **CLOSED}[record_id])


def record(**changes: Any) -> SimpleNamespace:  # noqa: ANN401
    return SimpleNamespace(**{
        "id": "rec-1", "mime_type": BLOCKS, "connector_name": Connectors.SALESFORCE, "record_type": RecordType.DEAL, **changes,
    })


def answer(container: BlocksContainer | dict[str, Any], media_type: str = BLOCKS) -> StreamingResponse:
    body = json.dumps(container) if isinstance(container, dict) else container.model_dump_json()
    # In two chunks, as a connector that streams sends it.
    return StreamingResponse(iter([body[:20], body[20:]]), media_type=media_type, headers={"Content-Disposition": "inline"})


async def body_of(response: Response | StreamingResponse) -> str:
    if not isinstance(response, StreamingResponse):
        return response.body.decode()
    return "".join([c if isinstance(c, str) else c.decode() async for c in response.body_iterator])


# The pages behind the records of ``notion_table``, as Notion names them.
PAGES = {"row-1": "p1", "id-closed": "p2", "row-3": "p3", "id-open": "r-open", "id-gone": "r-closed"}


def reader(opened: set[str]) -> AsyncMock:
    asked = AsyncMock(return_value=opened)
    asked.source_ids = AsyncMock(side_effect=lambda ids: {i: PAGES[i] for i in ids if i in PAGES})
    return asked


async def read(container: BlocksContainer, *, opened: set[str] | None = None, **changes: Any) -> BlocksContainer:  # noqa: ANN401
    """What the reader gets: checked to be a sound container that says nothing of a closed item."""
    asked = reader(set(OPEN) if opened is None else opened)
    media = changes.pop("media_type", BLOCKS)
    text = await body_of(await with_openable_links(answer(container, media), record(**changes), asked))
    assert asked.await_count <= 1, "one check for all the links"
    for record_id, name in CLOSED.items():
        assert record_id not in text
        assert name not in text
    out = BlocksContainer.model_validate_json(text)
    for items in (out.blocks, out.block_groups):
        assert [item.index for item in items] == list(range(len(items)))
    return out


def group(**fields: Any) -> BlockGroup:  # noqa: ANN401
    return BlockGroup(**{"index": 0, "type": GroupType.TEXT_SECTION, "format": DataFormat.MARKDOWN, "data": "Body", **fields})


def names(links: list[ChildRecord] | None) -> list[str]:
    return [link.child_name for link in links or []]


@pytest.mark.parametrize("connector", [
    Connectors.SALESFORCE, Connectors.JIRA, Connectors.CONFLUENCE, Connectors.GITHUB, Connectors.GITLAB, Connectors.ZENDESK,
])
async def test_the_links_of_a_section_and_of_a_block(connector: Connectors) -> None:
    links = [child("id-open"), child("id-closed"), child("id-gone")]
    out = await read(BlocksContainer(
        block_groups=[group(children_records=links), group(index=1, sub_type=GroupSubType.COMMENT, children_records=[child("id-closed")])],
        blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Text", children_records=links)],
    ), connector_name=connector)
    assert names(out.block_groups[0].children_records) == names(out.blocks[0].children_records) == ["Open item"]
    assert not out.block_groups[1].children_records
    assert [g.data for g in out.block_groups] == ["Body", "Body"]
    assert out.blocks[0].data == "Text"


async def test_the_attachments_of_a_review_comment() -> None:
    comment = BlockComment(text="See the file", format=DataFormat.TXT, attachments=[
        CommentAttachment(id=i, name={**OPEN, **CLOSED}[i]) for i in ("id-closed", "id-open")
    ])
    only_closed = BlockComment(text="And this", format=DataFormat.TXT, attachments=[CommentAttachment(id="id-gone", name=CLOSED["id-gone"])])
    out = await read(BlocksContainer(
        blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="Line", comments=[[comment, only_closed]])],
        block_groups=[group(comments=[[comment]])],
    ), connector_name=Connectors.GITLAB)
    first, second = out.blocks[0].comments[0]
    assert [a.name for a in first.attachments] == ["Open item"]
    assert not second.attachments
    assert (first.text, second.text) == ("See the file", "And this")
    assert [a.name for a in out.block_groups[0].comments[0][0].attachments] == ["Open item"]


@pytest.mark.parametrize("account", ["team", "individual"])
@pytest.mark.parametrize("linked,left", [
    (["id-open", "id-closed"], ["id-open"]),
    (["id-closed", "id-open", "id-open-2"], ["id-open", "id-open-2"]),
    (["id-closed"], []),
    (["id-open"], ["id-open"]),
])
async def test_a_slack_message_and_the_line_that_lists_its_files(account: str, linked: list[str], left: list[str]) -> None:
    if account == "team":
        from app.connectors.sources.slack.team import connector as slack
        cls = slack.SlackConnector
    else:
        from app.connectors.sources.slack.individual import connector as slack
        cls = slack.SlackIndividualConnector
    connector = cls.__new__(cls)
    connector.workspace_domain = "w"
    ctx = slack.ProcessingContext(
        channel_id="C1", channel_groups_map={"C1": "rg"}, user_id_to_email={}, user_id_to_name={"U1": "Alice"},
        channel_id_to_name={"C1": "general"}, rate_limiter=slack.RateLimiter(limits={2: 10, 3: 10, 4: 10}, headroom=1.0),
    )
    message = {"ts": "100.000001", "user": "U1", "text": "the files <https://a.example|a>", "reply_count": 2}

    def build(ids: list[str]) -> Block:
        return connector._build_message_block(message, 0, 0, ctx, [child(i) for i in ids] or None)

    out = await read(BlocksContainer(
        block_groups=[group(data=None, children=BlockGroupChildren.from_indices([0]))], blocks=[build(linked)],
    ), connector_name=Connectors.SLACK, record_type=RecordType.MESSAGE)
    # Exactly the message as it would be with the open files alone.
    assert out.blocks[0].data == build(left).data
    assert "Reply Count: 2" in out.blocks[0].data
    assert names(out.blocks[0].children_records) == [OPEN[i] for i in left]


async def test_a_linear_project_loses_the_whole_section_of_a_closed_link() -> None:
    def reference(index: int, record_id: str) -> BlockGroup:
        name = child(record_id).child_name
        return BlockGroup(
            index=index, name=name, type=GroupType.TEXT_SECTION, sub_type=GroupSubType.CHILD_RECORD, description=f"Document: {name}",
            source_group_id=f"src-{record_id}", weburl="https://linear.example/doc", children_records=[child(record_id)],
        )

    out = await read(BlocksContainer(
        block_groups=[group(), reference(1, "id-closed"), reference(2, "id-open"), group(index=3, data="Update")],
        blocks=[Block(index=0, parent_index=3, type=BlockType.TEXT, format=DataFormat.TXT, data="Under the update")],
    ), connector_name=Connectors.LINEAR, record_type=RecordType.PROJECT)
    assert [g.name for g in out.block_groups] == [None, "Open item", None]
    assert out.blocks[0].parent_index == 2


def reference_block(index: int, title: str, ids: list[str], *, parent: int | None = 0, kind: str = "link_to_page") -> Block:
    return Block(
        index=index, parent_index=parent, type=BlockType.TEXT, sub_type=BlockSubType.CHILD_RECORD, format=DataFormat.TXT, data=title,
        source_name=title, source_id=f"ext-{index}", source_type=kind,
        table_row_metadata=TableRowMetadata(children_records=[child(i) for i in ids]) if ids else None,
    )


async def test_the_page_references_of_a_notion_page() -> None:
    text = {"type": BlockType.TEXT, "format": DataFormat.TXT}
    container = BlocksContainer(
        block_groups=[
            group(data=None, children=BlockGroupChildren.from_indices([0, 1, 2, 3, 4, 5], [1])),
            group(index=1, parent_index=0, sub_type=GroupSubType.COMMENT, format=DataFormat.JSON, data={
                "text": "A comment", "attachments": [{"name": n, "id": i} for i, n in {**CLOSED, **OPEN}.items()],
            }, children=BlockGroupChildren.from_indices([6])),
        ],
        blocks=[
            Block(index=0, parent_index=0, data="Before", **text),
            reference_block(1, CLOSED["id-closed"], ["id-closed"]),
            reference_block(2, "Harbour ledger, Open item", ["id-closed", "id-open"], kind="link_to_database"),
            # Never resolved to a record.
            reference_block(3, CLOSED["id-gone"], [], kind="child_page"),
            reference_block(4, OPEN["id-open"], ["id-open"]),
            Block(index=5, parent_index=0, data="After", **text),
            Block(index=6, parent_index=1, data="Under the comment", **text),
        ],
    )
    # As Notion's connector answers.
    out = await read(
        container, connector_name=Connectors.NOTION, record_type=RecordType.WEBPAGE, media_type="application/octet-stream",
    )
    assert [b.data for b in out.blocks] == ["Before", "Open item", "Open item", "After", "Under the comment"]
    assert out.blocks[1].source_name == "Open item"
    page, comment = out.block_groups
    assert [(r.start, r.end) for r in page.children.block_ranges] == [(0, 3)]
    assert [(r.start, r.end) for r in page.children.block_group_ranges] == [(1, 1)]
    assert [(r.start, r.end) for r in comment.children.block_ranges] == [(4, 4)]
    assert [a["name"] for a in comment.data["attachments"]] == list(OPEN.values())


@pytest.mark.parametrize("closed_name", ["Open item", "item", "Second open item, Open item"])
async def test_a_closed_reference_leaves_the_open_ones_beside_it_whole(closed_name: str) -> None:
    """Two data sources of one database may share a title, or a title may read like a list of others."""
    links = [child("id-open"), ChildRecord(child_type=ChildType.RECORD, child_id="id-same", child_name=closed_name), child("id-open-2")]
    block = reference_block(0, ", ".join(names(links)), ["id-open"], parent=None, kind="link_to_database")
    block.table_row_metadata = TableRowMetadata(children_records=links)
    out = await read(BlocksContainer(blocks=[block]), connector_name=Connectors.NOTION, record_type=RecordType.WEBPAGE)
    assert (out.blocks[0].data, out.blocks[0].source_name) == ("Open item, Second open item",) * 2


def title(text: str) -> dict[str, Any]:
    return {"type": "title", "title": [{"plain_text": text}]}


async def notion_table(*, not_found: str | None = None) -> BlocksContainer:
    """Rows: one that relates to an open and a closed page, one whose own page is closed, one that relates to nothing.
    ``not_found``: the page whose record could not be looked up when the table was built."""
    pages = {"p1": ChildRecord(child_type=ChildType.RECORD, child_id="row-1", child_name="Task A"), "p2": child("id-closed"),
             "p3": ChildRecord(child_type=ChildType.RECORD, child_id="row-3", child_name="Task C"),
             "r-open": child("id-open"), "r-closed": child("id-gone")}
    rows = [
        {"id": "p1", "properties": {"Name": title("Task A"), "Project": {"type": "relation", "relation": [{"id": "r-closed"}, {"id": "r-open"}]}}},
        {"id": "p2", "properties": {"Name": title(CLOSED["id-closed"]), "Project": {"type": "relation", "relation": []}}},
        {"id": "p3", "properties": {"Name": title("Task C"), "Project": {"type": "relation", "relation": []}}},
    ]
    blocks, groups = await NotionBlockParser(logger=MagicMock()).parse_data_source_to_blocks(
        {"properties": {"Name": {"type": "title"}, "Project": {"type": "relation"}}}, rows, "ds1",
        get_record_child_callback=AsyncMock(side_effect=lambda page: None if page == not_found else pages.get(page)),
    )
    return BlocksContainer(blocks=blocks, block_groups=groups)


async def test_the_rows_and_the_cells_of_a_notion_table() -> None:
    container = await notion_table()
    assert CLOSED["id-closed"] in container.block_groups[0].data["table_markdown"]
    out = await read(
        container, opened={*OPEN, "row-1", "row-3"}, connector_name=Connectors.NOTION, record_type=RecordType.DATASOURCE,
        media_type="application/octet-stream",
    )
    assert [b.data["cells"] for b in out.blocks] == [["Name", "Project"], ["Task A", "Open item"], ["Task C", ""]]
    assert [json.loads(b.data["row"])["cells"] for b in out.blocks] == [b.data["cells"] for b in out.blocks]
    assert out.blocks[1].data["row_natural_language_text"] == "Task A\u200B|\u200BOpen item"
    # As if the row had never been there.
    assert [b.data["row_number"] for b in out.blocks] == [b.table_row_metadata.row_number for b in out.blocks] == [1, 2, 3]
    table = out.block_groups[0].table_metadata
    assert (table.num_of_rows, table.num_of_cells) == (3, 6)


@pytest.mark.parametrize("opened", [{*OPEN, "row-3"}, {*OPEN, *CLOSED, "row-1", "row-3"}], ids=["not their page", "all"])
async def test_a_row_whose_own_page_was_not_found_is_left_out(opened: set[str]) -> None:
    """Its first link is a page it relates to, and opening that one says nothing of the row."""
    container = await notion_table(not_found="p1")
    row = container.blocks[1]
    # The open relation comes first.
    row.table_row_metadata.children_records.sort(key=lambda link: link.child_id != "id-open")
    assert names(row.table_row_metadata.children_records) == ["Open item", CLOSED["id-gone"]]
    text = await body_of(await with_openable_links(
        answer(container, "application/octet-stream"), record(connector_name=Connectors.NOTION, record_type=RecordType.DATASOURCE), reader(opened),
    ))
    assert "Task A" not in text
    assert "Task C" in text


async def test_nothing_is_served_when_the_pages_of_the_rows_cannot_be_read() -> None:
    asked = reader({*OPEN, "row-1", "row-3"})
    asked.source_ids = AsyncMock(side_effect=HTTPException(status_code=503))
    with pytest.raises(HTTPException) as refused:
        await with_openable_links(
            answer(await notion_table(), "application/octet-stream"),
            record(connector_name=Connectors.NOTION, record_type=RecordType.DATASOURCE), asked,
        )
    assert refused.value.status_code == 503


async def test_a_table_whose_pages_are_all_open_stays_as_it_is() -> None:
    container = await notion_table()
    everything = reader({"row-1", "row-3", *OPEN, *CLOSED})
    response = await with_openable_links(
        answer(container, "application/octet-stream"), record(connector_name=Connectors.NOTION_PERSONAL, record_type=RecordType.DATASOURCE),
        everything,
    )
    assert await body_of(response) == container.model_dump_json()


async def test_a_link_without_an_id_is_left_out() -> None:
    container = {"blocks": [], "block_groups": [
        {"index": 0, "type": "text_section", "data": "Body", "children_records": [{"child_type": "record", "child_name": "Harbour ledger"}]},
    ]}
    asked = AsyncMock(return_value=set())
    assert "Harbour ledger" not in await body_of(await with_openable_links(answer(container), record(), asked))
    asked.assert_not_awaited()


async def test_the_answer_keeps_its_headers_with_the_new_length() -> None:
    body = BlocksContainer(block_groups=[group(children_records=[child("id-closed")])]).model_dump_json().encode()
    response = await with_openable_links(
        Response(body, media_type=BLOCKS, headers={"Content-Disposition": "inline"}), record(), AsyncMock(return_value=set()),
    )
    assert response.headers["content-disposition"] == "inline"
    assert int(response.headers["content-length"]) == len(response.body) != len(body)


@pytest.mark.parametrize("media_type,changes", [
    ("application/pdf", {"mime_type": "application/pdf", "record_type": RecordType.FILE}),
    ("text/markdown", {}),
    ("application/octet-stream", {"mime_type": "application/zip", "connector_name": Connectors.NOTION, "record_type": RecordType.FILE}),
])
async def test_a_file_is_not_read(media_type: str, changes: dict[str, Any]) -> None:
    response = StreamingResponse(iter([b"bytes"]), media_type=media_type)
    source, asked = response.body_iterator, AsyncMock()
    assert await with_openable_links(response, record(**changes), asked) is response
    assert response.body_iterator is source
    asked.assert_not_awaited()


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"blocks": ["x"]}'])
async def test_blocks_that_cannot_be_read_are_not_passed_on(body: bytes) -> None:
    with pytest.raises(HTTPException) as refused:
        await with_openable_links(StreamingResponse(iter([body]), media_type=BLOCKS), record(), AsyncMock())
    assert refused.value.status_code == 500


# --------------------------------------------------------------------------- the routes


def wire(monkeypatch: pytest.MonkeyPatch) -> tuple[AsyncMock, SimpleNamespace]:
    container = BlocksContainer(block_groups=[group(children_records=[child("id-open"), child("id-open-2"), child("id-closed")])])
    connector = MagicMock(rate_budget=None)
    connector.stream_record = AsyncMock(side_effect=lambda *_a: answer(container))
    monkeypatch.setattr(router, "_get_streaming_connector", AsyncMock(return_value=connector))
    monkeypatch.setattr(router, "get_document_or_503", AsyncMock(return_value={"_key": "conn-1", "isActive": True}))
    monkeypatch.setattr(router, "refuse_hidden_demo_record", AsyncMock())
    check = AsyncMock(side_effect=lambda _graph, ids, _user, _org: ids & set(OPEN))
    monkeypatch.setattr(router, "accessible_node_ids", check)
    request = SimpleNamespace(
        app=SimpleNamespace(container=MagicMock(), state=SimpleNamespace(connector_registry=MagicMock())),
        state=SimpleNamespace(user={"userId": "u1", "orgId": "org-1"}), headers={},
    )
    return check, request


def stored() -> SimpleNamespace:
    return record(org_id="org-1", connector_id="conn-1", record_name="Deal", is_placeholder=False)


async def linked(response: StreamingResponse) -> list[str]:
    return names(BlocksContainer.model_validate_json(await body_of(response)).block_groups[0].children_records)


async def serve(request: SimpleNamespace, **changes: Any) -> StreamingResponse:  # noqa: ANN401
    return await router._resolve_record_content_response(**{
        "record": stored(), "org_id": "org-1", "user_id": "u1", "is_admin": False, "convert_to": None, "version": None, "request": request,
        "config_service": MagicMock(), "graph_provider": MagicMock(), **changes,
    })


@pytest.mark.parametrize("changes", [{}, {"is_admin": True}, {"emit_validators": True}, {"convert_to": "application/pdf"}])
async def test_a_person_gets_the_links_they_can_open(monkeypatch, changes: dict[str, Any]) -> None:
    check, request = wire(monkeypatch)
    monkeypatch.setattr(router, "_served_info", AsyncMock(return_value=None))
    assert await linked(await serve(request, **changes)) == list(OPEN.values())
    check.assert_awaited_once()
    assert check.await_args.args[1:] == ({*OPEN, "id-closed"}, "u1", "org-1")


@pytest.mark.parametrize("content", ["a table", "links alone"])
@pytest.mark.parametrize("down", ["access", "limit"])
async def test_a_check_that_cannot_answer_is_a_503_and_not_shorter_content(monkeypatch, content: str, down: str) -> None:
    check, request = wire(monkeypatch)
    if content == "a table":
        table = await notion_table()
        connector = MagicMock()
        connector.stream_record = AsyncMock(side_effect=lambda *_a: answer(table, "application/octet-stream"))
        monkeypatch.setattr(router, "_get_streaming_connector", AsyncMock(return_value=connector))
    if down == "access":
        check.side_effect = PermissionVerificationUnavailableError()
    else:
        monkeypatch.setattr(router, "connection_limit", lambda _user: {"apps": ["conn-1"]})
        monkeypatch.setattr(connection_limit, "outside_connection", AsyncMock(side_effect=PermissionVerificationUnavailableError()))
    with pytest.raises(HTTPException) as refused:
        await serve(request)
    assert refused.value.status_code == 503


async def test_a_connected_app_gets_the_links_inside_its_limit(monkeypatch) -> None:
    _, request = wire(monkeypatch)
    monkeypatch.setattr(router, "connection_limit", lambda _user: {"apps": ["conn-1"]})
    outside = AsyncMock(return_value={"id-open-2"})
    monkeypatch.setattr(router, "ids_outside_connection", outside)
    assert await linked(await serve(request)) == ["Open item"]
    outside.assert_awaited_once()


async def test_the_agents_content_route_answers_for_its_user(monkeypatch) -> None:
    check, request = wire(monkeypatch)
    monkeypatch.setattr(router, "get_record_or_503", AsyncMock(return_value=stored()))
    monkeypatch.setattr(router, "can_read_record", AsyncMock(return_value=True))
    out = await router.get_record_content_internal(
        request=request, record_id="rec-1", version=None, graph_provider=MagicMock(), config_service=MagicMock(),
        claims={"orgId": "org-1", "userId": "u1"},
    )
    assert await linked(out) == list(OPEN.values())
    check.assert_awaited_once()


@pytest.mark.parametrize("indexing", [True, False])
async def test_the_signed_link_is_whole_for_indexing_alone(monkeypatch, indexing: bool) -> None:
    check, request = wire(monkeypatch)
    monkeypatch.setattr(router, "get_record_or_503", AsyncMock(return_value=stored()))
    monkeypatch.setattr(router, "get_org_or_503", AsyncMock(return_value={"_key": "org-1"}))
    monkeypatch.setattr(router, "can_read_record", AsyncMock(return_value=True))
    monkeypatch.setattr(router, "get_document_or_503", AsyncMock(return_value={"_key": "conn-1", "type": "X", "isActive": True}))
    monkeypatch.setattr(router, "_caller_org_and_user", lambda _request: ("org-1", "" if indexing else "u1", indexing))
    handler = MagicMock()
    handler.validate_token.return_value = SimpleNamespace(user_id="u1", record_id="rec-1", additional_claims={"org_id": "org-1"})
    out = await router.download_file(request, "org-1", "rec-1", "salesforce", "tok", handler, MagicMock())
    assert len(await linked(out)) == (3 if indexing else 2)
    assert check.await_count == (0 if indexing else 1)


async def test_the_indexing_stream_keeps_every_link(monkeypatch) -> None:
    check, request = wire(monkeypatch)
    monkeypatch.setattr(router, "get_record_or_503", AsyncMock(return_value=SimpleNamespace(
        **{**vars(stored()), "connector_name": SimpleNamespace(value="Salesforce")},
    )))
    monkeypatch.setattr(router, "get_org_or_503", AsyncMock(return_value={"_key": "org-1"}))
    out = await router.stream_record_internal(
        request=request, record_id="rec-1", graph_provider=MagicMock(), config_service=MagicMock(), claims={"orgId": "org-1"},
    )
    assert len(await linked(out)) == 3
    check.assert_not_awaited()
