"""The writer and the indexing service together: an item's text is taken away, or replaced, while a run is indexing it.

The push, the run's last write and the deindexRecord handler run against a real store, in both orders, with the event
the writer really sent. The vector side is stood in for (see ``replaced_content_contract``).
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import Connectors, EventTypes
from app.connectors.core.registry.connector_registry import _org_app_edge
from app.connectors.sources.custom_source.model import SOURCE_TYPE, Body, Content
from app.core.org_context import for_org
from app.events.events import _pushed_checksum
from app.exceptions.indexing_exceptions import (
    IndexingError,
    PasswordProtectedError,
)
from app.models.blocks import BlocksContainer
from app.modules.indexing.connector_off_events import begin_run_revision
from app.modules.indexing.record_diagnostics import write_with_revision_rule
from app.modules.indexing.replaced_content import send_clean_ups, write_end
from app.modules.pipeline.stages.record_io import _is_current
from app.modules.transformers.pipeline import IndexingPipeline
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.interface.graph_db_provider import REVISION_BOUND_FIELDS
from app.services.messaging.config import StreamMessage
from app.utils.user_errors import CONNECTOR_OFF
from tests.integration.graph_db.replaced_content_contract import Run, deindex
from tests.integration.graph_db.test_custom_source_stored_copy import _Index
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    as_indexed,
    body,
    box,
    doc,
    s,  # noqa: F401 - the fixture: a source on each store
    without_text,
)
from tests.support.record_handler import make_record_handler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine

    from app.connectors.sources.custom_source.model import Change

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def indexing(s: Source, *, earlier_copy: bool) -> tuple[str, Run]:  # noqa: F811
    """An item pushed with text, and a run that has read it."""
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    key = s.id("item", "doc")
    if earlier_copy:
        await as_indexed(s, "doc", f"old-{key}")
        await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="second text")])
    revision = (await s.record("doc"))["externalRevisionId"]
    await s.provider.batch_update_nodes(
        [{"_key": key, "id": key, "indexingStatus": "IN_PROGRESS"}], C.RECORDS.value
    )
    run = Run(SimpleNamespace(provider=s.provider, org=s.org), key)
    run.context.run(begin_run_revision, {"_key": key, "externalRevisionId": revision})
    return key, run


async def announced(s: Source, key: str) -> None:  # noqa: F811
    """Hand the handler what the writer sent."""
    [event] = [p for e, p in s.sent() if e == "deindexRecord"]
    assert event["recordId"] == key
    await deindex(SimpleNamespace(provider=s.provider, org=s.org), key, event["virtualRecordId"])


@pytest.mark.parametrize("earlier_copy", [False, True])
@pytest.mark.parametrize("first", ["handler", "run"])
async def test_text_taken_away_during_a_run_never_comes_back(
    s: Source, first: str, earlier_copy: bool,  # noqa: F811
) -> None:
    key, run = await indexing(s, earlier_copy=earlier_copy)
    s.sent()
    await s.writer.apply(s.ctx, [without_text("doc", 3)])

    if first == "handler":
        await announced(s, key)
        assert await run.refused()
    else:
        assert await run.refused()
        await announced(s, key)

    stored = await s.record("doc")
    assert not is_searchable_record(stored)
    assert stored.get("virtualRecordId") is None
    assert stored["indexingStatus"] == "AUTO_INDEX_OFF"


async def test_text_replaced_during_a_run_is_left_for_the_next_run(s: Source) -> None:  # noqa: F811
    key, run = await indexing(s, earlier_copy=False)
    await s.writer.apply(s.ctx, [doc("doc", "ann", version=3, text="other text")])

    assert await run.refused()

    assert (await s.record("doc"))["indexingStatus"] != "COMPLETED"


OLD_COPY = {
    "contentRev": "old-rev", "pageCount": 7, "classifyOwed": True, "classifyOwedDueAt": 5,
    "entitiesOwed": True, "entitiesOwedDueAt": 5, "owedSince": 4,
}


async def owing(s: Source) -> str:  # noqa: F811
    """An indexed item that still waits for the enrichment of the text it shares with another."""
    assert set(OLD_COPY) - {"contentRev"} == REVISION_BOUND_FIELDS
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    key = s.id("item", "doc")
    await as_indexed(s, "doc", f"old-{key}")
    await s.provider.batch_update_nodes([{"_key": key, "id": key, **OLD_COPY}], C.RECORDS.value)
    assert _is_current(await s.record("doc"), "old-rev")
    return key


def left(record: dict) -> dict:
    return {name: record[name] for name in OLD_COPY if record.get(name) is not None}


async def test_text_taken_away_takes_what_described_it(s: Source) -> None:  # noqa: F811
    key = await owing(s)

    await s.writer.apply(s.ctx, [without_text("doc", 2)])

    stored = await s.record("doc")
    assert left(stored) == {}
    # A stage still at work on the old text writes nothing more.
    assert not _is_current(stored, "old-rev")
    assert not await s.provider.settle_owed_copy(key, "old-rev", "classify", {"extractionStatus": "COMPLETED"})
    assert not await s.provider.set_owed_due_time(key, "old-rev", "classify", 9)


async def test_the_handler_takes_what_a_run_wrote_since(s: Source) -> None:  # noqa: F811
    key = await owing(s)
    s.sent()
    await s.writer.apply(s.ctx, [without_text("doc", 2)])
    await s.provider.batch_update_nodes([{"_key": key, "id": key, **OLD_COPY}], C.RECORDS.value)

    await announced(s, key)

    assert left(await s.record("doc")) == {}


async def test_text_replaced_takes_what_described_the_old_one(s: Source) -> None:  # noqa: F811
    """The old copy answers searches until the next run ends, but nothing read out of its text stays, and nothing settles it."""
    key = await owing(s)

    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="second text")])

    replaced = await s.record("doc")
    assert replaced["virtualRecordId"] == f"old-{key}"
    assert left(replaced) == {}
    assert not await s.provider.settle_owed_copy(key, "old-rev", "classify", {"extractionStatus": "COMPLETED"})
    assert (await s.record("doc"))["extractionStatus"] == replaced["extractionStatus"] != "COMPLETED"

    assert await write_with_revision_rule(s.provider, key, C.RECORDS.value, {"contentRev": "new-rev"})
    assert left(await s.record("doc")) == {"contentRev": "new-rev"}


# --- the new text ends without an index -------------------------------------------------------------------------------


class Indexing:
    """The real handler over the real store. The parse fails with ``error``; the vector side only notes what it lets go."""

    def __init__(self, s: Source, key: str) -> None:  # noqa: F811
        self.s, self.key, self.released = s, key, []
        # the last event the writer published for the record, as it published it
        self.event_type, self.event = [
            (name, payload) for name, payload in s.sent()
            if name in (EventTypes.NEW_RECORD.value, EventTypes.UPDATE_RECORD.value) and payload["recordId"] == key
        ][-1]

        async def release(_org_id: str, record_id: str, virtual_record_id: str | None) -> None:
            if virtual_record_id:
                self.released.append(virtual_record_id)
                assert await s.provider.update_node(record_id, C.RECORDS.value, {"virtualRecordId": None})

        self.handler = make_record_handler()
        self.handler.event_processor.graph_provider = s.provider
        self.handler.event_processor.processor = SimpleNamespace(graph_provider=s.provider, _release_skipped_content=release)

    async def run(self, *, error: Exception | None = None, final: bool = False) -> None:
        async def on_event(*_: object, **__: object) -> AsyncIterator[object]:
            raise error or AssertionError("this file is not parsed")
            yield

        self.handler.event_processor.on_event = MagicMock(side_effect=on_event)
        payload = {**self.event, "signedUrl": "https://example.invalid/f", "is_final_failure": final}
        with (
            for_org(self.s.org, job="replaced-content-test"),
            patch.object(self.handler, "_download_from_signed_url", AsyncMock(return_value=b"text")),
        ):
            try:
                async for _ in self.handler.process_event(self.event_type, payload):
                    pass
            except Exception as raised:
                if error is None or type(raised) is AssertionError:
                    raise

    async def deindex(self, payload: dict) -> None:
        with for_org(self.s.org, job="replaced-content-test"):
            async for _ in self.handler.process_event(EventTypes.DEINDEX_RECORD.value, payload):
                pass

    async def give_up(self) -> None:
        with for_org(self.s.org, job="replaced-content-test"):
            await self.handler.on_recovery_exhausted(self.key, resume_enrichment=False)


async def program(s: Source) -> Change:  # noqa: F811
    """The item again, its text replaced by an uploaded file of a type nothing indexes."""
    owner = s.id("item", "doc")
    stored = await s.content.store_inline(s.ctx, owner, body("MZ"))
    s.content.refs[(s.org, s.conn, owner, "program")] = stored.upload_id
    s.content.files[stored.upload_id] = ("setup.exe", "application/vnd.microsoft.portable-executable")
    return dataclasses.replace(
        doc("doc", "ann", version=2), content=Content(title="doc", body=Body("ref", ref="program")),
    )


async def replaced(s: Source, *, by_program: bool = False) -> tuple[str, Indexing]:  # noqa: F811
    """An indexed item whose text the client has replaced, in a source its organization holds as the registry sets it up."""
    await s.provider.batch_update_nodes([{"_key": s.conn, "id": s.conn, "type": SOURCE_TYPE}], C.APPS.value)
    await s.provider.batch_create_edges([_org_app_edge(s.org, s.conn, 1)], C.ORG_APP_RELATION.value)
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    key = s.id("item", "doc")
    await as_indexed(s, "doc", f"old-{key}")
    await s.writer.apply(s.ctx, [await program(s) if by_program else doc("doc", "ann", version=2, text="second text")])
    assert is_searchable_record(await s.record("doc"))  # until the run of the new text ends
    return key, Indexing(s, key)


@pytest.mark.parametrize(("status", "end"), [
    ("FILE_TYPE_NOT_SUPPORTED", {}),
    ("FAILED", {"error": RuntimeError("no parser reads it"), "final": True}),
    ("PASSWORD_PROTECTED", {"error": PasswordProtectedError("needs a password")}),
    ("FAILED", None),
], ids=["unsupported", "failed", "locked", "given-up"])
async def test_a_replaced_text_leaves_search_when_the_new_one_gets_no_index(s: Source, status: str, end: dict | None) -> None:  # noqa: F811
    key, indexing = await replaced(s, by_program=status == "FILE_TYPE_NOT_SUPPORTED")

    await (indexing.give_up() if end is None else indexing.run(**end))

    stored = await s.record("doc")
    assert stored["indexingStatus"] == status
    assert not is_searchable_record(stored)
    if end is not None:  # after "given up" the recovery pass asks for the clean-up
        assert (stored.get("virtualRecordId"), indexing.released) == (None, [f"old-{key}"])
    assert stored["storageDocumentId"]  # the new file stays, and can be indexed later


async def test_a_replaced_text_answers_while_the_run_is_tried_again(s: Source) -> None:  # noqa: F811
    key, indexing = await replaced(s)

    await indexing.run(error=RuntimeError("the store hung up"))

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "QUEUED"
    assert is_searchable_record(stored)
    assert (stored["virtualRecordId"], indexing.released) == (f"old-{key}", [])


async def test_a_text_that_was_not_replaced_survives_a_failed_run(s: Source) -> None:  # noqa: F811
    await s.writer.apply(s.ctx, [box("box"), doc("doc", "ann")])
    key = s.id("item", "doc")
    await as_indexed(s, "doc", f"old-{key}")
    revision = (await s.record("doc"))["externalRevisionId"]
    await s.provider.batch_update_nodes(
        [{"_key": key, "id": key, "indexingStatus": "QUEUED", "indexedRevisionId": revision}], C.RECORDS.value
    )
    indexing = Indexing(s, key)

    await indexing.run(error=RuntimeError("no parser reads it"), final=True)

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "FAILED"
    assert is_searchable_record(stored)
    assert indexing.released == []


async def test_the_old_text_stays_out_of_search_when_the_clean_up_fails_for_good(s: Source) -> None:  # noqa: F811
    key, indexing = await replaced(s, by_program=True)
    processor = indexing.handler.event_processor.processor
    release, processor._release_skipped_content = processor._release_skipped_content, AsyncMock(side_effect=OSError("the vector store is away"))
    asked: list[tuple[str, dict]] = []

    async def ask(record_id: str, payload: dict) -> None:
        asked.append((record_id, payload))

    async def recovery_pass() -> int:
        asked.clear()
        with for_org(s.org, job="replaced-content-test"):
            return await send_clean_ups(s.provider, s.org, ask, page_size=1, max_pages=50)

    await indexing.run()

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "FILE_TYPE_NOT_SUPPORTED"
    assert not is_searchable_record(stored)
    for _ in range(2):  # it is found again until it is done
        assert await recovery_pass() == 1
        assert asked[0][0] == key
        with pytest.raises(OSError):
            await indexing.deindex(asked[0][1])
        assert not is_searchable_record(await s.record("doc"))

    processor._release_skipped_content = release
    await indexing.deindex(asked[0][1])

    assert indexing.released == [f"old-{key}"]
    assert await recovery_pass() == 0
    assert (await s.record("doc"))["storageDocumentId"]


async def test_a_list_that_cannot_be_read_does_not_hold_up_the_others(s: Source) -> None:  # noqa: F811
    key, indexing = await replaced(s, by_program=True)
    indexing.handler.event_processor.processor._release_skipped_content = AsyncMock(side_effect=OSError("away"))
    await indexing.run()  # its list comes after AUTO_INDEX_OFF's
    read, asked = s.provider.get_documents_paginated, []

    async def broken(*args: object, **kwargs: object) -> object:
        if kwargs["filters"].get("indexingStatus") == "AUTO_INDEX_OFF":
            raise OSError("no answer")
        return await read(*args, **kwargs)

    async def ask(record_id: str, _payload: dict) -> None:
        asked.append(record_id)

    with patch.object(s.provider, "get_documents_paginated", broken), for_org(s.org, job="replaced-content-test"):
        with pytest.raises(OSError):
            await send_clean_ups(s.provider, s.org, ask, page_size=5)
        await send_clean_ups(s.provider, s.org, ask, page_size=5)

    assert asked == [key]


async def test_no_write_shows_the_end_with_the_old_text_still_in_search(s: Source) -> None:  # noqa: F811
    """The status and the flag are one write: a process that stops right after it leaves nothing to find."""
    key, indexing = await replaced(s)
    write, seen = s.provider.update_node_fields_if, []

    async def watched(*args: object, **kwargs: object) -> object:
        written = await write(*args, **kwargs)
        stored = await s.record("doc")
        seen.append((stored["indexingStatus"], is_searchable_record(stored)))
        return written

    with patch.object(s.provider, "update_node_fields_if", watched):
        await indexing.run(error=RuntimeError("no parser reads it"), final=True)

    assert ("FAILED", False) in seen
    assert ("FAILED", True) not in seen


async def test_a_replaced_text_leaves_search_when_its_message_is_given_up(s: Source) -> None:  # noqa: F811
    key, indexing = await replaced(s)
    message = StreamMessage(eventType="updateRecord", payload={"recordId": key, "orgId": s.org})
    write, ends = s.provider.update_node_fields_if, []

    async def watched(*args: object, **kwargs: object) -> object:
        ends.append(args[2])
        return await write(*args, **kwargs)

    with patch.object(s.provider, "update_node_fields_if", watched), for_org(s.org, job="replaced-content-test"):
        await indexing.handler.on_message_abandoned(message, reason="tried too often", attempts=5)

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "FAILED"
    assert not is_searchable_record(stored)
    assert ends[0]["indexingStatus"] == "FAILED" and ends[0]["failedAt"]  # the first write ends the run whole


async def test_a_new_push_during_the_last_write_is_judged_by_its_own_content(s: Source) -> None:  # noqa: F811
    """The text comes back as it was indexed, between the read and the write: that copy is of the current text again."""
    key, _ = await replaced(s)
    first = (await s.record("doc"))["indexedRevisionId"]
    write, pushed = s.provider.update_node_fields_if, []

    async def meanwhile(*args: object, **kwargs: object) -> object:
        if not pushed:
            pushed.append(True)
            await s.provider.batch_update_nodes([{"_key": key, "id": key, "externalRevisionId": first}], C.RECORDS.value)
        return await write(*args, **kwargs)

    with patch.object(s.provider, "update_node_fields_if", meanwhile), for_org(s.org, job="replaced-content-test"):
        assert await write_end(s.provider, key, {"indexingStatus": "FAILED"})

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "FAILED"
    assert is_searchable_record(stored)


async def ends_empty(s: Source, key: str, revision: str | None) -> None:  # noqa: F811
    """The parse in this service found nothing in the text: the pipeline ends the run."""
    record = SimpleNamespace(
        id=key, org_id=s.org, virtual_record_id=f"new-{key}", connector_name=Connectors.CUSTOM_SOURCE, external_revision_id=revision,
        block_containers=BlocksContainer(blocks=[], block_groups=[]),
    )
    pipeline = IndexingPipeline(SimpleNamespace(graph_provider=s.provider), MagicMock())
    with patch("app.modules.transformers.pipeline.ensure_record_alive", AsyncMock()):
        await pipeline.apply(SimpleNamespace(record=record, settings={}, event_type=None, prev_virtual_record_id=None))


@pytest.mark.parametrize("end", ["failed", "empty", "empty in the pipeline", "message given up", "recovery given up"])
@pytest.mark.parametrize("when", ["before", "during"])
async def test_the_end_of_an_earlier_text_says_nothing_about_the_next(s: Source, end: str, when: str) -> None:  # noqa: F811
    """The run read the second text and ends without an index; the third is pushed before its ending write, or while it runs.
    The item keeps waiting for the run of the third."""
    key, indexing = await replaced(s)
    read = await s.record("doc")
    pushed: list[dict] = []

    async def push() -> None:
        if not pushed:
            pushed.append({})
            await s.writer.apply(s.ctx, [doc("doc", "ann", version=3, text="third text")])
            pushed[0] = await s.record("doc")

    write = s.provider.update_node_fields_if

    async def meanwhile(record_id: str, collection: str, fields: dict, *rest: object, **more: object) -> object:
        if when == "during" and fields.get("indexingStatus") in ("FAILED", "EMPTY"):
            await push()
        return await write(record_id, collection, fields, *rest, **more)

    async def ending() -> None:
        if end == "empty in the pipeline":
            begin_run_revision({**read, "_key": key})
            if when == "before":
                await push()
            await ends_empty(s, key, read["externalRevisionId"])
            return
        if end in ("failed", "empty"):
            begin_run_revision({**read, "_key": key})
            if when == "before":
                await push()
            assert not await write_end(s.provider, key, {"indexingStatus": "FAILED" if end == "failed" else "EMPTY", "reason": "no"})
            return
        get = s.provider.get_document

        async def read_first(*args: object, **more: object) -> object:
            found = await get(*args, **more)
            if when == "before" and args[0] == key:
                await push()
            return found

        with patch.object(s.provider, "get_document", read_first):
            if end == "recovery given up":
                with pytest.raises(IndexingError):  # the next recovery pass looks at the record again
                    await indexing.give_up()
            else:
                message = StreamMessage(eventType="updateRecord", payload={"recordId": key, "orgId": s.org})
                await indexing.handler.on_message_abandoned(message, reason="tried too often", attempts=5)

    with patch.object(s.provider, "update_node_fields_if", meanwhile), for_org(s.org, job="replaced-content-test"):
        await ending()

    assert pushed
    stored = await s.record("doc")
    assert stored["externalRevisionId"] == pushed[0]["externalRevisionId"] != read["externalRevisionId"]
    assert (stored["indexingStatus"], stored.get("reason")) == (pushed[0]["indexingStatus"], pushed[0].get("reason"))
    assert stored["indexingStatus"] not in ("FAILED", "EMPTY")


class Reading:
    """One run of the item's present text, in a context of its own: it takes the checksum of what it read, and ends."""

    def __init__(self, s: Source, key: str, text: str) -> None:  # noqa: F811
        self.s, self.key, self.text = s, key, text
        self.run = Run(SimpleNamespace(provider=s.provider, org=s.org), key)

    async def _apart(self, work: Coroutine) -> object:
        with for_org(self.s.org, job="replaced-content-test"):
            return await asyncio.create_task(work, context=self.run.context)

    async def begins(self) -> None:
        stored = await self.s.record("doc")
        self.revision = stored["externalRevisionId"]
        self.run.context = contextvars.copy_context()
        self.run.context.run(begin_run_revision, {**stored, "_key": self.key})
        await self.s.provider.batch_update_nodes(
            [{"_key": self.key, "id": self.key, "indexingStatus": "IN_PROGRESS"}], C.RECORDS.value)
        await self._apart(_Index(self.s).processor._check_duplicate_by_md5(self.text.encode(), {**stored, "_key": self.key}))

    async def ends(self, how: str) -> bool:
        """Whether the run was told that its text is no longer the item's, or left the item alone without a word."""
        if how == "empty":
            await self._apart(ends_empty(self.s, self.key, self.revision))
            return True
        return await self._apart(self.run.refused())


@pytest.mark.parametrize("end", ["indexed", "empty"])
@pytest.mark.parametrize("late", [False, True], ids=["before the new run", "after the new run"])
async def test_the_new_text_and_its_checksum_stay_whenever_the_earlier_run_ends(s: Source, end: str, late: bool) -> None:  # noqa: F811
    """A push empties the checksum and a run stores the one of what it read: an earlier run stores neither over the new text."""
    texts = {2: "second text", 3: "third text"}
    checksum = {version: _pushed_checksum([text.encode()], "text/plain", "doc") for version, text in texts.items()}
    _, uid = s.people["ann"]
    await s.open_doors()
    key, _ = await replaced(s)
    assert await s.provider.get_accessible_virtual_record_ids(uid, s.org, raise_on_error=True) == {f"old-{key}": key}
    earlier = Reading(s, key, texts[2])
    await earlier.begins()
    assert (await s.record("doc"))["md5Checksum"] == checksum[2]

    await s.writer.apply(s.ctx, [doc("doc", "ann", version=3, text=texts[3])])
    pushed = await s.record("doc")
    assert pushed.get("md5Checksum") is None

    if not late:
        assert await earlier.ends(end)
        waiting = await s.record("doc")
        assert (waiting["indexingStatus"], waiting.get("md5Checksum")) == (pushed["indexingStatus"], None)
    present = Reading(s, key, texts[3])
    await present.begins()
    assert not await present.ends("indexed")
    if late:
        assert await earlier.ends(end)

    stored = await s.record("doc")
    assert stored["externalRevisionId"] == stored["indexedRevisionId"] == pushed["externalRevisionId"]
    assert (stored["indexingStatus"], stored["md5Checksum"]) == ("COMPLETED", checksum[3])
    found = await s.provider.get_accessible_virtual_record_ids(uid, s.org, raise_on_error=True)
    assert found == {f"new-{key}": key}


async def test_a_paused_source_keeps_the_text_until_it_goes_on(s: Source) -> None:  # noqa: F811
    key, _ = await replaced(s)
    with for_org(s.org, job="replaced-content-test"):
        assert await write_end(s.provider, key, {"indexingStatus": "AUTO_INDEX_OFF", "reason": CONNECTOR_OFF})
    assert is_searchable_record(await s.record("doc"))


async def test_a_copy_that_fails_with_its_twin_lets_go_of_the_replaced_text(s: Source) -> None:  # noqa: F811
    key, _ = await replaced(s)
    await s.writer.apply(s.ctx, [doc("twin", "ann")])
    twin = s.id("item", "twin")
    await s.provider.batch_update_nodes([
        {"_key": node, "id": node, "indexingStatus": status, "md5Checksum": f"of-{key}", "sizeInBytes": 9}
        for node, status in ((key, "QUEUED"), (twin, "FAILED"))
    ], C.RECORDS.value)

    with for_org(s.org, job="replaced-content-test"):
        assert await s.provider.update_queued_duplicates_status(twin, "FAILED", f"twin-{key}", run_md5=f"of-{key}") == 1

    stored = await s.record("doc")
    assert stored["indexingStatus"] == "FAILED"
    assert not is_searchable_record(stored)
