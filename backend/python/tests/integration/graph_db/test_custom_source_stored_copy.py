"""Two records share one stored copy only when their bytes and the way they are read are the same: otherwise a reader
of one is shown the other's content.

Real here: the writer, indexing's duplicate decision and each person's accessible records, on the three stores.
The stored copy (what a search hit shows and what is opened) is a dict keyed by the virtual record id, as the blob
and vector stores are.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.connectors.sources.custom_source import graph_writes as gw
from app.connectors.sources.custom_source.model import (
    AccessWrite,
    Body,
    Change,
    Content,
)
from app.events.events import EventProcessor
from tests.integration.graph_db.test_custom_source_graph_writes import World
from tests.integration.graph_db.test_custom_source_writer import (
    STORED,
    access,
    answers,
    box,
    s,  # noqa: F401  (the fixture, on the three stores)
)

if TYPE_CHECKING:
    from tests.integration.graph_db.test_custom_source_writer import Source

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# (type, media type, ann's text, bob's text): each pair is as long as each other and was once compared as equal.
DIFFERING = {
    "comment": ("comment", "text/plain", "The door code is <alpha>", "The door code is <omega>"),
    "link target": (
        None, "text/html",
        '<a href="https://x.example/alpha">the plan</a>', '<a href="https://x.example/omega">the plan</a>',
    ),
    "json outside data": (
        None, "text/plain",
        '{"blocks": [{"data": "same"}], "note": "alpha"}', '{"blocks": [{"data": "same"}], "note": "omega"}',
    ),
}


class _Index:
    def __init__(self, source: Source) -> None:
        host = MagicMock()
        host.sync_vector_membership = AsyncMock()
        host.indexing_pipeline.sync_vector_membership = AsyncMock()
        self.source, self.stored, self.checksums = source, {}, {}
        # A stored copy names the checksum of the content it was built from.
        host.sink_orchestrator.blob_storage.get_record_from_storage = AsyncMock(
            side_effect=lambda vrid, *_, **__: {"md5_hash": self.checksums.get(vrid)})
        self.processor = EventProcessor(logging.getLogger(__name__), host, source.provider, MagicMock())
        self.processor._sync_entities_for_attached_copy = AsyncMock()
        self.processor._vrid_has_stored_content = AsyncMock(return_value=True)
        self.processor._vrid_has_points_in = AsyncMock(return_value=True)

    async def index(self, key: str, text: str) -> None:
        record = await self.source.provider.get_document(key, C.RECORDS.value)
        decision = await self.processor._check_duplicate_by_md5(text.encode(), record)
        if not decision.skip_indexing:  # indexed itself: its copy holds its own text
            self.stored[f"v-{key}"] = text
            indexed = await self.source.provider.get_document(key, C.RECORDS.value)
            self.checksums[f"v-{key}"] = indexed.get("md5Checksum")
            await self.source.provider.batch_update_nodes(
                [{"_key": key, "id": key, "virtualRecordId": f"v-{key}",
                  "indexingStatus": "COMPLETED", "extractionStatus": "COMPLETED"}], C.RECORDS.value,
            )

    async def shown(self, who: str) -> dict[str, str]:
        """``{record id: the text}`` of every hit a search by ``who`` can show."""
        _, user_id = self.source.people[who]
        hits = await self.source.provider.get_accessible_virtual_record_ids(user_id, self.source.org, raise_on_error=True)
        return {record_id: self.stored[vrid] for vrid, record_id in hits.items()}

    async def opened(self, key: str) -> str:
        return self.stored[(await self.source.provider.get_document(key, C.RECORDS.value))["virtualRecordId"]]


async def _push(s: Source, type_: str | None, mime: str, texts: dict[str, str]) -> None:  # noqa: F811
    changes = [
        Change(
            "item", f"of-{who}", version=1,
            content=Content(title=f"of {who}", body=Body("text", mime_type=mime, data=text), type=type_),
            container="box", access=access(1, "none", who),
        )
        for who, text in texts.items()
    ]
    assert answers(await s.writer.apply(s.ctx, [box("box", "ann", "bob"), *changes])) == [STORED] * (len(changes) + 1)


@pytest.mark.parametrize("case", list(DIFFERING))
async def test_two_pushed_items_that_differ_are_each_shown_their_own_content(s: Source, case: str) -> None:  # noqa: F811
    type_, mime, *pair = DIFFERING[case]
    texts = dict(zip(("ann", "bob"), pair, strict=True))
    await _push(s, type_, mime, texts)
    index = _Index(s)
    for who, text in texts.items():
        await index.index(s.id("item", f"of-{who}"), text)

    for who, text in texts.items():
        key = s.id("item", f"of-{who}")
        assert await index.shown(who) == {key: text}, f"{who} is shown another person's content in search"
        assert await index.opened(key) == text, f"{who} opens another person's content"


async def test_pushed_items_of_equal_bytes_still_share_one_copy(s: Source) -> None:  # noqa: F811
    texts = dict.fromkeys(("ann", "bob"), "Lunch is at noon")
    await _push(s, None, "text/plain", texts)
    index = _Index(s)
    for who, text in texts.items():
        await index.index(s.id("item", f"of-{who}"), text)

    assert len(index.stored) == 1
    for who, text in texts.items():
        assert await index.shown(who) == {s.id("item", f"of-{who}"): text}


async def _web_page(s: Source, reader: str) -> str:  # noqa: F811
    """A record of another connector that ``reader`` alone may read. (``Source.record`` reads a stored record, so the
    record is built with the plain builder ``World`` has under that name.)"""
    key = f"web-{uuid.uuid4().hex[:8]}"

    async def work(tx: gw.GraphTransactionStore) -> None:
        await gw.put_item(tx, World.record(s, key), container_id=None, parent_id=None)
        await gw.replace_access(
            tx, s.node("item", key), AccessWrite("none", "any"), holders=[s.user(reader)], above_id=None)

    await s.write(work)
    assert await s.readers(key) == {reader}
    return key


async def test_a_pushed_text_never_shares_the_copy_of_another_connectors_page(s: Source) -> None:  # noqa: F811
    page = '<p>Payroll runs <a href="https://intranet.example/salaries">on Friday</a></p>'
    text = "Payroll runs\non Friday"  # the page as duplicate detection compares it
    web = await _web_page(s, "bob")
    # A source that reports the size of the text, not of the file it serves.
    await s.provider.batch_update_nodes(
        [{"_key": web, "id": web, "mimeType": "text/html", "sizeInBytes": len(text)}], C.RECORDS.value)
    await _push(s, None, "text/plain", {"ann": text})
    index = _Index(s)
    await index.index(web, page)
    await index.index(s.id("item", "of-ann"), text)

    assert await index.shown("ann") == {s.id("item", "of-ann"): text}, "ann is shown the page she may not read"
    assert await index.opened(s.id("item", "of-ann")) == text
