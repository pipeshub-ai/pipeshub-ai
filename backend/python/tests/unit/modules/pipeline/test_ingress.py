"""StageIngress: the indexer's completion becomes the embed prerequisite for the record's revision."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, ProgressStatus
from app.exceptions.indexing_exceptions import RecordDeletedError
from app.models.blocks import Block, BlocksContainer, BlockType, DataFormat
from app.modules.pipeline.fingerprint import content_facts
from app.modules.pipeline.ingress import StageIngress
from app.modules.pipeline.models import Priority, RecordView
from app.services.graph_db.interface.graph_db_provider import REVISION_BOUND_FIELDS
from app.services.resource_governor.models import ParseTier
from tests.support.followers_world import REV, VRID, World, real_coordinator


def _record(connector: Connectors = Connectors.KNOWLEDGE_BASE) -> MagicMock:
    record = MagicMock()
    record.id, record.org_id, record.virtual_record_id = "rec-1", "org-1", "vr-1"
    record.connector_id, record.connector_name = "conn-1", connector
    record.mime_type, record.extension = "text/plain", "txt"
    record.block_containers = BlocksContainer(
        blocks=[Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="hello")], block_groups=[]
    )
    return record


def _ingress(document: dict[str, object] | None) -> tuple[StageIngress, AsyncMock, AsyncMock]:
    coordinator, graph = AsyncMock(), AsyncMock()
    coordinator.on_external_done = AsyncMock(return_value=["job"])
    graph.get_document = AsyncMock(return_value=document)
    # the record holds no such revision: the write that matches it is refused, the one that matches what it holds drops the count
    graph.update_node_fields_if_match = AsyncMock(side_effect=lambda _k, _c, updates, _expected: "pageCount" in updates)
    return StageIngress(coordinator, graph, MagicMock()), coordinator, graph


@pytest.mark.asyncio
async def test_the_revision_and_content_facts_describe_the_record() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    record = _record()
    assert await ingress.on_indexed(record, trigger="newRecord") == ["job"]
    stage, view = coordinator.on_external_done.await_args.args
    kwargs = coordinator.on_external_done.await_args.kwargs
    assert stage == "embed" and isinstance(view, RecordView)
    facts = content_facts(record.block_containers)
    assert (view.rev, view.text_digest, view.text_chars, view.tier) == ("abc", facts.text_digest, 5, ParseTier.LIGHT)
    assert kwargs == {
        "priority": Priority.INTERACTIVE, "trigger": "newRecord", "force": False,
        "keep_claim_on_publish_failure": True, "defer": frozenset(), "record_events": False,
    }


@pytest.mark.asyncio
async def test_classification_left_for_first_use_is_not_dispatched() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    await ingress.on_indexed(_record(), trigger="newRecord", defer_classify=True)
    assert coordinator.on_external_done.await_args.kwargs["defer"] == frozenset({"classify"})


@pytest.mark.asyncio
async def test_a_connector_record_is_bulk_priority() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    await ingress.on_indexed(_record(Connectors.GOOGLE_DRIVE), trigger="newRecord")
    assert coordinator.on_external_done.await_args.kwargs["priority"] is Priority.BULK


@pytest.mark.asyncio
async def test_a_missing_revision_is_derived_from_the_blocks_and_stored() -> None:
    ingress, coordinator, graph = _ingress({})
    record = _record()
    await ingress.on_indexed(record, trigger=None)
    rev = content_facts(record.block_containers).blocks_digest[:16]
    # a record with no revision holds no count it can vouch for: it goes with the new revision (the rule of write_attempt_start)
    graph.update_node.assert_not_awaited()
    assert graph.update_node_fields_if_match.await_args.args[:3] == ("rec-1", "records", {"contentRev": rev, **dict.fromkeys(REVISION_BOUND_FIELDS)})
    assert coordinator.on_external_done.await_args.args[1].rev == rev
    assert coordinator.on_external_done.await_args.kwargs["trigger"] == "index"


@pytest.mark.asyncio
async def test_a_forced_event_forces_the_stages_it_dispatches() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    ingress.mark_forced("rec-1")
    await ingress.on_indexed(_record(), trigger="reindexRecord")
    assert coordinator.on_external_done.await_args.kwargs["force"] is True
    ingress.clear_forced("rec-1")
    await ingress.on_indexed(_record(), trigger="reindexRecord")
    assert coordinator.on_external_done.await_args.kwargs["force"] is False


@pytest.mark.asyncio
async def test_an_event_that_asks_for_its_outcome_marks_the_stage_jobs_it_dispatches() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    ingress.mark_record_events("rec-1")
    await ingress.on_indexed(_record(), trigger="newRecord")
    assert coordinator.on_external_done.await_args.kwargs["record_events"] is True
    ingress.clear_record_events("rec-1")
    await ingress.on_indexed(_record(), trigger="newRecord")
    assert coordinator.on_external_done.await_args.kwargs["record_events"] is False


@pytest.mark.asyncio
async def test_a_same_bytes_redrive_that_asks_for_its_outcome_marks_the_stage_jobs() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.stage_names = MagicMock(return_value=["classify"])
    coordinator.redrive_revision = AsyncMock(return_value=["job"])
    await ingress.redrive_unchanged("vr-1", "abc", record_events=True)
    assert coordinator.redrive_revision.await_args.kwargs["record_events"] is True


@pytest.mark.asyncio
async def test_a_deleted_record_raises_record_deleted() -> None:
    ingress, coordinator, graph = _ingress(None)
    with pytest.raises(RecordDeletedError) as raised:
        await ingress.on_indexed(_record(), trigger="newRecord")
    assert raised.value.record_id == "rec-1"
    assert graph.get_document.await_args.kwargs == {"raise_on_error": True}
    coordinator.on_external_done.assert_not_called()


@pytest.mark.asyncio
async def test_a_trashed_record_raises_record_deleted() -> None:
    ingress, coordinator, _ = _ingress({"contentRev": "abc", "isDeleted": True})
    with pytest.raises(RecordDeletedError):
        await ingress.on_indexed(_record(), trigger="newRecord")
    coordinator.on_external_done.assert_not_called()


@pytest.mark.asyncio
async def test_an_unreadable_graph_is_not_mistaken_for_a_deletion() -> None:
    ingress, _, graph = _ingress(None)
    graph.get_document.side_effect = ConnectionError("graph down")
    with pytest.raises(ConnectionError):
        await ingress.on_indexed(_record(), trigger="newRecord")


@pytest.mark.asyncio
async def test_a_retry_re_runs_stages_for_the_current_revision() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.redrive_revision = AsyncMock(return_value=["vr-1:abc:classify@1"])
    assert await ingress.redrive("vr-1", "abc", ["classify"]) == ["vr-1:abc:classify@1"]
    coordinator.redrive_revision.assert_awaited_once_with(
        "vr-1", "abc", ["classify"], priority=Priority.INTERACTIVE, force=True
    )


@pytest.mark.asyncio
async def test_a_first_use_redrive_is_not_forced() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.redrive_revision = AsyncMock(return_value=[])
    await ingress.redrive("vr-1", "abc", ["classify"], force=False)
    assert coordinator.redrive_revision.await_args.kwargs["force"] is False


@pytest.mark.asyncio
async def test_a_retry_without_a_revision_falls_back_to_a_reindex() -> None:
    ingress, coordinator, _ = _ingress(None)
    assert await ingress.redrive("vr-1", None, ["classify"]) is None
    assert await ingress.redrive(None, "abc", ["classify"]) is None
    coordinator.redrive_revision.assert_not_called()


@pytest.mark.asyncio
async def test_a_deferred_record_whose_hand_off_was_lost_is_recovered() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.has_seen_revision = AsyncMock(return_value=False)
    waiting = {"indexingStatus": "COMPLETED", "extractionStatus": "NOT_STARTED", "virtualRecordId": "vr-1", "contentRev": "abc"}
    assert await ingress.handoff_lost({**waiting, "extractionDeferred": True}) is True
    # NOT_STARTED without the marker is a cut-short enrichment or an older record: final.
    assert await ingress.handoff_lost(waiting) is False


_INDEXED_QUEUED = {
    "indexingStatus": "COMPLETED", "extractionStatus": "QUEUED", "virtualRecordId": "vr-1", "contentRev": "abc",
}


@pytest.mark.asyncio
async def test_an_indexed_record_whose_revision_the_runtime_never_saw_lost_its_hand_off() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.has_seen_revision = AsyncMock(return_value=False)
    assert await ingress.handoff_lost(_INDEXED_QUEUED) is True
    coordinator.has_seen_revision.assert_awaited_once_with("vr-1", "abc")


@pytest.mark.asyncio
async def test_a_revision_the_runtime_recorded_is_the_runtimes_to_finish() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.has_seen_revision = AsyncMock(return_value=True)
    assert await ingress.handoff_lost(_INDEXED_QUEUED) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("fields", [
    {"extractionStatus": "COMPLETED"},
    {"extractionStatus": "FAILED"},
    {"indexingStatus": "QUEUED"},
])
async def test_only_an_indexed_record_still_queued_for_classification_is_checked(fields: dict[str, str]) -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.has_seen_revision = AsyncMock(return_value=False)
    assert await ingress.handoff_lost({**_INDEXED_QUEUED, **fields}) is False
    coordinator.has_seen_revision.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_indexed_queued_record_without_a_revision_lost_its_hand_off() -> None:
    ingress, coordinator, _ = _ingress(None)
    coordinator.has_seen_revision = AsyncMock(return_value=True)
    assert await ingress.handoff_lost({**_INDEXED_QUEUED, "contentRev": None}) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("held", ["", None, 5])
async def test_an_empty_or_unusable_stored_revision_also_drops_the_count(held: object) -> None:
    ingress, _, graph = _ingress({"contentRev": held, "pageCount": 9})
    record = _record()
    await ingress.on_indexed(record, trigger=None)
    rev = content_facts(record.block_containers).blocks_digest[:16]
    graph.update_node.assert_not_awaited()
    assert graph.update_node_fields_if_match.await_args.args[:3] == ("rec-1", "records", {"contentRev": rev, **dict.fromkeys(REVISION_BOUND_FIELDS)})


@pytest.mark.asyncio
async def test_a_sql_table_stage_state_takes_the_sql_readers_light_tier() -> None:
    """A SQL table event names no extension and its mime has no tier of its own; the SQL reader is light (F23i)."""
    ingress, coordinator, _ = _ingress({"contentRev": "abc"})
    record = _record(Connectors.KNOWLEDGE_BASE)
    record.mime_type, record.extension = "application/vnd.sql.table", None
    await ingress.on_indexed(record, trigger="newRecord")
    assert coordinator.on_external_done.await_args.args[1].tier is ParseTier.LIGHT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("states", "lost"),
    [
        ({"embed": "org-1"}, False), ({"embed": "org-1", "classify": "org-1"}, False),
        ({"embed": None}, False), ({"embed": None, "classify": None}, False),
        ({}, True), ({"embed": "org-2"}, True), ({"embed": "org-1", "classify": "org-2"}, True),
    ],
)
async def test_only_a_stage_another_organization_holds_adds_a_lost_hand_off(states: dict[str, str | None], lost: bool) -> None:
    """Where every state names the record's organization, or none, what counts as lost is what it was."""
    world = World(copies=0)
    for stage, org_id in states.items():
        world.seed_state(ProgressStatus.COMPLETED, stage=stage, org_id=org_id)
    ingress = StageIngress(real_coordinator(world)[0], AsyncMock(), MagicMock())
    record = {**_INDEXED_QUEUED, "orgId": "org-1", "virtualRecordId": VRID, "contentRev": REV}
    assert await ingress.handoff_lost(record) is lost
    assert await ingress.held_by_another(VRID, REV, "org-1") is ("org-2" in states.values())
