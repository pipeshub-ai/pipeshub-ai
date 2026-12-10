"""RepackNeeded carries the raw lowest limit (``lo``), but the script refuses any cost above
``lo x target`` (0.85). A batch whose tokens fall between the two is "repacked" into one identical part, which is refused
again: the indexing path recurses without progress. Real script for the reply; a bucket that applies the same rule for
the path."""

from __future__ import annotations

import sys
from typing import Any
from unittest.mock import patch

import pytest

from app.modules.transformers import embed_admission
from app.modules.transformers import vectorstore as vsmod
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    Cost,
    RateLimits,
    RepackNeeded,
    Ticket,
)
from tests.support.write_batch import write_batch

pytestmark = pytest.mark.usefixtures("bound_org")


@pytest.fixture(autouse=True)
def _windows() -> Any:  # noqa: ANN401
    """The window of this module's key is process-wide: start and leave with none."""
    from app.services.llm_gateway.embed_window import reset_windows_for_tests

    reset_windows_for_tests()
    try:
        yield
    finally:
        reset_windows_for_tests()

TPM = 5_000


def test_the_script_refuses_between_target_and_limit_and_names_the_raw_limit() -> None:
    state = ops.BucketState({}, {})
    now = 1_000_000_000.0
    state, reply = ops.step(state, ops.args_of("ADMIT", tpm=TPM, cost_r=1, cost_t=int(0.9 * TPM), member="a"), None, now)
    assert reply[0] == ops.TOO_LARGE, reply
    dim, lo = reply[1], reply[2]
    assert dim == 2 and lo == TPM  # the raw limit, not 0.85 x TPM: a part of 0.9 x TPM "fits" under it


class _Bucket:
    def __init__(self) -> None:
        self.admits = 0

    async def admit(self, cost: Cost, *, allowance: Any = None) -> Ticket:  # noqa: ANN401
        self.admits += 1
        if self.admits > 40:
            raise AssertionError("no progress: 40 admissions of the same batch")
        if cost.input_tokens > 0.85 * TPM:  # the script's rule (cost x unit > 60 s, unit = 60 s / (lo x target))
            raise RepackNeeded(int(0.85 * TPM), "tokens")  # the bucket reports the size it admits, its share applied once
        return Ticket(BucketKey("k"), 1, cost, 0.0)

    async def settle(self, *_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None

    async def throttled(self, *_a: Any, **_k: Any) -> None:  # noqa: ANN401
        return None


class _Adapter:
    key = BucketKey("k")
    limits = RateLimits(tpm=TPM)

    def __init__(self, bucket: _Bucket) -> None:
        self.bucket = bucket

    def expected_requests(self, n: int) -> int:
        return 1

    def cost(self, texts: list[str], exact: int | None = None) -> Cost:
        return Cost(requests=1, input_tokens=sum(vsmod._token_len(t) for t in texts))


class _Present:
    async def check(self) -> bool:
        return True


async def test_a_batch_between_target_and_limit_is_split_until_it_fits() -> None:
    from langchain_core.documents import Document

    from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
    from app.services.spend_guard.retry_policy import RetryBudget
    from tests.support.vectorstore_world import make_vectorstore

    vs = make_vectorstore()
    vs.embedding_provider = "openAI"
    vs.embedding_size = 4

    async def send(texts: list[str], **_kw: Any) -> list[list[float]]:  # noqa: ANN401
        return [[0.1] * 4 for _ in texts]

    from unittest.mock import AsyncMock

    vs.dense_embeddings = AsyncMock()
    vs.dense_embeddings.aembed_documents = send

    async def upsert_points(collection_name: str, points: list[Any]) -> None:
        return None

    vs.vector_db_service.upsert_points = upsert_points
    word = "alpha "
    per_doc = vsmod._token_len(word * 100)
    n = int(0.9 * TPM / per_doc)  # about 0.9 x TPM in all
    docs = [Document(page_content=word * 100, metadata={"blockId": f"b{i}"}) for i in range(n)]
    total = sum(vsmod._token_len(d.page_content) for d in docs)
    assert 0.85 * TPM < total <= TPM, total
    bucket = _Bucket()
    gateway = EmbeddingGateway(retry_budget=RetryBudget())
    old = sys.getrecursionlimit()
    with patch("app.modules.transformers.vectorstore.get_embedding_gateway", return_value=gateway), \
            patch.object(embed_admission, "limiter_for", return_value=_Adapter(bucket)), \
            patch.object(type(vs), "_precision_guard"), \
            patch("app.modules.transformers.vectorstore._RecordPresence"):
        fence = type("F", (), {"token": "t", "point_id": staticmethod(lambda base: base)})()
        await write_batch(vs, docs, "rec-1", "col", _Present(), fence, sparse=[None] * n)
    sys.setrecursionlimit(old)
    assert bucket.admits <= 4, bucket.admits


def test_repack_parts_use_the_reported_limit_as_it_is_and_always_make_progress() -> None:
    items = [1_000] * 7  # tokens each
    parts = embed_admission.repack_parts(items, 5_950, "tokens", tokens_of=lambda x: x)
    assert [len(p) for _s, p in parts] == [5, 2]  # the limit is already the enforced size: no second 0.85
    # a single cut that would leave the batch whole is halved instead
    whole = embed_admission.repack_parts(items[:6], 10**9, "tokens", tokens_of=lambda x: x)
    assert [len(p) for _s, p in whole] == [3, 3]
    assert embed_admission.repack_parts([5], 3, "tokens", tokens_of=lambda x: x) == [(0, [5])]  # one item: nothing to split
