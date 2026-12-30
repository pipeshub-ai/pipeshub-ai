"""Confluence Cloud commenters: read on the indexing stream from the comments the page's text shows.

A Confluence comment has no audience of its own (it follows its page), so every footer and inline comment the text
shows counts, replies too. The text names a comment's current version author through the user lookup; an author the
lookup could not name is counted and never linked. Commenters are written only when the page is streamed for
indexing, never when a person opens it.
"""

from __future__ import annotations

import ast
import inspect
import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.data_processor.commenter_backfill import (
    SETTLED,
    CommentersRead,
)
from app.connectors.sources.atlassian.confluence_cloud import (
    connector as confluence_module,
)
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ConfluenceConnector,
)
from app.models.entities import OriginTypes, Record, RecordType
from tests.support.log_capture import failure_line


def _adf(text: str | None) -> dict[str, Any]:
    content = [{"type": "paragraph", "content": [{"type": "text", "text": text}]}] if text else [{"type": "paragraph"}]
    return {"type": "doc", "content": content}


def _comment(cid: str, author: str | None, text: str | None = "hello", *, parent: str | None = None,
             at: str = "2025-01-01T00:00:00.000Z", body: object = "adf") -> dict[str, Any]:
    comment: dict[str, Any] = {"id": cid, "version": {"createdAt": at}, "_links": {"webui": f"/c/{cid}"}}
    if author:
        comment["version"]["authorId"] = author
    if body == "adf":
        comment["body"] = {"atlas_doc_format": {"value": json.dumps(_adf(text))}}
    elif body is not None:
        comment["body"] = body
    if parent:
        comment["parentCommentId"] = parent
    return comment


NAMES = {"acc-ada": "Ada", "acc-ben": "Ben", "acc-cy": "Cy", "acc-dee": "Unknown", "acc-bot": "Automation for Confluence"}
APPS = {"acc-bot"}


def _lookup(names: dict[str, str]) -> AsyncMock:
    """The user lookup the headers make: names, and the ids it reads as app accounts into ``apps_out``."""
    def look(ids: set[str], apps_out: set[str] | None = None) -> dict[str, str]:
        if apps_out is not None:
            apps_out.update(i for i in ids if i in APPS)
        return {i: names.get(i, "Unknown") for i in ids}
    return AsyncMock(side_effect=look)


def _connector() -> ConfluenceConnector:
    dep = MagicMock()
    dep.org_id = "org-1"
    dep.link_record_commenters = AsyncMock()
    config = MagicMock()
    config.get_config = AsyncMock()
    return ConfluenceConnector(logging.getLogger("test.confluence.commenters"), dep, MagicMock(), config,
                               "conn-1", "team", "u-1")


async def _parse(connector: ConfluenceConnector, footer: list, inline: list, *, indexed: bool = True) -> tuple[Any, list]:
    connector._comments_indexed = AsyncMock(return_value=indexed)
    connector._fetch_page_comments_recursive = AsyncMock(side_effect=[footer, inline])
    connector._batch_fetch_user_display_names = _lookup(NAMES)
    out: list[CommentersRead] = []
    container = await connector._parse_confluence_page_to_blocks(
        page_data={"body": {"atlas_doc_format": {"value": json.dumps(_adf("page"))}}}, page_id="p-1",
        page_title="Page", weburl="https://site.atlassian.net/wiki/spaces/S/pages/1",
        record_type=RecordType.CONFLUENCE_PAGE, commenters_out=out,
    )
    return container, out


async def test_footer_inline_and_reply_authors_are_the_commenters_in_order_of_first_comment() -> None:
    footer = [_comment("1", "acc-ada"), _comment("2", "acc-ben", parent="1", at="2025-01-02T00:00:00.000Z")]
    inline = [_comment("3", "acc-cy", at="2025-01-03T00:00:00.000Z"), _comment("4", "acc-ada", at="2025-01-04T00:00:00.000Z")]
    _, out = await _parse(_connector(), footer, inline)
    assert [c.source_id for c in out[0].commenters] == ["acc-ada", "acc-ben", "acc-cy"]
    assert out[0].commenters[0].last_commented_at == 1735948800000
    assert out[0].unlinked == 0


async def test_an_author_the_text_shows_as_unknown_is_counted_and_never_linked() -> None:
    _, out = await _parse(_connector(), [_comment("1", "acc-ada"), _comment("2", "acc-dee")], [])
    assert [c.source_id for c in out[0].commenters] == ["acc-ada"]
    assert out[0].unlinked == 1


async def test_a_comment_the_text_does_not_show_names_nobody() -> None:
    footer = [_comment("1", "acc-ada"), _comment("2", "acc-ben", body={"atlas_doc_format": {"value": "not json"}}),
              _comment("3", "acc-cy", body=None), {**_comment("4", "acc-ada"), "id": None}]
    container, out = await _parse(_connector(), footer, [])
    assert [c.source_id for c in out[0].commenters] == ["acc-ada"]
    assert {g.source_group_id for g in container.block_groups if g.sub_type and g.sub_type.value == "comment"} == {"1"}


async def test_every_commenter_is_named_by_a_comment_header_in_the_text() -> None:
    footer = [_comment("1", "acc-ada"), _comment("2", "acc-ben", text=None)]
    container, out = await _parse(_connector(), footer, [_comment("3", "acc-cy")])
    headers = " ".join(str(b.data) for b in container.blocks)
    for person in out[0].commenters:
        assert person.display_name and person.display_name in headers
    # A comment whose body holds no text still gets its header: the text names everyone it counts.
    assert "Ben" in headers


async def test_with_comments_not_indexed_no_commenters_are_read() -> None:
    connector = _connector()
    _, out = await _parse(connector, [], [], indexed=False)
    assert out == []
    connector._fetch_page_comments_recursive.assert_not_awaited()


async def test_a_page_with_no_comment_says_nobody_commented() -> None:
    _, out = await _parse(_connector(), [], [])
    assert out == [CommentersRead([], 0)]


def _page_record() -> Record:
    return Record(id="r-1", org_id="org-1", record_name="Page", record_type=RecordType.CONFLUENCE_PAGE,
                  external_record_id="p-1", version=1, connector_id="conn-1", mime_type="text/html",
                  origin=OriginTypes.CONNECTOR, connector_name=Connectors.CONFLUENCE)


@pytest.mark.parametrize("indexing", [True, False])
async def test_commenters_are_written_only_on_the_indexing_stream(indexing: bool) -> None:
    connector = _connector()
    read = CommentersRead([], 0)
    if indexing:
        with streaming_for_indexing():
            await connector._store_streamed_commenters(_page_record(), [read])
    else:
        await connector._store_streamed_commenters(_page_record(), [read])
    assert connector.data_entities_processor.link_record_commenters.await_count == (1 if indexing else 0)


async def test_a_failed_commenter_write_is_logged_and_the_text_is_still_served(caplog: pytest.LogCaptureFixture) -> None:
    connector = _connector()
    connector.data_entities_processor.link_record_commenters = AsyncMock(side_effect=RuntimeError("store down 42"))
    connector._fetch_page_data_with_adf = AsyncMock(return_value={
        "body": {"atlas_doc_format": {"value": json.dumps(_adf("the page text"))}}})
    connector._get_fresh_datasource = AsyncMock()
    connector._list_current_attachments_v2 = AsyncMock(return_value=([], None, None, None))
    connector._comments_indexed = AsyncMock(return_value=True)
    connector._fetch_page_comments_recursive = AsyncMock(side_effect=[[_comment("1", "acc-ada")], []])
    connector._batch_fetch_user_display_names = _lookup(NAMES)

    with caplog.at_level(logging.WARNING, logger=connector.logger.name), streaming_for_indexing():
        response = await connector.stream_record(_page_record().model_copy(update={
            "mime_type": "application/blocks", "weburl": "https://site.atlassian.net/wiki/spaces/S/pages/1"}))
        body = b"".join([chunk async for chunk in response.body_iterator]).decode()

    connector.data_entities_processor.link_record_commenters.assert_awaited_once()
    assert "the page text" in body and "hello" in body
    fields = failure_line(caplog.records, "confluence.commenters_not_written", "internal", logging.WARNING, "store down 42")
    assert fields["record_id"] == "r-1" and fields["connector_id"] == "conn-1"


async def test_the_backfill_reads_a_page_as_the_indexing_stream_does() -> None:
    connector = _connector()
    connector._fetch_page_comments_recursive = AsyncMock(side_effect=[[_comment("1", "acc-ada")], [_comment("2", "acc-dee")]])
    connector._batch_fetch_user_display_names = _lookup(NAMES)
    answers = await connector._read_backfill_commenters([_page_record()])
    assert [c.source_id for c in answers["r-1"].commenters] == ["acc-ada"] and answers["r-1"].unlinked == 1


async def test_the_backfill_leaves_a_page_whose_comments_cannot_be_read() -> None:
    connector = _connector()
    connector._fetch_page_comments_recursive = AsyncMock(side_effect=confluence_module.CommentsUnreadable("x"))
    assert await connector._read_backfill_commenters([_page_record()]) == {}


async def test_an_app_account_is_nobody_never_linked_and_never_counted() -> None:
    footer = [_comment("1", "acc-ada"), _comment("2", "acc-bot"), _comment("3", "acc-bot", parent="2")]
    container, out = await _parse(_connector(), footer, [])
    assert [c.source_id for c in out[0].commenters] == ["acc-ada"] and out[0].unlinked == 0
    # The text still shows the app's comment under its header.
    assert "Automation for Confluence" in " ".join(str(b.data) for b in container.blocks)


async def test_the_backfill_counts_an_app_account_as_nobody_too() -> None:
    connector = _connector()
    connector._fetch_page_comments_recursive = AsyncMock(side_effect=[[_comment("1", "acc-bot")], [_comment("2", "acc-ben")]])
    connector._batch_fetch_user_display_names = _lookup(NAMES)
    answers = await connector._read_backfill_commenters([_page_record()])
    assert [c.source_id for c in answers["r-1"].commenters] == ["acc-ben"] and answers["r-1"].unlinked == 0


def _user(status: int, body: dict[str, Any] | None = None) -> MagicMock:
    response = MagicMock(status=status)
    response.json = MagicMock(return_value=body or {})
    return response


async def test_the_user_lookup_reads_app_accounts_from_the_account_type() -> None:
    connector = _connector()
    ds = MagicMock()
    users = {
        "acc-ada": _user(200, {"displayName": "Ada", "accountType": "atlassian"}),
        "acc-bot": _user(200, {"displayName": "Automation", "accountType": "app"}),
        "acc-cus": _user(200, {"displayName": "Cus", "accountType": "customer"}),
        "acc-err": _user(500),
    }
    ds.get_user_v1 = AsyncMock(side_effect=lambda account_id: users[account_id])
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    apps: set[str] = set()
    names = await connector._batch_fetch_user_display_names(set(users), apps_out=apps)
    assert apps == {"acc-bot"}
    assert names == {"acc-ada": "Ada", "acc-bot": "Automation", "acc-cus": "Cus", "acc-err": "Unknown"}
    # Without a set to fill it answers as before.
    assert await connector._batch_fetch_user_display_names({"acc-ada"}) == {"acc-ada": "Ada"}


def _numbered_page() -> Record:
    return _page_record().model_copy(update={"external_record_id": "101"})


def _listing(status: int) -> MagicMock:
    response = MagicMock(status=status)
    response.json = MagicMock(return_value={"results": [], "_links": {}})
    return response


async def test_a_page_confluence_answers_404_for_is_settled_by_the_backfill() -> None:
    connector = _connector()
    ds = MagicMock()
    ds.get_page_footer_comments = AsyncMock(return_value=_listing(404))
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    assert await connector._read_backfill_commenters([_numbered_page()]) == {"r-1": SETTLED}


@pytest.mark.parametrize("status", [403, 500, 429])
async def test_a_listing_refused_otherwise_leaves_the_page_unread(status: int) -> None:
    connector = _connector()
    ds = MagicMock()
    ds.get_page_footer_comments = AsyncMock(return_value=_listing(status))
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    assert await connector._read_backfill_commenters([_numbered_page()]) == {}
    ds.get_page_footer_comments.assert_awaited_once()


async def test_a_gone_listing_is_still_unreadable_to_the_indexing_stream() -> None:
    connector = _connector()
    ds = MagicMock()
    ds.get_page_footer_comments = AsyncMock(return_value=_listing(404))
    connector._get_fresh_datasource = AsyncMock(return_value=ds)
    with pytest.raises(confluence_module.CommentsUnreadable):
        await connector._fetch_page_comments_recursive("1", RecordType.CONFLUENCE_PAGE, "footer")


async def test_no_backfill_runs_while_comments_are_not_indexed() -> None:
    connector = _connector()
    connector._comments_indexed = AsyncMock(return_value=False)
    assert await connector._commenter_backfill() is None


def test_the_commenters_are_taken_only_from_the_comments_the_text_shows() -> None:
    """``confluence_commenters`` is called on lists ``_comments_the_text_shows`` built, and the text builder iterates
    the same lists. A new caller reading authors from the raw listing fails here."""
    tree = ast.parse(inspect.getsource(confluence_module))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "confluence_commenters"]
    assert len(calls) == 2
    funcs = {f.name: ast.unparse(f) for f in ast.walk(tree) if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
    builder = funcs["_parse_confluence_page_to_blocks"]
    assert "footer_comments = self._comments_the_text_shows(footer_comments)" in builder
    assert "inline_comments = self._comments_the_text_shows(inline_comments)" in builder
    assert builder.index("_comments_the_text_shows(inline_comments)") < builder.index("confluence_commenters(")
    assert "shown = self._comments_the_text_shows(" in funcs["_read_backfill_commenters"]


async def test_the_backfill_covers_only_the_types_whose_comments_are_indexed() -> None:
    connector = _connector()
    connector._comments_indexed = AsyncMock(side_effect=lambda t: t == RecordType.CONFLUENCE_BLOGPOST)
    backfill = await connector._commenter_backfill()
    assert backfill is not None and backfill._types == frozenset({RecordType.CONFLUENCE_BLOGPOST.value})
