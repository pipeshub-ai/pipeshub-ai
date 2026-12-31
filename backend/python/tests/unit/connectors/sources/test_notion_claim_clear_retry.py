"""A page moved out of a Notion database whose claim clear failed is read again, on every save path.

A move need not change last_edited_time, so nothing else reads the page again: its old values would stay current. The
page is saved as unread instead (only its revision), which the reconcile pass and the walk read as "walk this page
again". When that save fails too, the run is not reported clean, and a reindex fails.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    ReindexSuperseded,
)
from app.connectors.sources.notion import connector as connector_module
from app.connectors.sources.notion.connector import (
    ClaimClearsLost,
    NotionConnector,
    _is_unread,
)
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, encode_map
from app.modules.attributes.values_pass import chunk_is_current
from tests.unit.connectors.attributes import notion_world as world
from tests.unit.connectors.sources.test_notion_property_attributes import (
    _claimed_node,
    _ClaimGraph,
    _connector,
    _reindexing,
    _route_claims_to,
    _row_record,
    _search_answer,
    _values,
    writing,  # noqa: F401  (fixture)
)

CONNECTOR_FILE = Path(connector_module.__file__)


class _Revisions:
    """The processor's ``batch_update_nodes`` writing the graph's nodes; ``fail`` makes it refuse, and "superseded" refuses
    it as a reindex's write after a sync started (the processor's stamp check)."""

    def __init__(self, graph: _ClaimGraph, fail: str | None = None) -> None:
        self.graph, self.fail = graph, fail
        self.saved: list[dict[str, Any]] = []

    async def batch_update_nodes(self, nodes: list[dict[str, Any]], _collection: str) -> bool:
        if self.fail == "raises":
            raise ConnectionError("graph store down")
        if self.fail == "superseded":
            raise ReindexSuperseded("a sync ran while this reindex read the source")
        if self.fail == "partial":
            return False
        for node in nodes:
            self.saved.append(node)
            self.graph.nodes.setdefault(node["_key"], {}).update({k: v for k, v in node.items() if k != "_key"})
        return True



async def _moved_world(fail_claims: int, fail_revision: str | None = None) -> tuple[NotionConnector, Any, Any, Any, Any]:
    """A row moved to the workspace (its claims to clear) beside a row that stays, both written in one save whose
    first ``fail_claims`` claim writes fail."""
    connector, _ = _connector([_search_answer(world.DATA_SOURCES)])
    await connector._load_property_definitions()
    graph = _ClaimGraph({})
    row = world.ROWS[0]
    as_row = _row_record(row, revision="2026-01-01T10:00:00.000Z")
    graph.nodes[as_row.id] = _claimed_node(as_row, _values(row))
    moved_page = {**row, "parent": {"type": "workspace", "workspace": True}}
    moved = _row_record(moved_page, revision="2026-01-01T10:00:00.000Z")
    moved.id = as_row.id
    connector._set_row_values(moved, moved_page)
    still = _row_record(world.ROWS[1], revision="2026-01-01T10:00:00.000Z")
    graph.nodes[still.id] = _claimed_node(still, _values(world.ROWS[1]))
    connector._set_row_values(still, world.ROWS[1])
    _route_claims_to(connector, graph)
    write = connector.data_entities_processor.data_store_provider.write_claim_chunk
    route = write.side_effect
    calls = {"n": 0}

    async def flaky(*args: Any) -> Any:  # noqa: ANN401
        calls["n"] += 1
        if calls["n"] <= fail_claims:
            raise ConnectionError("graph store down")
        return await route(*args)

    write.side_effect = flaky
    revisions = _Revisions(graph, fail_revision)
    connector.data_entities_processor.batch_update_nodes = revisions.batch_update_nodes
    # A write that skips the processor would skip a reindex's stamp check: it must not reach the store directly.
    connector.data_store_provider = MagicMock()
    connector.revisions = revisions
    return connector, graph, moved, still, moved_page


@pytest.mark.usefixtures("writing")
async def test_a_failed_clear_saves_only_that_page_as_unread_and_the_next_sync_reads_and_clears_it() -> None:
    connector, graph, moved, still, moved_page = await _moved_world(fail_claims=1)
    assert not await connector._write_row_values([moved, still])
    revisions = connector.revisions
    assert [n["_key"] for n in revisions.saved] == [moved.id], "only the page whose clear failed"
    assert set(revisions.saved[0]) == {"_key", "externalRevisionId"}, "only its revision is written"
    assert _is_unread(revisions.saved[0]["externalRevisionId"]) and _is_unread(moved.external_revision_id)
    assert not connector._failed_pages and not connector._read_failed

    # The next sync's reconcile pass picks the unread page out of what Notion lists, though it was not edited.
    stored = {moved_page["id"]: moved}
    again = connector._stored_pages_to_save_again({moved_page["id"]: moved_page}, stored, set())
    assert [o["id"] for o in again] == [moved_page["id"]]
    # Its save writes the clear: the old values are gone and its keys read absent, not current values.
    assert await connector._write_row_values([moved])
    node = graph.nodes[moved.id]
    assert SOURCE_ATTRIBUTES not in node and chunk_is_current(node, 1)
    assert graph.nodes[still.id][SOURCE_ATTRIBUTES] == encode_map(_values(world.ROWS[1]))


@pytest.mark.usefixtures("writing")
@pytest.mark.parametrize("fail", ["raises", "partial"])
async def test_a_failed_clear_whose_unread_save_fails_too_leaves_the_run_incomplete(fail: str) -> None:
    connector, _, moved, still, _ = await _moved_world(fail_claims=1, fail_revision=fail)
    assert not await connector._write_row_values([moved, still])
    # Not among the pages retried next sync: nothing selects it again (its new parent and revision are stored).
    assert connector._failed_pages == set()
    assert connector._clears_unsaved == {moved.external_record_id}
    assert connector._read_failed and connector_module._CLEARS_UNSAVED in connector._incomplete_reasons
    assert not _is_unread(moved.external_revision_id)


def _finishing(connector: NotionConnector) -> AsyncMock:
    for name in ("_reconcile_with_source", "_refresh_touched_data_sources", "_sweep_placeholder_records",
                 "_retire_leftover_database_records"):
        setattr(connector, name, AsyncMock())
    connector.notify = AsyncMock()
    return connector.notify


@pytest.mark.usefixtures("writing")
async def test_a_lost_clear_retry_is_not_promised_a_retry_next_sync() -> None:
    connector, _, moved, still, _ = await _moved_world(fail_claims=1, fail_revision="raises")
    assert not await connector._write_row_values([moved, still])
    notify = _finishing(connector)
    await connector._finish_sync()
    assert notify.await_count == 1
    message = notify.await_args.kwargs["message"]
    assert "next sync" not in message
    assert message.startswith("1 Notion page(s)") and "reindexing" in message
    assert connector._read_failed and connector.last_sync_summary["skipped"] == connector_module._CLEARS_UNSAVED


async def test_a_run_with_failed_pages_and_lost_clear_retries_tells_each_apart() -> None:
    connector, _ = _connector([])
    connector._failed_pages = {"page-a", "page-b"}
    connector._clears_unsaved = {"page-c"}
    notify = _finishing(connector)
    await connector._finish_sync()
    messages = [c.kwargs["message"] for c in notify.await_args_list]
    assert len(messages) == 2
    assert messages[0].startswith("2 Notion page(s)") and "retried on the next sync" in messages[0]
    assert messages[1].startswith("1 Notion page(s)") and "next sync" not in messages[1]


async def test_a_new_run_forgets_the_last_runs_lost_clear_retries() -> None:
    connector, _ = _connector([])
    connector._clears_unsaved = {"page-c"}
    connector._forget_last_run()
    assert connector._clears_unsaved == set()


@pytest.mark.usefixtures("writing")
async def test_a_value_write_that_fails_without_a_clear_marks_nothing_unread() -> None:
    connector, _, _, still, _ = await _moved_world(fail_claims=1)
    assert not await connector._write_row_values([still])
    assert connector.revisions.saved == [] and not connector._read_failed


@pytest.mark.usefixtures("writing")
async def test_a_reindex_whose_clear_and_unread_save_both_fail_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _, moved, _, moved_page = await _moved_world(fail_claims=1, fail_revision="raises")
    stored, fresh = _reindexing(connector, monkeypatch)
    moved.external_revision_id = "2026-02-01T00:00:00.000Z"
    connector._transform_to_webpage_record = AsyncMock(return_value=moved)
    connector._get_fresh_datasource.return_value.retrieve_page.return_value.data.json = lambda: moved_page
    with pytest.raises(ClaimClearsLost):
        await connector.reindex_records([stored])


@pytest.mark.usefixtures("writing")
async def test_a_reindex_superseded_by_a_sync_does_not_replace_its_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """A sync that started during the reindex saved a newer revision: the older one is not written over it, and the
    reindex ends as superseded (that sync reads the page), not as a lost clear nor a failed page."""
    connector, graph, moved, _, moved_page = await _moved_world(fail_claims=1, fail_revision="superseded")
    stored, _fresh = _reindexing(connector, monkeypatch)
    moved.external_revision_id = "2026-02-01T00:00:00.000Z"
    graph.nodes[moved.id]["externalRevisionId"] = "2026-03-01T00:00:00.000Z"
    connector._transform_to_webpage_record = AsyncMock(return_value=moved)
    connector._get_fresh_datasource.return_value.retrieve_page.return_value.data.json = lambda: moved_page
    with pytest.raises(ReindexSuperseded):
        await connector.reindex_records([stored])
    assert graph.nodes[moved.id]["externalRevisionId"] == "2026-03-01T00:00:00.000Z"
    assert not connector._failed_pages and not connector._read_failed
    connector.data_store_provider.execute_in_transaction.assert_not_called()


@pytest.mark.usefixtures("writing")
async def test_a_reindex_whose_clear_fails_saves_the_page_as_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _, moved, _, moved_page = await _moved_world(fail_claims=1)
    stored, _fresh = _reindexing(connector, monkeypatch)
    moved.external_revision_id = "2026-02-01T00:00:00.000Z"
    connector._transform_to_webpage_record = AsyncMock(return_value=moved)
    connector._get_fresh_datasource.return_value.retrieve_page.return_value.data.json = lambda: moved_page
    await connector.reindex_records([stored])
    assert [n["_key"] for n in connector.revisions.saved] == [moved.id]


@pytest.mark.usefixtures("writing")
async def test_a_promoted_placeholder_whose_clear_fails_is_saved_unread() -> None:
    connector, _, moved, _, moved_page = await _moved_world(fail_claims=1)
    stub = _row_record(world.ROWS[0])
    stub.id = moved.id
    connector._transform_to_webpage_record = AsyncMock(return_value=moved)
    connector._with_user_grants = AsyncMock(side_effect=lambda rows, _connection: rows)
    connector.data_entities_processor.on_new_records = AsyncMock()
    await connector._materialize_placeholder(stub, moved_page)
    assert [n["_key"] for n in connector.revisions.saved] == [moved.id]
    assert connector._read_failed and connector_module._ROW_VALUES_UNSTORED in connector._incomplete_reasons


@pytest.mark.usefixtures("writing")
async def test_a_reconcile_save_whose_claims_failed_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    connector, _, moved, _, _ = await _moved_world(fail_claims=1)
    processor = connector.data_entities_processor
    processor.get_record_by_external_id = AsyncMock(return_value=None)
    monkeypatch.setattr(connector_module, "save_synced_records", AsyncMock())
    connector._with_user_grants = AsyncMock(side_effect=lambda rows, _connection: rows)
    assert not await connector._save_content_records([(moved, [])])
    assert [n["_key"] for n in connector.revisions.saved] == [moved.id]


_CLAIM_SAVES = frozenset({"_write_row_values", "_save_content_records"})


def _discarded(source: str) -> list[int]:
    """Lines where an awaited claim-writing save is a bare statement: its answer is dropped."""
    return [node.lineno for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await)
            and isinstance(call := node.value.value, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr in _CLAIM_SAVES]


def test_no_call_of_a_claim_writing_save_drops_its_answer() -> None:
    assert _discarded(CONNECTOR_FILE.read_text()) == []


def test_the_scan_finds_a_dropped_answer() -> None:
    source = "async def f(self):\n    await self._save_content_records(b)\n    ok = await self._write_row_values(r)\n"
    assert _discarded(source) == [2]
