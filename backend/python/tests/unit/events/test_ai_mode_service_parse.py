"""The service pipeline asks the parsing service for plain tables when the org's AI mode turns table summaries off,
and sends exactly today's request otherwise (golden)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.unit.events.test_orchestrator_flow import (
    _indexing_sink,
    _make_event_processor,
    _service_parsing_client,
)
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate


async def _parse_kwargs() -> dict[str, object]:
    parsing_client = _service_parsing_client()
    ep = _make_event_processor(parsing_client=parsing_client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    ep._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    _ = [e async for e in ep._orchestrate_via_services(
        record_id="rec-1", org_id="org-1", virtual_record_id="v-1", record_name="d.pdf", mime_type="application/pdf",
        extension="pdf", event_type="newRecord", prev_virtual_record_id=None, file_content=b"%PDF", content_rev="rev-a",
    )]
    return dict(parsing_client.parse.await_args.kwargs)


async def test_service_pipeline_sends_skip_only_when_off() -> None:
    use_gate(FakeAiConfig("cpu"))
    assert (await _parse_kwargs())["skip_table_enrichment"] is True


@pytest.mark.parametrize("mode", ["no gate", None, "cloud", "gpu_small"])
async def test_service_pipeline_request_is_unchanged_when_tables_may_use_the_model(mode: str | None) -> None:
    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    assert "skip_table_enrichment" not in await _parse_kwargs()
