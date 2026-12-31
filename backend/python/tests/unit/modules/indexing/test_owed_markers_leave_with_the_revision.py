"""A copy that leaves its revision or vrid drops its owed-enrichment markers in the same write (docs/indexing-service.md, section 4.19).

The inventory is generated from the source: every dict literal in ``app/`` that names ``virtualRecordId`` (the
``contentRev`` writers are inventoried by ``test_record_diagnostics.py``) must be classified, so a new writer fails
here until someone says how it treats the markers. Each classified writer that moves a record has a behavioural case.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.events import EventProcessor
from app.modules.indexing import keep_old_copy, page_limit
from app.modules.indexing.record_diagnostics import write_with_revision_rule
from app.services.graph_db.interface.graph_db_provider import (
    OWED_MARKER_FIELDS,
    REVISION_BOUND_FIELDS,
)
from tests.support.swap_world import FakeGraph, committer, ctx_for

APP = Path(__file__).resolve().parents[4] / "app"
OWED = {
    "classifyOwed": True, "classifyOwedDueAt": 5, "entitiesOwed": True, "entitiesOwedDueAt": 5,
}

# Not record writes: vector-store payloads and filters, event payloads, reads, storage moves, tool plumbing.
NOT_RECORD_WRITES = (
    "agents/", "api/", "harness/", "utils/", "scripts/", "models/", "modules/retrieval/", "modules/artifacts/",
    "modules/transformers/vectorstore.py", "modules/transformers/blob_storage.py", "modules/indexing/run.py",
    "modules/indexing/stray_sweep.py", "modules/indexing/record_republish.py", "modules/pipeline/first_use.py",
    "modules/pipeline/parse_now.py", "connectors/services/", "connectors/sources/localKB/push/",
    "connectors/core/base/data_processor/", "services/chat_attachments/", "services/vector_db/",
    "services/graph_db/", "schema/",
)

# (file, enclosing function) -> how the writer treats the markers. The writers that name only ``contentRev``
# (``update_record_fields``, ``ingress.on_indexed``, ``apply_refuse``, ``write_with_revision_rule``, the attempt start in
# ``_dispatch_event``) are inventoried by ``test_record_diagnostics.py``; their cases are below.
WRITERS: dict[tuple[str, str], str] = {
    ("connectors/sources/custom_source/writer.py", "Writer._announced"): "an event payload, no record write",
    ("events/events.py", "EventProcessor._attach_to_finished_twin"): "sets them itself (the attach write)",
    ("events/events.py", "EventProcessor._reuse_finished_duplicate"): "other-collection vrid lend: the copy never owes",
    ("events/events.py", "EventProcessor._dispatch_event._leave_old_copy"): "update_record_fields drops them",
    ("events/events.py", "EventProcessor._begin_swap"): "a pending vrid beside the record's own: it stays on its vrid",
    ("events/events.py", "EventProcessor._vrid_has_points_in"): "a vector filter",
    ("events/events.py", "EventProcessor._put_back_kept_record"): "puts back the revision, and its markers with it",
    ("events/processor.py", "Processor._release_skipped_content"): "a release request, no record write",
    ("indexing_main.py", "recover_in_progress_records.process_single_record"): "an event payload",
    ("migrations/local_repo_browse_migration.py", "_membership_events"): "an event payload",
    ("modules/indexing/copy_checksum.py", "others_have_content"): "a read of the other holders",
    ("modules/indexing/page_limit.py", "apply_keep"): "a match condition",
    ("modules/indexing/pdf_page_limit_audit.py", "_note"): "a match condition",
    ("modules/indexing/replaced_content.py", "without_a_copy"): (
        "drops them: the fields a custom source's writer and ``remove_from_search`` write when a text is taken away"
    ),
    ("modules/indexing/replaced_content.py", "send_clean_ups"): "an event payload, no record write",
    ("modules/ocr/viewing.py", "keep_layer"): "a match condition (names the viewing copy only while the record is on this copy)",
    ("modules/reconciliation/service.py", "index_run_stamp"): "a stamp inside the stored reconciliation metadata, no record write",
    ("modules/record_index/projection.py", "core_row"): "the record index's copy of a record's core fields, no record write",
    ("modules/record_index/projection.py", "project_record"): "the record index's document, no record write",
    ("modules/transformers/graphdb.py", "GraphDBTransformer.apply"): "the record's own vrid, unchanged",
    ("modules/transformers/graphdb.py", "GraphDBTransformer._write_record_metadata"): "the record's own vrid, unchanged",
    ("modules/transformers/sink_orchestrator.py", "sink_only_end_fields"): "the record's own vrid, unchanged",
    ("modules/transformers/sink_orchestrator.py", "SinkOrchestrator._update_indexing_status"): "the record's own vrid, unchanged",
    ("modules/transformers/swap_commit.py", "SwapCommitter.commit"): "the move unsets them",
    ("modules/transformers/swap_commit.py", "SwapCommitter._confirm_after_commit"): "a read",
    ("modules/transformers/swap_commit.py", "SwapCommitter._blocks_in_store"): "a vector filter",
    ("modules/transformers/swap_commit.py", "SwapCommitter._present_among"): "a vector filter",
    ("modules/transformers/swap_commit.py", "SwapCommitter._retire_membership"): "a vector filter",
    ("modules/transformers/swap_commit.py", "SwapCommitter._repoint_twins.one"): (
        "twins follow the new copy with the same content; their markers stay and a settle that finds no state under the new vrid redrives one"
    ),
    ("services/janitor/tasks/orphan_vector_points.py", "OrphanVectorPoints._sweep_page"): "a vector filter",
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._repair_membership_after_give_up"): "a match condition",
    ("services/messaging/kafka/handlers/record.py", "RecordEventHandler._index_from_blob"): "a match condition",
}


def _sites() -> dict[tuple[str, str], int]:
    found: dict[tuple[str, str], int] = {}
    for path in sorted(APP.rglob("*.py")):
        relative = path.relative_to(APP).as_posix()
        if any(relative.startswith(prefix) or relative == prefix for prefix in NOT_RECORD_WRITES):
            continue
        text = path.read_text(encoding="utf-8-sig")
        if "virtualRecordId" not in text:
            continue

        class Visitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.stack: list[str] = []

            def _scope(self, node: ast.AST) -> None:
                self.stack.append(node.name)  # type: ignore[attr-defined]
                self.generic_visit(node)
                self.stack.pop()

            visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scope

            def visit_Dict(self, node: ast.Dict) -> None:
                if any(isinstance(k, ast.Constant) and k.value == "virtualRecordId" for k in node.keys):
                    key = (relative, ".".join(self.stack) or "<module>")  # noqa: B023 - the visitor runs inside this iteration
                    found[key] = found.get(key, 0) + 1
                self.generic_visit(node)

        Visitor().visit(ast.parse(text))
    return found


def test_every_writer_that_names_a_vrid_is_classified() -> None:
    found = set(_sites())
    assert sorted(found - set(WRITERS)) == [], "a new write of virtualRecordId: say how it treats the owed markers"
    assert sorted(set(WRITERS) - found) == [], "a classified writer is gone: drop it from the inventory"


def test_the_revision_bound_set_names_every_marker() -> None:
    assert OWED_MARKER_FIELDS <= REVISION_BOUND_FIELDS and "pageCount" in REVISION_BOUND_FIELDS


class _Host(EventProcessor):
    def __init__(self, graph: AsyncMock) -> None:
        self.logger = MagicMock()
        self.graph_provider = graph


@pytest.mark.asyncio
async def test_a_move_to_another_vrid_through_update_record_fields_removes_the_markers() -> None:
    graph = AsyncMock()
    graph.update_node = AsyncMock(return_value=True)
    host = _Host(graph)
    doc = {"_key": "c1", "virtualRecordId": "old", **OWED}

    with patch("app.events.events.scope_fields_enabled", return_value=False):
        assert await host.update_record_fields(doc, {"virtualRecordId": "new"})

    written = graph.update_node.await_args.args[2]
    assert written["virtualRecordId"] == "new"
    assert {name: written.get(name, "missing") for name in OWED_MARKER_FIELDS} == dict.fromkeys(OWED_MARKER_FIELDS)


@pytest.mark.asyncio
async def test_a_write_that_keeps_the_vrid_leaves_the_markers() -> None:
    graph = AsyncMock()
    graph.update_node = AsyncMock(return_value=True)
    doc = {"_key": "c1", "virtualRecordId": "same", **OWED}

    await _Host(graph).update_record_fields(doc, {"virtualRecordId": "same", "isDirty": False})

    assert not (set(graph.update_node.await_args.args[2]) & OWED_MARKER_FIELDS)


@pytest.mark.asyncio
async def test_the_markers_a_write_sets_itself_are_kept_when_it_changes_the_vrid() -> None:
    graph = AsyncMock()
    graph.update_node = AsyncMock(return_value=True)
    doc = {"_key": "c1", "virtualRecordId": "old", "classifyOwed": True}

    with patch("app.events.events.scope_fields_enabled", return_value=False):
        await _Host(graph).update_record_fields(doc, {"virtualRecordId": "new", "classifyOwed": True, "classifyOwedDueAt": 9})

    written = graph.update_node.await_args.args[2]
    assert written["classifyOwed"] is True and written["classifyOwedDueAt"] == 9 and written["entitiesOwed"] is None


@pytest.mark.asyncio
async def test_the_revision_rule_drops_every_bound_field_unless_the_write_sets_it() -> None:
    graph = AsyncMock()
    graph.update_node_fields_if_match = AsyncMock(side_effect=[False, True])
    graph.get_document = AsyncMock(return_value={"contentRev": "old", **OWED, "pageCount": 3})
    graph.update_node_fields_if_match.side_effect = [False, True]

    assert await write_with_revision_rule(graph, "c1", "records", {"contentRev": "new", "classifyOwed": True})

    cleared = graph.update_node_fields_if_match.await_args.args[2]
    assert cleared["contentRev"] == "new" and cleared["classifyOwed"] is True
    assert {cleared[name] for name in REVISION_BOUND_FIELDS - {"classifyOwed"}} == {None}


@pytest.mark.asyncio
async def test_the_swap_commit_unsets_the_markers_in_the_move() -> None:
    graph = FakeGraph({"A": {
        "orgId": "o", "virtualRecordId": "X", "pendingVirtualRecordId": "Y", "indexingStatus": "IN_PROGRESS",
        "md5Checksum": "m", "connectorId": "k1", **OWED,
    }})
    swap, _ = committer(graph)
    with patch("app.modules.transformers.swap_commit.scope_fields_enabled", return_value=False), \
         patch("app.modules.transformers.swap_commit.sync_vector_membership", AsyncMock()):
        assert await swap.commit(ctx_for("A", "Y"), keep_old_copy.SwapRun("A", "o", "X", "Y"), {"indexingStatus": "COMPLETED"})

    assert graph.records["A"]["virtualRecordId"] == "Y"
    assert not (set(graph.records["A"]) & OWED_MARKER_FIELDS)


@pytest.mark.asyncio
async def test_the_page_limit_tombstone_drops_the_markers() -> None:
    mark = AsyncMock()
    host = SimpleNamespace(processor=SimpleNamespace(_mark_record=mark), graph_provider=AsyncMock(), logger=MagicMock())
    doc = page_limit.LongDocument(
        record_id="c1", snapshot={"_key": "c1", **OWED}, org_id="o", content=None, content_rev="rev", md5=None, host=host,
    )
    with patch("app.modules.indexing.unindex.unindex_record", AsyncMock()):
        await page_limit.apply_refuse(doc, page_limit.Refuse("FAILED", "too many pages", 900))

    extra = mark.await_args.kwargs["extra_fields"]
    assert extra["contentRev"].startswith(page_limit.REFUSED_REV_PREFIX)
    assert {extra[name] for name in OWED_MARKER_FIELDS} == {None}
