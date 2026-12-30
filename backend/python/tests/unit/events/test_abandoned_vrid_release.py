"""An abandoned copy is released by one awaited owner: points, then stored content, then the mapping row.

The world is a real ``IndexingPipeline`` and ``StoredContentCleanup`` over recording fakes (``tests/support/vrid_release_world.py``).
"""
from __future__ import annotations

import ast
import asyncio
import contextvars
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.events.events import EventProcessor
from app.events.processor import Processor
from app.modules.indexing import run as run_module
from app.modules.indexing import vrid_guard
from app.modules.indexing.vrid_guard import guard_virtual_record
from app.modules.transformers.vectorstore import VirtualRecordBusy
from app.services.vector_db import membership
from tests.support.vrid_release_world import MAPPING, World

ORG = "org-1"
VRID = "v-abandoned"
APP = Path(__file__).resolve().parents[3] / "app"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(membership, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    monkeypatch.setattr(
        vrid_guard, "messaging_env", SimpleNamespace(concurrency_lease_seconds=30.0, record_lease_wait_seconds=0.05)
    )


def _unstamped(node: dict[str, Any]) -> dict[str, Any]:
    """A written handle without its ``updatedAt``, which must be a millisecond timestamp (EE's mapping schema needs it)."""
    assert isinstance(node.get("updatedAt"), int) and node["updatedAt"] > 1_600_000_000_000
    return {k: v for k, v in node.items() if k != "updatedAt"}


def _events_for(world: World) -> EventProcessor:
    """An event processor over the world. Its sink answers a legacy blob delete too, so a path that still spawns one is seen."""
    processor = MagicMock()
    processor.indexing_pipeline = world.pipeline

    async def legacy_delete(org_id: str, vrid: str) -> None:
        await world.blobs.purge_virtual_record_documents(org_id, vrid)

    processor.sink_orchestrator.blob_storage.delete_storage_docs_for_vrid = AsyncMock(side_effect=legacy_delete)
    return EventProcessor(MagicMock(), processor, world.graph, MagicMock())


async def _release_copy(ep: EventProcessor, org_id: str, vrid: str) -> None:
    """The event step that lets go of a copy: the keep path's own entry point where the processor has one."""
    entry = getattr(ep, "_release_pending_copy", None) or ep._release_abandoned_vrid
    await entry(org_id, vrid)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _world_warnings(caplog: pytest.LogCaptureFixture, world: World) -> list[str]:
    """Warnings from the code under test only. caplog also holds other loggers' records, such as the guard's one-time
    process-local warning, which only the first test in a worker sees."""
    return [r.getMessage() for r in caplog.records if r.name == world.logger.name and r.levelno >= logging.WARNING]


def _row(world: World, vrid: str = VRID, org: str = ORG) -> None:
    world.graph.rows[vrid] = {"id": vrid, "orgId": org, "documentId": "doc-1"}


# the release does nothing when it cannot run -------------------------------------------------------------------


@pytest.mark.parametrize("error", [VirtualRecordBusy("busy"), RuntimeError("down")])
async def test_a_failed_rewrite_deletes_no_stored_content(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    world = World()
    _row(world)
    ep = _events_for(world)
    monkeypatch.setattr(run_module, "_rewrite_or_delete_virtual_record", AsyncMock(side_effect=error))
    before = set(asyncio.all_tasks())

    await _release_copy(ep, ORG, VRID)  # the error is swallowed and logged
    await _settle()

    assert world.events == [] and world.blobs.purges == []
    assert world.graph.rows[VRID]["orgId"] == ORG and world.graph.row_deletes == []
    assert not (asyncio.all_tasks() - before), "no background task is left behind"


async def test_a_busy_guard_at_entry_writes_nothing() -> None:
    world = World()
    ep = _events_for(world)
    async with guard_virtual_record("someone-else", ORG, VRID):
        # a different task holds the guard: the release does not wait it out
        await asyncio.create_task(_release_copy(ep, ORG, VRID), context=contextvars.Context())
    await _settle()

    assert world.events == [] and world.graph.rows == {} and world.blobs.purges == []


# the order of the release --------------------------------------------------------------------------------------


async def test_release_order_is_points_then_content_then_mapping() -> None:
    world = World()
    _row(world)
    ep = _events_for(world)

    await _release_copy(ep, ORG, VRID)
    await _settle()

    assert world.events == ["points", "blobs", "stage_states", "mapping"]
    assert world.blobs.purges == [(ORG, VRID)] and world.graph.rows == {}


# a copy with no mapping row ------------------------------------------------------------------------------------


async def test_blobs_with_no_mapping_row_are_purged_once() -> None:
    world = World()
    ep = _events_for(world)

    await _release_copy(ep, ORG, VRID)
    await _settle()

    assert world.blobs.purges == [(ORG, VRID)]
    assert world.graph.rows == {}


async def test_a_no_row_release_writes_its_handle_before_deleting() -> None:
    world = World()

    outcome = await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert outcome == "deleted"
    assert world.events == ["tombstone", "points", "blobs", "stage_states", "mapping"]
    assert [(key, _unstamped(node)) for key, node in world.graph.tombstones] == [(VRID, {"id": VRID, "orgId": ORG})]
    assert world.graph.rows == {}, "removed by the stored-content cleanup after the purge"


async def test_with_no_org_known_anywhere_nothing_is_purged_or_written(caplog: pytest.LogCaptureFixture) -> None:
    world = World()
    with caplog.at_level(logging.WARNING, logger="vrid-release-world"):
        outcome = await world.pipeline.release_abandoned_virtual_record(None, VRID)

    assert outcome == "skipped"
    assert world.events == [] and world.graph.rows == {}
    assert len(_world_warnings(caplog, world)) == 1



# a skipped file's copy -----------------------------------------------------------------------------------------


async def test_a_skipped_files_copy_is_released_under_the_guard() -> None:
    """The stored content is purged while the copy's guard is held: a record cannot attach between the holder check and the purge."""
    world = World()
    _row(world)
    world.hold(VRID, key="rec-skipped")
    refused: list[bool] = []

    async def attach() -> None:
        try:
            async with guard_virtual_record("dedup:rec-2", ORG, VRID, wait_s=0):
                refused.append(False)
        except VirtualRecordBusy:
            refused.append(True)

    async def try_to_attach() -> None:
        # another task: it does not inherit this one's hold on the guard
        await asyncio.create_task(attach(), context=contextvars.Context())

    original = world.blobs.purge_virtual_record_documents

    async def purge(org_id: str, vrid: str) -> int:
        await try_to_attach()
        return await original(org_id, vrid)

    world.blobs.purge_virtual_record_documents = purge  # type: ignore[method-assign]
    legacy = AsyncMock(side_effect=lambda org_id, vrid: purge(org_id, vrid))
    processor = object.__new__(Processor)
    processor.graph_provider, processor.logger = world.graph, MagicMock()
    processor.indexing_pipeline = world.pipeline
    processor.sink_orchestrator = MagicMock()
    processor.sink_orchestrator.blob_storage.delete_storage_docs_for_vrid = legacy

    # the file's own record detaches first, as the processor does
    world.graph.records["rec-skipped"]["virtualRecordId"] = None
    await processor._release_skipped_content(ORG, "rec-skipped", VRID)

    assert refused == [True], "the purge ran without the guard"
    assert world.blobs.purges == [(ORG, VRID)]


def _skipping_processor(cas_wins: bool = True) -> Processor:
    processor = object.__new__(Processor)
    processor.logger = MagicMock()
    processor.graph_provider = MagicMock()
    processor.graph_provider.update_node_fields_if_match = AsyncMock(return_value=cas_wins)
    processor.indexing_pipeline = MagicMock()
    processor.indexing_pipeline.release_abandoned_virtual_record = AsyncMock(return_value="deleted")
    processor._drop_code_blocks = AsyncMock()
    processor._release_skipped_content = AsyncMock()
    processor._mark_record = AsyncMock()
    processor.order = []
    processor.graph_provider.update_node_fields_if_match.side_effect = lambda *a, **k: processor.order.append("cas") or cas_wins
    processor._release_skipped_content.side_effect = lambda *a: processor.order.append("old")
    processor.indexing_pipeline.release_abandoned_virtual_record.side_effect = lambda *a: processor.order.append("new") or "deleted"
    return processor


async def _skip(processor: Processor, vrid: str) -> None:
    async for _ in processor._skip_code_file("a.env", "rec-1", 10, "too_large", "too large", org_id=ORG, virtual_record_id=vrid):
        pass


@pytest.mark.parametrize("swapping", [False, True])
async def test_a_refusal_during_a_replacement_releases_both_copies(swapping: bool) -> None:
    """Refused after a replacement copy was started: the old copy the record names and the pending one both go, the pending
    field first so the running record no longer holds that copy. Without a swap only the copy the record names goes."""
    from app.modules.indexing import keep_old_copy
    from app.services.graph_db.common.record_visibility import PENDING_VIRTUAL_RECORD_ID

    processor = _skipping_processor()
    if swapping:
        keep_old_copy.begin_swap(keep_old_copy.SwapRun("rec-1", ORG, "v-old", "v-new"))
    try:
        await _skip(processor, "v-new")
    finally:
        keep_old_copy.end_swap()
    if swapping:
        cas = processor.graph_provider.update_node_fields_if_match.await_args
        assert cas.args[3] == {PENDING_VIRTUAL_RECORD_ID: "v-new"} and cas.kwargs["unset"] == [PENDING_VIRTUAL_RECORD_ID]
        processor._release_skipped_content.assert_awaited_once_with(ORG, "rec-1", "v-old")
        processor.indexing_pipeline.release_abandoned_virtual_record.assert_awaited_once_with(ORG, "v-new")
        assert processor.order == ["cas", "old", "new"]
    else:
        processor.graph_provider.update_node_fields_if_match.assert_not_awaited()
        processor._release_skipped_content.assert_awaited_once_with(ORG, "rec-1", "v-new")
        processor.indexing_pipeline.release_abandoned_virtual_record.assert_not_awaited()
    processor._mark_record.assert_awaited_once()


async def test_a_failed_old_copy_release_still_releases_the_refused_new_copy() -> None:
    """The old copy's release raises: the pending copy is released anyway, and the error still reaches the caller."""
    from app.modules.indexing import keep_old_copy

    processor = _skipping_processor()
    processor._release_skipped_content.side_effect = RuntimeError("store down")
    keep_old_copy.begin_swap(keep_old_copy.SwapRun("rec-1", ORG, "v-old", "v-new"))
    try:
        with pytest.raises(RuntimeError):
            await _skip(processor, "v-new")
    finally:
        keep_old_copy.end_swap()
    processor.indexing_pipeline.release_abandoned_virtual_record.assert_awaited_once_with(ORG, "v-new")
    processor._mark_record.assert_not_awaited()


async def test_a_refusal_whose_pending_copy_was_taken_over_is_retried() -> None:
    """Another run took the pending field meanwhile: its copy is not released, and the event is retried."""
    from app.events.processor import IndexingError
    from app.modules.indexing import keep_old_copy

    processor = _skipping_processor(cas_wins=False)
    keep_old_copy.begin_swap(keep_old_copy.SwapRun("rec-1", ORG, "v-old", "v-new"))
    try:
        with pytest.raises(IndexingError):
            await _skip(processor, "v-new")
    finally:
        keep_old_copy.end_swap()
    processor._release_skipped_content.assert_not_awaited()
    processor.indexing_pipeline.release_abandoned_virtual_record.assert_not_awaited()
    processor._mark_record.assert_not_awaited()


# a purge that fails --------------------------------------------------------------------------------------------


async def test_a_purge_that_fails_once_leaves_a_handle_for_the_sweep(caplog: pytest.LogCaptureFixture) -> None:
    world = World()
    world.blobs.fail = {1}
    with caplog.at_level(logging.WARNING, logger="vrid-release-world"):
        outcome = await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert outcome == "content_pending"
    # Two warnings, both from code that predates the release owner: the cleanup's, with the cause, and the aggregate one
    # that says the sweep will retry. The release owner adds none of its own (it logs at INFO that it stopped).
    warnings = _world_warnings(caplog, world)
    assert len(warnings) == 2, warnings
    assert warnings[0].startswith("Could not remove the stored content") and "still in storage" in warnings[1], warnings
    assert not [w for w in warnings if w.startswith("Released the points")]
    assert _unstamped(world.graph.rows[VRID]) == {"id": VRID, "orgId": ORG}, "the tombstone is the sweep's handle"
    assert world.blobs.purges == [(ORG, VRID)]

    # The sweep reads the tombstone's org, purges and drops the row.
    assert await world.cleanup.release_virtual_records([VRID]) == []
    assert world.blobs.purges == [(ORG, VRID), (ORG, VRID)]
    assert world.graph.rows == {}


async def test_a_row_that_is_present_survives_a_failed_purge() -> None:
    world = World()
    _row(world)
    world.blobs.fail = {1}

    assert await world.pipeline.release_abandoned_virtual_record(ORG, VRID) == "content_pending"

    assert VRID in world.graph.rows and world.graph.tombstones == []


# an org that differs from the row's ----------------------------------------------------------------------------


async def test_an_org_that_differs_from_the_rows_keeps_the_row(caplog: pytest.LogCaptureFixture) -> None:
    world = World()
    _row(world, org="org-a")
    with caplog.at_level(logging.WARNING, logger="vrid-release-world"):
        outcome = await world.pipeline.release_abandoned_virtual_record("org-b", VRID)

    assert outcome == "org_mismatch"
    assert world.events == [] and world.blobs.purges == [] and VRID in world.graph.rows
    warnings = _world_warnings(caplog, world)
    assert len(warnings) == 1 and "org-a" in warnings[0] and "org-b" in warnings[0]
    # the sweep purges under the row's own org
    assert await world.cleanup.release_virtual_records([VRID]) == []
    assert world.blobs.purges == [("org-a", VRID)]


async def test_a_row_without_an_org_is_purged_under_the_callers_org_and_names_it() -> None:
    # Kills: the cleanup not being told the org, which reads a legacy row with no org as "no owner", skips the purge
    # and drops the row, reporting "deleted" while the files remain with no handle.
    world = World()
    world.graph.rows[VRID] = {"id": VRID, "documentId": "doc-1"}
    outcome = await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert outcome == "deleted"
    assert world.blobs.purges == [(ORG, VRID)]


async def test_a_row_without_an_org_is_given_one_before_a_failed_purge_leaves_it_for_the_sweep() -> None:
    world = World()
    world.graph.rows[VRID] = {"id": VRID, "documentId": "doc-1"}
    world.blobs.fail = {1}
    outcome = await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert outcome == "content_pending"
    assert world.graph.rows[VRID]["orgId"] == ORG  # the sweep can now find where the content is filed


@pytest.mark.parametrize("row", [{"id": VRID, "documentId": "doc-1"}, None], ids=["a row without an org", "no row"])
async def test_a_copy_two_orgs_have_points_on_is_named_only_by_the_last(row: dict | None) -> None:
    # Kills: naming the row after the first org's release, which makes the second org's release an org mismatch and
    # leaves its points with no release and no sweep.
    world = World()
    if row is not None:
        world.graph.rows[VRID] = dict(row)
    world.vectors.point_orgs = {"org-a", "org-b"}

    assert await world.pipeline.release_abandoned_virtual_record("org-a", VRID) == "kept"
    assert world.graph.rows.get(VRID) == row and world.graph.tombstones == []
    assert world.blobs.purges == []

    assert await world.pipeline.release_abandoned_virtual_record("org-b", VRID) == "deleted"
    assert world.vectors.point_orgs == set()
    assert world.blobs.purges == [("org-b", VRID)]
    assert VRID not in world.graph.rows


async def test_two_orgs_releasing_at_once_still_leave_a_sweep_handle_when_the_last_purge_fails() -> None:
    # Kills: naming the row only before the points are deleted. Both orgs can see the other's points at that check and
    # neither names the row; the one that then finds the points gone purges the content with nothing for the sweep to find.
    world = World()
    answers = iter([True, False])  # the pre-check sees the other org's points, the membership check finds them gone

    async def other_org_holds(vrid: str, org_id: str) -> bool:
        return next(answers, False)

    world.vectors.other_orgs_hold_virtual_record = other_org_holds  # type: ignore[method-assign]
    world.blobs.fail = {1}

    assert await world.pipeline.release_abandoned_virtual_record(ORG, VRID) == "content_pending"
    assert _unstamped(world.graph.rows[VRID]) == {"id": VRID, "orgId": ORG}  # the handle the sweep needs
    assert await world.cleanup.release_virtual_records([VRID]) == []  # and the sweep purges under it
    assert world.blobs.purges == [(ORG, VRID), (ORG, VRID)]


async def test_an_org_named_after_the_row_was_read_is_never_overwritten() -> None:
    # Kills: an unconditional write of the org, which hands a copy that org A already named (and whose purge is pending)
    # to org B, whose purge cannot remove A's documents.
    world = World()
    world.graph.rows[VRID] = {"id": VRID, "documentId": "doc-1"}  # B reads this row: no org yet
    real_get = world.graph.get_document
    reads = {"n": 0}

    async def get_then_a_names_it(key: str, collection: str, *a: Any, **k: Any) -> dict | None:  # noqa: ANN401
        row = await real_get(key, collection, *a, **k)
        reads["n"] += 1
        if reads["n"] == 1:
            world.graph.rows[VRID]["orgId"] = "org-a"  # A names the row after B's read
        return row

    world.graph.get_document = get_then_a_names_it  # type: ignore[method-assign]
    outcome = await world.pipeline.release_abandoned_virtual_record("org-b", VRID)

    assert world.graph.rows[VRID]["orgId"] == "org-a"  # A's naming stands
    assert world.blobs.purges == []  # B purges nothing under its own org
    assert outcome in ("content_pending", "kept")


# a copy another record holds -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("org", "trashed"), [("org-other", False), (ORG, True)], ids=["a holder in another org", "a trashed holder"]
)
async def test_a_held_copy_gets_no_tombstone_and_loses_no_row(org: str, trashed: bool) -> None:
    world = World()
    world.hold(VRID, org=org, trashed=trashed)

    outcome = await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert outcome == "kept"
    assert world.graph.tombstones == [] and world.graph.rows == {}
    assert world.blobs.purges == []
    assert "mapping" not in world.events and "stage_states" not in world.events and "tombstone" not in world.events


async def test_a_holder_that_appears_after_the_tombstone_does_not_remove_it() -> None:
    world = World()

    async def attach() -> None:
        world.hold(VRID, org="org-other")

    world.graph.after_tombstone = attach

    await world.pipeline.release_abandoned_virtual_record(ORG, VRID)

    assert _unstamped(world.graph.rows[VRID]) == {"id": VRID, "orgId": ORG}, "the helper never deletes a tombstone it wrote"
    assert world.graph.row_deletes == [] and world.blobs.purges == []


# one owner in the source ---------------------------------------------------------------------------------------

_GONE = ("_spawn_abandoned_vrid_cleanup", "_cleanup_abandoned_vrid_storage", "_ABANDONED_VRID_CLEANUPS", "delete_storage_docs_for_vrid")
# Files that may name the mapping collection in a delete: the cleanup that owns the row, the stores, and three attachment paths that
# remove a mapping they themselves created for an upload that was never indexed.
_MAPPING_DELETE_ALLOWED = (
    "modules/indexing/stored_content_cleanup.py",
    "api/routes/chatbot.py",
    "services/chat_attachments/erasure.py",
    "services/chat_attachments/cancelled.py",
)
_DELETERS = {"delete_nodes", "delete_nodes_and_edges", "remove_nodes_by_field"}


def _sources() -> list[tuple[str, str, ast.Module]]:
    out = []
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        if rel.startswith("services/graph_db/") or rel.startswith("scripts/"):  # noqa: PIE810
            continue
        text = path.read_text(encoding="utf-8-sig")
        interesting = "rewrite_or_delete_virtual_record" in text or "VIRTUAL_RECORD_TO_DOC_ID_MAPPING" in text
        out.append((rel, text, ast.parse(text) if interesting else ast.Module(body=[], type_ignores=[])))
    return out


def test_one_owner_releases_an_abandoned_copy() -> None:
    sources = _sources()
    gone = [(rel, name) for rel, text, _ in sources for name in _GONE if name in text]
    assert gone == [], "the spawned cleanup and the blob-side release are gone"

    bare, mapping_deletes = [], []
    for rel, _text, tree in sources:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name.endswith("rewrite_or_delete_virtual_record") and not rel.endswith("services/vector_db/membership.py"):  # noqa: SIM102
                if len(node.args) + len([k for k in node.keywords if k.arg == "release_mapping"]) < 6:
                    bare.append(f"{rel}:{node.lineno}")
            if name in _DELETERS and any(  # noqa: SIM102
                isinstance(n, ast.Attribute) and n.attr == "VIRTUAL_RECORD_TO_DOC_ID_MAPPING"
                for arg in [*node.args, *[k.value for k in node.keywords]] for n in ast.walk(arg)
            ):
                if not rel.endswith(_MAPPING_DELETE_ALLOWED):
                    mapping_deletes.append(f"{rel}:{node.lineno}")
    assert bare == [], "every release names what removes the stored content"
    assert mapping_deletes == [], "the stored-content cleanup is the one owner of the mapping row"
    assert MAPPING == "virtualRecordToDocIdMapping"
