"""An RSS entry's new title or link reaches its record on the next sync.

The fake store follows the real one where it matters here:
``get_record_by_external_id`` answers a plain ``Record`` (never a ``FileRecord``),
and ``on_new_records`` rewrites an existing record only when its revision changes.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import feedparser
import pytest
from fastapi import HTTPException

from app.connectors.sources.rss.connector import RSSConnector
from app.connectors.sources.web.fetch_strategy import (
    FetchResponse,
    unsafe_address_response,
)
from app.models.entities import FileRecord, Record
from app.models.permission import Permission

FEED = "https://blog.example.com/rss"
JAN_1 = (2026, 1, 1, 0, 0, 0, 0, 1, 0)
FEB_1 = (2026, 2, 1, 0, 0, 0, 0, 32, 0)
JAN_1_MS = 1767225600000
FEB_1_MS = 1769904000000


class FakeRecordStore:
    """The slice of DataSourceEntitiesProcessor the RSS sync uses, over an in-memory graph."""

    org_id = "org-1"

    def __init__(self) -> None:
        self.by_external_id: dict[str, FileRecord] = {}
        self.metadata_updates: list[str] = []
        self.content_writes: list[str] = []

    async def get_record_by_external_id(self, connector_id: str, external_id: str) -> Record | None:
        stored = self.by_external_id.get(external_id)
        if stored is None:
            return None
        return Record(**{k: v for k, v in stored.model_dump().items() if k in Record.model_fields})

    async def get_file_record_by_id(self, record_id: str) -> FileRecord | None:
        return next((r for r in self.by_external_id.values() if r.id == record_id), None)

    async def on_new_records(self, batch: list[tuple[FileRecord, list[Permission]]]) -> list[FileRecord]:
        for record, _ in batch:
            existing = self.by_external_id.get(record.external_record_id)
            if existing is not None:
                record.id = existing.id
                if existing.external_revision_id == record.external_revision_id:
                    continue
                self.content_writes.append(record.external_record_id)
            self.by_external_id[record.external_record_id] = record.model_copy()
        return [record for record, _ in batch]

    async def on_record_metadata_update(self, record: FileRecord, *, existing_only: bool = False) -> None:
        existing = self.by_external_id.get(record.external_record_id)
        if existing is None:
            if not existing_only:
                self.by_external_id[record.external_record_id] = record.model_copy()
            return
        self.metadata_updates.append(record.external_record_id)
        self.by_external_id[record.external_record_id] = record.model_copy(
            update={"id": existing.id, "indexing_status": existing.indexing_status}
        )

    def name_of(self, external_id: str) -> str:
        return self.by_external_id[external_id].record_name


def _connector(store: FakeRecordStore) -> RSSConnector:
    conn = RSSConnector(
        logger=MagicMock(),
        data_entities_processor=store,
        data_store_provider=MagicMock(),
        config_service=AsyncMock(),
        connector_id="rss-conn-1",
        scope="team",
        created_by="user-1",
    )
    conn.fetch_full_content = False
    conn.session = MagicMock()
    return conn


def _feed(*entries: dict) -> MagicMock:
    feed = MagicMock()
    feed.entries = list(entries)
    feed.feed = {"title": "Blog"}
    return feed


def _entry(title: str, summary: str = "The same body.", guid: str = "urn:post-1",
           link: str = "https://blog.example.com/post-1") -> dict:
    return {"title": title, "link": link, "id": guid, "summary": summary}


async def _sync(conn: RSSConnector, *entries: dict, feed_url: str = FEED) -> None:
    conn.processed_urls.clear()
    with patch.object(conn, "create_record_group", new_callable=AsyncMock), \
         patch.object(conn, "_fetch_and_parse_feed", new_callable=AsyncMock,
                      return_value=_feed(*entries)):
        await conn._process_feed(feed_url, [])


def _parsed_entry(title: str, pub_date: str) -> dict:
    """An entry as feedparser gives it, with a publication date and no update date."""
    rss = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Blog</title><item>'
        f"<guid>urn:post-1</guid><title>{title}</title>"
        f"<link>https://blog.example.com/post-1</link><pubDate>{pub_date}</pubDate>"
        "<description>The same body.</description></item></channel></rss>"
    )
    return feedparser.parse(rss).entries[0]


class TestRetitledEntry:
    @pytest.mark.asyncio
    async def test_a_new_title_on_the_same_text_renames_the_record(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Original title"))
        record_id = store.by_external_id["urn:post-1"].id

        await _sync(conn, _entry("Retitled"))

        assert store.name_of("urn:post-1") == "Retitled"
        assert store.by_external_id["urn:post-1"].id == record_id
        assert store.metadata_updates == ["urn:post-1"]
        # Same text, so nothing is re-indexed.
        assert store.content_writes == []

    @pytest.mark.asyncio
    async def test_a_new_link_on_the_same_text_updates_the_record(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))

        await _sync(conn, _entry("Post", link="https://blog.example.com/posts/post-1"))

        assert store.by_external_id["urn:post-1"].weburl == "https://blog.example.com/posts/post-1"
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_an_unchanged_entry_writes_nothing(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))

        await _sync(conn, _entry("Post"))

        assert store.metadata_updates == []
        assert store.content_writes == []

    @pytest.mark.asyncio
    async def test_new_text_and_title_go_through_the_content_update_alone(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))

        await _sync(conn, _entry("Post, revised", summary="A different body."))

        assert store.name_of("urn:post-1") == "Post, revised"
        assert store.content_writes == ["urn:post-1"]
        assert store.metadata_updates == []

    @pytest.mark.asyncio
    async def test_a_failed_title_update_does_not_stop_the_feed(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("A", guid="urn:a", link="https://blog.example.com/a"),
                    _entry("B", guid="urn:b", link="https://blog.example.com/b"))
        real_update = store.on_record_metadata_update

        async def fail_first(record: FileRecord, **kwargs: bool) -> None:
            if record.external_record_id == "urn:a":
                raise RuntimeError("graph unavailable")
            await real_update(record, **kwargs)

        store.on_record_metadata_update = fail_first  # type: ignore[method-assign]

        await _sync(conn, _entry("A2", guid="urn:a", link="https://blog.example.com/a"),
                    _entry("B2", guid="urn:b", link="https://blog.example.com/b"))

        assert store.name_of("urn:a") == "A"
        assert store.name_of("urn:b") == "B2"

    @pytest.mark.asyncio
    async def test_a_failed_read_of_the_stored_record_changes_nothing(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))
        store.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("graph down"))  # type: ignore[method-assign]

        await _sync(conn, _entry("Retitled"))

        assert store.name_of("urn:post-1") == "Post"
        assert store.metadata_updates == []

    @pytest.mark.asyncio
    async def test_a_failed_title_update_is_retried_by_the_next_sync(self) -> None:
        # RSS keeps no sync checkpoint: every sync re-reads the feed and compares it
        # with the stored record, so an update that failed is found again next time.
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))
        real_update = store.on_record_metadata_update
        store.on_record_metadata_update = AsyncMock(side_effect=RuntimeError("graph down"))  # type: ignore[method-assign]

        await _sync(conn, _entry("Retitled"))
        assert store.name_of("urn:post-1") == "Post"

        store.on_record_metadata_update = real_update  # type: ignore[method-assign]
        await _sync(conn, _entry("Retitled"))

        assert store.name_of("urn:post-1") == "Retitled"
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_a_failed_lookup_is_retried_by_the_next_sync(self) -> None:
        store = FakeRecordStore()
        conn = _connector(store)
        await _sync(conn, _entry("Post"))
        real_lookup = store.get_record_by_external_id
        store.get_record_by_external_id = AsyncMock(side_effect=RuntimeError("graph down"))  # type: ignore[method-assign]

        await _sync(conn, _entry("Retitled"))
        assert store.name_of("urn:post-1") == "Post"

        store.get_record_by_external_id = real_lookup  # type: ignore[method-assign]
        await _sync(conn, _entry("Retitled"))

        assert store.name_of("urn:post-1") == "Retitled"


class TestArticleThatDoesNotLoad:
    """A synced entry whose article page fails keeps its text and takes the feed's metadata."""

    @staticmethod
    async def _synced(store: FakeRecordStore, entry: dict) -> RSSConnector:
        conn = _connector(store)
        conn.fetch_full_content = True
        with patch.object(conn, "_fetch_article_content", new_callable=AsyncMock,
                          return_value="The article text."):
            await _sync(conn, entry)
        store.content_writes.clear()
        return conn

    @staticmethod
    async def _sync_with_failing_article(
        conn: RSSConnector, store: FakeRecordStore, entry: dict, feed_url: str = FEED
    ) -> AsyncMock:
        with patch.object(conn, "_fetch_article_content", new_callable=AsyncMock,
                          side_effect=HTTPException(status_code=404)), \
             patch.object(store, "on_new_records", wraps=store.on_new_records) as new_records:
            await _sync(conn, entry, feed_url=feed_url)
        return new_records

    @pytest.mark.asyncio
    async def test_a_new_title_and_link_are_saved_and_the_stored_text_is_kept(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        before = store.by_external_id["urn:post-1"].model_copy()

        new_records = await self._sync_with_failing_article(
            conn, store, _entry("Release 2.0", link="https://blog.example.com/moved.pdf"))

        after = store.by_external_id["urn:post-1"]
        assert after.record_name == "Release 2.0"
        assert after.weburl == "https://blog.example.com/moved.pdf"
        assert (after.id, after.external_revision_id, after.md5_hash, after.size_in_bytes) == \
               (before.id, before.external_revision_id, before.md5_hash, before.size_in_bytes)
        # The feed gives no dates, and the record is written back whole.
        assert (after.source_created_at, after.source_updated_at) == \
               (before.source_created_at, before.source_updated_at)
        assert store.metadata_updates == ["urn:post-1"]
        # on_new_records is the path that publishes indexing events.
        new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_new_feed_date_alone_is_saved(self) -> None:
        store = FakeRecordStore()
        entry = _entry("Post") | {"published_parsed": (2026, 1, 1, 0, 0, 0, 0, 1, 0)}
        conn = await self._synced(store, entry)
        created = store.by_external_id["urn:post-1"].source_created_at

        await self._sync_with_failing_article(
            conn, store, entry | {"updated_parsed": (2026, 2, 1, 0, 0, 0, 0, 32, 0)})

        after = store.by_external_id["urn:post-1"]
        assert after.source_created_at == created
        assert after.source_updated_at > created
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_an_unchanged_entry_writes_nothing(self) -> None:
        # No dates in the feed: the time of the sync must not count as a change.
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))

        new_records = await self._sync_with_failing_article(conn, store, _entry("Post"))

        assert store.metadata_updates == []
        new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_update_date_alone_leaves_the_stored_publication_date(self) -> None:
        store = FakeRecordStore()
        both = {"published_parsed": JAN_1, "updated_parsed": JAN_1}
        conn = await self._synced(store, _entry("Post") | both)

        await self._sync_with_failing_article(conn, store, _entry("Post") | {"updated_parsed": FEB_1})

        after = store.by_external_id["urn:post-1"]
        assert after.source_created_at == JAN_1_MS
        assert after.source_updated_at == FEB_1_MS
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_a_publication_date_alone_leaves_the_stored_update_date(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post") | {"published_parsed": JAN_1, "updated_parsed": FEB_1})

        # An older publication date alone must not replace the newer stored update date.
        await self._sync_with_failing_article(conn, store, _entry("Post") | {"published_parsed": JAN_1})

        after = store.by_external_id["urn:post-1"]
        assert (after.source_created_at, after.source_updated_at) == (JAN_1_MS, FEB_1_MS)
        assert store.metadata_updates == []

    @pytest.mark.asyncio
    async def test_a_new_publication_date_alone_moves_the_update_date_filled_from_it(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _parsed_entry("Post", "Thu, 01 Jan 2026 00:00:00 GMT"))

        await self._sync_with_failing_article(
            conn, store, _parsed_entry("Post", "Sun, 01 Feb 2026 00:00:00 GMT"))

        after = store.by_external_id["urn:post-1"]
        assert (after.source_created_at, after.source_updated_at) == (FEB_1_MS, FEB_1_MS)
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_another_feed_with_the_same_entry_id_changes_nothing(self) -> None:
        # A URN id is not prefixed with the feed URL, so two feeds can name one record.
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        before = store.by_external_id["urn:post-1"].model_copy()

        new_records = await self._sync_with_failing_article(
            conn, store, _entry("Other feed's title", link="https://other.example.com/post-1"),
            feed_url="https://other.example.com/rss")

        after = store.by_external_id["urn:post-1"]
        assert (after.record_name, after.weburl, after.external_record_group_id) == \
               (before.record_name, before.weburl, FEED)
        assert store.metadata_updates == []
        new_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_parsed_entry_without_an_update_date_keeps_the_stored_one(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post") | {"published_parsed": JAN_1, "updated_parsed": FEB_1})

        await self._sync_with_failing_article(
            conn, store, _parsed_entry("Retitled", "Thu, 01 Jan 2026 00:00:00 GMT"))

        after = store.by_external_id["urn:post-1"]
        assert after.record_name == "Retitled"
        assert (after.source_created_at, after.source_updated_at) == (JAN_1_MS, FEB_1_MS)

    @pytest.mark.asyncio
    async def test_another_feed_read_first_in_the_same_sync_does_not_hold_back_the_update(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        other_feed = "https://other.example.com/rss"
        feeds = {other_feed: _feed(_entry("Other feed's title", link="https://other.example.com/post-1")),
                 FEED: _feed(_entry("Retitled"))}

        conn.processed_urls.clear()
        with patch.object(conn, "_fetch_article_content", new_callable=AsyncMock,
                          side_effect=HTTPException(status_code=404)), \
             patch.object(conn, "create_record_group", new_callable=AsyncMock), \
             patch.object(conn, "_fetch_and_parse_feed", new_callable=AsyncMock,
                          side_effect=lambda url, *a, **k: feeds[url]):
            # One sync reads every feed with the same set of handled ids.
            await conn._process_feed(other_feed, [])
            await conn._process_feed(FEED, [])

        after = store.by_external_id["urn:post-1"]
        assert (after.record_name, after.external_record_group_id) == ("Retitled", FEED)
        assert store.metadata_updates == ["urn:post-1"]

    @pytest.mark.asyncio
    async def test_a_record_purged_before_the_update_is_not_written_back(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        real_update = store.on_record_metadata_update

        async def purge_then_update(record: FileRecord, **kwargs: bool) -> None:
            del store.by_external_id[record.external_record_id]
            await real_update(record, **kwargs)

        store.on_record_metadata_update = purge_then_update  # type: ignore[method-assign]
        await self._sync_with_failing_article(conn, store, _entry("Retitled"))

        assert store.by_external_id == {}

    @pytest.mark.asyncio
    async def test_a_feed_date_of_1_january_1970_is_saved(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post") | {"published_parsed": JAN_1, "updated_parsed": JAN_1})
        epoch = (1970, 1, 1, 0, 0, 0, 3, 1, 0)

        await self._sync_with_failing_article(
            conn, store, _entry("Post") | {"published_parsed": epoch, "updated_parsed": epoch})

        after = store.by_external_id["urn:post-1"]
        assert (after.source_created_at, after.source_updated_at) == (0, 0)

    @pytest.mark.asyncio
    async def test_a_third_feed_cannot_take_over_an_id_left_for_its_own_feed(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        failing, readable = "https://failing.example.com/rss", "https://readable.example.com/rss"
        feeds = {
            failing: _feed(_entry("Failing feed's title", link="https://failing.example.com/post-1")),
            readable: _feed(_entry("Readable feed's title", link="https://readable.example.com/post-1")),
            FEED: _feed(_entry("Retitled")),
        }

        async def article(url: str, **_: object) -> str:
            if url.startswith("https://readable."):
                return "Another text."
            raise HTTPException(status_code=404)

        conn.processed_urls.clear()
        with patch.object(conn, "_fetch_article_content", side_effect=article), \
             patch.object(conn, "create_record_group", new_callable=AsyncMock), \
             patch.object(conn, "_fetch_and_parse_feed", new_callable=AsyncMock,
                          side_effect=lambda url, *a, **k: feeds[url]):
            for url in (failing, readable, FEED):
                await conn._process_feed(url, [])

        after = store.by_external_id["urn:post-1"]
        assert (after.record_name, after.external_record_group_id) == ("Retitled", FEED)
        assert store.content_writes == []

    @staticmethod
    async def _sync_with_fetch_result(
        conn: RSSConnector, entry: dict, result: FetchResponse
    ) -> None:
        with patch("app.connectors.sources.rss.connector.fetch_url_with_fallback",
                   new_callable=AsyncMock, return_value=result):
            await _sync(conn, entry)

    @pytest.mark.asyncio
    async def test_a_link_refused_by_the_address_policy_is_not_saved(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        refused = "http://169.254.169.254/latest"

        await self._sync_with_fetch_result(
            conn, _entry("Retitled", link=refused), unsafe_address_response(refused))

        after = store.by_external_id["urn:post-1"]
        assert (after.record_name, after.weburl) == ("Retitled", "https://blog.example.com/post-1")
        assert after.path == "/post-1"

    @pytest.mark.asyncio
    async def test_a_link_the_site_answers_with_an_error_is_saved(self) -> None:
        store = FakeRecordStore()
        conn = await self._synced(store, _entry("Post"))
        moved = "https://blog.example.com/posts/post-1"
        not_found = FetchResponse(
            status_code=404, content_bytes=b"", headers={}, final_url=moved,
            strategy="aiohttp", success=False,
        )

        await self._sync_with_fetch_result(conn, _entry("Post", link=moved), not_found)

        assert store.by_external_id["urn:post-1"].weburl == moved

