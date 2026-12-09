"""The in-memory vector service returns only the payload keys a scroll asks for, as the real stores do, so a reader that forgets
to ask for a key fails in a unit test and not only on a real store."""
from __future__ import annotations

import pytest

from app.services.vector_db.models import CollectionConfig, VectorPoint
from tests.support.in_memory_vector_db import InMemoryVectorDBService

pytestmark = pytest.mark.asyncio


async def _db() -> InMemoryVectorDBService:
    db = InMemoryVectorDBService()
    await db.create_collection("c", CollectionConfig(embedding_size=2))
    await db.upsert_points("c", [VectorPoint(
        id="p1", dense_vector=[1.0, 0.0],
        payload={"page_content": "text", "metadata": {"orgId": "o", "blockId": "b1", "virtualRecordId": "v", "other": 7}},
    )])
    return db


async def test_a_scroll_returns_only_the_listed_keys_even_nested() -> None:
    db = await _db()
    flt = await db.filter_collection(must={"orgId": "o"})
    page = await db.scroll("c", flt, 10, with_payload=["metadata.blockId", "metadata.virtualRecordId"])
    assert page.points[0].payload == {"metadata": {"blockId": "b1", "virtualRecordId": "v"}}


async def test_a_key_that_is_not_there_is_left_out_not_null() -> None:
    db = await _db()
    flt = await db.filter_collection(must={"orgId": "o"})
    page = await db.scroll("c", flt, 10, with_payload=["metadata.missing", "nothing.here"])
    assert page.points[0].payload == {}


async def test_no_list_returns_the_whole_payload_as_a_copy() -> None:
    db = await _db()
    flt = await db.filter_collection(must={"orgId": "o"})
    page = await db.scroll("c", flt, 10)
    assert page.points[0].payload["page_content"] == "text"
    page.points[0].payload["metadata"]["blockId"] = "changed"
    assert (await db.scroll("c", flt, 10)).points[0].payload["metadata"]["blockId"] == "b1"
