"""Cases of the writers of document v2 that the shared conformance cases leave open: two organisations holding the same
record ids, tombstone collection across connectors, one record twice in one call, and the connector ``insert_scope``
is asked for. Each runs against one store's writer, as the conformance cases do.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from app.services.vector_db.record_index import stale_marker_scope
from tests.unit.modules.record_index.conformance import CONNECTOR, OTHER_CONNECTOR, doc

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from app.services.vector_db.record_index import IndexWriterV2
    from tests.unit.modules.record_index.conformance import WriteScope

    Case = Callable[[IndexWriterV2, WriteScope], Awaitable[None]]


def _org() -> str:
    return uuid.uuid4().hex[:24]


async def two_orgs_with_the_same_record_ids_never_touch_each_other(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    a, b = _org(), _org()
    ids = ["r1", "r2", "r3"]
    await writer.upsert_attributes_fenced([doc(a, r, rev=1) for r in ids] + [doc(b, r, rev=1) for r in ids],
                                          insert_scope=stale_marker_scope)
    await writer.delete_fenced(a, CONNECTOR, ["r3"], deleted_at_ms=1)
    await writer.delete_fenced(b, CONNECTOR, ["r3"], deleted_at_ms=1)
    assert await writer.collect_tombstones(a, CONNECTOR, deleted_before_ms=10, limit=100) == 1
    assert set(await writer.read(b, ids)) == set(ids), "a's collection removed b's tombstone"
    await writer.upsert_attributes_fenced([doc(a, "r1", rev=5, kw=["x=1"])], insert_scope=stale_marker_scope)
    assert (await writer.read(b, ["r1"]))["r1"]["attr_kw"] == [], "a's write reached b's document"
    assert await writer.purge(a, None) == 2
    assert set(await writer.read(b, ids)) == set(ids), "a's purge removed b's documents"


async def tombstone_collection_stays_in_its_connector(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.delete_fenced(org, CONNECTOR, ["c1"], deleted_at_ms=1)
    await writer.delete_fenced(org, OTHER_CONNECTOR, ["o1"], deleted_at_ms=1)
    assert await writer.collect_tombstones(org, CONNECTOR, deleted_before_ms=10, limit=100) == 1
    assert set(await writer.read(org, ["c1", "o1"])) == {"o1"}


async def one_record_twice_in_one_call_keeps_the_highest_fence(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=9, kw=["v=9"]), doc(org, "r1", rev=3, kw=["v=3"])],
                                                insert_scope=stale_marker_scope)
    assert out.written == {"r1"}
    assert (await writer.read(org, ["r1"]))["r1"]["attr_kw"] == ["v=9"]


async def insert_scope_is_asked_for_each_records_own_connector(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    asked: dict[str, set[str]] = {}

    async def scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
        assert org_id == org
        asked.setdefault(connector_id, set()).update(record_ids)
        return await stale_marker_scope(org_id, connector_id, record_ids)

    out = await writer.upsert_attributes_fenced(
        [doc(org, "a1", rev=1), doc(org, "b1", rev=1, connector=OTHER_CONNECTOR), doc(org, "a2", rev=1)], insert_scope=scope)
    assert out.inserted == {"a1", "a2", "b1"}
    assert asked == {CONNECTOR: {"a1", "a2"}, OTHER_CONNECTOR: {"b1"}}


def store_cases() -> list[Case]:
    return [
        two_orgs_with_the_same_record_ids_never_touch_each_other,
        tombstone_collection_stays_in_its_connector,
        one_record_twice_in_one_call_keeps_the_highest_fence,
        insert_scope_is_asked_for_each_records_own_connector,
    ]
