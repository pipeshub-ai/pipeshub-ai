"""A Confluence page links the Jira issues its body names, through the same references a Jira description makes.

- ``page_mentions`` reads smart links and link marks to ``/browse/KEY``, typed addresses and typed keys; the Jira
  issue macro, whose site its parameters do not name, is not read; an unreadable body is None, never an empty list;
- the sync reads the body of a new or changed page (or one whose links were never read) and sets its links; an
  unchanged page keeps the stored ones; a page whose body cannot be read keeps them too, and its revision is marked
  so that its next read, by a sync or a re-index, reads them again; a re-index reads the links with the page;
- a body read on its own is read once for both the page's links and its inline images;
- through the real link code, a page and an issue join in every order of their saves; a key no issue has, an address
  on a site the org does not sync, and a macro whose key another site holds join nothing; and a page and an issue
  that name each other are one neighbour to each other.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, RecordRelations
from app.connectors.sources.atlassian.confluence_cloud.connector import (
    LINKS_UNREAD_SUFFIX,
    ListedBodies,
)
from app.connectors.sources.atlassian.confluence_cloud.page_links import page_mentions
from app.models.entities import RecordType, RelatedExternalRecord
from tests.unit.connectors.core.links.link_world import (
    READ_COMMITTED,
    SNAPSHOT,
    Spec,
    World,
    explore,
    run_world,
)
from tests.unit.connectors.sources.test_confluence_connector import (
    _mk_connector,
    _mk_resp,
    _mock_ds_for_embedded_images,
    _setup_sync_content,
    _sync_page_data_with_attachments,
)

pytestmark = pytest.mark.timeout(300)

SITE = "https://acme.atlassian.net"
OTHER_SITE = "https://beta.atlassian.net"
PAGE_URL = f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan"
ISSUE_URL = f"{SITE}/browse/PA-1"


def _doc(*content: dict[str, Any]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(content)}


def _para(*inline: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(inline)}


def _text(text: str, href: str | None = None) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    if href:
        node["marks"] = [{"type": "link", "attrs": {"href": href}}]
    return node


def _jira_macro(node_type: str = "extension", **params: str) -> dict[str, Any]:
    return {"type": node_type, "attrs": {
        "extensionType": "com.atlassian.confluence.macro.core", "extensionKey": "jira",
        "parameters": {"macroParams": {name: {"value": value} for name, value in params.items()},
                       "macroMetadata": {"title": "Jira"}},
    }}


def _named(related: list[RelatedExternalRecord] | None) -> set[tuple[str, str]]:
    assert related is not None
    return {("key", r.issue_key) if r.issue_key else ("url", r.external_record_id) for r in related}


class TestPageMentions:
    @pytest.mark.parametrize("node_type", ["extension", "inlineExtension", "bodiedExtension"])
    @pytest.mark.parametrize("params", [
        {"server": "System Jira", "serverId": "a1b2", "key": "PA-1"},
        {"key": "PA-1"},
        {"jqlQuery": "project = PA", "server": "System Jira"},
    ], ids=["server", "key-only", "search"])
    def test_a_macro_names_no_issue_its_parameters_cannot_place_on_a_site(self, node_type: str, params: dict) -> None:
        body = _doc(_para(_text("Tracked in "), _jira_macro(node_type, **params)))
        assert page_mentions(body) == []

    def test_a_macro_whose_address_is_also_linked_names_it_by_the_address(self) -> None:
        body = _doc(_para(_jira_macro(server="System Jira", key="PA-1"), {"type": "inlineCard", "attrs": {"url": ISSUE_URL}}))
        assert _named(page_mentions(body)) == {("url", ISSUE_URL)}

    @pytest.mark.parametrize("card", ["inlineCard", "blockCard", "embedCard"])
    def test_a_smart_link_names_the_issue_at_its_address(self, card: str) -> None:
        body = _doc(_para({"type": card, "attrs": {"url": f"{ISSUE_URL}?focusedCommentId=3"}}))
        [ref] = page_mentions(body)
        assert (ref.external_record_id, ref.record_type) == (ISSUE_URL, RecordType.TICKET)

    def test_a_link_a_typed_address_and_a_typed_key(self) -> None:
        body = _doc(
            _para(_text("the checklist", href=f"{SITE}/browse/PA-2")),
            _para(_text(f"see {SITE}/browse/PA-3 and PA-4.")),
        )
        assert _named(page_mentions(body)) == {
            ("url", f"{SITE}/browse/PA-2"), ("url", f"{SITE}/browse/PA-3"), ("key", "PA-4"),
        }

    def test_the_body_as_the_api_returns_it_a_json_string(self) -> None:
        body = json.dumps(_doc(_para(_text("PA-1"))))
        assert _named(page_mentions(body)) == {("key", "PA-1")}

    def test_a_key_named_twice_is_one_reference(self) -> None:
        body = _doc(_para(_text("PA-1 and "), _text("again PA-1")))
        assert [r.issue_key for r in page_mentions(body)] == ["PA-1"]

    @pytest.mark.parametrize("body", ["", "not json", None, 7])
    def test_an_unreadable_body_is_none_not_no_links(self, body: Any) -> None:  # noqa: ANN401
        assert page_mentions(body) is None

    def test_an_empty_page_names_nothing(self) -> None:
        assert page_mentions(_doc()) == []


@dataclass
class _PageSpec(Spec):
    """A Confluence page whose references are what ``page_mentions`` reads from its body."""

    body: dict[str, Any] = field(default_factory=dict)

    def related(self) -> list[RelatedExternalRecord] | None:
        return page_mentions(self.body) if self.reads_links else None


def _page(body: dict[str, Any], rid: str = "page-b") -> _PageSpec:
    return _PageSpec(rid, PAGE_URL, connector=Connectors.CONFLUENCE, record_type=RecordType.CONFLUENCE_PAGE, body=body)


def _issue(rid: str, url: str, mentions: list[str] | None = None) -> Spec:
    return Spec(rid, url, list(mentions or []))


async def _all_orders(mode: str, actors: Any) -> int:  # noqa: ANN401
    """Every order of ``actors``; run_world asserts after each that the stored links are the ones the final records
    give, and that nothing is left owed."""

    async def one(choices: list[int]) -> list[tuple[int, int]]:
        return await run_world(mode, choices, actors)

    runs, _seed = await explore(one)
    return runs


MODES = [READ_COMMITTED, SNAPSHOT]


class TestPageLinksInEveryOrder:
    @pytest.mark.parametrize("mode", MODES)
    @pytest.mark.parametrize("body", [
        _doc(_para(_text("the checklist", href=ISSUE_URL))),
        _doc(_para({"type": "inlineCard", "attrs": {"url": ISSUE_URL}})),
        _doc(_para(_text(f"see {ISSUE_URL}"))),
        _doc(_para(_text("see PA-1"))),
    ], ids=["link", "smart-link", "typed-address", "typed-key"])
    async def test_a_page_naming_an_issue_joins_whichever_is_saved_first(self, mode: str, body: dict) -> None:
        assert await _all_orders(mode, lambda w: {
            "page": lambda: w.save(_page(body)),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL)),
        }) > 1

    @pytest.mark.parametrize("mode", MODES)
    async def test_a_page_and_an_issue_naming_each_other_are_one_neighbour(self, mode: str) -> None:
        await _all_orders(mode, lambda w: {
            "page": lambda: w.save(_page(_doc(_para({"type": "inlineCard", "attrs": {"url": ISSUE_URL}})))),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL, [PAGE_URL])),
        })


async def _final_links(actors: Any) -> set[tuple[str, str, str]]:  # noqa: ANN401
    seen: list[set[tuple[str, str, str]]] = []

    def check(world: World) -> None:
        world.assert_all_present()
        seen.append(world.double.links())

    await run_world(READ_COMMITTED, [], actors, check=check)
    return seen[-1]


class TestWhatJoinsNothing:
    async def test_a_two_way_link_is_one_neighbour_from_either_side(self) -> None:
        links = await _final_links(lambda w: {
            "page": lambda: w.save(_page(_doc(_para({"type": "inlineCard", "attrs": {"url": ISSUE_URL}})))),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL, [PAGE_URL])),
        })
        linked = RecordRelations.LINKED_TO.value
        assert links == {("page-b", "issue-a", linked), ("issue-a", "page-b", linked)}
        # Neighbours are read without direction (``get_linked_records``): one each, not two.
        neighbours = {rid: {b if a == rid else a for a, b, _ in links if rid in (a, b)} for rid in ("page-b", "issue-a")}
        assert neighbours == {"page-b": {"issue-a"}, "issue-a": {"page-b"}}

    async def test_a_key_no_synced_issue_has_joins_nothing(self) -> None:
        links = await _final_links(lambda w: {
            "page": lambda: w.save(_page(_doc(_para(_text("ZZ-9 and UTF-8"))))),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL)),
        })
        assert links == set()

    async def test_a_macro_of_another_server_does_not_join_the_synced_issue_with_its_key(self) -> None:
        links = await _final_links(lambda w: {
            "page": lambda: w.save(_page(_doc(_para(_jira_macro(server="Partner Jira", serverId="ff00", key="PA-1"))))),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL)),
        })
        assert links == set()

    async def test_an_address_on_a_site_the_org_does_not_sync_joins_nothing(self) -> None:
        links = await _final_links(lambda w: {
            "page": lambda: w.save(_page(_doc(_para({"type": "inlineCard", "attrs": {"url": f"{OTHER_SITE}/browse/PA-1"}})))),
            "issue": lambda: w.save(_issue("issue-a", ISSUE_URL)),
        })
        assert links == set()


def _stored(revision: str, *, links_read: bool = True) -> MagicMock:
    return MagicMock(id="rec-p1", external_revision_id=revision, link_refs_digest="d" if links_read else None)


class TestWhenTheSyncReadsAPagesLinks:
    @pytest.mark.parametrize(("existing", "reads"), [
        (None, True),
        (_stored("1:c1"), False),
        (_stored("2:c1"), True),
        (_stored("1:c1", links_read=False), True),
    ], ids=["new", "unchanged", "new-revision", "never-read"])
    def test_a_new_or_changed_page_or_one_never_read(self, existing: Any, reads: bool) -> None:  # noqa: ANN401
        c = _mk_connector()
        assert c._reads_page_links(MagicMock(external_revision_id="1:c1"), existing) is reads

    def test_a_page_saved_while_its_links_were_unread_is_read_again(self) -> None:
        c = _mk_connector()
        record = MagicMock(external_revision_id="2:c1")
        c._set_page_links(record, None, _stored("1:c1"))
        assert record.related_external_records is None
        assert record.external_revision_id == "2:c1" + LINKS_UNREAD_SUFFIX
        # The next listing gives the page's own revision, which differs: its links are read again.
        assert c._reads_page_links(MagicMock(external_revision_id="2:c1"), _stored(record.external_revision_id))
        assert c._links_may_be_unread(_sync_page_data_with_attachments([]) | {"version": {"number": 2}},
                                      _stored(record.external_revision_id))

    def test_a_read_marks_nothing_and_a_mark_is_not_doubled(self) -> None:
        c = _mk_connector()
        read = MagicMock(external_revision_id="2:c1")
        c._set_page_links(read, [], _stored("1:c1"))
        assert (read.related_external_records, read.external_revision_id) == ([], "2:c1")
        marked = MagicMock(external_revision_id="2:c1" + LINKS_UNREAD_SUFFIX)
        c._set_page_links(marked, None, _stored("1:c1"))
        assert marked.external_revision_id == "2:c1" + LINKS_UNREAD_SUFFIX

    @pytest.mark.parametrize("existing", [
        None, _stored("2:c1", links_read=False), _stored("1:c1", links_read=False), _stored("2:c1"),
    ], ids=["new", "never-read", "never-read-new-revision", "same-revision"])
    def test_a_page_holding_no_links_of_an_older_revision_is_not_marked(self, existing: Any) -> None:  # noqa: ANN401
        # A mark would make an unchanged page read as changed and be indexed again; one holding no links reads its
        # links on its next read anyway (its stored digest stays None).
        c = _mk_connector()
        record = MagicMock(external_revision_id="2:c1")
        c._set_page_links(record, None, existing)
        assert record.related_external_records is None
        assert record.external_revision_id == "2:c1"

    def test_the_listing_marks_the_same_pages_for_the_batch_read(self) -> None:
        c = _mk_connector()
        item = _sync_page_data_with_attachments([])
        assert c._links_may_be_unread(item, None)
        assert not c._links_may_be_unread(item, _stored("1:c1"))
        assert not c._links_may_be_unread(item, _stored("1"))
        assert c._links_may_be_unread(item, _stored("2:c1"))
        assert c._links_may_be_unread(item, _stored("1:c1", links_read=False))


def _ds_with_bodies(bodies: dict[str, dict[str, Any]]) -> MagicMock:
    ds = _mock_ds_for_embedded_images(attachments_v2=[], adf_body=_doc())
    ds.get_pages = AsyncMock(return_value=_mk_resp(200, {"results": [
        {"id": item_id, "body": {"atlas_doc_format": {"value": json.dumps(body)}}} for item_id, body in bodies.items()
    ]}))
    return ds


def _sync_with(c: Any, ds: MagicMock, items: list[dict[str, Any]], stored: dict[str, Any]) -> list[MagicMock]:  # noqa: ANN401
    _setup_sync_content(c)
    ds.get_pages_v1 = AsyncMock(return_value=_mk_resp(200, {"results": items, "_links": {}}))
    c._get_fresh_datasource = AsyncMock(return_value=ds)
    c._fetch_page_permissions = AsyncMock(return_value=[])
    records = {item["id"]: MagicMock(id=f"rec-{item['id']}", external_revision_id="1:c1", inherit_permissions=True,
                                     related_external_records=None) for item in items}

    async def process(data: dict[str, Any], *_args: Any, **_kwargs: Any) -> MagicMock:  # noqa: ANN401
        return MagicMock(record=records[data["id"]])

    c._process_webpage_with_update = process
    c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value=stored)
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
    return [records[item["id"]] for item in items]


def _checkpoints(c: Any) -> list[str]:  # noqa: ANN401
    return [call.args[1]["last_sync_time"] for call in c.pages_sync_point.update_sync_point.await_args_list
            if call.args[1].get("last_sync_time")]


class TestTheSyncSetsAPagesLinks:
    async def test_new_pages_are_read_together_and_get_the_issues_they_name(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({
            "100001": _doc(_para(_text("see PA-1"))),
            "100002": _doc(_para({"type": "inlineCard", "attrs": {"url": ISSUE_URL}})),
        })
        items = [_sync_page_data_with_attachments([]), _sync_page_data_with_attachments([], item_id="100002")]
        first, second = _sync_with(c, ds, items, {})

        listing = await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        assert listing.complete and _checkpoints(c)
        ds.get_pages.assert_awaited_once()
        assert ds.get_pages.await_args.kwargs["id"] == [100001, 100002]
        ds.get_page_content_v2.assert_not_awaited()
        assert _named(first.related_external_records) == {("key", "PA-1")}
        assert _named(second.related_external_records) == {("url", ISSUE_URL)}

    async def test_an_unchanged_page_reads_no_body_and_keeps_its_links(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        [record] = _sync_with(c, ds, [_sync_page_data_with_attachments([])], {"100001": _stored("1:c1")})

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        ds.get_pages.assert_not_awaited()
        ds.get_page_content_v2.assert_not_awaited()
        assert record.related_external_records is None

    async def test_a_body_that_cannot_be_read_keeps_the_stored_links(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        [record] = _sync_with(c, ds, [_sync_page_data_with_attachments([])], {})

        listing = await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        ds.get_page_content_v2.assert_awaited_once()
        assert record.related_external_records is None
        assert record.external_revision_id == "1:c1"
        saved = c.data_entities_processor.on_new_records.call_args[0][0]
        assert [r for r, _ in saved] == [record]
        # The checkpoint moves: one unreadable body does not hold the space's window. The page is read again by id.
        assert listing.complete and _checkpoints(c)
        assert c._links_reads[("S1", RecordType.CONFLUENCE_PAGE)] == ({"100001"}, set())

    async def test_an_unchanged_page_never_read_whose_body_cannot_be_read_keeps_its_revision(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        stored = {"100001": _stored("1:c1", links_read=False)}
        [record] = _sync_with(c, ds, [_sync_page_data_with_attachments([])], stored)

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        ds.get_page_content_v2.assert_awaited_once()
        assert record.related_external_records is None
        # Still the stored revision: the page is not taken as changed, and its next sync reads its links again.
        assert record.external_revision_id == "1:c1"
        assert c._reads_page_links(record, stored["100001"])

    async def test_a_body_read_on_its_own_serves_the_links_and_the_images(self) -> None:
        c = _mk_connector()
        image = {"id": "img-1", "title": "a.png", "mediaType": "image/png"}
        ds = _mock_ds_for_embedded_images(attachments_v2=[image], adf_body=_doc(_para(_text(f"see {ISSUE_URL}"))))
        [record] = _sync_with(c, ds, [_sync_page_data_with_attachments([image])], {})

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        ds.get_page_content_v2.assert_awaited_once()
        assert _named(record.related_external_records) == {("url", ISSUE_URL)}


def _reindexed(c: Any, data: dict[str, Any]) -> MagicMock:  # noqa: ANN401
    ds = MagicMock()
    ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(200, data))
    c._get_fresh_datasource = AsyncMock(return_value=ds)
    c._comments_indexed = AsyncMock(return_value=True)
    c._fetch_page_permissions = AsyncMock(return_value=[])
    return ds


def _owed_store(c: Any, before: dict[str, list[str]]) -> dict[str, Any]:  # noqa: ANN401
    """The links-owed sync points, keyed by record type, read from ``before`` and written back into the result."""
    written: dict[str, Any] = {}

    async def read(key: str) -> dict[str, Any] | None:
        for kind, ids in before.items():
            if "links_owed" in key and kind in key:
                return {"ids": json.dumps(ids)}
        return None

    async def update(key: str, data: dict[str, Any]) -> None:
        if "links_owed" in key:
            written[key] = json.loads(data["ids"])

    c.pages_sync_point.read_sync_point = AsyncMock(side_effect=read)
    c.pages_sync_point.update_sync_point = AsyncMock(side_effect=update)
    return written


class TestLinksOwedAreReadAgain:
    async def test_a_page_whose_body_could_not_be_read_is_kept_for_the_next_sync(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        _sync_with(c, ds, [_sync_page_data_with_attachments([])], {})
        written = _owed_store(c, {})
        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        await c._retry_links_owed("S1")

        assert list(written.values()) == [["100001"]]

    async def test_the_next_sync_reads_an_owed_page_by_id_and_forgets_it_once_read(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({"100001": _doc(_para(_text(f"see {ISSUE_URL}")))})
        [record] = _sync_with(c, ds, [_sync_page_data_with_attachments([])], {"100001": _stored("1:c1" + LINKS_UNREAD_SUFFIX)})
        written = _owed_store(c, {"CONFLUENCE_PAGE/": ["100001"]})

        await c._retry_links_owed("S1")

        assert ds.get_pages_v1.await_args.kwargs["within_ids"] == ["100001"]
        assert _named(record.related_external_records) == {("url", ISSUE_URL)}
        assert list(written.values()) == [[]]

    async def test_a_page_whose_body_still_cannot_be_read_stays_owed(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        _sync_with(c, ds, [_sync_page_data_with_attachments([])], {"100001": _stored("1:c1" + LINKS_UNREAD_SUFFIX)})
        _owed_store(c, {"CONFLUENCE_PAGE/": ["100001"]})

        await c._retry_links_owed("S1")

        ds.get_pages_v1.assert_awaited_once()
        # Unchanged, so nothing is written: the stored list still holds the page.
        assert c.pages_sync_point.update_sync_point.await_count == 0

    async def test_a_page_gone_or_left_out_is_forgotten(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        _sync_with(c, ds, [], {})
        written = _owed_store(c, {"CONFLUENCE_PAGE/": ["100001"]})

        await c._retry_links_owed("S1")

        assert list(written.values()) == [[]]

    async def test_a_page_read_in_this_sync_is_not_read_again(self) -> None:
        c = _mk_connector()
        ds = _ds_with_bodies({})
        _sync_with(c, ds, [], {})
        c._note_links_read("S1", RecordType.CONFLUENCE_PAGE, "100001", read=True)
        written = _owed_store(c, {"CONFLUENCE_PAGE/": ["100001"]})

        await c._retry_links_owed("S1")

        ds.get_pages_v1.assert_not_awaited()
        assert list(written.values()) == [[]]

    @pytest.mark.parametrize("bound", [None, 1])
    async def test_a_space_sync_that_fails_after_a_failed_body_read_still_stores_its_id(
        self, monkeypatch: pytest.MonkeyPatch, bound: int | None,
    ) -> None:
        if bound:
            monkeypatch.setattr("app.connectors.sources.atlassian.confluence_cloud.connector.LINKS_OWED_MAX", bound)
        c = _mk_connector()
        ds = _ds_with_bodies({})
        ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        _sync_with(c, ds, [_sync_page_data_with_attachments([])], {})
        written = _owed_store(c, {"CONFLUENCE_PAGE/": ["099999", "100000"]})
        c._sync_folders = AsyncMock(return_value=None)
        c._remove_folders_gone = AsyncMock()
        c._reindex_pages_with_changed_comments = AsyncMock()
        c._remove_content_gone_from_source = AsyncMock(side_effect=RuntimeError("graph read failed"))
        space = MagicMock(short_name="S1", external_group_id="sp1")
        space.name = "Space 1"

        with pytest.raises(RuntimeError):
            await c._sync_space_content(space)

        # The ids owed before are kept too: the sync ended before reading them again.
        assert list(written.values()) == [["099999", "100000", "100001"][: bound or 3]]
        assert c._links_reads == {}

    @pytest.mark.parametrize(("outcome", "kept"), [
        ("links-saved", []),
        ("empty-document-saved", []),
        ("gone-or-left-out", []),
        ("save-fails", ["100001"]),
        ("body-read-fails", ["100001"]),
        ("no-document-value", ["100001"]),
        ("listing-fails", ["100001"]),
        ("restrictions-unread", ["100001"]),
        ("fails-before-the-batch", ["100001"]),
    ])
    async def test_an_id_leaves_the_list_only_once_its_links_are_saved_or_it_is_gone(
        self, outcome: str, kept: list[str],
    ) -> None:
        c = _mk_connector()
        body = _doc() if outcome == "empty-document-saved" else _doc(_para(_text(f"see {ISSUE_URL}")))
        unread_body = outcome in ("body-read-fails", "no-document-value")
        ds = _ds_with_bodies({} if unread_body else {"100001": body})
        items = [] if outcome == "gone-or-left-out" else [_sync_page_data_with_attachments([])]
        if outcome == "fails-before-the-batch":
            # Another page of the same listing page saves, so the batch save succeeds without the one that failed.
            items.append(_sync_page_data_with_attachments([], item_id="100002"))
            ds = _ds_with_bodies({"100001": body, "100002": body})
        _sync_with(c, ds, items, {"100001": _stored("1:c1" + LINKS_UNREAD_SUFFIX)})
        if outcome == "fails-before-the-batch":
            reader = c._content_reader()
            fields_for = reader.fields_for

            async def fails_for_the_owed_page(datasource: Any, content_type: str, item_id: str, *args: Any) -> Any:  # noqa: ANN401
                if item_id == "100001":
                    raise RuntimeError("metadata read failed")
                return await fields_for(datasource, content_type, item_id, *args)

            reader.fields_for = fails_for_the_owed_page
        if outcome == "body-read-fails":
            ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(503, {}))
        if outcome == "no-document-value":
            ds.get_page_content_v2 = AsyncMock(return_value=_mk_resp(200, {"id": "100001", "body": {}}))
        if outcome == "save-fails":
            c.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("write failed"))
            c.data_entities_processor.on_record_content_update = AsyncMock(side_effect=RuntimeError("write failed"))
        if outcome == "listing-fails":
            ds.get_pages_v1 = AsyncMock(return_value=_mk_resp(503, {}))
        if outcome == "restrictions-unread":
            c._fetch_page_permissions = AsyncMock(return_value=None)
        written = _owed_store(c, {"CONFLUENCE_PAGE/": ["100001"]})
        c._sync_space_parts = AsyncMock()
        space = MagicMock(short_name="S1", external_group_id="sp1")
        space.name = "Space 1"

        await c._sync_space_content(space)

        assert ds.get_pages_v1.await_args.kwargs["within_ids"] == ["100001"]
        # Nothing written means the stored list, which holds the id, stays.
        assert written.get(next(iter(written), ""), ["100001"]) == kept
        assert c._links_reads == {}

    async def test_the_list_is_bounded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.connectors.sources.atlassian.confluence_cloud.connector.LINKS_OWED_MAX", 2)
        c = _mk_connector()
        _sync_with(c, _ds_with_bodies({}), [], {})
        for item_id in ("3", "1", "2"):
            c._note_links_read("S1", RecordType.CONFLUENCE_PAGE, item_id, read=False)
        written = _owed_store(c, {})

        await c._retry_links_owed("S1")

        assert list(written.values()) == [["1", "2"]]


class TestAReindexReadsThePagesLinks:
    def _page_data(self, body: Any) -> dict[str, Any]:  # noqa: ANN401
        data = _sync_page_data_with_attachments([]) | {"version": {"number": 2}, "spaceId": "sp1"}
        if body is not None:
            data["body"] = {"atlas_doc_format": {"value": json.dumps(body)}}
        return data

    async def test_a_changed_page_is_read_with_its_links(self) -> None:
        c = _mk_connector()
        ds = _reindexed(c, self._page_data(_doc(_para(_text(f"see {ISSUE_URL}")))))
        stored = MagicMock(id="rec-p1", external_record_id="100001", external_revision_id="1:c1", version=1,
                           mime_type="text/blocks")

        record, _permissions = await c._check_and_fetch_updated_page("org-1", stored)

        assert ds.get_page_content_v2.await_args.kwargs["body_format"] == "atlas_doc_format"
        assert _named(record.related_external_records) == {("url", ISSUE_URL)}
        assert record.external_revision_id == "2:c1"

    @pytest.mark.parametrize("kind", ["page", "blogpost"])
    async def test_an_unchanged_page_never_read_is_read_with_its_links(self, kind: str) -> None:
        c = _mk_connector()
        data = self._page_data(_doc(_para(_text(f"see {ISSUE_URL}"))))
        ds = _reindexed(c, data)
        ds.get_blog_post_by_id = AsyncMock(return_value=_mk_resp(200, data))
        check = c._check_and_fetch_updated_page if kind == "page" else c._check_and_fetch_updated_blogpost
        stored = MagicMock(id="rec-p1", external_record_id="100001", external_revision_id="2:c1", version=1,
                           mime_type="text/blocks", link_refs_digest=None, is_placeholder=False)

        record, _permissions = await check("org-1", stored)

        assert _named(record.related_external_records) == {("url", ISSUE_URL)}
        assert (record.external_revision_id, record.version) == ("2:c1", 1)

    @pytest.mark.parametrize("kind", ["page", "blogpost"])
    async def test_an_unchanged_page_whose_links_were_read_is_not_read_again(self, kind: str) -> None:
        c = _mk_connector()
        data = self._page_data(_doc())
        ds = _reindexed(c, data)
        ds.get_blog_post_by_id = AsyncMock(return_value=_mk_resp(200, data))
        check = c._check_and_fetch_updated_page if kind == "page" else c._check_and_fetch_updated_blogpost
        stored = MagicMock(id="rec-p1", external_record_id="100001", external_revision_id="2:c1", version=1,
                           mime_type="text/blocks", link_refs_digest="d")

        assert await check("org-1", stored) is None

    @pytest.mark.parametrize("kind", ["page", "blogpost"])
    async def test_an_unchanged_placeholder_is_not_read_again(self, kind: str) -> None:
        # A placeholder is given no reference digest, so a missing one does not mean its links are owed.
        c = _mk_connector()
        data = self._page_data(_doc())
        ds = _reindexed(c, data)
        ds.get_blog_post_by_id = AsyncMock(return_value=_mk_resp(200, data))
        check = c._check_and_fetch_updated_page if kind == "page" else c._check_and_fetch_updated_blogpost
        stored = MagicMock(id="rec-p1", external_record_id="100001", external_revision_id="2:c1", version=1,
                           mime_type="text/blocks", link_refs_digest=None, is_placeholder=True)

        assert await check("org-1", stored) is None

    async def test_a_page_read_without_its_body_keeps_its_links_owed(self) -> None:
        c = _mk_connector()
        _reindexed(c, self._page_data(None))
        stored = MagicMock(id="rec-p1", external_record_id="100001", external_revision_id="1:c1", version=1,
                           mime_type="text/blocks")

        record, _permissions = await c._check_and_fetch_updated_page("org-1", stored)

        assert record.related_external_records is None
        assert record.external_revision_id == "2:c1" + LINKS_UNREAD_SUFFIX


class TestListedBodiesForLinks:
    async def test_items_whose_links_are_read_are_in_the_one_batch_read(self) -> None:
        ds = MagicMock()
        ds.get_pages = AsyncMock(return_value=_mk_resp(200, {"results": [
            {"id": "2", "body": {"atlas_doc_format": {"value": "{}"}}},
        ]}))
        bodies = ListedBodies([{"id": "1"}, {"id": "2"}, {"id": "3"}], link_ids={"2"})

        assert await bodies.body_of(ds, "page", "2", MagicMock()) == (True, "{}")
        assert ds.get_pages.await_args.kwargs["id"] == [2]
        assert await bodies.body_of(ds, "page", "3", MagicMock()) == (False, None)
