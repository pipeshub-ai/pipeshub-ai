"""The fenced-write contract of document v2 (``IndexWriterV2``), as cases any store's writer runs.

A store's test module calls ``conformance_cases()`` in a ``pytest.mark.parametrize`` and runs each case with a fresh
writer and that store's own scope write (the scope writers are the only other writers of a document):

    @pytest.mark.parametrize("case", conformance_cases(), ids=lambda c: c.__name__)
    async def test_conformance(case, writer, write_scope):
        await case(writer, write_scope)

``write_scope(writer, org_id, record_ids, payload)`` sets scope fields of existing documents and never an attribute field.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from app.services.vector_db.record_index import (
    ATTRIBUTE_PART_FIELDS,
    MAX_FENCE,
    IndexDocumentV2,
    IndexWriterV2,
    empty_attribute_part,
    fence_of,
    stale_marker_scope,
)

WriteScope = Callable[[IndexWriterV2, str, Sequence[str], Mapping[str, Any]], Awaitable[None]]
Case = Callable[[IndexWriterV2, WriteScope], Awaitable[None]]

CONNECTOR = "conn-a"
OTHER_CONNECTOR = "conn-b"


def doc(org: str, rid: str, *, rev: int, epoch: int = 0, kw: Sequence[str] = (), digest: str | None = None,
        connector: str = CONNECTOR, tombstone: bool = False) -> IndexDocumentV2:
    part = empty_attribute_part() | {
        "fence": fence_of(epoch, rev), "attrRev": rev, "projEpoch": epoch, "schemaVersion": 2, "slotGen": 0,
        "doc_hash": digest if digest is not None else "|".join(sorted(kw)) + ("|t" if tombstone else ""),
        "recordType": "TICKET", "attr_kw": sorted(kw), "attr_num": [], "attr_date": [], "attr_present": [],
        "attr_unknown": [], "attr_draft": [], "attr_extracted": [], "attr_corrected": [], "ctx_kw": [], "conv_kw": [],
        "textIndexed": False, "tombstone": tombstone,
    }
    return IndexDocumentV2(org, rid, connector, part)


def _org() -> str:
    # 24 hex characters, the shape of a real org id: a store that keys its rows by org (pgvector) checks it.
    return uuid.uuid4().hex[:24]


async def _one(writer: IndexWriterV2, org: str, rid: str) -> dict[str, Any] | None:
    return (await writer.read(org, [rid])).get(rid)


async def an_absent_document_is_inserted_with_its_scope_part(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=1, kw=["a=1"])], insert_scope=stale_marker_scope)
    assert out.written == {"r1"} and out.inserted == {"r1"} and not out.superseded and not out.unproven
    stored = await _one(writer, org, "r1")
    assert stored is not None and stored["attr_kw"] == ["a=1"] and stored["fence"] == fence_of(0, 1)
    marker = (await stale_marker_scope(org, CONNECTOR, ["r1"]))["r1"]
    assert all(stored.get(k) == v for k, v in marker.items())


async def the_same_write_twice_is_superseded_the_second_time(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    page = [doc(org, "r1", rev=2, kw=["a=1"]), doc(org, "r2", rev=1)]
    await writer.upsert_attributes_fenced(page, insert_scope=stale_marker_scope)
    before = await writer.read(org, ["r1", "r2"])
    again = await writer.upsert_attributes_fenced(page, insert_scope=stale_marker_scope)
    assert again.superseded == {"r1", "r2"} and not again.written
    assert await writer.read(org, ["r1", "r2"]) == before


async def a_lower_fence_is_refused_and_a_higher_one_replaces_only_the_attribute_part(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=5, kw=["a=1"])], insert_scope=stale_marker_scope)
    await write_scope(writer, org, ["r1"], {"scopeFence": 7, "scopeToken": "t7", "fieldOfANewerRelease": [1, 2]})
    stale = await writer.upsert_attributes_fenced([doc(org, "r1", rev=4, kw=["a=old"])], insert_scope=stale_marker_scope)
    assert stale.superseded == {"r1"}
    assert (await _one(writer, org, "r1"))["attr_kw"] == ["a=1"]
    newer = await writer.upsert_attributes_fenced([doc(org, "r1", rev=6, kw=[])], insert_scope=stale_marker_scope)
    assert newer.written == {"r1"} and not newer.inserted
    stored = await _one(writer, org, "r1")
    assert stored["attr_kw"] == [], "a value the graph cleared is cleared"
    assert (stored["scopeFence"], stored["scopeToken"], stored["fieldOfANewerRelease"]) == (7, "t7", [1, 2])


async def an_equal_fence_with_another_hash_is_written_only_as_a_repair(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, kw=["a=1"])], insert_scope=stale_marker_scope)
    plain = await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, kw=["a=2"])], insert_scope=stale_marker_scope)
    assert plain.superseded == {"r1"} and (await _one(writer, org, "r1"))["attr_kw"] == ["a=1"]
    repaired = await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, kw=["a=2"])],
                                                     insert_scope=stale_marker_scope, repair=True)
    assert repaired.written == {"r1"} and (await _one(writer, org, "r1"))["attr_kw"] == ["a=2"]


async def a_later_epoch_wins_over_any_revision_of_an_earlier_one(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=(1 << 32) - 1)], insert_scope=stale_marker_scope)
    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=1, epoch=1, kw=["a=1"])],
                                                insert_scope=stale_marker_scope)
    assert out.written == {"r1"}


async def a_delete_is_final_at_every_fence(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=2, kw=["a=1"])], insert_scope=stale_marker_scope)
    deleted = await writer.delete_fenced(org, CONNECTOR, ["r1", "never-written"], deleted_at_ms=1_000)
    assert deleted.done == {"r1", "never-written"}
    for rid in ("r1", "never-written"):
        stored = await _one(writer, org, rid)
        assert stored is not None and stored["tombstone"] is True and stored["fence"] == MAX_FENCE
        assert stored["attr_kw"] in (None, []), "a tombstone keeps no value"
    top = (MAX_FENCE >> 32) - 1
    late = await writer.upsert_attributes_fenced(
        [doc(org, "r1", rev=(1 << 32) - 1, epoch=top, kw=["a=late"]), doc(org, "never-written", rev=1, kw=["a=late"])],
        insert_scope=stale_marker_scope, repair=True)
    assert late.superseded == {"r1", "never-written"}, "a late write or a late insert after a delete is refused"
    stored = await writer.read(org, ["r1", "never-written"])
    assert all(d["tombstone"] is True for d in stored.values()) and len(stored) == 2


async def a_not_live_record_is_hidden_and_comes_back_at_a_higher_fence(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=2, kw=["a=1"])], insert_scope=stale_marker_scope)
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, tombstone=True)], insert_scope=stale_marker_scope)
    assert (await _one(writer, org, "r1"))["tombstone"] is True
    back = await writer.upsert_attributes_fenced([doc(org, "r1", rev=4, kw=["a=1"])], insert_scope=stale_marker_scope)
    assert back.written == {"r1"} and (await _one(writer, org, "r1"))["tombstone"] is False


async def tombstones_are_collected_only_for_hard_deletes_past_the_cutoff(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "soft", rev=3, tombstone=True)], insert_scope=stale_marker_scope)
    await writer.delete_fenced(org, CONNECTOR, ["old"], deleted_at_ms=1_000)
    await writer.delete_fenced(org, CONNECTOR, ["young"], deleted_at_ms=5_000)
    assert await writer.collect_tombstones(org, CONNECTOR, deleted_before_ms=2_000, limit=100) == 1
    assert set(await writer.read(org, ["soft", "old", "young"])) == {"soft", "young"}


async def a_purge_removes_its_connector_or_its_org_and_nothing_else(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org, other_org = _org(), _org()
    await writer.upsert_attributes_fenced([doc(org, "a1", rev=1), doc(org, "b1", rev=1, connector=OTHER_CONNECTOR),
                                           doc(other_org, "x1", rev=1)], insert_scope=stale_marker_scope)
    await writer.delete_fenced(org, CONNECTOR, ["a2"], deleted_at_ms=1)
    assert await writer.purge(org, CONNECTOR) == 2
    assert set(await writer.read(org, ["a1", "a2", "b1"])) == {"b1"}
    assert not await writer.holds_any(org, CONNECTOR) and await writer.holds_any(org, OTHER_CONNECTOR)
    assert await writer.holds_any(org, None)
    assert await writer.purge(org, None) == 1
    assert not await writer.holds_any(org, None) and await writer.holds_any(other_org, None)
    assert await writer.read(org, ["b1"]) == {} and set(await writer.read(other_org, ["x1"])) == {"x1"}


async def an_id_the_insert_scope_leaves_out_is_not_inserted(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()

    async def nothing(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
        return {}

    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=1)], insert_scope=nothing)
    assert out.unproven == {"r1"} and await writer.read(org, ["r1"]) == {}


async def versions_page_by_record_id(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, f"r{i}", rev=i + 1) for i in range(5)],
                                          insert_scope=stale_marker_scope)
    await writer.delete_fenced(org, CONNECTOR, ["r2"], deleted_at_ms=1)
    first = await writer.versions(org, CONNECTOR, after=None, limit=3)
    rest = await writer.versions(org, CONNECTOR, after=first[-1].record_id, limit=3)
    assert [v.record_id for v in first + rest] == [f"r{i}" for i in range(5)]
    assert [v.tombstone for v in first + rest] == [False, False, True, False, False]
    assert first[0].fence == fence_of(0, 1)


async def versions_of_the_whole_org_name_each_documents_connector(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org, other = _org(), _org()
    docs = [doc(org, "a1", rev=1), doc(org, "b1", rev=1, connector=OTHER_CONNECTOR), doc(org, "c1", rev=1),
            doc(other, "a1", rev=1)]
    await writer.upsert_attributes_fenced(docs, insert_scope=stale_marker_scope)
    await writer.delete_fenced(org, CONNECTOR, ["c1"], deleted_at_ms=5)
    first = await writer.versions(org, None, after=None, limit=2)
    rest = await writer.versions(org, None, after=first[-1].record_id, limit=10)
    assert [(v.record_id, v.connector_id, v.tombstone) for v in (*first, *rest)] == [
        ("a1", CONNECTOR, False), ("b1", OTHER_CONNECTOR, False), ("c1", CONNECTOR, True)]
    assert [v.connector_id for v in await writer.versions(org, CONNECTOR, after=None, limit=10)] == [CONNECTOR, CONNECTOR]


async def every_write_sets_the_whole_attribute_part(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=1)], insert_scope=stale_marker_scope)
    stored = await _one(writer, org, "r1")
    assert set(ATTRIBUTE_PART_FIELDS) <= set(stored)


async def a_write_for_another_connector_moves_the_document_there(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    """A record that moved to another connector (a legacy KB rewritten onto the KB app): the new connector's write takes
    the document over at its fence or a later one, with that connector's insert scope, as an insert would."""
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, kw=["a=1"]), doc(org, "gone", rev=1)],
                                          insert_scope=stale_marker_scope)
    await write_scope(writer, org, ["r1"], {"scopeFence": 7, "scopeToken": "t7"})
    await writer.delete_fenced(org, CONNECTOR, ["gone"], deleted_at_ms=1)
    stale = await writer.upsert_attributes_fenced([doc(org, "r1", rev=2, connector=OTHER_CONNECTOR)],
                                                  insert_scope=stale_marker_scope)
    assert stale.superseded == {"r1"} and (await _one(writer, org, "r1"))["connectorId"] == CONNECTOR
    moved = await writer.upsert_attributes_fenced(
        [doc(org, "r1", rev=3, kw=["a=1"], connector=OTHER_CONNECTOR), doc(org, "gone", rev=2, connector=OTHER_CONNECTOR)],
        insert_scope=stale_marker_scope)
    assert moved.written == {"r1"} and moved.inserted == {"r1"} and moved.superseded == {"gone"}
    stored = await _one(writer, org, "r1")
    assert stored["connectorId"] == OTHER_CONNECTOR and stored["attr_kw"] == ["a=1"]
    assert "scopeToken" not in stored, "the old connector's scope stamp does not travel with the document"
    marker = (await stale_marker_scope(org, OTHER_CONNECTOR, ["r1"]))["r1"]
    assert all(stored.get(k) == v for k, v in marker.items())
    assert await writer.holds_any(org, OTHER_CONNECTOR)
    assert [v.record_id for v in await writer.versions(org, CONNECTOR, after=None, limit=10)] == ["gone"]


async def two_documents_of_one_record_in_one_call_write_the_higher_fence_once(
        writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    out = await writer.upsert_attributes_fenced([doc(org, "r1", rev=9, kw=["a=9"]), doc(org, "r1", rev=3, kw=["a=3"])],
                                                insert_scope=stale_marker_scope)
    assert out.written == {"r1"} and out.inserted == {"r1"} and not out.superseded and not out.unproven
    assert (await _one(writer, org, "r1"))["attr_kw"] == ["a=9"]
    again = await writer.upsert_attributes_fenced([doc(org, "r1", rev=3, kw=["a=3"]), doc(org, "r1", rev=10, kw=["a=10"])],
                                                  insert_scope=stale_marker_scope)
    assert again.written == {"r1"} and not again.inserted and not again.superseded and not again.unproven
    assert (await _one(writer, org, "r1"))["attr_kw"] == ["a=10"]


async def a_write_past_its_deadline_is_not_applied_and_answers_unproven(writer: IndexWriterV2,
                                                                         write_scope: WriteScope) -> None:
    org = _org()
    await writer.upsert_attributes_fenced([doc(org, "r1", rev=1, kw=["a=1"])], insert_scope=stale_marker_scope)

    async def slow_scope(org_id: str, connector_id: str, record_ids: Sequence[str]) -> Mapping[str, Mapping[str, Any]]:
        await asyncio.sleep(0.3)
        return await stale_marker_scope(org_id, connector_id, record_ids)

    usual = writer.write_deadline_s
    writer.write_deadline_s = 0.05
    try:
        out = await writer.upsert_attributes_fenced(
            [doc(org, "r1", rev=2, kw=["a=2"]), doc(org, "r2", rev=1, kw=["b=1"])], insert_scope=slow_scope,
        )
        assert writer.capabilities().write_deadline_s == 0.05
    finally:
        # The cases after this one may share the writer.
        writer.write_deadline_s = usual
    assert out.unproven == {"r1", "r2"} and not out.written and not out.superseded
    assert (await _one(writer, org, "r1"))["attr_kw"] == ["a=1"] and await _one(writer, org, "r2") is None


async def a_repeated_id_in_one_delete_is_written_once(writer: IndexWriterV2, write_scope: WriteScope) -> None:
    org = _org()
    out = await writer.delete_fenced(org, CONNECTOR, ["r1", "r1"], deleted_at_ms=5)
    assert out.written == {"r1"} and not out.superseded and not out.unproven


def conformance_cases() -> list[Case]:
    return [
        an_absent_document_is_inserted_with_its_scope_part,
        the_same_write_twice_is_superseded_the_second_time,
        a_lower_fence_is_refused_and_a_higher_one_replaces_only_the_attribute_part,
        an_equal_fence_with_another_hash_is_written_only_as_a_repair,
        a_later_epoch_wins_over_any_revision_of_an_earlier_one,
        a_delete_is_final_at_every_fence,
        a_not_live_record_is_hidden_and_comes_back_at_a_higher_fence,
        tombstones_are_collected_only_for_hard_deletes_past_the_cutoff,
        a_purge_removes_its_connector_or_its_org_and_nothing_else,
        an_id_the_insert_scope_leaves_out_is_not_inserted,
        versions_page_by_record_id,
        versions_of_the_whole_org_name_each_documents_connector,
        every_write_sets_the_whole_attribute_part,
        a_write_for_another_connector_moves_the_document_there,
        two_documents_of_one_record_in_one_call_write_the_higher_fence_once,
        a_write_past_its_deadline_is_not_applied_and_answers_unproven,
        a_repeated_id_in_one_delete_is_written_once,
    ]
