"""The extension hook told that a record is searchable: called once by the write that marks it COMPLETED and when queued
copies are promoted, never for a write that did not land, never in the way of what follows, and a no-op by default."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.modules.pipeline import record_indexed as ri
from app.modules.pipeline.duplicates import (
    QueuedCopiesNotReleasedError,
    ReleaseSteps,
    release_queued_copies,
)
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
async def test_the_completed_write_calls_the_hook_once_it_has_landed(lands: bool) -> None:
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


@pytest.mark.asyncio
async def test_while_a_copy_swap_is_open_the_completed_write_leaves_the_hook_for_after_the_swap_finishes() -> None:
    orch, hook = _orchestrator(lands=True), AsyncMock(return_value=None)
    orch.swap = MagicMock(commit=AsyncMock(return_value=True))
    ctx = _ctx()
    with ExitStack() as stack:
        stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=object()))
        stack.enter_context(patch.object(so, "notify_record_indexed", AsyncMock()))
        stack.enter_context(patch.object(edition_services, "record_indexed", hook))
        if hasattr(so, "parser_identity"):
            stack.enter_context(patch.object(so.parser_identity, "indexed_parser_fields", return_value={}))
        assert await orch._update_indexing_status(ctx) is True
    hook.assert_not_awaited()
    assert not getattr(ctx, "record_indexed_told", False)


@pytest.mark.asyncio
async def test_a_failing_hook_does_not_undo_the_completed_write_or_skip_the_notification() -> None:
    orch = _orchestrator(lands=True)
    with ExitStack() as stack:
        stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=None))
        notify = stack.enter_context(patch.object(so, "notify_record_indexed", AsyncMock()))
        stack.enter_context(patch.object(edition_services, "record_indexed", AsyncMock(side_effect=RuntimeError("x"))))
        if hasattr(so, "parser_identity"):
            stack.enter_context(patch.object(so.parser_identity, "indexed_parser_fields", return_value={}))
        assert await orch._update_indexing_status(_ctx()) is True
    notify.assert_awaited_once()


@pytest.mark.parametrize("told", [True, False])
@pytest.mark.asyncio
async def test_a_cancel_after_the_completed_write_calls_the_hook_only_if_it_had_not_returned(told: bool) -> None:
    orch, hook = _orchestrator(lands=True), AsyncMock(return_value=None)
    ctx = SimpleNamespace(**vars(_ctx()), indexed_at_ms=1, record_indexed_told=told, reconciliation_context=None)
    with patch.object(so, "note_record_completed", AsyncMock()), patch.object(edition_services, "record_indexed", hook):
        await orch._finish_completed_on_cancel(ctx, "rec-1")
    assert hook.await_count == (0 if told else 1)


@pytest.mark.asyncio
async def test_a_cancel_with_a_copy_swap_still_open_does_not_call_the_hook() -> None:
    orch, hook = _orchestrator(lands=True), AsyncMock(return_value=None)
    ctx = SimpleNamespace(**vars(_ctx()), indexed_at_ms=1, record_indexed_told=False, reconciliation_context=None)
    with ExitStack() as stack:
        stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=object()))
        stack.enter_context(patch.object(so, "note_record_completed", AsyncMock()))
        stack.enter_context(patch.object(edition_services, "record_indexed", hook))
        await orch._finish_completed_on_cancel(ctx, "rec-1")
    hook.assert_not_awaited()


@pytest.mark.asyncio
async def test_after_a_slow_metadata_save_the_cancel_path_hook_still_ends_on_its_own_timeout() -> None:
    orch = _orchestrator(lands=True)
    ctx = SimpleNamespace(**vars(_ctx()), indexed_at_ms=1, record_indexed_told=False, reconciliation_context=None)

    async def slow(*_: Any) -> None:  # noqa: ANN401
        await asyncio.sleep(0.15)

    async def hook(*_: Any) -> None:  # noqa: ANN401
        await asyncio.sleep(5)

    log = MagicMock()
    with ExitStack() as stack:
        stack.enter_context(patch.object(so, "_LANDED_DEADLINE_S", 0.2))
        stack.enter_context(patch.object(ri, "RECORD_INDEXED_BUDGET_SECONDS", 0.1))
        stack.enter_context(patch.object(ri, "log_failure", log))
        stack.enter_context(patch.object(orch, "_save_reconciliation_metadata", slow))
        stack.enter_context(patch.object(so, "note_record_completed", AsyncMock()))
        stack.enter_context(patch.object(edition_services, "record_indexed", hook))
        await orch._finish_completed_on_cancel(ctx, "rec-1")
    assert log.call_args.args[1] == "record_indexed.hook_failed"
    assert isinstance(log.call_args.args[2], TimeoutError)


@pytest.mark.asyncio
async def test_search_is_notified_before_the_hook_runs() -> None:
    orch, order = _orchestrator(lands=True), []
    with ExitStack() as stack:
        stack.enter_context(patch.object(so.keep_old_copy, "current_swap", return_value=None))
        stack.enter_context(patch.object(so, "notify_record_indexed", AsyncMock(side_effect=lambda **_: order.append("notify"))))
        stack.enter_context(patch.object(edition_services, "record_indexed", AsyncMock(side_effect=lambda *_: order.append("hook"))))
        if hasattr(so, "parser_identity"):
            stack.enter_context(patch.object(so.parser_identity, "indexed_parser_fields", return_value={}))
        ctx = _ctx()
        assert await orch._update_indexing_status(ctx) is True
    assert order == ["notify", "hook"]


@pytest.mark.asyncio
async def test_the_hook_runner_logs_a_failure_or_a_timeout_and_lets_an_outer_cancel_through() -> None:
    graph = MagicMock()
    with patch.object(edition_services, "record_indexed", AsyncMock(side_effect=RuntimeError("x"))):
        await ri.run_record_indexed_hook(graph, "o", "rec-1", "v1")

    async def slow(*_: Any) -> None:  # noqa: ANN401
        await asyncio.sleep(10)

    with patch.object(ri, "RECORD_INDEXED_BUDGET_SECONDS", 0.01), patch.object(edition_services, "record_indexed", slow):
        await ri.run_record_indexed_hook(graph, "o", "rec-1", "v1")
        task = asyncio.ensure_future(ri.run_record_indexed_hook(graph, "o", "rec-1", "v1"))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.parametrize(("promoted", "ids"), [(2, ["copy-1", "copy-2"]), (-1, [])])
@pytest.mark.asyncio
async def test_promoted_queued_copies_each_call_the_hook_and_a_refused_promotion_none(promoted: int, ids: list[str]) -> None:
    graph = MagicMock()

    async def promote(*_: Any, promoted_ids: list[str], **__: Any) -> int:  # noqa: ANN401
        promoted_ids.extend(ids)
        return promoted

    graph.update_queued_duplicates_status = AsyncMock(side_effect=promote)
    graph.find_next_queued_duplicate = AsyncMock(return_value={"_key": "waiting"})
    record = {"indexingStatus": "COMPLETED", "virtualRecordId": "v1", "orgId": "o"}
    steps = ReleaseSteps(reconcile=AsyncMock(), has_copies=AsyncMock(return_value=False), arm_pending=AsyncMock(), sink=None, send_next=AsyncMock())
    hook = AsyncMock(return_value=None)
    with patch.object(edition_services, "record_indexed", hook), patch(
        "app.modules.pipeline.duplicates.notify_record_indexed", AsyncMock()
    ):
        if promoted < 0:
            with pytest.raises(QueuedCopiesNotReleasedError):
                await release_queued_copies(graph, "rec-1", record, trigger=MagicMock(), entities_owed=False, steps=steps)
        else:
            await release_queued_copies(graph, "rec-1", record, trigger=MagicMock(), entities_owed=False, steps=steps)
    assert [c.args for c in hook.await_args_list] == [(graph, "o", copy_id, "v1") for copy_id in ids]


@pytest.mark.skipif(edition_tree_present(), reason="an overlay replaces this hook in this checkout")
@pytest.mark.asyncio
async def test_the_default_hook_does_nothing() -> None:
    graph = MagicMock()
    assert await edition_services.record_indexed(graph, "o", "rec-1", "v1") is None
    assert graph.mock_calls == []
