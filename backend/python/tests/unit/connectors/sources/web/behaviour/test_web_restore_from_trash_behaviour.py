"""A page the connector moved to the trash comes back once the crawl may keep it again.

The page's text is usually the same as before, so nothing about it looks changed; it is
written as a new page all the same, since only that write restores a record and has it indexed.
"""

import json

import pytest
from web_behaviour_fakes import (
    START_URL,
    FakeCheckpointStore,
    FakeRecordsDb,
    FakeWeb,
    MakeConnector,
    Page,
)

from app.config.constants.arangodb import DeleteSource, ProgressStatus

NOTES = "http://site.test/notes.txt"
ONLY_PDF = {"sync": {"values": {"file_extensions": {"operator": "in", "value": ["pdf"], "type": "multiselect"}}}}
NOT_TXT = {"sync": {"values": {"file_extensions": {"operator": "not_in", "value": ["txt"], "type": "multiselect"}}}}


@pytest.fixture(autouse=True)
def trash_on(db: FakeRecordsDb) -> None:
    db.soft_delete = True


async def _sync_with(connector: object, checkpoints: FakeCheckpointStore, filters: dict) -> dict:
    """Save the filters, which clears the sync points, and run the full crawl that follows; returns its report."""
    connector.config_service.filters = filters
    checkpoints.sync_points.clear()
    await connector.run_sync()
    return _report(checkpoints)


def _report(checkpoints: FakeCheckpointStore) -> dict:
    return next(json.loads(p["lastRun"]) for p in checkpoints.sync_points.values() if "lastRun" in p)


def _site(site: FakeWeb, **page: object) -> None:
    site.html(START_URL, "Home", "/notes.txt")
    site.add(NOTES, Page(body=b"meeting notes", content_type="text/plain; charset=utf-8", **page))


@pytest.mark.parametrize("crawl_type", ["single", "recursive"])
async def test_a_page_comes_back_when_the_filter_is_widened_again(
    crawl_type: str, site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, make_connector: MakeConnector
) -> None:
    site.html(START_URL, "Home")
    connector = await make_connector(crawl_type=crawl_type)
    await connector.run_sync()
    db.mark_indexed()
    before = db.pages()[START_URL]
    stored_copy = site.storage_docs[before.storage_document_id]

    await _sync_with(connector, checkpoints, ONLY_PDF)
    assert db.live_pages() == {}
    report = await _sync_with(connector, checkpoints, ONLY_PDF)
    assert db.live_pages() == {}, "it stays away while the filter leaves it out"
    assert (report["pages_saved"], report["pages_stored"]) == (0, 0)

    report = await _sync_with(connector, checkpoints, {})

    after = db.live_pages()[START_URL]
    assert (after.id, after.version) == (before.id, before.version)
    assert after.storage_document_id == before.storage_document_id
    assert site.storage_docs[after.storage_document_id] == stored_copy
    assert (report["pages_saved"], report["pages_stored"]) == (1, 1)
    [restored] = db.restored
    assert restored.rewrite_permissions, "its grants are the ones this crawl read, not the ones it was deleted with"
    assert restored.indexing_status != ProgressStatus.COMPLETED.value


async def test_a_restored_page_follows_the_indexing_filter_of_now(
    site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, make_connector: MakeConnector
) -> None:
    site.html(START_URL, "Home")
    connector = await make_connector()
    await connector.run_sync()
    db.pages()[START_URL].indexing_status = ProgressStatus.AUTO_INDEX_OFF.value
    await _sync_with(connector, checkpoints, ONLY_PDF)

    await _sync_with(connector, checkpoints, {})

    assert db.live_pages()[START_URL].indexing_status != ProgressStatus.AUTO_INDEX_OFF.value


async def test_a_page_with_only_a_new_validator_comes_back_too(
    site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, make_connector: MakeConnector
) -> None:
    _site(site, etag='"v1"')
    connector = await make_connector()
    await connector.run_sync()
    await _sync_with(connector, checkpoints, NOT_TXT)
    # The same bytes behind a new validator, which on a live page is saved as metadata only.
    _site(site, etag='"v2"')

    await _sync_with(connector, checkpoints, {})

    assert set(db.live_pages()) == {START_URL, NOTES}
    assert [r.weburl for r in db.restored] == [NOTES]


async def test_a_page_deleted_on_the_site_comes_back_unchanged_on_an_incremental_sync(
    site: FakeWeb, db: FakeRecordsDb, make_connector: MakeConnector
) -> None:
    _site(site, etag='"v1"')
    connector = await make_connector()
    await connector.run_sync()
    site.remove(NOTES)
    await connector.run_sync()
    await connector.run_sync()
    assert set(db.live_pages()) == {START_URL}

    _site(site, etag='"v1"')
    await connector.run_sync()

    assert set(db.live_pages()) == {START_URL, NOTES}
    assert site.not_modified == [], "a 304 would bring no content to write"


async def test_a_page_the_sitemap_calls_unchanged_comes_back(
    site: FakeWeb, db: FakeRecordsDb, make_connector: MakeConnector
) -> None:
    listed = (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{START_URL}</loc></url><url><loc>{NOTES}</loc><lastmod>2020-01-01</lastmod></url></urlset>"
    ).encode()
    site.add("http://site.test/sitemap.xml", Page(body=listed, content_type="application/xml"))
    _site(site)
    connector = await make_connector(discovery="sitemap")
    await connector.run_sync()
    db.trash(db.pages()[NOTES].id, DeleteSource.CONNECTOR)

    await connector.run_sync()

    assert set(db.live_pages()) == {START_URL, NOTES}


async def test_a_page_stored_under_an_older_key_comes_back(
    site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, make_connector: MakeConnector
) -> None:
    about = "http://site.test/about"
    site.html(START_URL, "Home", "/about")
    site.html(about, "About")
    connector = await make_connector()
    await connector.run_sync()
    old = db.records.pop(f"{about}/").model_copy(update={"external_record_id": about})
    db.records[about] = old
    db.trash(old.id, DeleteSource.CONNECTOR)

    await _sync_with(connector, checkpoints, {})

    assert db.live_pages()[about].id == old.id


@pytest.mark.parametrize("text", ["Content of Home", "New text"])
@pytest.mark.parametrize("crawl_type", ["single", "recursive"])
async def test_a_page_a_person_deleted_stays_in_the_trash_and_is_not_counted(
    crawl_type: str, text: str, site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore,
    make_connector: MakeConnector,
) -> None:
    site.html(START_URL, "Home")
    connector = await make_connector(crawl_type=crawl_type)
    await connector.run_sync()
    db.trash(db.pages()[START_URL].id, DeleteSource.USER)
    site.html(START_URL, "Home", text=text)

    report = await _sync_with(connector, checkpoints, {})

    assert db.live_pages() == {}
    assert db.restored == []
    assert (report["pages_saved"], report["pages_stored"]) == (0, 0)


async def test_a_page_that_comes_back_needs_room_under_max_pages(
    site: FakeWeb, db: FakeRecordsDb, checkpoints: FakeCheckpointStore, make_connector: MakeConnector
) -> None:
    _site(site)
    connector = await make_connector(max_pages=1)
    await connector.run_sync()
    [kept] = db.live_pages().values()
    assert kept.weburl == START_URL
    db.records[NOTES] = kept.model_copy(update={
        "id": "notes", "external_record_id": NOTES, "weburl": NOTES,
        "is_deleted": True, "delete_source": DeleteSource.CONNECTOR,
    })

    report = await _sync_with(connector, checkpoints, {})

    assert set(db.live_pages()) == {START_URL}
    assert (report["pages_saved"], report["pages_stored"]) == (1, 1)
