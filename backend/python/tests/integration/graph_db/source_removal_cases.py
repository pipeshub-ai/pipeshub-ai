"""Removing a custom source and erasing an org, on whichever store the caller's harness holds. Storage and the Node
backend are the two sets the test keeps: the files that exist and the sources that still have push clients."""
from __future__ import annotations

import asyncio
import contextlib
import json
from functools import partial
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.services.storage_release import (
    DELETE_BEGUN,
    record_pending_storage_release,
)
from app.connectors.sources.custom_source import removal
from app.services.graph_db.ingest_rows import DetailsRow, SessionRow
from app.services.graph_db.push_rows import WaitingRow, push_rows_for
from tests.integration.graph_db.ingest_rows_contract import (
    NOW,
    Harness,
    in_tx,
    key,
    put,
    upload,
)
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from app.services.graph_db.ingest_rows import UploadRow

APPS = CollectionNames.APPS.value
NOTHING = {"ledger": 0, "details": 0, "sessions": 0, "uploads": 0, "waiting": 0}


class World:
    def __init__(self, h: Harness) -> None:
        self.h = h
        self.config = InMemoryConfigService()
        self.files: set[tuple[str, str, str]] = set()
        self.clients: set[tuple[str, str]] = set()
        self.broken: set[str] = set()       # upload ids whose file storage will not delete
        self.forgotten: list[tuple[str, str]] = []
        self.now = NOW
        self.removal = removal.SourceRemoval(
            h.provider, self.delete_files, self.remove_access, self.forget_schema,
            rows=h.store, now_ms=lambda: self.now,
        )

    async def delete_files(self, row: UploadRow) -> None:
        if row.upload_id in self.broken:
            raise ConnectionError("storage is down")
        self.files.discard((row.org_id, row.connector_id, row.upload_id))

    async def remove_access(self, org_id: str, connector_id: str) -> None:
        self.clients.discard((org_id, connector_id))

    async def forget_schema(self, org_id: str, connector_id: str) -> None:
        self.forgotten.append((org_id, connector_id))

    async def source(self, org: str | None = None, **fields: object) -> str:
        """A source with a row of every kind, files in every state and a push client."""
        org = org or self.h.org
        connector = await self.h.source(org)
        await self.fill(org, connector, **fields)
        self.clients.add((org, connector))
        return connector

    async def fill(self, org: str, connector: str, **fields: object) -> None:
        items = [key(), key(), key("container"), key("group")]
        await put(self.h, connector, *items, org=org, **fields)
        uploads = [
            _of(org, connector, upload(self.h, connector, items[0].id, state, document_id=document))
            for state, document in (("waiting", None), ("ready", "d1"), ("kept", "d2"), ("removing", None))
        ]

        async def work(tx: str) -> None:
            await self.h.store.save_details(tx, org, [DetailsRow(org, connector, items[0].id, facts={"a": 1})])
            await self.h.store.save_session(tx, org, SessionRow(org, connector, key().id, "sync", "open", 1, NOW))
            await self.h.store.add_uploads(tx, org, uploads)
            await push_rows_for(self.h.provider).save_waiting(
                tx, org, [WaitingRow(org, connector, items[0].id, "item", "someone@example.com")])

        await in_tx(self.h, org, work)
        self.files.update((org, connector, u.upload_id) for u in uploads)

    async def left(self, org: str, connector: str) -> dict[str, int]:
        return await self.h.left(org, connector)

    async def app_delete(self, org: str, connector: str) -> None:
        """What a connector delete does to the graph."""
        with self.h.scope(org):
            await self.h.provider.batch_upsert_nodes([{"id": connector, "status": "DELETING"}], collection=APPS)
            for attempt in range(20):
                if (await self.h.provider.delete_connector_instance(connector_id=connector, org_id=org)).get("success"):
                    return
                await asyncio.sleep(0.1 * attempt)
        raise AssertionError("the graph delete did not succeed")

    async def record(self, org: str, connector: str) -> None:
        with self.h.scope(org):
            app = await self.h.provider.get_document(connector, APPS, raise_on_error=True)
        await removal.record_source_removal(self.config, org_id=org, connector_id=connector, connector=app)

    async def pending(self) -> list[dict]:
        return await removal._INTENTS.list(self.config)

    async def settle(self, org: str, connector: str, seconds: float = 30.0) -> str:
        return await self.removal.settle(org, connector, asyncio.get_running_loop().time() + seconds)


def _of(org: str, connector: str, row: UploadRow) -> UploadRow:
    return type(row)(org, connector, row.upload_id, row.owner_id, row.state, row.created_at, row.updated_at,
                     document_id=row.document_id)


async def a_source_deleted_in_the_middle_of_a_push_leaves_nothing(w: World) -> None:
    h = w.h
    source, sibling = await w.source(), await w.source()
    theirs = await w.source(h.other_org)
    untouched = {who: await w.left(*who) for who in ((h.org, sibling), (h.other_org, theirs))}
    files, clients = {f for f in w.files if f[1] != source}, w.clients - {(h.org, source)}

    pushed = key()
    with h.scope(h.org):
        push = await h.begin()
        assert await h.store.touch_source(push, h.org, source, {}) is not None
        claimed = await h.store.lock_rows(push, h.org, source, [pushed])
        await h.store.save_rows(push, h.org, list(claimed.values()))

    await w.record(h.org, source)
    deleting = asyncio.create_task(w.app_delete(h.org, source))
    await asyncio.sleep(0.5)
    with h.scope(h.org):
        # Losing to the delete is as good as getting in first: either way the removal comes after.
        try:
            await h.commit(push)
        except Exception:
            with contextlib.suppress(Exception):
                await h.rollback(push)
    await deleting

    async def a_later_push(tx: str) -> None:
        assert await h.store.touch_source(tx, h.org, source, {}) is None, "a push into a removed source is refused"

    await in_tx(h, h.org, a_later_push)
    assert await w.settle(h.org, source) == "done"

    assert await w.left(h.org, source) == NOTHING
    assert w.files == files, "every file of the source is gone, and no other"
    assert w.clients == clients
    for who, rows in untouched.items():
        assert await w.left(*who) == rows


async def a_delete_that_failed_leaves_a_working_source(w: World) -> None:
    h = w.h
    source = await w.source()
    before, files = await w.left(h.org, source), set(w.files)

    with h.scope(h.org):
        await h.provider.batch_upsert_nodes([{"id": source, "status": "DELETING"}], collection=APPS)
    assert await w.settle(h.org, source) == "deleting", "the graph delete has not committed"
    with h.scope(h.org):
        await h.provider.batch_upsert_nodes([{"id": source, "status": None}], collection=APPS)
    assert await w.settle(h.org, source) == "kept"

    assert await w.left(h.org, source) == before
    assert w.files == files
    assert (h.org, source) in w.clients


async def a_file_that_cannot_go_keeps_its_row_and_is_tried_again(w: World) -> None:
    h = w.h
    source = await w.source()
    stuck = next(f[2] for f in w.files if f[1] == source)
    w.broken.add(stuck)
    await w.app_delete(h.org, source)

    try:
        await w.settle(h.org, source)
        raise AssertionError("it must not pass for done")
    except removal.SourceRemovalError:
        pass
    assert (await w.left(h.org, source))["uploads"] == 1
    assert w.files == {(h.org, source, stuck)}
    assert (h.org, source) not in w.clients, "the clients of a removed source go all the same"

    w.broken.clear()
    assert await w.settle(h.org, source) == "done"
    assert await w.left(h.org, source) == NOTHING
    assert not w.files


async def a_file_whose_link_can_still_write_is_deleted_again_later(w: World) -> None:
    h = w.h
    source = await w.source()
    late = _of(h.org, source, upload(h, source, "o"))

    async def work(tx: str) -> None:
        await h.store.add_uploads(tx, h.org, [type(late)(
            h.org, source, late.upload_id, "o", "waiting", NOW, NOW, link_until=NOW + 60_000)])

    await in_tx(h, h.org, work)
    w.files.add((h.org, source, late.upload_id))
    await w.app_delete(h.org, source)

    assert await w.settle(h.org, source) == "waiting"
    assert (await w.left(h.org, source))["uploads"] == 1, "its row stays, so it is not forgotten"
    w.files.add((h.org, source, late.upload_id))        # the send arrives
    w.now = NOW + 60_000 + removal.LINK_GRACE_MS
    assert await w.settle(h.org, source) == "done"
    assert not w.files
    assert await w.left(h.org, source) == NOTHING


async def a_large_source_is_finished_over_several_runs(w: World) -> None:
    h = w.h
    source = await w.source()
    await put(h, source, *[key() for _ in range(2 * removal.ROWS_PAGE + 5)])
    await w.app_delete(h.org, source)

    runs = 0
    removal_pages = removal.ROWS_PAGE
    removal.ROWS_PAGE = 100
    try:
        while (outcome := await w.settle(h.org, source, seconds=0.2)) != "done":
            assert outcome == "unfinished"
            runs += 1
            assert runs < 200
    finally:
        removal.ROWS_PAGE = removal_pages
    assert await w.left(h.org, source) == NOTHING


async def erasing_an_org_touches_nothing_of_another(w: World) -> None:
    h = w.h
    in_graph = await w.source()
    deleted_before = await w.source()
    await w.record(h.org, deleted_before)
    await w.app_delete(h.org, deleted_before)
    theirs = await w.source(h.other_org)
    # Stray rows of the other org under this org's source id must not go with it, nor the other way round.
    await w.fill(h.other_org, in_graph)
    kept = {who: await w.left(*who) for who in ((h.other_org, theirs), (h.other_org, in_graph))}
    files = {f for f in w.files if f[0] == h.other_org}

    assert await removal.remove_org_sources(lambda: w.removal, w.config, h.org, [in_graph])
    with h.scope(h.org):
        while await h.provider.delete_org_data_page(h.org, 100):
            pass
        assert await h.provider.count_org_nodes(h.org) == 0

    assert await w.left(h.org, in_graph) == NOTHING
    assert await w.left(h.org, deleted_before) == NOTHING
    assert w.files == files
    assert w.clients == {(h.other_org, theirs)}
    assert not await w.pending()
    for who, rows in kept.items():
        assert await w.left(*who) == rows
    with h.scope(h.other_org):
        while await h.store.delete_source_page(h.other_org, in_graph, 500):
            pass


async def the_task_clears_the_intent_only_when_nothing_is_left(w: World) -> None:
    h = w.h
    source, failed = await w.source(), await w.source()
    await w.record(h.org, source)
    await w.record(h.org, failed)       # this delete was put back
    stuck = next(f[2] for f in w.files if f[1] == source)
    w.broken.add(stuck)
    await w.app_delete(h.org, source)
    task = removal.SourceRemovalTask(w.removal)

    first = await task.run_batch(_context(w, NOW))
    assert (first.processed, first.failed) == (2, 1)
    [intent] = await w.pending()
    assert (intent["connectorId"], intent["attempts"]) == (source, 1)
    assert intent["nextAttemptAt"] > NOW
    assert (await task.run_batch(_context(w, NOW))).processed == 0, "held until its time"

    w.broken.clear()
    last = await task.run_batch(_context(w, intent["nextAttemptAt"]))
    assert (last.deleted, last.failed) == (1, 0)
    assert not await w.pending()
    assert await w.left(h.org, source) == NOTHING
    assert (h.org, failed) in w.clients


async def a_delete_that_was_interrupted_is_finished_whatever_the_status_says(w: World) -> None:
    h = w.h
    source, sibling = await w.source(), await w.source()
    before, files = await w.left(h.org, sibling), {f for f in w.files if f[1] == sibling}
    whole = await w.left(h.org, source)
    await w.record(h.org, source)
    await record_pending_storage_release(w.config, org_id=h.org, connector_id=source, state=DELETE_BEGUN)
    task, at = removal.SourceRemovalTask(w.removal), NOW

    async def status(value: str) -> None:
        with h.scope(h.org):
            await h.provider.batch_upsert_nodes([{"id": source, "status": value}], collection=APPS)

    async def there() -> bool:
        with h.scope(h.org):
            return await h.provider.get_document(source, APPS, raise_on_error=True) is not None

    async def the_task_waits(at: int) -> int:
        await status("IDLE")
        assert (await task.run_batch(_context(w, at))).skipped == 1
        [intent] = await w.pending()
        assert await w.left(h.org, source) == whole
        assert (h.org, source) in w.clients
        await status("DELETING")
        return intent["nextAttemptAt"]

    at = await the_task_waits(at)       # a run that stopped before the first row
    with h.scope(h.org):
        first = asyncio.create_task(h.provider.delete_connector_instance(connector_id=source, org_id=h.org))
        await asyncio.sleep(0.02)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
    if await there():                   # and one that stopped in the middle, unless the store was faster
        at = await the_task_waits(at)
        await w.app_delete(h.org, source)

    assert (await task.run_batch(_context(w, at))).deleted == 1
    assert not await w.pending()
    assert await w.left(h.org, source) == NOTHING
    assert await w.left(h.org, sibling) == before
    assert w.files == files
    assert w.clients == {(h.org, sibling)}


def _context(w: World, now: int) -> object:
    return SimpleNamespace(
        raw_config_service=w.config, graph_provider=w.h.provider, now_ms=now, dry_run=False,
        logger=removal.logger,
    )


async def only_a_custom_source_owes_a_removal(w: World) -> None:
    h = w.h
    await removal.record_source_removal(w.config, org_id=h.org, connector_id="c", connector={"type": "Jira"})
    await removal.record_source_removal(w.config, org_id=h.org, connector_id="c", connector=None)
    assert not await w.pending()


async def nothing_a_removed_source_declared_stays(w: World) -> None:
    # Imported here: the other cases of this file need no attribute catalog.
    from app.connectors.sources.custom_source import attributes, contract
    from app.modules.record_metadata.schemas import _schemas_key
    from tests.unit.connectors.sources.custom_source.test_attributes import _Config

    w.config = _Config()  # the catalog's lock needs a conditional delete
    w.removal = removal.SourceRemoval(
        w.h.provider, w.delete_files, w.remove_access, partial(removal.forget_schema, w.config),
        rows=w.h.store, now_ms=lambda: w.now,
    )
    h = w.h
    source, sibling = await w.source(), await w.source()
    theirs = await w.source(h.other_org)
    schemas = attributes.Schemas(w.config)
    declared = ((h.org, source, "salaryBand"), (h.org, sibling, "region"), (h.other_org, theirs, "caseOwner"))
    for org, connector, name in declared:
        # Twice: the first generation of the catalog is then one that was replaced.
        for values in (["secret-option", "b"], ["secret-option", "b", "c"]):
            await schemas.declare(org, connector, [
                contract.SchemaProperty(
                    name=name, displayLabel=name, type="ENUM", enumValues=[{"value": v} for v in values]),
            ])

    def of(connector: str) -> dict[str, str]:
        return {
            k: text for k, v in w.config.values.items() if connector in (text := f"{k} {json.dumps(v, default=str)}")
        }

    others = {c: of(c) for c in (sibling, theirs)}
    assert "salaryBand" in str(of(source))
    await w.record(h.org, source)
    await w.app_delete(h.org, source)

    # The config store will not delete, or fails: the removal stays owed, and the next run finishes it.
    delete, asked = w.config.delete_config, []

    async def refuses(key: str) -> bool:
        asked.append(key)
        return False

    async def fails(_key: str) -> bool:
        raise ConnectionError("store down")

    task, at = removal.SourceRemovalTask(w.removal), NOW
    for attempt, (broken, error) in enumerate(((refuses, removal.SourceRemovalError), (fails, ConnectionError)), 1):
        w.config.delete_config = broken
        with pytest.raises(error):
            await w.settle(h.org, source)
        kept = await w.config.list_keys_in_directory(f"{_schemas_key(source)}/")
        assert kept, "what could not be deleted is still there"
        assert (await task.run_batch(_context(w, at))).failed == 1
        [intent] = await w.pending()
        assert (intent["connectorId"], intent["attempts"]) == (source, attempt)
        at = intent["nextAttemptAt"]
    assert any(f"/{source}/" in k for k in asked), "the refusal was of this source's schema"
    w.config.delete_config = delete
    assert (await task.run_batch(_context(w, at))).deleted == 1
    assert not await w.pending()

    for _ in range(2):  # a repeated run finds nothing, and leaves nothing
        assert await w.settle(h.org, source) == "done"
        left = str(of(source))
        assert "salaryBand" not in left and "secret-option" not in left, left
        assert not [k for k in w.config.values if "attributeCatalog" in k and f"/{source}/" in k]
        assert not [k for k in w.config.values if f"/{source}/metadataSchemas" in k]
    assert {c: of(c) for c in (sibling, theirs)} == others
    for org, connector, name in declared[1:]:
        assert name in str(await schemas.get(org, connector))


CASES = (
    nothing_a_removed_source_declared_stays,
    a_source_deleted_in_the_middle_of_a_push_leaves_nothing,
    a_delete_that_failed_leaves_a_working_source,
    a_file_that_cannot_go_keeps_its_row_and_is_tried_again,
    a_file_whose_link_can_still_write_is_deleted_again_later,
    a_large_source_is_finished_over_several_runs,
    erasing_an_org_touches_nothing_of_another,
    the_task_clears_the_intent_only_when_nothing_is_left,
    a_delete_that_was_interrupted_is_finished_whatever_the_status_says,
    only_a_custom_source_owes_a_removal,
)
