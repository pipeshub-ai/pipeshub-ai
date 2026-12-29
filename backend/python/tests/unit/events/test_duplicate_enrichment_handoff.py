"""A duplicate is searchable when its twin is indexed, and owes the twin's enrichment.

The twin turns ``indexingStatus`` COMPLETED before its enrichment (classification and
entity extraction) runs. A duplicate arriving in that window is attached at once, in the
same write as its owed-enrichment markers, and never copies the twin's pending
``extractionStatus`` (nothing would finalise it). The follower settle, tested in
``tests/unit/modules/pipeline/test_followers.py``, writes the outcome later.

Driven through the real ``EventProcessor._check_duplicate_by_md5`` over an
in-memory records store. The twin's completion is the provider's promotion of
QUEUED duplicates, using the same field mapping the providers use.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.events.events import EventProcessor
from app.exceptions.indexing_exceptions import IndexingError
from app.modules.transformers.sink_orchestrator import SinkOrchestrator
from app.services.graph_db.conditions import Cond, holds
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_DUE_AT_FIELD,
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    ENTITIES_OWED_DUE_AT_FIELD,
    ENTITIES_OWED_FIELD,
    OWED_SINCE_FIELD,
    copy_enrichment_fields,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms

COMPLETED = ProgressStatus.COMPLETED.value
IN_PROGRESS = ProgressStatus.IN_PROGRESS.value
QUEUED = ProgressStatus.QUEUED.value
FAILED = ProgressStatus.FAILED.value
NOT_STARTED = ProgressStatus.NOT_STARTED.value

CONTENT = b"the same quarterly report, uploaded twice"
ORG = "org-1"

#: (organisation, id) of the finished copies these tests take as given: each is of the content its record names.
TWIN_VRID = "vr-twin"  # the id of the finished record of add_twin
FINISHED_COPIES = {(ORG, TWIN_VRID)}


class RecordsStore:
    """The records collection, with the queries dedup and promotion run against it."""

    async def accepts_owed_copy_fields(self) -> bool:
        return self.owed_fields_accepted

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        self.copied_relationships: list[tuple[str, str]] = []
        self.before_write: dict[tuple[str, str], Any] = {}
        self.owed_fields_accepted = True        # whether the live record schema declares the owed markers
        self.failing_reads: set[str] = set()
        self.writes: list[tuple[str, dict[str, Any]]] = []

    def add(self, key: str, **fields: Any) -> None:  # noqa: ANN401
        self.records[key] = {"_key": key, "orgId": ORG, "recordType": "FILE", **fields}

    async def write_attempt_start(self, key: str, fields: dict[str, Any], now: int | None = None, transaction: str | None = None) -> bool:
        return await self.update_node(key, CollectionNames.RECORDS.value, fields)

    async def update_node(self, key: str, collection: str, fields: dict[str, Any]) -> bool:
        assert collection == CollectionNames.RECORDS.value
        hook = self.before_write.pop((key, fields.get("indexingStatus")), None)
        if hook is not None:
            hook()
        self.writes.append((key, dict(fields)))
        self._merge(key, fields)
        return True

    def _merge(self, key: str, fields: dict[str, Any]) -> None:
        # A None removes the field, as the stores do.
        for name, value in fields.items():
            if value is None:
                self.records[key].pop(name, None)
            else:
                self.records[key][name] = value

    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any], **_: object
    ) -> bool:
        record = self.records.get(key)
        if record is None or any(record.get(name) != value for name, value in expected.items()):
            return False
        self._merge(key, updates)
        return True

    async def get_document(
        self, key: str, collection: str, *, raise_on_error: bool = False, **_: object
    ) -> dict[str, Any] | None:
        if key in self.failing_reads:
            # Both providers log a failed read and answer None unless asked to raise.
            if raise_on_error:
                raise ConnectionError("graph unavailable")
            return None
        record = self.records.get(key)
        return dict(record) if record is not None else None

    async def find_duplicate_records(
        self, record_key: str, md5_checksum: str, org_id: str, **_: object
    ) -> list[dict[str, Any]]:
        return [
            dict(r) for k, r in self.records.items()
            if k != record_key and r.get("md5Checksum") == md5_checksum and r.get("orgId") == org_id
        ]

    async def batch_update_nodes(self, rows: list[dict[str, Any]], collection: str) -> bool:
        assert collection == CollectionNames.RECORDS.value
        existing = [row for row in rows if row["id"] in self.records]
        for row in existing:
            self.records[row["id"]].update({k: v for k, v in row.items() if k != "id"})
        return len(existing) == len(rows)

    async def update_node_fields_if(
        self, key: str, collection: str, updates: dict[str, Any], conditions: list[Cond], *_: object, **__: object
    ) -> bool:
        assert collection == CollectionNames.RECORDS.value
        record = self.records.get(key)
        if record is None or not all(holds(c, record) for c in conditions):
            return False
        record.update(updates)
        return True

    async def copy_document_relationships(self, source: str, target: str) -> bool:
        self.copied_relationships.append((source, target))
        return True

    async def copy_named_entity_mentions(self, source: str, target: str) -> int:
        return 0

    def promote_queued_duplicates(self, record_id: str, new_status: str, reason: str | None = None) -> int:
        """The providers' promotion: one write per copy with status, vrid and the owed markers."""
        primary = self.records[record_id]
        queued = [
            r for k, r in self.records.items()
            if k != record_id and r.get("indexingStatus") == QUEUED
            and r.get("md5Checksum") == primary.get("md5Checksum") and r.get("orgId") == primary["orgId"]
        ]
        for record in queued:
            fields = {
                "indexingStatus": new_status,
                "virtualRecordId": primary.get("virtualRecordId"),
                **copy_enrichment_fields(new_status, primary, get_epoch_timestamp_in_ms(), entities_owed=True),
                **({"reason": reason} if reason else {}),
            }
            self.writes.append((record["_key"], fields))
            record.update(fields)
        return len(queued)


@pytest.fixture(autouse=True)
def named_entities_on(monkeypatch: pytest.MonkeyPatch) -> None:
    async def enabled(_config_service: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", enabled)


@pytest.fixture
def store() -> RecordsStore:
    return RecordsStore()


@pytest.fixture
def processor(store: RecordsStore) -> EventProcessor:
    pipeline_host = MagicMock()
    pipeline_host.indexing_pipeline = AsyncMock()
    pipeline_host.indexing_pipeline.vector_db_service.count_points = AsyncMock(return_value=1)
    pipeline_host.sink_orchestrator.blob_storage.get_actual_content_path = AsyncMock(return_value="stored/path")
    return EventProcessor(MagicMock(), pipeline_host, store, MagicMock())


def md5_of(processor: EventProcessor) -> str:
    return processor._hash_for_dedup(CONTENT, "FILE", None)


def add_twin(store: RecordsStore, processor: EventProcessor, extraction: str, **fields: Any) -> None:  # noqa: ANN401
    store.add("twin", **{
        "md5Checksum": md5_of(processor),
        "indexingStatus": COMPLETED,
        "virtualRecordId": TWIN_VRID,
        "extractionStatus": extraction,
        "processingStartedAt": get_epoch_timestamp_in_ms(),
        **fields,
    })


async def dedup(store: RecordsStore, processor: EventProcessor, key: str = "dup") -> Any:  # noqa: ANN401
    if key not in store.records:
        store.add(key, indexingStatus=QUEUED, extractionStatus=NOT_STARTED)
    return await processor._check_duplicate_by_md5(CONTENT, dict(store.records[key]))


PENDING = [QUEUED, IN_PROGRESS, ProgressStatus.PAUSED.value]


class TestTwinStillEnriching:
    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    @pytest.mark.parametrize("pending", PENDING)
    async def test_the_duplicate_is_searchable_at_once_and_owes_its_enrichment(self, store, processor, pending) -> None:
        add_twin(store, processor, pending)

        decision = await dedup(store, processor)

        copy = store.records["dup"]
        assert decision.skip_indexing is True
        assert copy["indexingStatus"] == COMPLETED and copy["virtualRecordId"] == "vr-twin"
        assert copy["extractionStatus"] == NOT_STARTED
        assert copy[CLASSIFY_OWED_FIELD] is True and copy[ENTITIES_OWED_FIELD] is True
        assert copy[CLASSIFY_OWED_DUE_AT_FIELD] > get_epoch_timestamp_in_ms()
        assert copy[ENTITIES_OWED_DUE_AT_FIELD] > get_epoch_timestamp_in_ms()
        assert "lastExtractionTimestamp" not in copy, "the settle stamps the outcome, not the attach"

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_an_unreadable_named_entity_flag_writes_the_copy_owing_its_mentions(self, store, processor, monkeypatch) -> None:
        async def unreadable(_config_service: object, *, raise_on_error: bool = False) -> bool:
            if raise_on_error:
                raise ConnectionError("the settings store went away")
            return False  # what a failed read answers when the caller does not ask for the error

        monkeypatch.setattr("app.services.featureflag.platform_settings.is_named_entity_extraction_enabled", unreadable)
        add_twin(store, processor, QUEUED)

        await dedup(store, processor)

        copy = store.records["dup"]
        assert copy["indexingStatus"] == COMPLETED and copy[ENTITIES_OWED_FIELD] is True

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_status_and_markers_are_one_write(self, store, processor) -> None:
        add_twin(store, processor, QUEUED)

        await dedup(store, processor)

        completing = [fields for key, fields in store.writes if key == "dup" and fields.get("indexingStatus") == COMPLETED]
        assert len(completing) == 1
        assert {CLASSIFY_OWED_FIELD, ENTITIES_OWED_FIELD, "extractionStatus"} <= completing[0].keys()
        assert not any(
            fields.get(CLASSIFY_OWED_FIELD) is not None for key, fields in store.writes
            if key == "dup" and fields.get("indexingStatus") != COMPLETED
        ), "no marker is written apart from the status"

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_store_whose_schema_lacks_the_markers_gets_the_copy_as_before_they_existed(self, store, processor) -> None:
        """A mixed fleet mid-upgrade: the live record schema does not declare the owed markers yet, so the copy is written COMPLETED and owes nothing."""
        store.owed_fields_accepted = False
        add_twin(store, processor, QUEUED)

        await dedup(store, processor)

        copy = store.records["dup"]
        assert copy["indexingStatus"] == COMPLETED and copy["extractionStatus"] == COMPLETED
        assert not ({CLASSIFY_OWED_FIELD, ENTITIES_OWED_FIELD, CLASSIFY_OWED_DUE_AT_FIELD, ENTITIES_OWED_DUE_AT_FIELD} & copy.keys())

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    @pytest.mark.parametrize("twin_extraction", [QUEUED, IN_PROGRESS, ProgressStatus.PAUSED.value, COMPLETED, FAILED, NOT_STARTED])
    async def test_the_copy_never_carries_an_in_flight_extraction_status(self, store, processor, twin_extraction) -> None:
        add_twin(store, processor, twin_extraction)

        await dedup(store, processor)

        assert store.records["dup"]["extractionStatus"] not in PENDING

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_deferred_twin_keeps_first_use(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, extractionDeferred=True)

        await dedup(store, processor)

        copy = store.records["dup"]
        assert copy["extractionStatus"] == NOT_STARTED
        assert CLASSIFY_OWED_FIELD not in copy and CLASSIFY_OWED_DUE_AT_FIELD not in copy

    async def test_a_twin_still_indexing_holds_the_duplicate_until_its_promotion(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == QUEUED

        store.records["twin"]["indexingStatus"] = COMPLETED
        store.records["twin"]["extractionStatus"] = QUEUED
        assert store.promote_queued_duplicates("twin", COMPLETED) == 1
        copy = store.records["dup"]
        assert copy["indexingStatus"] == COMPLETED and copy["extractionStatus"] == NOT_STARTED
        assert copy[CLASSIFY_OWED_FIELD] is True

    async def test_a_twin_that_fails_outright_finalises_the_duplicate(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        await dedup(store, processor)

        store.records["twin"].update(indexingStatus=FAILED, extractionStatus=FAILED)
        store.promote_queued_duplicates("twin", FAILED, reason="The original copy failed")

        assert store.records["dup"]["indexingStatus"] == FAILED
        assert store.records["dup"]["extractionStatus"] == FAILED
        assert CLASSIFY_OWED_FIELD not in store.records["dup"]


class TestOtherCollectionCopyReachesAFinalExtraction:
    """The other-collection pool keeps the enrichment window: no vrid is lent while the twin classifies, so the
    copy indexes under its own vrid and its own extraction reaches a final value (the #3878 invariant)."""

    @pytest.fixture(autouse=True)
    def two_collections(self, processor: EventProcessor) -> None:
        processor._resolve_write_collection = lambda doc: doc.get("col")  # type: ignore[method-assign]

    async def test_a_classifying_twin_in_another_collection_lends_nothing(self, store, processor) -> None:
        add_twin(store, processor, QUEUED, col="slack_records")
        store.add("dup", indexingStatus=QUEUED, extractionStatus=NOT_STARTED, col="drive_records")

        decision = await processor._check_duplicate_by_md5(CONTENT, dict(store.records["dup"]))

        assert decision.virtual_record_id is None and decision.skip_indexing is False
        assert store.records["dup"].get("virtualRecordId") is None
        assert store.records["dup"]["extractionStatus"] not in PENDING
        assert CLASSIFY_OWED_FIELD not in store.records["dup"]

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_finished_twin_in_another_collection_lends_its_vrid_as_before(self, store, processor) -> None:
        add_twin(store, processor, FAILED, col="slack_records")
        store.add("dup", indexingStatus=QUEUED, extractionStatus=NOT_STARTED, col="drive_records")

        decision = await processor._check_duplicate_by_md5(CONTENT, dict(store.records["dup"]))

        assert decision.virtual_record_id == "vr-twin" and decision.skip_indexing is False
        assert CLASSIFY_OWED_FIELD not in store.records["dup"], "its own indexing run enriches it"


class TestTwinAlreadyFinished:
    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    @pytest.mark.parametrize("final", [COMPLETED, FAILED, NOT_STARTED])
    async def test_the_duplicate_still_owes_its_enrichment_to_the_settle(self, store, processor, final) -> None:
        """Even a final twin: the uniform rule needs no second read of the twin, and the inline settle clears it."""
        add_twin(store, processor, final)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == COMPLETED
        assert store.records["dup"]["extractionStatus"] == NOT_STARTED
        assert store.records["dup"][CLASSIFY_OWED_FIELD] is True
        assert store.copied_relationships == [("twin", "dup")]

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_redelivered_duplicate_ends_in_the_same_state(self, store, processor) -> None:
        add_twin(store, processor, COMPLETED)
        await dedup(store, processor)
        first = dict(store.records["dup"])

        await dedup(store, processor)

        def stable(record: dict) -> dict:
            return {k: v for k, v in record.items() if not k.startswith("last") and not k.endswith("DueAt") and k != OWED_SINCE_FIELD}

        assert stable(store.records["dup"]) == stable(first)


class TestTheTwinCannotBeReadAfterQueueing:
    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_failed_read_fails_the_attempt_instead_of_acknowledging_it(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        store.before_write[("dup", QUEUED)] = lambda: store.failing_reads.add("twin")

        with pytest.raises(IndexingError):
            await dedup(store, processor)

        store.failing_reads.clear()
        store.records["twin"].update(indexingStatus=COMPLETED, extractionStatus=COMPLETED)
        decision = await dedup(store, processor)
        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == COMPLETED, "the redelivery reuses the finished twin"

    async def test_a_twin_deleted_meanwhile_leaves_the_duplicate_to_index_itself(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        store.before_write[("dup", QUEUED)] = lambda: store.records.pop("twin")

        decision = await dedup(store, processor)

        assert decision.skip_indexing is False


class TestTheTwinChangesBeforeTheReRead:
    async def test_a_twin_whose_content_changed_is_not_copied(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        store.before_write[("dup", QUEUED)] = lambda: store.records["twin"].update(
            md5Checksum="md5-of-an-edited-file", indexingStatus=COMPLETED, extractionStatus=COMPLETED,
            virtualRecordId="vr-edited",
        )

        decision = await dedup(store, processor)

        assert decision.skip_indexing is False, "indexed itself rather than borrowing another file's identity"
        assert store.records["dup"].get("virtualRecordId") != "vr-edited"
        assert store.copied_relationships == []

    async def test_a_twin_moved_to_the_trash_is_not_copied(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        store.before_write[("dup", QUEUED)] = lambda: store.records["twin"].update(
            indexingStatus=COMPLETED, extractionStatus=COMPLETED, virtualRecordId="vr-twin", isDeleted=True,
        )

        decision = await dedup(store, processor)

        assert decision.skip_indexing is False, "its vectors are being removed with it"
        assert store.copied_relationships == []

    async def test_a_twin_that_failed_first_leaves_the_duplicate_to_index_itself(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)

        def twin_fails_and_propagates() -> None:
            store.records["twin"].update(indexingStatus=FAILED, extractionStatus=FAILED)
            assert store.promote_queued_duplicates("twin", FAILED) == 0, "the duplicate is not QUEUED yet"

        store.before_write[("dup", QUEUED)] = twin_fails_and_propagates
        store.add("dup", indexingStatus=NOT_STARTED, extractionStatus=NOT_STARTED)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is False

    async def test_a_twin_waiting_on_its_retry_still_holds_the_duplicate(self, store, processor) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)
        store.before_write[("dup", QUEUED)] = lambda: store.records["twin"].update(indexingStatus=QUEUED)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == QUEUED


class TestTwinFinishesWhileTheDuplicateIsQueued:
    # Both sites of the selection read must treat an indexed twin as lendable whatever its classification is doing:
    # the first read (``select_duplicate``) and this re-read after the QUEUED write. A mutant that keeps the old "wait for
    # extraction" rule at the re-read only (mutant M1) lets the copy fall through to "index it itself" for the in-flight values.
    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    @pytest.mark.parametrize("twin_extraction", [COMPLETED, QUEUED, IN_PROGRESS, "PAUSED"])
    async def test_a_twin_finishing_between_the_check_and_the_queued_write_is_not_missed(
        self, store, processor, twin_extraction: str
    ) -> None:
        add_twin(store, processor, NOT_STARTED, indexingStatus=IN_PROGRESS)

        def twin_finishes_and_promotes() -> None:
            store.records["twin"].update(indexingStatus=COMPLETED, extractionStatus=twin_extraction)
            assert store.promote_queued_duplicates("twin", COMPLETED) == 0, "the duplicate is not QUEUED yet"

        store.before_write[("dup", QUEUED)] = twin_finishes_and_promotes
        store.add("dup", indexingStatus=NOT_STARTED, extractionStatus=NOT_STARTED)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == COMPLETED
        assert store.records["dup"]["extractionStatus"] == NOT_STARTED
        assert store.records["dup"][CLASSIFY_OWED_FIELD] is True
        assert store.copied_relationships == [("twin", "dup")]


def sink_over(store: RecordsStore) -> SinkOrchestrator:
    return SinkOrchestrator(
        graphdb=AsyncMock(), blob_storage=AsyncMock(), vector_store=AsyncMock(),
        graph_provider=store, logger=MagicMock(), config_service=MagicMock(),
    )


def twin_being_indexed(store: RecordsStore, processor: EventProcessor) -> MagicMock:
    store.add("twin", **{
        "md5Checksum": md5_of(processor),
        "indexingStatus": IN_PROGRESS,
        "extractionStatus": NOT_STARTED,
        "processingStartedAt": get_epoch_timestamp_in_ms(),
    })
    ctx = MagicMock()
    ctx.record.id = "twin"
    ctx.record.virtual_record_id = "vr-twin"
    return ctx


class TestTheIntervalBetweenIndexingAndEnrichment:
    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_duplicate_arriving_then_gets_the_twins_later_enrichment(self, store, processor) -> None:
        ctx = twin_being_indexed(store, processor)
        ctx.settings = {"enrichment_follows": True}
        await sink_over(store)._update_indexing_status(ctx)

        await dedup(store, processor)

        store.records["twin"].update(extractionStatus=COMPLETED, processingStartedAt=None)
        store.promote_queued_duplicates("twin", COMPLETED)
        assert store.records["dup"]["indexingStatus"] == COMPLETED
        assert store.records["dup"]["extractionStatus"] == NOT_STARTED
        assert store.records["dup"][CLASSIFY_OWED_FIELD] is True

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_twin_with_no_enrichment_running_is_copied_as_not_started_straight_away(self, store, processor) -> None:
        ctx = twin_being_indexed(store, processor)
        ctx.settings = {}
        await sink_over(store)._update_indexing_status(ctx)

        decision = await dedup(store, processor)

        assert decision.skip_indexing is True
        assert store.records["dup"]["indexingStatus"] == COMPLETED
        assert store.records["dup"]["extractionStatus"] == NOT_STARTED
        # The twin never deferred (no first-use flag): its copy owes like any other, and the settle finds nothing to wait on.
        assert store.records["dup"][CLASSIFY_OWED_FIELD] is True


class TestCopyEnrichmentFields:
    """The one rule for what a copy written COMPLETED, EMPTY or failed alongside its twin carries."""

    NOW = 1_000

    @pytest.mark.parametrize("pending", PENDING)
    def test_a_primary_still_classifying_does_not_hold_its_duplicates(self, pending: str) -> None:
        fields = copy_enrichment_fields(COMPLETED, {"extractionStatus": pending}, self.NOW)
        assert fields["extractionStatus"] == NOT_STARTED
        assert fields[CLASSIFY_OWED_FIELD] is True
        assert fields[CLASSIFY_OWED_DUE_AT_FIELD] == self.NOW + DUPLICATE_RECONCILE_GRACE_MS

    @pytest.mark.parametrize("extraction", [*PENDING, COMPLETED, FAILED, ProgressStatus.SKIPPED.value, NOT_STARTED])
    def test_a_copy_is_never_given_an_in_flight_status(self, extraction: str) -> None:
        for entities in (False, True):
            fields = copy_enrichment_fields(COMPLETED, {"extractionStatus": extraction}, self.NOW, entities_owed=entities)
            assert fields["extractionStatus"] not in PENDING

    def test_entities_are_owed_only_when_the_feature_is_on(self) -> None:
        off = copy_enrichment_fields(COMPLETED, {"extractionStatus": QUEUED}, self.NOW)
        on = copy_enrichment_fields(COMPLETED, {"extractionStatus": QUEUED}, self.NOW, entities_owed=True)
        assert ENTITIES_OWED_FIELD not in off and on[ENTITIES_OWED_FIELD] is True
        assert on[ENTITIES_OWED_DUE_AT_FIELD] == self.NOW + DUPLICATE_RECONCILE_GRACE_MS

    def test_a_deferred_twin_is_not_classified_by_its_copies(self) -> None:
        twin = {"extractionStatus": NOT_STARTED, "extractionDeferred": True}
        fields = copy_enrichment_fields(COMPLETED, twin, self.NOW, entities_owed=True)
        assert CLASSIFY_OWED_FIELD not in fields and fields[ENTITIES_OWED_FIELD] is True

    def test_no_marker_is_ever_false(self) -> None:
        fields = copy_enrichment_fields(COMPLETED, {"extractionStatus": QUEUED}, self.NOW, entities_owed=True)
        assert all(value is not False for value in fields.values())

    def test_a_primary_from_before_the_status_existed_counts_as_completed(self) -> None:
        assert copy_enrichment_fields(COMPLETED, {}, self.NOW) == {"extractionStatus": COMPLETED}

    def test_empty_and_failed_indexing_map_directly(self) -> None:
        assert copy_enrichment_fields(ProgressStatus.EMPTY.value, {}, self.NOW) == {"extractionStatus": ProgressStatus.EMPTY.value}
        assert copy_enrichment_fields(FAILED, {}, self.NOW) == {"extractionStatus": FAILED}
        assert copy_enrichment_fields("PASSWORD_PROTECTED", {}, self.NOW) == {"extractionStatus": ProgressStatus.SKIPPED.value}


class TestAttachedDuplicateParsingStatus:
    """The stale-record scan requeues a record whose parse is IN_PROGRESS while its indexing is
    not, so an attached duplicate must never be left there (it would be requeued and attached again)."""

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    @pytest.mark.parametrize("parsed", [COMPLETED, ProgressStatus.EMPTY.value])
    async def test_a_duplicate_takes_its_finished_twins_parse(self, store, processor, parsed) -> None:
        add_twin(store, processor, COMPLETED, parsingStatus=parsed)
        decision = await dedup(store, processor)
        assert decision.skip_indexing is True
        assert store.records["dup"]["parsingStatus"] == parsed

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_a_twin_with_no_parse_status_leaves_the_duplicates_alone(self, store, processor) -> None:
        add_twin(store, processor, COMPLETED)
        store.records.setdefault("dup", {"_key": "dup", "orgId": ORG, "recordType": "FILE"})
        store.records["dup"].update(indexingStatus=QUEUED, extractionStatus=NOT_STARTED, parsingStatus=NOT_STARTED)
        await dedup(store, processor)
        assert store.records["dup"]["parsingStatus"] == NOT_STARTED


class TestWhatManyCopiesCost:
    """The sibling-walk and reconcile counts of a group of n copies attaching to one finished twin."""

    COPIES = 25

    @pytest.mark.usefixtures("finished_copies_are_of_the_content")
    async def test_n_attaching_copies_cost_a_linear_walk_and_no_reconcile(self, store, processor, monkeypatch) -> None:
        from app.modules.indexing.duplicate_reconcile import DuplicateReconciler

        reconciles = AsyncMock(return_value=True)
        monkeypatch.setattr(DuplicateReconciler, "reconcile", reconciles)
        finds = 0
        real_find = store.find_duplicate_records

        async def counted_find(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            nonlocal finds
            finds += 1
            return await real_find(*args, **kwargs)

        store.find_duplicate_records = counted_find  # type: ignore[method-assign]
        add_twin(store, processor, ProgressStatus.IN_PROGRESS.value)
        for index in range(self.COPIES):
            decision = await dedup(store, processor, key=f"dup-{index}")
            assert decision.skip_indexing is True
        n = self.COPIES
        assert reconciles.await_count == 0, "a copy's own event never triggers a reconcile"
        assert len(store.copied_relationships) == n, "one taxonomy copy per attached copy"
        assert finds <= 2 * n, f"sibling-walk steps {finds} > 2n"
        completed_writes = [w for key, w in store.writes if w.get("indexingStatus") == COMPLETED]
        assert len(completed_writes) <= n, "one status-and-markers write per copy"

