"""Named interleavings of the writers of document v2, run as stepped schedules against one store's writer.

A page write reads which of its records the store holds, asks ``insert_scope`` for the scope part of the absent ones,
then writes. ``insert_scope`` therefore runs between the read and the write: each case below does another writer's
step there, then lets the page write go on, and checks the state the store ends in.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from app.services.vector_db.record_index import MAX_FENCE, stale_marker_scope
from tests.unit.modules.record_index.conformance import CONNECTOR, doc

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.services.vector_db.record_index import IndexWriterV2
    from tests.unit.modules.record_index.conformance import WriteScope

    Case = Callable[[IndexWriterV2, WriteScope], Awaitable[None]]


def _org() -> str:
    return uuid.uuid4().hex[:24]


def between(step: Callable[[], Awaitable[None]]):  # noqa: ANN201
    """An ``insert_scope`` that runs ``step`` once, after the page read and before the page write."""
    done = False

    async def scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
        nonlocal done
        if not done:
            done = True
            await step()
        return await stale_marker_scope(org_id, connector_id, record_ids)

    return scope


async def two_inserts_of_a_new_record_keep_the_higher_fence_in_both_orders(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    for first, second in ((3, 5), (5, 3)):
        org = _org()

        async def other_insert(org: str = org, rev: int = second) -> None:
            await writer.upsert_attributes_fenced([doc(org, "r1", rev=rev, kw=[f"by={rev}"])], insert_scope=stale_marker_scope)

        out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=first, kw=[f"by={first}"])],
                                                    insert_scope=between(other_insert))
        stored = (await writer.read(org, ["r1"]))["r1"]
        assert stored["attrRev"] == max(first, second) and stored["attr_kw"] == [f"by={max(first, second)}"]
        assert not out.inserted, "the other writer inserted it first"
        assert (out.written if first > second else out.superseded) == {"r1"}


async def a_delete_between_the_read_and_the_write_stays(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "held", rev=1)], insert_scope=stale_marker_scope)

    async def delete_both() -> None:
        await writer.delete_fenced(org, CONNECTOR, ["held", "new"], deleted_at_ms=1)

    out = await writer.upsert_attributes_fenced([doc(org, "held", rev=9, kw=["a=1"]), doc(org, "new", rev=9, kw=["a=1"])],
                                                insert_scope=between(delete_both))
    assert out.superseded == {"held", "new"}, "a late write after a delete, and a late insert after one, are refused"
    stored = await writer.read(org, ["held", "new"])
    assert all(s["tombstone"] is True and s["fence"] == MAX_FENCE for s in stored.values()) and len(stored) == 2


async def a_scope_write_between_the_read_and_the_write_is_kept(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    """The projector against a scope rewrite: neither puts back the other's part."""
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "held", rev=1, kw=["a=1"])], insert_scope=stale_marker_scope)

    async def rewrite() -> None:
        await write_scope(writer, org, ["held"], {"scopeFence": 4, "scopeToken": "after-read", "scopeStamp": "container"})

    out = await writer.upsert_attributes_fenced([doc(org, "held", rev=2, kw=["a=2"]), doc(org, "new", rev=1)],
                                                insert_scope=between(rewrite))
    assert out.written == {"held", "new"}
    stored = (await writer.read(org, ["held"]))["held"]
    assert (stored["scopeToken"], stored["scopeStamp"], stored["attr_kw"]) == ("after-read", "container", ["a=2"])


async def a_purge_between_the_read_and_the_write_brings_no_held_record_back(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    """A purge runs behind the projector's barrier; if one still lands inside a page, a record the page read as held
    is not written back (unproven, so the page repeats), and the purge's second pass removes any record the page
    inserted."""
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "held", rev=1)], insert_scope=stale_marker_scope)

    async def purge() -> None:
        await writer.purge(org, CONNECTOR)

    out = await writer.upsert_attributes_fenced([doc(org, "held", rev=2), doc(org, "new", rev=1)], insert_scope=between(purge))
    assert "held" in out.unproven and "held" not in await writer.read(org, ["held"])
    await writer.purge(org, CONNECTOR)
    assert await writer.read(org, ["held", "new"]) == {}


async def an_equal_fence_from_a_second_writer_is_superseded_not_doubled(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()

    async def same_write() -> None:
        await writer.upsert_attributes_fenced([doc(org, "r1", rev=4, kw=["a=1"])], insert_scope=stale_marker_scope)

    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=4, kw=["a=1"])], insert_scope=between(same_write))
    assert out.superseded == {"r1"} and not out.inserted


def interleavings() -> list[Case]:
    return [
        two_inserts_of_a_new_record_keep_the_higher_fence_in_both_orders,
        a_delete_between_the_read_and_the_write_stays,
        a_scope_write_between_the_read_and_the_write_is_kept,
        a_purge_between_the_read_and_the_write_brings_no_held_record_back,
        an_equal_fence_from_a_second_writer_is_superseded_not_doubled,
    ]
