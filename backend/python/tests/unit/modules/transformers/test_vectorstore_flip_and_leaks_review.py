"""A flip is not wrapped by the batch loop, and the summary and class-unit writes check for leaks like the other writes."""

from unittest.mock import AsyncMock

import pytest
from langchain_core.documents import Document

from app.exceptions.indexing_exceptions import VectorStoreError
from app.models.blocks import BlocksContainer
from app.services.messaging.precision_flip import PrecisionFlip
from app.services.vector_db.collection_pin import FP32, INT8
from tests.unit.modules.transformers.test_vectorstore_point_ids import _make_vectorstore
from tests.unit.modules.transformers.test_vectorstore_precision_records import (  # noqa: F401
    ORG,
    VRID,
    _reset,
    _store,
)
from tests.unit.services.vector_db.test_collection_pin import _FakeDb

_DOC_META = {"virtualRecordId": VRID, "orgId": ORG, "blockId": "b1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("sequential", [True, False])
async def test_a_flip_in_a_batch_is_raised_as_it_is_not_wrapped(sequential: bool) -> None:
    store = _make_vectorstore()
    store._is_local_cpu_embedding = lambda: sequential
    store._batches_by_tokens = lambda: False
    store._embed_and_upsert_documents = AsyncMock(side_effect=PrecisionFlip("the index holds fp32"))
    with pytest.raises(PrecisionFlip):
        await store._process_document_chunks([Document(page_content="a", metadata=dict(_DOC_META))], "rec-1", "records")


@pytest.mark.asyncio
@pytest.mark.parametrize("sequential", [True, False])
async def test_any_other_batch_error_is_still_wrapped(sequential: bool) -> None:
    store = _make_vectorstore()
    store._is_local_cpu_embedding = lambda: sequential
    store._batches_by_tokens = lambda: False
    store._embed_and_upsert_documents = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(VectorStoreError):
        await store._process_document_chunks([Document(page_content="a", metadata=dict(_DOC_META))], "rec-1", "records")


async def _leaking_store():  # noqa: ANN202
    db = _FakeDb()
    store = _store(db, INT8)
    await store._guard._pins._claim_unfenced("records", INT8)
    real = store._embed_and_upsert_documents

    async def leak_then_store(*a, **k):  # noqa: ANN202
        db.add(FP32, vrid=VRID, org=ORG)  # a peer wrote the other precision between our check and our write
        return await real(*a, **k)

    store._embed_and_upsert_documents = leak_then_store
    return store, db


@pytest.mark.asyncio
async def test_the_record_summary_write_removes_a_leaked_point_and_hands_the_record_back() -> None:
    store, db = await _leaking_store()
    store._build_record_summary_document = lambda *a, **k: Document(page_content="summary", metadata=dict(_DOC_META))
    with pytest.raises(PrecisionFlip):
        await store.index_record_summary("rec-1", VRID, ORG, semantic_metadata=None)
    assert FP32 not in [p["embedPrecision"] for p in db.points]


@pytest.mark.asyncio
async def test_the_class_unit_write_removes_a_leaked_point_and_hands_the_record_back(monkeypatch) -> None:
    store, db = await _leaking_store()
    monkeypatch.setattr(
        "app.modules.transformers.vectorstore.code_documents_for_record",
        lambda *a, **k: [Document(page_content="unit", metadata=dict(_DOC_META))],
    )
    with pytest.raises(PrecisionFlip):
        await store.index_class_units("rec-1", VRID, ORG, BlocksContainer(blocks=[], block_groups=[]))
    assert FP32 not in [p["embedPrecision"] for p in db.points]


@pytest.mark.asyncio
async def test_a_summary_write_with_nothing_leaked_completes() -> None:
    db = _FakeDb()
    store = _store(db, INT8)
    await store._guard._pins._claim_unfenced("records", INT8)
    store._build_record_summary_document = lambda *a, **k: Document(page_content="summary", metadata=dict(_DOC_META))
    await store.index_record_summary("rec-1", VRID, ORG, semantic_metadata=None)
    assert [p["embedPrecision"] for p in db.points] == [INT8]


@pytest.mark.asyncio
async def test_class_units_a_write_could_not_complete_fail_the_record_after_its_membership_is_resynced(monkeypatch) -> None:
    from app.exceptions.indexing_exceptions import IndexingError

    db = _FakeDb()
    store = _store(db, INT8)
    monkeypatch.setattr(
        "app.modules.transformers.vectorstore.code_documents_for_record",
        lambda *a, **k: [Document(page_content="unit", metadata=dict(_DOC_META))],
    )
    store._write_and_verify = AsyncMock(return_value={"a-missing-point"})  # the unowned write could not complete it
    store._resync_membership_after_write = AsyncMock()
    store._check_for_leaks = AsyncMock()
    with pytest.raises(IndexingError, match="1 of 1 are missing"):
        await store.index_class_units("rec-1", VRID, ORG, BlocksContainer(blocks=[], block_groups=[]))
    store._resync_membership_after_write.assert_awaited_once()
    store._check_for_leaks.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_summary_the_write_could_not_complete_fails_the_record() -> None:
    # Kills: the missing ids of the summary write being dropped after the old summary was deleted, so the record
    # reported success with no summary stored (the write holds no lease, so nothing sends it again).
    from app.exceptions.indexing_exceptions import IndexingError

    db = _FakeDb()
    store = _store(db, INT8)
    await store._guard._pins._claim_unfenced("records", INT8)
    store._build_record_summary_document = lambda *a, **k: Document(page_content="summary", metadata=dict(_DOC_META))
    store._write_and_verify = AsyncMock(return_value={"the-summary-point"})
    store._resync_membership_after_write = AsyncMock()
    store._check_for_leaks = AsyncMock()
    with pytest.raises(IndexingError, match="Summary point of record rec-1 was not stored"):
        await store.index_record_summary("rec-1", VRID, ORG, semantic_metadata=None)
    store._resync_membership_after_write.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_replacement_residue_the_write_could_not_complete_fails_the_record(monkeypatch) -> None:
    # Kills: the old residue being deleted and the replacement's missing ids dropped, so the residue counted as written.
    from app.exceptions.indexing_exceptions import IndexingError
    from app.modules.transformers import vectorstore as module

    db = _FakeDb()
    store = _store(db, INT8)
    residue_meta = {**_DOC_META, "blockId": module.code_residue_block_id(VRID), "unitKind": module.RESIDUE_UNIT_KIND}
    monkeypatch.setattr(module, "code_documents_for_record", lambda *a, **k: [Document(page_content="old residue", metadata=dict(residue_meta))])
    monkeypatch.setattr(module, "code_residue_documents", lambda *a, **k: [Document(page_content="new residue", metadata=dict(residue_meta))])
    store._write_and_verify = AsyncMock(side_effect=[set(), {"the-new-residue-point"}])  # the units land; the replacement does not
    store.delete_blocks_by_ids = AsyncMock()
    store._resync_membership_after_write = AsyncMock()
    store._check_for_leaks = AsyncMock()

    async def stored_now() -> BlocksContainer:
        return BlocksContainer(blocks=[], block_groups=[])

    with pytest.raises(IndexingError, match="are missing"):
        await store.index_class_units("rec-1", VRID, ORG, BlocksContainer(blocks=[], block_groups=[]), stored_now=stored_now)
    assert store._write_and_verify.await_count == 2
    store.delete_blocks_by_ids.assert_awaited_once()
