"""The write that ends a run takes the parsing-capacity wait text away, whatever kind of run it is."""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.indexing.embed_resume import EmbedAttempt, begin_attempt, end_attempt
from app.modules.indexing.parse_now_marker import ParseNowRun, begin_run, end_run
from app.modules.transformers import sink_orchestrator as so
from app.services.parsing import wait_reason as wr
from tests.support.eventually import until


def _ctx() -> Any:  # noqa: ANN401
    record = SimpleNamespace(
        id="rec-1", virtual_record_id="v1", is_vlm_ocr_processed=False, connector_name="c", connector_id="cid",
        external_record_group_id=None, org_id="o", record_status=None, indexing_status=None, parsing_status=None,
    )
    return SimpleNamespace(record=record, settings={}, parser_identity=None, parser_identity_source=None)


@pytest.mark.parametrize("run", ["with_attempt", "no_attempt", "parse_now"])
@pytest.mark.asyncio
async def test_the_completed_write_clears_the_wait_text(run: str) -> None:
    orch = so.SinkOrchestrator.__new__(so.SinkOrchestrator)
    orch.graph_provider = MagicMock()
    orch.graph_provider.update_node_fields_if = AsyncMock(return_value=True)
    orch.config_service = None
    orch.logger = MagicMock()
    graph = MagicMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    wr.bind_wait_reason_sink("rec-1", graph, attempt_started_at=1)
    if run == "with_attempt":
        begin_attempt(EmbedAttempt(delivery_id="d1", rev="r", vrid="v1", prior=None, resume=False))
    if run == "parse_now":
        begin_run(ParseNowRun(store_only=False, content_rev="rev"))
    try:
        wr.note_parsing_capacity_wait()
        assert await until(lambda: wr._sink.get().landed)  # the write has applied
        assert wr._sink.get().landed
        with ExitStack() as stack:
            stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=None))
            stack.enter_context(patch.object(so, "notify_record_indexed", AsyncMock()))
            if hasattr(so, "parser_identity"):
                stack.enter_context(patch.object(so.parser_identity, "indexed_parser_fields", return_value={}))
            assert await orch._update_indexing_status(_ctx())
        fields = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert fields["indexingStatus"] == "COMPLETED"
        assert fields.get("reason", "missing") is None, sorted(fields)
    finally:
        end_attempt()
        end_run()
        wr.release_wait_reason_sink()
