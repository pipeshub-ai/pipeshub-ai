"""The record stages write the stored record only while the record is on the job's revision,
and each writes only its own section of it, whichever finishes first."""

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.events.processor import convert_record_dict_to_record
from app.models.blocks import BlocksContainer, SemanticMetadata
from app.models.entities import Record
from app.modules.named_entities.domain.models import NamedEntityExtraction
from app.modules.pipeline.connector_gate import ConnectorBeingDeleted
from app.modules.pipeline.leases import RecordLeases, RevisionSuperseded
from app.modules.pipeline.models import Priority, StageJob
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.stage import Deadline
from app.modules.pipeline.stages.classify_io import GraphClassifyIO
from app.modules.pipeline.stages.entities_io import GraphEntitiesIO
from app.modules.pipeline.stages.record_io import StoredRecordMissing
from app.modules.transformers.stored_write import classification_sidecar_token_path
from app.modules.transformers.transformer import TransformContext
from app.services.resource_governor.models import ParseTier


def _job(stage: str = "classify") -> StageJob:
    return StageJob.model_validate({
        "stage": stage, "stage_version": 1, "org_id": "org-1", "virtual_record_id": "vr-1",
        "rev": "rev-a", "record_ids": ("rec-1",), "connector_id": "conn-1", "tier": ParseTier.LIGHT,
        "priority": Priority.BULK, "trigger": "embed", "text_digest": "t", "blocks_digest": "b",
        "text_chars": 10, "has_tables": False, "has_images": False,
    })


class _Blob:
    """An in-memory stored record: ``rewrite_semantic_metadata`` reads it once, replaces its metadata and
    writes it back, as the real one does; it records the layout and sidecar each write was given."""

    def __init__(self, stored: dict[str, Any] | None, *, flags: dict[str, bool] | None = None) -> None:
        self.stored = stored
        self.saves = 0
        self.writes: list[dict[str, Any]] = []
        self.config_service = MagicMock()
        self.config_service.get_config = AsyncMock(
            return_value={"featureFlags": flags or {}, "artifactReadGeneration": "gen-1"}
        )
        self.get_record_from_storage = AsyncMock(side_effect=self._get)
        self.rewrite_semantic_metadata = AsyncMock(side_effect=self._rewrite)

    async def _get(self, virtual_record_id: str, org_id: str) -> dict[str, Any] | None:
        return None if self.stored is None else {**self.stored}

    async def _rewrite(
        self, org_id: str, record_id: str, virtual_record_id: str, transform: Any, *, stored_write: Any, sidecar: Any = None,  # noqa: ANN401
    ) -> dict[str, Any] | None:
        from app.modules.transformers.blob_storage import StoredRecordNotFound

        if self.stored is None:
            raise StoredRecordNotFound("no stored record")
        new = await transform({**self.stored})
        self.writes.append({"record_id": record_id, "layout": stored_write.layout, "sidecar": sidecar})
        if new is None:
            return None
        if sidecar is not None and stored_write.layout == "cow":
            # Filed before the mapping switches to the stored record that has the same classification.
            _ = await sidecar.write(classification_sidecar_token_path(sidecar.stage_version), "gen-1:run-1", new)
        self.stored = {**self.stored, "semantic_metadata": new}
        self.saves += 1
        return self.stored


def _record_document(rev: str) -> dict[str, Any]:
    return {
        "_key": "rec-1", "orgId": "org-1", "contentRev": rev, "recordName": "a.txt", "recordType": "FILE",
        "externalRecordId": "ext-1", "connectorId": "conn-1", "mimeType": "text/plain",
        "connectorName": "KB", "origin": "UPLOAD",
    }


def _graph(rev: str, stored_rev: str | None = None) -> MagicMock:
    """The record ``rec-1`` on *rev*; its mapping says the stored record holds *stored_rev* (default *rev*), written by ``gen-1:run-1``."""
    graph = MagicMock()
    record = _record_document(rev)
    mapping = {"storedRev": stored_rev or rev, "storedRun": "gen-1:run-1"}

    async def get_document(key: str, collection: str, *args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return mapping if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value else record

    graph.get_document = AsyncMock(side_effect=get_document)
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=["rec-1"])
    return graph


def _sink() -> MagicMock:
    sink = MagicMock()
    sink.prepare_enrichment = AsyncMock()
    sink.write_enrichment = AsyncMock()
    sink.write_summary_point = AsyncMock()
    sink.persist_named_entities = AsyncMock(return_value="written")
    sink.entity_resolution_mode = MagicMock(return_value="apply")
    return sink


def _record(document: dict[str, Any]) -> Record:
    return convert_record_dict_to_record(document)


def _classify_io(blob: _Blob, rev: str = "rev-a", sink: MagicMock | None = None) -> GraphClassifyIO:
    return GraphClassifyIO(
        _job(), Deadline(30), policy=DEFAULT_POLICY, graph=_graph(rev), blob_storage=blob,  # type: ignore[arg-type]
        sink=sink or _sink(), classifier=AsyncMock(), config_service=MagicMock(),
        record_from_document=_record, record_leases=RecordLeases(),
    )


def _entities_io(blob: _Blob, rev: str = "rev-a") -> GraphEntitiesIO:
    return GraphEntitiesIO(
        _job("entities"), Deadline(30), policy=DEFAULT_POLICY, graph=_graph(rev), blob_storage=blob,  # type: ignore[arg-type]
        sink=_sink(), config_service=MagicMock(), record_from_document=_record, record_leases=RecordLeases(),
    )


# The content the entities were extracted from, as the stage hands it to save().
_BLOCKS = BlocksContainer(blocks=[], block_groups=[])


def _extraction() -> NamedEntityExtraction:
    return NamedEntityExtraction(status="COMPLETED", strategy="deterministic")


@pytest.mark.asyncio
async def test_a_record_that_moved_to_a_newer_revision_is_not_written() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = _classify_io(blob, rev="rev-b")
    with pytest.raises(RevisionSuperseded):
        await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))
    with pytest.raises(RevisionSuperseded):
        await io.restore_stored_metadata(_job(), SemanticMetadata(summary="s"))
    with pytest.raises(RevisionSuperseded):
        await _entities_io(blob, rev="rev-b").save(_job("entities"), ["rec-1"], _extraction(), _BLOCKS)
    assert blob.saves == 0


@pytest.mark.asyncio
async def test_a_kept_classification_is_restored_only_while_its_state_is_unchanged() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = _classify_io(blob)

    async def superseded() -> bool:
        return False

    async def unchanged() -> bool:
        return True

    with pytest.raises(RevisionSuperseded):
        await io.restore_stored_metadata(_job(), SemanticMetadata(summary="old"), still_current=superseded)
    assert blob.saves == 0
    await io.restore_stored_metadata(_job(), SemanticMetadata(summary="old"), still_current=unchanged)
    assert blob.saves == 1


@pytest.mark.asyncio
async def test_a_restored_classification_puts_its_summary_point_back() -> None:
    """A re-index of unchanged content deletes the record's vectors and rewrites the stored record
    without its classification. Restoring the kept classification must also restore the summary
    point, or the record silently drops out of summary-level search."""
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    sink = _sink()
    io = _classify_io(blob, sink=sink)

    async def superseded() -> bool:
        return False

    with pytest.raises(RevisionSuperseded):
        await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"), still_current=superseded)
    sink.write_summary_point.assert_not_awaited()

    await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"))

    [call] = sink.write_summary_point.await_args_list
    ctx: TransformContext = call.args[0]
    assert ctx.record.id == "rec-1" and ctx.record.virtual_record_id == "vr-1"
    assert ctx.record.semantic_metadata.summary == "kept"
    sink.write_enrichment.assert_not_awaited()  # the taxonomy survives a re-index


@pytest.mark.asyncio
async def test_the_summary_point_is_written_before_the_classification_goes_back() -> None:
    """Once the stored record holds the classification the job counts as done, so a summary
    point that failed after that write would stay missing. Written first, a failure leaves the
    classification out and the next delivery restores both."""
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    sink = _sink()
    saves_when_written: list[int] = []

    async def fail_once(ctx: TransformContext) -> None:
        saves_when_written.append(blob.saves)
        if len(saves_when_written) == 1:
            raise RuntimeError("embedding model not loaded")

    sink.write_summary_point = AsyncMock(side_effect=fail_once)
    io = _classify_io(blob, sink=sink)

    with pytest.raises(RuntimeError):
        await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"))
    assert blob.saves == 0
    assert not await _classify_io(blob).stored_metadata_present(_job())

    await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"))
    assert saves_when_written == [0, 0]
    assert blob.saves == 1


@pytest.mark.asyncio
async def test_no_stored_record_is_reported_as_missing() -> None:
    with pytest.raises(StoredRecordMissing):
        await _classify_io(_Blob(None)).restore_stored_metadata(_job(), SemanticMetadata(summary="s"))


@pytest.mark.asyncio
async def test_the_stored_record_is_read_once_per_job_before_writing() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = _classify_io(blob)
    assert not await io.stored_metadata_present(_job())
    assert await io.load_blocks(_job()) is not None
    blob.get_record_from_storage.assert_awaited_once()


@pytest.mark.asyncio
async def test_entities_never_writes_the_stored_record() -> None:
    """Classification is the stored record's only stage writer, so the two stages cannot drop
    each other's work there whichever finishes first."""
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}, "semantic_metadata": None})
    entities = _entities_io(blob)
    assert await entities.current_record_ids(_job("entities")) == ["rec-1"]

    assert await entities.save(_job("entities"), ["rec-1"], _extraction(), _BLOCKS) == "written"

    assert blob.saves == 0
    assert blob.stored["semantic_metadata"] is None  # type: ignore[index]


@pytest.mark.asyncio
async def test_classification_keeps_a_legacy_named_entity_section() -> None:
    """A record indexed before the entities stage keeps its extraction in the stored record;
    classifying it again must not drop it."""
    legacy = {"status": "COMPLETED", "entities": []}
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}, "semantic_metadata": {"named_entities": legacy}})
    classify = _classify_io(blob)
    assert await classify.current_record_ids(_job()) == ["rec-1"]

    await classify.save(_job(), ["rec-1"], SemanticMetadata(summary="s", topics=["VPN"], categories=["Security"]))

    stored = blob.stored["semantic_metadata"]  # type: ignore[index]
    assert stored["summary"] == "s" and stored["named_entities"] == legacy


@pytest.mark.asyncio
async def test_classify_writes_the_enrichment_after_the_stored_record() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    sink = _sink()
    io = _classify_io(blob, sink=sink)
    await io.current_record_ids(_job())
    await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))
    sink.prepare_enrichment.assert_awaited_once()
    sink.write_enrichment.assert_awaited_once()
    assert blob.saves == 1


class _Leases:
    """A lease manager that records who holds what."""

    def __init__(self) -> None:
        self.held: set[str] = set()

    async def try_acquire(self, pool: str, holder: str, limit: int, lease_seconds: float) -> bool:
        self.held.add(pool)
        return True

    async def renew(self, pool: str, holder: str, lease_seconds: float) -> bool:
        return True

    async def release(self, pool: str, holder: str) -> None:
        self.held.discard(pool)


def _two_records(second_rev: str) -> MagicMock:
    """rec-1 on the job's revision; rec-2 (a bound copy) on ``second_rev``."""
    graph = _graph("rev-a")
    base = _record_document("rev-a")

    async def document(record_id: str, collection: str, **_: object) -> dict[str, Any]:
        if collection == CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value:
            return {"storedRev": "rev-a", "storedRun": "gen-1:run-1"}
        rev = "rev-a" if record_id == "rec-1" else second_rev
        return {**base, "_key": record_id, "contentRev": rev}

    graph.get_document = AsyncMock(side_effect=document)
    return graph


def _bound_leases() -> tuple[RecordLeases, _Leases]:
    leases, manager = RecordLeases(), _Leases()
    leases.bind(manager)  # type: ignore[arg-type]
    return leases, manager


@pytest.mark.asyncio
@pytest.mark.parametrize("second_rev", ["rev-a", "rev-b"])
async def test_classification_outputs_are_written_under_each_records_lease(second_rev: str) -> None:  # review: revision fence
    leases, manager = _bound_leases()
    seen: list[tuple[str, bool]] = []
    sink = _sink()

    async def write_enrichment(ctx: TransformContext, index_summary: bool = True) -> None:
        seen.append((ctx.record.id, f"record:{ctx.record.id}" in manager.held))

    sink.write_enrichment = AsyncMock(side_effect=write_enrichment)
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = GraphClassifyIO(
        _job(), Deadline(30), policy=DEFAULT_POLICY, graph=_two_records(second_rev), blob_storage=blob,  # type: ignore[arg-type]
        sink=sink, classifier=AsyncMock(), config_service=MagicMock(),
        record_from_document=_record, record_leases=leases,
    )
    await io.save(_job(), ["rec-1", "rec-2"], SemanticMetadata(summary="s"))
    # Each write ran holding that record's lease; a copy on a newer revision got nothing.
    expected = [("rec-1", True), ("rec-2", True)] if second_rev == "rev-a" else [("rec-1", True)]
    assert seen == expected
    assert manager.held == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("second_rev", ["rev-a", "rev-b"])
async def test_named_entities_are_persisted_under_each_records_lease(second_rev: str) -> None:
    leases, manager = _bound_leases()
    seen: list[tuple[str, bool]] = []
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = GraphEntitiesIO(
        _job("entities"), Deadline(30), policy=DEFAULT_POLICY, graph=_two_records(second_rev), blob_storage=blob,  # type: ignore[arg-type]
        sink=_sink(), config_service=MagicMock(), record_from_document=_record, record_leases=leases,
    )

    async def persist(ctx: TransformContext, extraction: NamedEntityExtraction, snapshot_out: dict | None = None) -> str:
        seen.append((ctx.record.id, f"record:{ctx.record.id}" in manager.held))
        return "kept"

    io._sink.persist_named_entities = AsyncMock(side_effect=persist)  # type: ignore[attr-defined]
    assert await io.save(_job("entities"), ["rec-1", "rec-2"], _extraction(), _BLOCKS) == "kept"
    expected = [("rec-1", True), ("rec-2", True)] if second_rev == "rev-a" else [("rec-1", True)]
    assert seen == expected


@pytest.mark.asyncio
async def test_classification_and_entities_are_written_under_the_jobs_virtual_record() -> None:
    # The summary point is keyed by the record's virtual record id; written without one it
    # lands under "None", outside the record, where search filters and deletes never reach it.
    seen: list[str | None] = []
    sink = _sink()

    async def write_enrichment(ctx: TransformContext, index_summary: bool = True) -> None:
        seen.append(ctx.record.virtual_record_id)

    async def persist(ctx: TransformContext, extraction: NamedEntityExtraction, snapshot_out: dict | None = None) -> str:
        seen.append(ctx.record.virtual_record_id)
        return "kept"

    sink.write_enrichment = AsyncMock(side_effect=write_enrichment)
    sink.persist_named_entities = AsyncMock(side_effect=persist)
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    await _classify_io(blob, sink=sink).save(_job(), ["rec-1"], SemanticMetadata(summary="s"))
    entities = GraphEntitiesIO(
        _job("entities"), Deadline(30), policy=DEFAULT_POLICY, graph=_graph("rev-a"), blob_storage=blob,  # type: ignore[arg-type]
        sink=sink, config_service=MagicMock(), record_from_document=_record, record_leases=RecordLeases(),
    )
    await entities.save(_job("entities"), ["rec-1"], _extraction(), _BLOCKS)
    assert seen == ["vr-1", "vr-1"]


class _Sidecars:
    """Records each sidecar write with whether the record's lease was held and how many stored
    record writes had landed by then."""

    def __init__(self, manager: _Leases, blob: _Blob) -> None:
        self.calls: list[dict[str, Any]] = []
        self._manager, self._blob = manager, blob

    async def write(
        self, org_id: str, virtual_record_id: str, rev: str | None, name: str, version: int, payload: dict[str, Any],
        *, stored_run: str | None,
    ) -> bool:
        self.calls.append({
            "at": (org_id, virtual_record_id, rev, name, version), "payload": payload, "stored_run": stored_run,
            "held": "record:rec-1" in self._manager.held, "saves": self._blob.saves,
        })
        return True

    async def write_at(
        self, org_id: str, virtual_record_id: str, rev: str | None, path: str, payload: dict[str, Any],
        *, stored_run: str | None,
    ) -> bool:
        self.calls.append({
            "at": (org_id, virtual_record_id, rev, path), "payload": payload, "stored_run": stored_run,
            "held": "record:rec-1" in self._manager.held, "saves": self._blob.saves,
        })
        return True


def _with_sidecars(
    blob: _Blob, *, rev: str = "rev-a", entities: bool = False, sink: MagicMock | None = None,
    stored_rev: str | None = None,
) -> tuple[GraphClassifyIO | GraphEntitiesIO, _Sidecars]:
    leases, manager = _bound_leases()
    sidecars = _Sidecars(manager, blob)
    common: dict[str, Any] = {
        "policy": DEFAULT_POLICY, "graph": _graph(rev, stored_rev), "blob_storage": blob, "sink": sink or _sink(),
        "config_service": MagicMock(), "record_from_document": _record, "record_leases": leases,
        "sidecars": sidecars,
    }
    if entities:
        return GraphEntitiesIO(_job("entities"), Deadline(30), **common), sidecars
    return GraphClassifyIO(_job(), Deadline(30), classifier=AsyncMock(), **common), sidecars


@pytest.mark.asyncio
async def test_classify_files_its_sidecar_under_the_lease_before_the_switch_that_names_it() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}}, flags={"ENABLE_ARTIFACT_READ_SHADOW": True})
    io, sidecars = _with_sidecars(blob)
    metadata = SemanticMetadata(summary="s", topics=["VPN"], named_entities={"entities": []})

    await io.save(_job(), ["rec-1"], metadata)  # type: ignore[arg-type]

    [call] = sidecars.calls
    org, vrid, rev, path = call["at"]
    assert (org, vrid, rev) == ("org-1", "vr-1", "rev-a")
    assert path.startswith("enrich/classification.") and path.endswith("@1.json")
    # The sidecar exists before the stored record that has the same classification is switched in.
    assert call["held"] is True and call["saves"] == 0 and blob.saves == 1
    classification = metadata.model_dump(mode="json", exclude={"named_entities"})
    assert call["payload"] == {"storedRun": "gen-1:run-1", "storedMeta": path, "classification": classification}
    # Filed in the set of the stored write the envelope names.
    assert call["stored_run"] == "gen-1:run-1"


@pytest.mark.asyncio
async def test_classify_in_place_files_no_sidecar() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io, sidecars = _with_sidecars(blob)

    await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))  # type: ignore[arg-type]

    assert sidecars.calls == [] and blob.saves == 1
    assert [w["layout"] for w in blob.writes] == ["in_place"]


@pytest.mark.asyncio
async def test_classify_files_no_sidecar_when_the_stored_record_was_not_written() -> None:
    superseded_blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io, superseded = _with_sidecars(superseded_blob, rev="rev-b")
    with pytest.raises(RevisionSuperseded):
        await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))  # type: ignore[arg-type]

    io, missing = _with_sidecars(_Blob(None))
    with pytest.raises(StoredRecordMissing):
        await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))  # type: ignore[arg-type]

    failing_blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    failing_blob.rewrite_semantic_metadata = AsyncMock(side_effect=RuntimeError("storage down"))
    io, failed = _with_sidecars(failing_blob)
    with pytest.raises(RuntimeError):
        await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))  # type: ignore[arg-type]

    assert superseded.calls == missing.calls == failed.calls == []


@pytest.mark.asyncio
async def test_a_restored_classification_files_its_sidecar_for_the_jobs_revision() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}}, flags={"ENABLE_ARTIFACT_READ_SHADOW": True})
    io, sidecars = _with_sidecars(blob)

    async def superseded() -> bool:
        return False

    with pytest.raises(RevisionSuperseded):
        await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"), still_current=superseded)  # type: ignore[union-attr]
    assert sidecars.calls == []

    await io.restore_stored_metadata(_job(), SemanticMetadata(summary="kept"))  # type: ignore[union-attr]
    [call] = sidecars.calls
    assert call["at"][:3] == ("org-1", "vr-1", "rev-a") and call["at"][3].startswith("enrich/classification.")
    assert call["held"] is True and call["saves"] == 0 and call["payload"]["classification"]["summary"] == "kept"


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "filed"), [("written", True), ("kept", False), ("disabled", False), ("failed", False)])
async def test_entities_files_its_sidecar_only_for_a_written_extraction(outcome: str, filed: bool) -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    sink = _sink()
    sink.persist_named_entities = AsyncMock(return_value=outcome)
    io, sidecars = _with_sidecars(blob, entities=True, sink=sink)
    extraction = _extraction()

    assert await io.save(_job("entities"), ["rec-1"], extraction, _BLOCKS) == outcome  # type: ignore[arg-type]

    if not filed:
        assert sidecars.calls == []
        return
    [call] = sidecars.calls
    assert call["at"] == ("org-1", "vr-1", "rev-a", "entities", 1)
    assert call["held"] is True and call["payload"] == extraction.model_dump(mode="json")
    assert call["stored_run"] == "gen-1:run-1"
    assert blob.saves == 0


@pytest.mark.asyncio
async def test_entities_names_no_stored_write_when_the_stored_record_holds_another_revision() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io, sidecars = _with_sidecars(blob, entities=True, stored_rev="rev-b")

    assert await io.save(_job("entities"), ["rec-1"], _extraction(), _BLOCKS) == "written"  # type: ignore[arg-type]

    [call] = sidecars.calls
    assert call["stored_run"] is None


def _deleting_classify_io(blob: _Blob, deleting: set[str]) -> GraphClassifyIO:
    async def connector_deleting(connector_id: str) -> bool:
        return connector_id in deleting

    return GraphClassifyIO(
        _job(), Deadline(30), policy=DEFAULT_POLICY, graph=_graph("rev-a"), blob_storage=blob,  # type: ignore[arg-type]
        sink=_sink(), classifier=AsyncMock(), config_service=MagicMock(),
        record_from_document=_record, record_leases=RecordLeases(), connector_deleting=connector_deleting,
    )


@pytest.mark.asyncio
async def test_a_connector_being_deleted_is_raised_not_reported_as_no_record() -> None:
    """No record would end the run STALE, which is terminal; a delete that is put back must leave it runnable."""
    io = _deleting_classify_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}), {"conn-1"})
    with pytest.raises(ConnectorBeingDeleted):
        await io.current_record_ids(_job())


@pytest.mark.asyncio
async def test_a_delete_that_starts_mid_run_stops_the_next_write() -> None:
    """The lease checks the record is still current before every write; a connector being deleted is not."""
    deleting: set[str] = set()
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = _deleting_classify_io(blob, deleting)
    assert await io.current_record_ids(_job()) == ["rec-1"]
    deleting.add("conn-1")
    with pytest.raises(ConnectorBeingDeleted):
        await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))
    assert blob.saves == 0


async def _trash(io: GraphClassifyIO | GraphEntitiesIO) -> None:
    document = await io._graph.get_document("rec-1", CollectionNames.RECORDS.value)
    document["isDeleted"] = True


@pytest.mark.parametrize("io_for", [_classify_io, _entities_io])
@pytest.mark.asyncio
async def test_a_record_in_the_trash_is_not_a_stages_to_work_on(io_for: Callable[[_Blob], GraphClassifyIO | GraphEntitiesIO]) -> None:
    """No current record ends the run before the model is asked. A restore indexes the record again, which claims the stage again."""
    io = io_for(_Blob({"block_containers": {"blocks": [], "block_groups": []}}))
    assert await io.current_record_ids(_job()) == ["rec-1"]
    await _trash(io)
    assert await io.current_record_ids(_job()) == []


@pytest.mark.asyncio
async def test_a_record_trashed_mid_run_is_not_written() -> None:
    blob, sink = _Blob({"block_containers": {"blocks": [], "block_groups": []}}), _sink()
    io = _classify_io(blob, sink=sink)
    record_ids = await io.current_record_ids(_job())
    await _trash(io)
    with pytest.raises(RevisionSuperseded):
        await io.save(_job(), record_ids, SemanticMetadata(summary="s"))
    assert blob.saves == 0
    sink.write_enrichment.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_live_connector_is_written_as_before() -> None:
    blob = _Blob({"block_containers": {"blocks": [], "block_groups": []}})
    io = _deleting_classify_io(blob, {"conn-other"})
    assert await io.current_record_ids(_job()) == ["rec-1"]
    await io.save(_job(), ["rec-1"], SemanticMetadata(summary="s"))
    assert blob.saves == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["snapshot", "twin"])
async def test_a_copy_whose_entity_points_were_not_all_written_stays_owed(path: str) -> None:
    """``sync_entities_for_duplicate`` answers False after some points failed; the copy's write must raise, as the reconcile keeps its pending flag,
    so the follower leaves the owed marker instead of settling the copy without its points."""
    io = _entities_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}))
    io._document = AsyncMock(return_value={**_record_document("rev-a"), "orgId": "org-1"})  # type: ignore[method-assign]
    io._graph.copy_named_entity_mentions = AsyncMock()  # type: ignore[attr-defined]
    io._sink.sync_entities_for_duplicate = AsyncMock(return_value=False)  # type: ignore[attr-defined]
    with patch("app.modules.named_entities.graph_writer.NamedEntityGraphWriter") as writer:
        writer.return_value.write_snapshot = AsyncMock()
        with pytest.raises(RuntimeError, match="entity points"):
            if path == "snapshot":
                _ = await io.write_for_copy(_job("entities"), "rec-1", {})
            else:
                _ = await io.copy_from_twin(_job("entities"), "twin-1", "rec-1")


@pytest.mark.asyncio
async def test_a_copy_is_written_from_the_raw_names_when_the_save_resolved_nothing() -> None:
    """No snapshot (resolution off or shadow): the copy is written as that save wrote its own records, with no resolution, not refused."""
    sink = _sink()
    io = _classify_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}), sink=sink)
    io._document = AsyncMock(return_value=_record_document("rev-a"))  # type: ignore[method-assign]
    output = SemanticMetadata(summary="s").model_dump_json()
    assert await io.write_for_copy(_job(), "rec-1", output, None) is True
    written = sink.write_enrichment.await_args.args[0]
    assert written.entity_resolution is None and written.record.semantic_metadata.summary == "s"


@pytest.mark.asyncio
async def test_the_twins_edges_are_copied_only_while_both_records_stay_on_the_jobs_revision() -> None:
    """``copy_from_twin`` hands the provider a fence on the job's revision for the copy and for the twin: a record that moved on since the
    settle read it copies nothing there, and the settle raises so the copy stays owed."""
    from app.services.graph_db.copy_fence import CopyFence

    io = _classify_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}))
    io._document = AsyncMock(return_value={**_record_document("rev-a"), "orgId": "org-1"})  # type: ignore[method-assign]
    copy = AsyncMock(return_value=True)
    io._graph.copy_document_relationships = copy  # type: ignore[attr-defined]
    assert await io.copy_from_twin(_job(), "twin-1", "rec-1") is True
    assert copy.await_args.kwargs["fence"] == CopyFence(target_rev="rev-a", source_rev="rev-a")

    copy.return_value = False  # the provider refused the fence
    with pytest.raises(RuntimeError, match="could not be copied"):
        _ = await io.copy_from_twin(_job(), "twin-1", "rec-1")


@pytest.mark.asyncio
async def test_the_twins_mentions_are_copied_under_the_same_fence() -> None:
    from app.services.graph_db.copy_fence import CopyFence

    io = _entities_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}))
    io._document = AsyncMock(return_value={**_record_document("rev-a"), "orgId": "org-1"})  # type: ignore[method-assign]
    io._graph.copy_named_entity_mentions = AsyncMock()  # type: ignore[attr-defined]
    io._sink.sync_entities_for_duplicate = AsyncMock(return_value=True)  # type: ignore[attr-defined]
    assert await io.copy_from_twin(_job("entities"), "twin-1", "rec-1") is True
    assert io._graph.copy_named_entity_mentions.await_args.kwargs["fence"] == CopyFence(target_rev="rev-a", source_rev="rev-a")  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_snapshot_node_that_is_gone_is_written_again_and_one_that_is_there_is_left() -> None:
    """The kept resolution names canonical nodes by key; a removed one is marked new so the write recreates it under the same key."""
    from app.modules.entity_resolution.models import KINDS_BY_COLLECTION

    sink = _sink()
    io = _classify_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}), sink=sink)
    io._document = AsyncMock(return_value={**_record_document("rev-a"), "orgId": "org-1"})  # type: ignore[method-assign]
    topics = CollectionNames.TOPICS.value
    categories = CollectionNames.CATEGORIES.value
    assert topics in KINDS_BY_COLLECTION and categories in KINDS_BY_COLLECTION

    record_reads = io._graph.get_document  # type: ignore[attr-defined]

    async def get_document(key: str, collection: str, *args: Any, **kwargs: Any) -> dict[str, Any] | None:  # noqa: ANN401
        if collection not in (topics, categories):
            return await record_reads(key, collection, *args, **kwargs)
        return None if key == "cat-gone" else {"id": key}

    io._graph.get_document = AsyncMock(side_effect=get_document)  # type: ignore[attr-defined]
    entries = [
        {"slot": KINDS_BY_COLLECTION[c].slot, "collection": c, "key": k, "name": k, "normalized": k, "extractedNames": [k]}
        for c, k in ((categories, "cat-gone"), (topics, "topic-there"))
    ]
    output = SemanticMetadata(summary="s").model_dump_json()
    assert await io.write_for_copy(_job(), "rec-1", output, {"mode": "apply", "entries": entries}) is True
    written = sink.write_enrichment.await_args.args[0].entity_resolution
    assert {entity.key: entity.is_new for entity in written.entries.values()} == {"cat-gone": True, "topic-there": False}


@pytest.mark.asyncio
async def test_a_failed_read_of_a_snapshot_node_raises_and_nothing_is_written() -> None:
    sink = _sink()
    io = _classify_io(_Blob({"block_containers": {"blocks": [], "block_groups": []}}), sink=sink)
    io._document = AsyncMock(return_value={**_record_document("rev-a"), "orgId": "org-1"})  # type: ignore[method-assign]
    record_reads = io._graph.get_document  # type: ignore[attr-defined]

    async def get_document(key: str, collection: str, *args: Any, **kwargs: Any) -> dict[str, Any] | None:  # noqa: ANN401
        if collection == CollectionNames.CATEGORIES.value:
            if kwargs.get("raise_on_error"):
                raise ConnectionError("store down")
            return None  # what a read that swallows its failure answers: the node looks absent
        return await record_reads(key, collection, *args, **kwargs)

    io._graph.get_document = AsyncMock(side_effect=get_document)  # type: ignore[attr-defined]
    from app.modules.entity_resolution.models import KINDS_BY_COLLECTION

    category = CollectionNames.CATEGORIES.value
    entry = {"slot": KINDS_BY_COLLECTION[category].slot, "collection": category, "key": "c", "name": "c", "normalized": "c", "extractedNames": ["c"]}
    with pytest.raises(ConnectionError):
        _ = await io.write_for_copy(_job(), "rec-1", SemanticMetadata(summary="s").model_dump_json(), {"entries": [entry]})
    sink.write_enrichment.assert_not_awaited()
