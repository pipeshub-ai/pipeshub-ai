"""A record's first index does not delete points that cannot exist.

The full replace of a record's points deleted by virtual record id before it wrote: on a first index (a vrid minted just
now) that is a delete, and a precision check in front of it, that match nothing (~2 s of a 13 s slot hold on a loaded
stack). It is skipped only for a vrid the attempt itself minted; every other index keeps the delete.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

if TYPE_CHECKING:
    from collections.abc import Iterator

import pytest

from app.modules.indexing.embed_resume import (
    EmbedAttempt,
    begin_attempt,
    end_attempt,
    is_fresh_vrid,
    mark_fresh_vrid,
)
from tests.unit.modules.transformers.test_vectorstore_resume import (
    ORG,
    RECORD,
    VRID,
    Chain,
    _bound_org,  # noqa: F401  (autouse fixture of the module under reuse)
)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    end_attempt()
    yield
    end_attempt()


async def _chain() -> Chain:
    chain = await Chain(items=30).start()
    chain.store.delete_embeddings = AsyncMock(wraps=chain.store.delete_embeddings)  # type: ignore[method-assign]
    chain.store.require_matching_precision_before_delete = AsyncMock()  # type: ignore[method-assign]
    return chain


async def _index(chain: Chain, *, fresh: bool, attempt: bool = True) -> None:
    container = await chain.parse()
    chain.store_blob(container, "rev1")
    if attempt:
        begin_attempt(EmbedAttempt(delivery_id="d1", rev="rev1", vrid=VRID, prior={}))
    mark_fresh_vrid(VRID if fresh else None)
    await chain.store.index_documents(container, ORG, RECORD, VRID)


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [True, False], ids=["resumable", "plain"])
async def test_a_first_index_skips_the_delete_and_the_precision_check(attempt: bool) -> None:
    chain = await _chain()
    await _index(chain, fresh=True, attempt=attempt)
    chain.store.delete_embeddings.assert_not_awaited()
    chain.store.require_matching_precision_before_delete.assert_not_awaited()
    assert chain.ids(), "the points are still written"


@pytest.mark.asyncio
@pytest.mark.parametrize("attempt", [True, False], ids=["resumable", "plain"])
async def test_any_other_index_still_deletes_first(attempt: bool) -> None:
    chain = await _chain()
    await _index(chain, fresh=False, attempt=attempt)
    chain.store.delete_embeddings.assert_awaited_once()
    chain.store.require_matching_precision_before_delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_reindex_replaces_the_points_a_first_index_wrote() -> None:
    chain = await _chain()
    await _index(chain, fresh=True)
    first = chain.ids()
    end_attempt()
    chain.store.delete_embeddings.reset_mock()
    await _index(chain, fresh=False)
    chain.store.delete_embeddings.assert_awaited_once()
    assert not (chain.ids() & first) and len(chain.ids()) == len(first)  # the first set is gone, replaced, not added to


def test_the_mark_names_one_vrid_and_ends_with_the_attempt() -> None:
    mark_fresh_vrid("a")
    assert is_fresh_vrid("a") and not is_fresh_vrid("b") and not is_fresh_vrid(None)
    end_attempt()
    assert not is_fresh_vrid("a")
