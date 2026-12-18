"""The extension hook told that a record is searchable: called once by the write that marks it COMPLETED, never by a
write that did not land, and a no-op by default."""
from __future__ import annotations

from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.modules.transformers import sink_orchestrator as so
from tests.edition_overlay import edition_tree_present


def _ctx() -> Any:  # noqa: ANN401
    record = SimpleNamespace(
        id="rec-1", virtual_record_id="v1", is_vlm_ocr_processed=False, connector_name="c", connector_id="cid",
        external_record_group_id=None, org_id="o", record_status=None, indexing_status=None, parsing_status=None,
    )
    return SimpleNamespace(record=record, settings={}, parser_identity=None, parser_identity_source=None)


def _orchestrator(*, lands: bool) -> so.SinkOrchestrator:
    orch = so.SinkOrchestrator.__new__(so.SinkOrchestrator)
    orch.graph_provider = MagicMock()
    orch.graph_provider.update_node_fields_if = AsyncMock(return_value=lands)
    orch.config_service = None
    orch.logger = MagicMock()
    return orch


@pytest.mark.parametrize("lands", [True, False])
@pytest.mark.asyncio
async def test_the_completed_write_tells_the_edition_once_it_has_landed(lands: bool) -> None:
    orch, hook = _orchestrator(lands=lands), AsyncMock(return_value=None)
    with ExitStack() as stack:
        stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=None))
        stack.enter_context(patch.object(so, "notify_record_indexed", AsyncMock()))
        stack.enter_context(patch.object(edition_services, "record_indexed", hook))
        if hasattr(so, "parser_identity"):
            stack.enter_context(patch.object(so.parser_identity, "indexed_parser_fields", return_value={}))
        assert await orch._update_indexing_status(_ctx()) is lands
    if lands:
        hook.assert_awaited_once_with(orch.graph_provider, "o", "rec-1", "v1")
    else:
        hook.assert_not_awaited()


@pytest.mark.skipif(edition_tree_present(), reason="an overlay replaces this hook in this checkout")
@pytest.mark.asyncio
async def test_the_default_hook_does_nothing() -> None:
    graph = MagicMock()
    assert await edition_services.record_indexed(graph, "o", "rec-1", "v1") is None
    assert graph.mock_calls == []
