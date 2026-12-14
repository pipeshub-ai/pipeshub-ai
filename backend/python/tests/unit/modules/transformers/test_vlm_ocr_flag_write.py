"""The indexed write carries ``isVLMOcrProcessed`` for every indexing, so an old true never outlives a re-index that read the record otherwise."""
from __future__ import annotations

import pytest

from tests.unit.modules.transformers.test_sink_orchestrator import (
    _make_ctx,
    _make_orchestrator,
)


async def _row(flag: object) -> dict:
    orch = _make_orchestrator()
    ctx = _make_ctx()
    ctx.record.is_vlm_ocr_processed = flag
    await orch._update_indexing_status(ctx)
    return orch.graph_provider.update_node_fields_if.await_args.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [True, False])
async def test_the_flag_is_written_for_every_indexing(flag: bool) -> None:
    assert (await _row(flag))["isVLMOcrProcessed"] is flag


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "true", 1])
async def test_a_value_that_is_not_a_bool_leaves_the_stored_flag_alone(flag: object) -> None:
    assert "isVLMOcrProcessed" not in await _row(flag)
