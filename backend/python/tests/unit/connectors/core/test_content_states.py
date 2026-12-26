"""``DataSourceEntitiesProcessor.set_content_states``: per bounded batch, one read of what is stored, then one batched
conditional write of the states that changed, on the connector's own records."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.models import content_state
from app.models.content_state import ContentState
from app.services.graph_db.conditions import EQ, Cond


def _processor(stored: dict[str, str | None]) -> tuple[DataSourceEntitiesProcessor, MagicMock]:
    graph = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[{"_key": k, "contentState": v} for k, v in stored.items()])
    graph.update_nodes_if = AsyncMock(side_effect=lambda coll, updates, conds: list(updates))
    provider = MagicMock()
    provider.graph_provider = graph
    return DataSourceEntitiesProcessor(logging.getLogger("test"), provider, MagicMock()), graph


@pytest.fixture(autouse=True)
def _writes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_state, "CONTENT_STATE_WRITE", True)


async def test_only_changed_states_are_written_in_one_conditional_write() -> None:
    processor, graph = _processor({"a": "current", "b": None, "c": "current"})

    written = await processor.set_content_states(
        "cf", {"a": ContentState.CURRENT, "b": ContentState.CURRENT, "c": ContentState.ARCHIVED, "gone": ContentState.CURRENT},
    )

    assert written == 2
    graph.get_nodes_by_field_in.assert_awaited_once()
    assert graph.get_nodes_by_field_in.await_args.kwargs["raise_on_error"] is True
    graph.update_nodes_if.assert_awaited_once_with(
        CollectionNames.RECORDS.value,
        {"b": {"contentState": "current"}, "c": {"contentState": "archived"}},
        [Cond("connectorId", EQ, "cf")],
    )


async def test_nothing_changed_writes_nothing() -> None:
    processor, graph = _processor({"a": "archived"})

    assert await processor.set_content_states("cf", {"a": ContentState.ARCHIVED}) == 0
    graph.update_nodes_if.assert_not_awaited()


async def test_a_failed_read_raises_and_writes_nothing() -> None:
    processor, graph = _processor({})
    graph.get_nodes_by_field_in.side_effect = RuntimeError("store down")

    with pytest.raises(RuntimeError):
        await processor.set_content_states("cf", {"a": ContentState.ARCHIVED})
    graph.update_nodes_if.assert_not_awaited()


async def test_the_release_switch_off_reads_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content_state, "CONTENT_STATE_WRITE", False)
    processor, graph = _processor({"a": "current"})

    assert await processor.set_content_states("cf", {"a": ContentState.ARCHIVED}) == 0
    graph.get_nodes_by_field_in.assert_not_awaited()
    graph.update_nodes_if.assert_not_awaited()


async def test_a_large_space_is_read_and_written_in_bounded_batches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processor_module, "CONTENT_STATE_BATCH", 2)
    processor, graph = _processor({})
    graph.get_nodes_by_field_in.side_effect = lambda coll, field, keys, **kw: [{"_key": k} for k in keys]

    written = await processor.set_content_states("cf", dict.fromkeys(("a", "b", "c"), ContentState.CURRENT))

    assert written == 3
    assert [c.args[2] for c in graph.get_nodes_by_field_in.await_args_list] == [["a", "b"], ["c"]]
    assert [sorted(c.args[1]) for c in graph.update_nodes_if.await_args_list] == [["a", "b"], ["c"]]


async def test_a_failed_later_batch_raises_and_the_earlier_batch_stays_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processor_module, "CONTENT_STATE_BATCH", 2)
    processor, graph = _processor({})
    graph.get_nodes_by_field_in.side_effect = lambda coll, field, keys, **kw: [{"_key": k} for k in keys]
    graph.update_nodes_if.side_effect = [["a", "b"], RuntimeError("store down")]

    with pytest.raises(RuntimeError):
        await processor.set_content_states("cf", dict.fromkeys(("a", "b", "c"), ContentState.CURRENT))
    assert sorted(graph.update_nodes_if.await_args_list[0].args[1]) == ["a", "b"]
