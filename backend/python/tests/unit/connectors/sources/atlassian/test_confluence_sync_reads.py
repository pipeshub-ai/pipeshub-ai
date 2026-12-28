"""Confluence Cloud sync: the reads a listing page saves, and pages saved while the next is read.

- restrictions the listing carried are used as they are, unless a list may be cut short;
- the stored records of a listing page are read in one query, ids it did not cover one by one;
- a page with no image attachment that could be inlined reads no comments, and its body only for its links;
- the bodies of a listing page's items with images are read in one call, any it misses one by one;
- a page is saved while the next is read, one save at a time, in listing order, and a failed
  save stops the listing.
"""

import asyncio
import inspect
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.confluence_cloud.connector import (
    ListedBodies,
    PageWrites,
)
from app.ee.permission_sync.confluence_cloud import ConfluenceCloudPermissionsMixin
from app.models.entities import RecordType
from tests.unit.connectors.sources.test_confluence_connector import (
    _mk_connector,
    _mk_resp,
    _mock_ds_for_embedded_images,
    _setup_sync_content,
    _sync_page_data_with_attachments,
)

_listed = ConfluenceCloudPermissionsMixin._listed_restrictions


def _principals(users: list[dict[str, Any]], groups: list[dict[str, Any]], **page: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "user": {"results": users, "size": len(users), "limit": 100, **page},
        "group": {"results": groups, "size": len(groups), "limit": 100},
    }


def _restrictions(read: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    return {"restrictions": {"read": {"restrictions": read}, "update": {"restrictions": update}}}


class TestListedRestrictions:
    def test_complete_lists_are_used_as_they_are(self) -> None:
        alice = {"accountId": "a-1"}
        devs = {"name": "devs", "id": "g-1"}
        out = _listed(_restrictions(_principals([alice], [devs]), _principals([], [])))
        assert out == [
            {"operation": "read", "restrictions": {"user": {"results": [alice]}, "group": {"results": [devs]}}},
            {"operation": "update", "restrictions": {"user": {"results": []}, "group": {"results": []}}},
        ]

    @pytest.mark.parametrize("page", [
        {"totalSize": 5},                      # more than the page holds
        {"limit": 1},                          # a full page may hide more
        {"_links": {"next": "/next"}},         # says so outright
        {"size": 2},                           # counts one the list does not hold
    ])
    def test_a_list_that_may_be_cut_short_is_read_instead(self, page: dict[str, Any]) -> None:
        item = _restrictions(_principals([{"accountId": "a-1"}], [], **page), _principals([], []))
        assert _listed(item) is None

    @pytest.mark.parametrize("item", [
        None,
        {},
        {"restrictions": {}},
        {"restrictions": {"read": {"restrictions": _principals([], [])}}},          # no update list
        {"restrictions": {"read": {"restrictions": {"user": {"results": []}}},      # no group list
                          "update": {"restrictions": _principals([], [])}}},
    ])
    def test_missing_lists_are_read_instead(self, item: Any) -> None:  # noqa: ANN401
        assert _listed(item) is None


class TestStoredRecordsOfAListingPage:
    async def test_one_read_for_the_page_and_its_attachments(self) -> None:
        c = _mk_connector()
        stored_page = MagicMock(id="rec-p1")
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={"100001": stored_page})
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)
        items = [_sync_page_data_with_attachments([{"id": "att1"}, {"id": "att2"}])]

        stored = await c._stored_records_of(items, with_attachments=True)

        c.data_entities_processor.get_records_by_external_ids.assert_awaited_once_with(
            c.connector_id, ["100001", "att1", "att2"],
        )
        assert stored == {"100001": stored_page, "att1": None, "att2": None}
        assert await c._stored_record(stored, "100001") is stored_page
        assert await c._stored_record(stored, "att2") is None
        # Only an id the page did not cover is read on its own.
        await c._stored_record(stored, "att3")
        c.data_entities_processor.get_record_by_external_id.assert_awaited_once_with(
            connector_id=c.connector_id, external_record_id="att3",
        )

    async def test_a_failed_read_falls_back_to_one_by_one(self) -> None:
        c = _mk_connector()
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(side_effect=RuntimeError("down"))
        single = MagicMock(id="rec-p1")
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=single)

        stored = await c._stored_records_of([{"id": "100001"}], with_attachments=False)

        assert stored == {}
        assert await c._stored_record(stored, "100001") is single

    async def test_sync_content_reads_the_page_once(self) -> None:
        c = _mk_connector()
        _setup_sync_content(c)
        attachments = [{"id": "pdf-1", "title": "doc.pdf", "mediaType": "application/pdf"}]
        ds = _mock_ds_for_embedded_images(attachments_v2=attachments, adf_body={"type": "doc", "content": []})
        ds.get_pages_v1 = AsyncMock(return_value=_mk_resp(200, {
            "results": [_sync_page_data_with_attachments(attachments), _sync_page_data_with_attachments([], item_id="100002")],
            "_links": {},
        }))
        c._get_fresh_datasource = AsyncMock(return_value=ds)
        c._fetch_page_permissions = AsyncMock(return_value=[])
        c._process_webpage_with_update = AsyncMock(
            return_value=MagicMock(record=MagicMock(id="rec-p1", inherit_permissions=True))
        )
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(return_value={})
        c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=None)

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        c.data_entities_processor.get_records_by_external_ids.assert_awaited_once_with(
            c.connector_id, ["100001", "pdf-1", "100002"],
        )
        c.data_entities_processor.get_record_by_external_id.assert_not_awaited()


class TestNoImageNoBodyRead:
    async def test_a_page_without_images_reads_no_comments_and_its_body_only_for_links(self) -> None:
        c = _mk_connector()
        _setup_sync_content(c)
        attachments = [{"id": "pdf-1", "title": "doc.pdf", "mediaType": "application/pdf"}]
        ds = _mock_ds_for_embedded_images(attachments_v2=attachments, adf_body={"type": "doc", "content": []})
        ds.get_pages_v1 = AsyncMock(return_value=_mk_resp(200, {
            "results": [_sync_page_data_with_attachments(attachments)], "_links": {},
        }))
        c._get_fresh_datasource = AsyncMock(return_value=ds)
        c._fetch_page_permissions = AsyncMock(return_value=[])
        c._process_webpage_with_update = AsyncMock(
            return_value=MagicMock(record=MagicMock(id="rec-p1", inherit_permissions=True))
        )

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)

        # A new page's body is read once, for the records it names (the batch read is not set up here).
        ds.get_page_content_v2.assert_awaited_once()
        ds.get_page_footer_comments.assert_not_awaited()
        ds.get_page_inline_comments.assert_not_awaited()
        saved = c.data_entities_processor.on_new_records.call_args[0][0]
        assert [r.external_record_id for r, _ in saved if getattr(r, "record_type", None) == RecordType.FILE] == ["pdf-1"]


class TestPageWrites:
    async def test_saves_run_one_at_a_time_in_order(self) -> None:
        writes = PageWrites(MagicMock())
        events: list[str] = []
        gate = asyncio.Event()

        async def save(name: str, wait: bool) -> None:
            events.append(f"start {name}")
            if wait:
                await gate.wait()
            events.append(f"end {name}")

        await writes.submit(save("p1", True))
        await asyncio.sleep(0)
        events.append("reading p2")          # the next page is read while p1 is saved
        submit_p2 = asyncio.create_task(writes.submit(save("p2", False)))
        await asyncio.sleep(0)
        assert events == ["start p1", "reading p2"]   # p2 waits for p1
        gate.set()
        await submit_p2
        await writes.drain()
        assert events == ["start p1", "reading p2", "end p1", "start p2", "end p2"]

    async def test_a_failed_save_raises_on_every_later_call(self) -> None:
        writes = PageWrites(MagicMock())

        async def fail() -> None:
            raise RuntimeError("write failed")

        async def later() -> None:
            raise AssertionError("must not start after a failed save")

        await writes.submit(fail())
        with pytest.raises(RuntimeError, match="write failed"):
            await writes.drain()
        unsaved = later()
        with pytest.raises(RuntimeError, match="write failed"):
            await writes.submit(unsaved)
        assert inspect.getcoroutinestate(unsaved) == inspect.CORO_CLOSED
        with pytest.raises(RuntimeError, match="write failed"):
            await writes.drain()

    async def test_settle_logs_instead_of_raising(self) -> None:
        logger = MagicMock()
        writes = PageWrites(logger)

        async def fail() -> None:
            raise RuntimeError("write failed")

        await writes.submit(fail())
        await writes.settle(ValueError("another error"))
        logger.warning.assert_called_once()

    async def test_settle_does_not_log_the_error_already_on_its_way_out(self) -> None:
        logger = MagicMock()
        writes = PageWrites(logger)

        async def fail() -> None:
            raise RuntimeError("write failed")

        await writes.submit(fail())
        with pytest.raises(RuntimeError) as raised:
            await writes.drain()
        await writes.settle(raised.value)
        logger.warning.assert_not_called()

    async def test_cancel_cancels_the_save_in_flight(self) -> None:
        writes = PageWrites(MagicMock())
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def slow() -> None:
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        await writes.submit(slow())
        await started.wait()
        await writes.cancel()
        assert cancelled.is_set()

    async def test_sync_content_stops_when_a_page_save_fails(self) -> None:
        c = _mk_connector()
        _setup_sync_content(c)
        first = _sync_page_data_with_attachments([], item_id="100001")
        second = _sync_page_data_with_attachments([], item_id="100002")
        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(side_effect=[
            _mk_resp(200, {"results": [first], "_links": {"next": "/wiki/rest/api/content/search?cursor=c2"}}),
            _mk_resp(200, {"results": [second], "_links": {}}),
        ])
        c._get_fresh_datasource = AsyncMock(return_value=ds)
        c._fetch_page_permissions = AsyncMock(return_value=[])
        c._process_webpage_with_update = AsyncMock(
            return_value=MagicMock(record=MagicMock(id="rec", inherit_permissions=True))
        )
        c.data_entities_processor.on_new_records = AsyncMock(side_effect=RuntimeError("write failed"))

        with pytest.raises(RuntimeError, match="write failed"):
            await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)
        # No checkpoint moved past a page that was not saved.
        c.pages_sync_point.update_sync_point.assert_not_awaited()

    async def test_the_next_page_reads_stored_records_after_the_previous_page_is_saved(self) -> None:
        # Offset paging can list an item on two pages when content changes under the listing.
        c = _mk_connector()
        _setup_sync_content(c)
        item = _sync_page_data_with_attachments([], item_id="100001")
        ds = MagicMock()
        ds.get_pages_v1 = AsyncMock(side_effect=[
            _mk_resp(200, {"results": [item], "_links": {"next": "/wiki/rest/api/content/search?cursor=c2"}}),
            _mk_resp(200, {"results": [item], "_links": {}}),
        ])
        c._get_fresh_datasource = AsyncMock(return_value=ds)
        c._fetch_page_permissions = AsyncMock(return_value=[])
        c._process_webpage_with_update = AsyncMock(
            return_value=MagicMock(record=MagicMock(id="rec", inherit_permissions=True))
        )
        saved: dict[str, Any] = {}
        seen: list[Any] = []

        async def save(*_a: Any, **_k: Any) -> None:  # noqa: ANN401
            await asyncio.sleep(0.01)
            saved["100001"] = MagicMock(id="rec")

        async def read(_connector_id: str, ids: list[str]) -> dict[str, Any]:
            seen.append(saved.get("100001"))
            return {i: saved.get(i) for i in ids}

        c.data_entities_processor.on_new_records = AsyncMock(side_effect=save)
        c.data_entities_processor.get_records_by_external_ids = AsyncMock(side_effect=read)

        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)
        assert seen[0] is None and seen[1] is not None


# One attachment as the listing's inline (v1) list and as the v2 attachment list give it (the simulator's answers,
# which follow the vendor's API specs).
_BY = {"type": "known", "accountId": "712020:ba0b", "accountType": "atlassian", "publicName": "Joshua Johnson",
       "displayName": "Joshua Johnson", "isExternalCollaborator": False}
_V1_ATTACHMENT = {
    "id": "att5040000013500", "type": "attachment", "status": "current", "title": "roadmap-52.png",
    "metadata": {"mediaType": "image/png", "comment": "", "labels": {"results": [], "size": 0}},
    "extensions": {"mediaType": "image/png", "fileSize": 92028, "comment": "", "mediaTypeDescription": "PNG Image",
                   "fileId": "5a62cc43-7b7d-45ed-851a-c14684722831", "collectionName": "contentId-400000135"},
    "version": {"by": _BY, "when": "2022-02-08T06:46:01.644Z", "number": 1, "minorEdit": False, "message": ""},
    "history": {"latest": True, "createdDate": "2022-02-08T06:46:01.644Z",
                "lastUpdated": {"by": _BY, "when": "2022-02-08T06:46:01.644Z", "number": 1}},
    "_links": {
        "webui": "/pages/viewpageattachments.action?pageId=400000135&preview=/400000135/5040000013500/roadmap-52.png",
        "download": "/download/attachments/400000135/roadmap-52.png?version=1&modificationDate=1644302761644&api=v2",
        "self": "https://x.atlassian.net/wiki/rest/api/content/att5040000013500",
    },
}
_V2_ATTACHMENT = {
    "id": "att5040000013500", "status": "current", "title": "roadmap-52.png", "createdAt": "2022-02-08T06:46:01.644Z",
    "pageId": "400000135", "mediaType": "image/png", "mediaTypeDescription": "PNG Image", "comment": "",
    "fileId": "5a62cc43-7b7d-45ed-851a-c14684722831", "fileSize": 92028,
    "webuiLink": "/pages/viewpageattachments.action?pageId=400000135&preview=/400000135/5040000013500/roadmap-52.png",
    "downloadLink": "/download/attachments/400000135/roadmap-52.png?version=1&modificationDate=1644302761644&api=v2",
    "version": {"number": 1, "message": "", "minorEdit": False, "authorId": "712020:ba0b",
                "createdAt": "2022-02-08T06:46:01.644Z"},
    "_links": {
        "download": "/download/attachments/400000135/roadmap-52.png?version=1&modificationDate=1644302761644&api=v2",
        "webui": "/pages/viewpageattachments.action?pageId=400000135&preview=/400000135/5040000013500/roadmap-52.png",
    },
}
_BASE = "https://x.atlassian.net/wiki"


class TestListedAttachmentsAsV2:
    def test_the_inline_list_converts_to_what_v2_gives(self) -> None:
        from app.connectors.sources.atlassian.confluence_cloud.connector import (
            ConfluenceConnector,
        )

        assert ConfluenceConnector._listed_attachments_as_v2([_V1_ATTACHMENT], "400000135", "page") == [_V2_ATTACHMENT]

    def test_the_records_built_from_either_are_the_same(self) -> None:
        from app.connectors.sources.atlassian.confluence_cloud.connector import (
            ConfluenceConnector,
        )

        c = _mk_connector()
        converted = ConfluenceConnector._listed_attachments_as_v2([_V1_ATTACHMENT], "400000135", "page")
        built = [
            c._transform_to_attachment_file_record(
                att, "400000135", "98300001", parent_node_id="rec-p1", attachment_api_base_url=_BASE,
            )
            for att in (converted[0], _V2_ATTACHMENT)
        ]
        # The id and the build-time stamps are new on every build.
        from_listing, from_v2 = (r.model_dump(exclude={"id", "created_at", "updated_at"}) for r in built)
        assert from_listing == from_v2
        assert from_v2["weburl"].startswith(_BASE)

    @pytest.mark.parametrize("change", [
        lambda a: a["extensions"].pop("fileId"),        # an image is matched to the body by its file id
        lambda a: a["extensions"].pop("fileSize"),      # the inline-size limit reads it
        lambda a: (a["extensions"].pop("mediaType"), a["metadata"].pop("mediaType")),
        lambda a: a.pop("version"),
        lambda a: a.pop("history"),
        lambda a: a["_links"].pop("webui"),
        lambda a: a.update(status="archived"),
    ])
    def test_a_missing_field_reads_v2_instead(self, change: Any) -> None:  # noqa: ANN401
        import copy

        from app.connectors.sources.atlassian.confluence_cloud.connector import (
            ConfluenceConnector,
        )

        att = copy.deepcopy(_V1_ATTACHMENT)
        change(att)
        assert ConfluenceConnector._listed_attachments_as_v2([att], "400000135", "page") is None

    def test_a_blog_post_attachment_names_its_blog_post(self) -> None:
        from app.connectors.sources.atlassian.confluence_cloud.connector import (
            ConfluenceConnector,
        )

        converted = ConfluenceConnector._listed_attachments_as_v2([_V1_ATTACHMENT], "200001", "blogpost")
        assert converted[0]["blogPostId"] == "200001" and "pageId" not in converted[0]


def _page_listing(attachment_list: dict[str, Any], *, base: str | None = _BASE) -> Any:  # noqa: ANN401
    page = _sync_page_data_with_attachments([])
    page["children"] = {"attachment": attachment_list}
    return _mk_resp(200, {"results": [page], "_links": {"base": base} if base else {}})


async def _sync_one_page(listing: Any) -> Any:  # noqa: ANN401
    c = _mk_connector()
    _setup_sync_content(c)
    ds = _mock_ds_for_embedded_images(attachments_v2=[_V2_ATTACHMENT], adf_body={"type": "doc", "content": []})
    ds.get_pages_v1 = AsyncMock(return_value=listing)
    c._get_fresh_datasource = AsyncMock(return_value=ds)
    c._fetch_page_permissions = AsyncMock(return_value=[])
    c._process_webpage_with_update = AsyncMock(
        return_value=MagicMock(record=MagicMock(id="rec-p1", inherit_permissions=True))
    )
    await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)
    return c, ds


class TestSyncUsesACompleteInlineList:
    async def test_no_v2_read_for_a_complete_inline_list(self) -> None:
        c, ds = await _sync_one_page(_page_listing({"results": [_V1_ATTACHMENT], "size": 1, "limit": 25}))

        ds.get_page_attachments.assert_not_awaited()
        saved = c.data_entities_processor.on_new_records.call_args[0][0]
        files = [r for r, _ in saved if getattr(r, "record_type", None) == RecordType.FILE]
        assert [r.weburl for r in files] == [_BASE + _V2_ATTACHMENT["webuiLink"]]

    @pytest.mark.parametrize("listing", [
        _page_listing({"results": [_V1_ATTACHMENT], "size": 2, "limit": 25}),                   # more than listed
        _page_listing({"results": [_V1_ATTACHMENT], "size": 1, "limit": 1}),                    # a full page
        _page_listing({"results": [_V1_ATTACHMENT], "size": 1, "_links": {"next": "/n"}}),      # a next page
        _page_listing({"results": [_V1_ATTACHMENT], "size": 1, "limit": 25}, base=None),         # no base for its links
    ])
    async def test_v2_is_read_when_the_inline_list_may_not_be_whole(self, listing: Any) -> None:  # noqa: ANN401
        _, ds = await _sync_one_page(listing)

        ds.get_page_attachments.assert_awaited_once()


_IMG = {"id": "img-1", "title": "photo.png", "mediaType": "image/png", "fileId": "fid-1", "fileSize": 10}
_PDF = {"id": "pdf-1", "title": "doc.pdf", "mediaType": "application/pdf", "fileSize": 10}
_ADF = {"type": "doc", "content": [{"type": "media", "attrs": {"id": "fid-1", "type": "file", "alt": "photo.png"}}]}


def _bodies_resp(ids: list[str], status: int = 200) -> Any:  # noqa: ANN401
    return _mk_resp(status, {"results": [
        {"id": i, "body": {"atlas_doc_format": {"value": json.dumps(_ADF)}}} for i in ids
    ]})


def _item(item_id: str, attachments: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": item_id, "children": {"attachment": {"results": attachments}}}


class TestListedBodies:
    async def test_one_read_for_the_items_with_images(self) -> None:
        ds = MagicMock(get_pages=AsyncMock(return_value=_bodies_resp(["1", "3"])))
        bodies = ListedBodies([_item("1", [_IMG]), _item("2", [_PDF]), _item("3", [{**_IMG, "mediaType": None,
                                                                                      "extensions": {"mediaType": "image/gif"}}])])
        assert (await bodies.body_of(ds, "page", "1", MagicMock()))[0]
        assert (await bodies.body_of(ds, "page", "3", MagicMock()))[0]
        assert await bodies.body_of(ds, "page", "2", MagicMock()) == (False, None)
        ds.get_pages.assert_awaited_once_with(id=[1, 3], body_format="atlas_doc_format", limit=250)

    async def test_items_before_the_first_asked_are_not_read(self) -> None:
        ds = MagicMock(get_blog_posts=AsyncMock(return_value=_bodies_resp(["2"])))
        bodies = ListedBodies([_item("1", [_IMG]), _item("2", [_IMG])])
        assert (await bodies.body_of(ds, "blogpost", "2", MagicMock()))[0]
        assert await bodies.body_of(ds, "blogpost", "1", MagicMock()) == (False, None)
        ds.get_blog_posts.assert_awaited_once_with(id=[2], body_format="atlas_doc_format", limit=250)

    @pytest.mark.parametrize("answer", [_bodies_resp([]), _bodies_resp(["1"], status=500), RuntimeError("down")])
    async def test_an_item_the_read_missed_is_read_on_its_own(self, answer: Any) -> None:  # noqa: ANN401
        get_pages = AsyncMock(side_effect=answer) if isinstance(answer, Exception) else AsyncMock(return_value=answer)
        bodies = ListedBodies([_item("1", [_IMG])])
        assert await bodies.body_of(MagicMock(get_pages=get_pages), "page", "1", MagicMock()) == (False, None)


class TestSyncReadsListedBodiesOnce:
    async def _sync(self, *, batch: bool) -> tuple[Any, list[str]]:
        c = _mk_connector()
        _setup_sync_content(c)
        ds = _mock_ds_for_embedded_images(attachments_v2=[_IMG, _PDF], adf_body=_ADF)
        if batch:
            ds.get_pages = AsyncMock(return_value=_bodies_resp(["100001", "100002"]))
        ds.get_pages_v1 = AsyncMock(return_value=_mk_resp(200, {"results": [
            _sync_page_data_with_attachments([_IMG, _PDF], item_id="100001", title="P1"),
            _sync_page_data_with_attachments([_IMG, _PDF], item_id="100002", title="P2"),
        ], "_links": {}}))
        c._get_fresh_datasource = AsyncMock(return_value=ds)
        c._fetch_page_permissions = AsyncMock(return_value=[])
        c._process_webpage_with_update = AsyncMock(
            return_value=MagicMock(record=MagicMock(id="rec-p1", inherit_permissions=True))
        )
        await c._sync_content("S1", RecordType.CONFLUENCE_PAGE)
        saved = c.data_entities_processor.on_new_records.call_args[0][0]
        return ds, sorted(r.external_record_id for r, _ in saved if isinstance(r.external_record_id, str))

    async def test_same_records_with_one_body_read(self) -> None:
        ds, batched = await self._sync(batch=True)
        ds.get_pages.assert_awaited_once()
        ds.get_page_content_v2.assert_not_awaited()
        one_by_one_ds, one_by_one = await self._sync(batch=False)
        assert one_by_one_ds.get_page_content_v2.await_count == 2
        assert batched == one_by_one
