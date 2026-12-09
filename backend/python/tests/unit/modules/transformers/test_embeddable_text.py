"""A chunk with nothing to embed is not wanted, not written and not counted, the same way everywhere.

The ids a record expects are built before its batches run, and a batch drops chunks with no text. If the two lists
differ, a resumed run waits for points that were never written and fails its own completeness check on every retry.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.documents import Document

from app.exceptions.indexing_exceptions import EmbeddingError
from app.modules.indexing.embed_resume import EmbedAttempt
from app.modules.transformers.vectorstore import _embeddable, deterministic_point_id
from app.services.vector_db.collection_epoch import Fence
from tests.support.write_batch import write_batch
from tests.unit.modules.transformers.test_embedding_count_guard import (
    Provider,
    _docs,
    _gateway_of,
    _points,
)
from tests.unit.modules.transformers.test_embedding_count_guard import (
    _store as _count_store,
)

pytestmark = pytest.mark.usefixtures("bound_org")

ORG, VRID, RECORDS = "o1", "vr-1", "records"
BLANKS = ("", "   ", "\n\t", "​", "​ ‍﻿", "  　")


@pytest.mark.parametrize("text", BLANKS)
def test_whitespace_and_invisible_only_text_is_not_embeddable(text: str) -> None:
    assert not _embeddable(text)


@pytest.mark.parametrize("text", ["a", " a ", "​a​", "0", "é"])
def test_text_with_a_visible_character_is_embeddable(text: str) -> None:
    assert _embeddable(text)


def test_a_non_string_is_not_embeddable() -> None:
    assert not _embeddable(None) and not _embeddable(b"abc")


def _record_store(blank: str):  # noqa: ANN202
    store = _count_store(Provider())
    store._guard = SimpleNamespace(capture=AsyncMock(return_value=Fence(RECORDS, "token-0")))
    store._still_present = AsyncMock(return_value=True)
    sent: list[list[Document]] = []

    async def batches(docs, _record_id, _collection, fence=None):  # noqa: ANN202
        sent.append(list(docs))

    store._process_document_chunks = batches
    store.require_matching_precision_before_delete = AsyncMock()
    store._write_embed_marker = AsyncMock()
    store.delete_embeddings = AsyncMock()
    store._check_for_leaks = AsyncMock()
    store._fence_and_verify = AsyncMock()
    documents = [
        Document(page_content=text, metadata={"virtualRecordId": VRID, "blockId": f"b{i}", "orgId": ORG})
        for i, text in enumerate(["text of b0", blank, "text of b2"])
    ]
    return store, documents, sent


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   ", "​"])
async def test_the_points_a_record_expects_exclude_chunks_with_no_text(blank: str) -> None:
    store, documents, sent = _record_store(blank)

    await store._embed_resumably(EmbedAttempt(delivery_id="d-1", rev="1", vrid=VRID), documents, "rec-1", VRID, RECORDS, ORG)

    from app.modules.indexing.embed_resume import EMBED_TOTAL

    assert store._write_embed_marker.await_args.args[1][EMBED_TOTAL] == 2  # not 3
    assert sum(len(batch) for batch in sent) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   ", "​"])
async def test_a_resumed_record_with_a_blank_chunk_asks_for_the_points_it_wrote(blank: str) -> None:
    from app.modules.indexing.embed_resume import EMBED_DIGEST, EMBED_KEY, digest_of

    store, documents, _sent = _record_store(blank)
    fence = await store._guard.capture(RECORDS)
    wanted = [deterministic_point_id(d.metadata, d.page_content, fence) for d in (documents[0], documents[2])]
    store.collection_registry = AsyncMock()
    store.collection_registry.fence_ready = lambda _c: True
    store._drop_points_of_other_runs = AsyncMock()
    store._existing_ids = AsyncMock(return_value=set(wanted))
    attempt = EmbedAttempt(delivery_id="d-1", rev="1", vrid=VRID)
    attempt.resume = True
    attempt.prior = {EMBED_DIGEST: digest_of(wanted), EMBED_KEY: store._embed_key()}

    await store._embed_resumably(attempt, documents, "rec-1", VRID, RECORDS, ORG)

    store._fence_and_verify.assert_awaited_once()
    assert store._fence_and_verify.await_args.args[2] == wanted  # the ids of the chunks that were written, no more


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["​", "​‍", "﻿"])
async def test_a_zero_width_only_chunk_is_not_sent_to_the_provider(blank: str) -> None:
    provider = Provider(refuses=(blank,))
    vs = _count_store(provider)
    with _gateway_of(vs):
        await write_batch(vs, _docs("a", blank, "c"), "r1", "records")
    assert all(blank not in call for call in provider.calls)
    assert len(_points(vs)) == 2


@pytest.mark.asyncio
async def test_a_failed_single_call_does_not_carry_the_chunk_text() -> None:
    class Echo(Provider):
        async def aembed_documents(self, texts, **kw):  # noqa: ANN202
            if len(texts) == 1:
                raise ValueError(f"cannot embed input: {texts[0]!r}")
            return await super().aembed_documents(texts, **kw)

    vs = _count_store(Echo(skip=(1,)))
    with _gateway_of(vs), pytest.raises(EmbeddingError) as raised:
        await write_batch(vs, _docs("secret-chunk", "b", "c"), "r1", "records")
    assert "secret-chunk" not in str(raised.value)
    assert "text 0 of 3" in str(raised.value)
