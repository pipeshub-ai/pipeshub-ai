"""Unit tests for app.modules.transformers.sink_orchestrator.SinkOrchestrator."""

import logging
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors
from app.exceptions.indexing_exceptions import RecordDeletedError
from app.models.entities import EntityRecord, EntityType
from app.modules.transformers.entity_vectorstore import EntityWriteOutcome
from app.modules.transformers.sink_orchestrator import SinkOrchestrator

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_ctx(record_id="rec-001"):
    """Build a mock TransformContext with a record carrying the given id."""
    record = MagicMock()
    record.id = record_id
    ctx = MagicMock()
    ctx.record = record
    ctx.settings = {}
    return ctx


def _make_orchestrator(
    graph_doc=None,
    vector_result=None,
):
    """Build a SinkOrchestrator with all sub-transformers mocked.

    Args:
        graph_doc: The document returned by graph_provider.get_document.
                   If None the record is treated as not found.
        vector_result: The return value of vector_store.apply.  Defaults to None
                       (truthy enough to continue).
    """
    graphdb = AsyncMock()
    blob_storage = AsyncMock()
    vector_store = AsyncMock()
    vector_store.apply = AsyncMock(return_value=vector_result)
    graph_provider = AsyncMock()
    graph_provider.get_document = AsyncMock(return_value=graph_doc)
    graph_provider.batch_update_nodes = AsyncMock(return_value=True)
    graph_provider.update_node_fields_if = AsyncMock(return_value=True)

    orch = SinkOrchestrator(
        graphdb=graphdb,
        blob_storage=blob_storage,
        vector_store=vector_store,
        graph_provider=graph_provider,
        logger=logging.getLogger("test-sink-orc"),
        config_service=MagicMock(),
    )
    # The Transformer base class does not set self.logger automatically in
    # all code paths.  Provide one so log calls don't blow up.
    orch.logger = MagicMock()

    return orch


# =========================================================================
# apply
# =========================================================================
class TestApply:
    """Tests for SinkOrchestrator.apply."""

    @pytest.mark.asyncio
    async def test_blob_storage_always_called_first(self):
        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"})
        ctx = _make_ctx()

        await orch.apply(ctx)

        orch.blob_storage.apply.assert_awaited_once_with(ctx)

    @pytest.mark.asyncio
    async def test_a_deleted_record_raises_record_deleted(self):
        orch = _make_orchestrator(graph_doc=None)
        ctx = _make_ctx("missing-id")

        with pytest.raises(RecordDeletedError):
            await orch.apply(ctx)

    @pytest.mark.asyncio
    async def test_a_trashed_record_raises_record_deleted(self) -> None:
        orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS", "isDeleted": True})

        with pytest.raises(RecordDeletedError):
            await orch.apply(_make_ctx("trashed-id"))

        orch.vector_store.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_completed_skips_vector_and_does_not_classify(self) -> None:
        """index() skips vector when already COMPLETED; classification is a pipeline stage."""
        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"})
        ctx = _make_ctx()

        await orch.apply(ctx)

        orch.vector_store.apply.assert_not_awaited()
        orch.graphdb.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_not_completed_runs_vector_only(self) -> None:
        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "IN_PROGRESS"},
            vector_result=None,  # None is not False, so processing continues
        )
        ctx = _make_ctx()

        await orch.apply(ctx)

        orch.vector_store.apply.assert_awaited_once_with(ctx)
        orch.graphdb.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_indexing_status_runs_vector_only(self) -> None:
        """If the document has no indexingStatus field it is not 'COMPLETED'."""
        orch = _make_orchestrator(
            graph_doc={"someOtherField": "x"},
            vector_result=None,
        )
        ctx = _make_ctx()

        await orch.apply(ctx)

        orch.vector_store.apply.assert_awaited_once()
        orch.graphdb.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_vector_store_returns_false_fails_pipeline(self):
        from app.exceptions.indexing_exceptions import IndexingError

        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "QUEUED"},
            vector_result=False,
        )
        ctx = _make_ctx()

        with pytest.raises(IndexingError, match="did not index"):
            await orch.apply(ctx)

        orch.vector_store.apply.assert_awaited_once()
        orch.graphdb.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_vector_store_returns_true_completes_indexing(self) -> None:
        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "NOT_STARTED"},
            vector_result=True,
        )
        ctx = _make_ctx()

        await orch.apply(ctx)

        orch.vector_store.apply.assert_awaited_once()
        orch.graphdb.apply.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_graph_provider_called_with_correct_args(self):
        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"})
        ctx = _make_ctx("my-record-id")

        await orch.apply(ctx)

        orch.graph_provider.get_document.assert_awaited_once_with(
            "my-record-id", "records", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_a_record_deleted_while_indexed_brings_back_no_mapping(self) -> None:
        """The metadata is saved before the COMPLETED write, which finds the record gone. The save requires the
        mapping this run wrote (a delete removes it, and a save must not bring it back), and the event ends as deleted."""
        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "IN_PROGRESS"},
            vector_result=True,
        )
        orch.graph_provider.update_node_fields_if.return_value = False
        ctx = _make_ctx()
        ctx.record.virtual_record_id = "vr-1"
        ctx.record.org_id = "org-1"
        ctx.reconciliation_context = MagicMock(new_metadata={"hashes": {}})

        with pytest.raises(RecordDeletedError):
            await orch.index(ctx)

        orch.vector_store.apply.assert_awaited_once()
        assert orch.blob_storage.save_reconciliation_metadata.await_args.kwargs["require_mapping"] is True
        orch.graph_provider.create_node_if_absent.assert_not_awaited()
        orch.graph_provider.batch_upsert_nodes.assert_not_awaited()


class TestSkipBlob:
    @pytest.mark.asyncio
    async def test_skip_blob_does_not_write_storage(self):
        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "NOT_STARTED"},
            vector_result=True,
        )
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True}

        await orch.index(ctx)

        orch.blob_storage.apply.assert_not_awaited()
        orch.vector_store.apply.assert_awaited_once_with(ctx)
        orch.graph_provider.update_node_fields_if.assert_awaited()

    @pytest.mark.asyncio
    async def test_skip_blob_reindexes_even_if_completed(self):
        orch = _make_orchestrator(
            graph_doc={"indexingStatus": "COMPLETED"},
            vector_result=True,
        )
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True}

        await orch.index(ctx)

        orch.blob_storage.apply.assert_not_awaited()
        orch.vector_store.apply.assert_awaited_once_with(ctx)

    @pytest.mark.asyncio
    async def test_a_vector_only_reindex_saves_the_stored_metadata_the_vector_store_updated(self) -> None:
        """No diff and no blob write, but the points are all written again: the stored reconciliation metadata goes through the apply
        (which records which blocks got a point) and is saved, so the recorded set follows an embedding-model change."""
        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"}, vector_result=True)
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True}
        ctx.reconciliation_context = None
        ctx.record.virtual_record_id, ctx.record.org_id = "vr-1", "org-1"
        orch.blob_storage.get_reconciliation_metadata = AsyncMock(return_value={"hashes": {"b": "h"}, "pointedBlocks": ["old"]})

        async def apply(c: object) -> bool:
            c.reconciliation_context.new_metadata["pointedBlocks"] = ["new"]
            return True

        orch.vector_store.apply = AsyncMock(side_effect=apply)
        await orch.index(ctx)
        saved = orch.blob_storage.save_reconciliation_metadata.await_args.args[3]
        completed = orch.graph_provider.update_node_fields_if.await_args.args[2]
        # No stored write in this run: the stamp names no stored run, so it never vouches for the stored blocks.
        assert saved == {
            "hashes": {"b": "h"}, "pointedBlocks": ["new"],
            "indexRun": {"virtualRecordId": "vr-1", "indexedAt": completed["lastIndexTimestamp"], "storedRun": None},
        }

    @pytest.mark.asyncio
    async def test_a_vector_only_reindex_whose_stored_metadata_cannot_be_read_fails_the_record(self) -> None:
        """An unreadable document is not an absent one: the old recorded set could name a block the reindex gives no point, so the
        record fails and is retried (and nothing is embedded or saved)."""
        from app.exceptions.indexing_exceptions import IndexingError
        from app.modules.transformers.blob_storage import (
            ReconciliationMetadataUnavailable,
        )

        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"}, vector_result=True)
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True}
        ctx.reconciliation_context = None
        ctx.record.virtual_record_id, ctx.record.org_id = "vr-1", "org-1"
        orch.blob_storage.get_reconciliation_metadata = AsyncMock(side_effect=ReconciliationMetadataUnavailable("down"))
        with pytest.raises(IndexingError):
            await orch.index(ctx)
        orch.vector_store.apply.assert_not_awaited()
        orch.blob_storage.save_reconciliation_metadata.assert_not_awaited()
        assert orch.blob_storage.get_reconciliation_metadata.await_args.kwargs == {"raise_on_error": True}

    @pytest.mark.asyncio
    async def test_a_vector_only_reindex_never_creates_the_metadata_document(self) -> None:
        """It has no storage path: the save updates the document in place and creates none at a guessed path."""
        orch = _make_orchestrator(graph_doc={"indexingStatus": "COMPLETED"}, vector_result=True)
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True}
        ctx.reconciliation_context = MagicMock(new_metadata={"hashes": {}})
        ctx.record.virtual_record_id, ctx.record.org_id = "vr-1", "org-1"
        await orch.index(ctx)
        assert orch.blob_storage.save_reconciliation_metadata.await_args.kwargs["create_if_missing"] is False


# =========================================================================
# enrich — entities-collection sync
# =========================================================================
class TestEnrichEntitySync:
    """Tests for the entity vector sync at the end of SinkOrchestrator.enrich."""

    @pytest.mark.asyncio
    async def test_shared_entity_is_written_for_every_record(self):
        """A second record referencing an entity the first record just wrote
        must still reach the store — it carries membership the point lacks."""
        orch = _make_orchestrator()
        orch.entity_vector_store = AsyncMock()
        from_drive = EntityRecord(
            entity_id="eng", entity_type=EntityType.DEPARTMENT, name="Engineering",
            org_id="org-1", connector_ids=["gdrive"], record_group_ids=["rg-A"],
        )
        from_confluence = EntityRecord(
            entity_id="eng", entity_type=EntityType.DEPARTMENT, name="Engineering",
            org_id="org-1", connector_ids=["confluence"], record_group_ids=["rg-B"],
        )
        orch.graphdb.apply = AsyncMock(side_effect=[[from_drive], [from_confluence]])

        await orch.enrich(_make_ctx("rec-A"))
        await orch.enrich(_make_ctx("rec-B"))

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        assert [call.args[0] for call in calls] == [[from_drive], [from_confluence]]


# =========================================================================
# _sync_record_identity_entities (record title and record group points)
# =========================================================================
class TestSyncRecordGroupEntity:
    """Tests for SinkOrchestrator._sync_record_identity_entities."""

    def _make_ctx_with_group(self, record_group_id="rg-1", org_id="org-1", connector_id="conn-1"):
        record = MagicMock()
        record.id = "rec-001"
        record.record_group_id = record_group_id
        record.org_id = org_id
        record.connector_id = connector_id
        record.record_name = ""
        ctx = MagicMock()
        ctx.record = record
        return ctx

    def _make_orchestrator_with_evs(self, group_doc=None):
        graph_provider = AsyncMock()
        graph_provider.get_record_group_by_id = AsyncMock(return_value=group_doc)
        entity_vector_store = AsyncMock()
        entity_vector_store.upsert_entities_batch = AsyncMock(return_value=EntityWriteOutcome())
        orch = SinkOrchestrator(
            graphdb=AsyncMock(),
            blob_storage=AsyncMock(),
            vector_store=AsyncMock(),
            graph_provider=graph_provider,
            logger=MagicMock(),
            config_service=MagicMock(),
            entity_vector_store=entity_vector_store,
        )
        return orch

    @pytest.mark.asyncio
    async def test_title_and_group_are_written_in_one_batch(self) -> None:
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_name = "Q3 plan.pdf"

        await orch._sync_record_identity_entities(ctx)

        orch.entity_vector_store.upsert_entities_batch.assert_awaited_once()
        entities = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        assert [e.entity_type for e in entities] == [EntityType.RECORD, EntityType.RECORD_GROUP]

    @staticmethod
    def _ticket_ctx() -> MagicMock:
        """As indexing hands it: a base Record, which does not hold the type its Ticket node stores."""
        from app.models.entities import Record, RecordType

        ctx = MagicMock()
        ctx.record = Record(
            id="rec-t1", org_id="org-1", record_name="Checkout fails on Safari", record_type=RecordType.TICKET,
            external_record_id="20001", version=1, origin="CONNECTOR", connector_name="JIRA", connector_id="conn-1",
        )
        return ctx

    @pytest.mark.asyncio
    async def test_a_tickets_point_keeps_the_item_type_its_ticket_node_stores(self) -> None:
        """Kind search filters on itemType once the app's facets are complete: a rewrite without it hid the ticket."""
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_nodes_by_field_in = AsyncMock(return_value=[{"id": "rec-t1", "type": "Bug"}])

        await orch._sync_record_identity_entities(self._ticket_ctx())

        [point] = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        assert point.entity_id == "rec-t1"
        assert (point.record_type, point.item_type) == ("TICKET", "BUG")

    @pytest.mark.asyncio
    async def test_a_tickets_point_is_left_as_stored_when_its_item_type_cannot_be_read(self) -> None:
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=ConnectionError("graph down"))

        await orch._sync_record_identity_entities(self._ticket_ctx())

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_people_the_record_names_get_points_with_merged_membership(self) -> None:
        """KG-13 slice 2: each member the record names gets a person point,
        merged so it keeps every connector and group it was named in."""
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_record_people = AsyncMock(return_value=[
            {"id": "u-ann", "name": "Ann Lee", "email": "ann@acme.com"},
            {"id": "u-bob", "name": None, "email": "bob@acme.com"},
        ])
        orch.graph_provider.get_person_nodes = AsyncMock(return_value=[
            {"id": "u-bob", "collection": "users", "name": None, "email": "bob@acme.com"},
        ])
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_name = "Q3 plan.pdf"

        await orch._sync_record_identity_entities(ctx)

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        people = next(c for c in calls if c.args[0][0].entity_type == EntityType.PERSON)
        assert people.kwargs["merge_membership"] is True
        assert [(e.entity_id, e.name) for e in people.args[0]] == [("u-ann", "Ann Lee"), ("u-bob", "bob@acme.com")]
        assert people.args[0][0].connector_ids == ["conn-1"] and people.args[0][0].record_group_ids == ["rg-1"]
        orch.graph_provider.get_record_people.assert_awaited_once_with("rec-001", "org-1")

    @pytest.mark.asyncio
    async def test_a_person_without_a_name_who_is_no_member_gets_no_point_named_by_address(self) -> None:
        orch = self._make_orchestrator_with_evs()
        nodes = [
            {"id": "p-none", "name": None, "email": "none@else.com"},
            {"id": "p-as-name", "name": "as@else.com", "email": "as@else.com"},
            {"id": "p-with", "name": "Zed <zed@else.com>", "email": None},
            {"id": "p-zed", "name": "Zed", "email": "zed@else.com"},
        ]
        orch.graph_provider.get_record_people = AsyncMock(return_value=nodes)
        orch.graph_provider.get_person_nodes = AsyncMock(
            return_value=[{**n, "collection": "person"} for n in nodes[:3]])

        await orch._sync_record_linked_entities("rec-001", "org-1", "conn-1", None, "FILE")

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        assert [(e.entity_id, e.name) for c in calls for e in c.args[0]] == [("p-zed", "Zed")]

    @pytest.mark.asyncio
    async def test_the_account_a_record_belongs_to_gets_a_point(self) -> None:
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.graph_provider.get_record_organizations = AsyncMock(return_value=[
            {"id": "acme", "name": "Acme"}, {"id": "blank", "name": " "},
        ])
        orch.graph_provider.get_organization_record_reach = AsyncMock(return_value={
            "acme": {"records": 0, "inferred": True}, "blank": {"records": 0, "inferred": True},
        })
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_type = "DEAL"

        await orch._sync_record_identity_entities(ctx)

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        linked = next(c for c in calls if c.args[0][0].entity_type == EntityType.ORGANIZATION)
        assert linked.kwargs["merge_membership"] is True
        assert [(e.entity_id, e.name) for e in linked.args[0]] == [("acme", "Acme")]
        assert linked.args[0][0].connector_ids == ["conn-1"]
        orch.graph_provider.get_record_organizations.assert_awaited_once_with("rec-001", "org-1")

    @pytest.mark.asyncio
    async def test_an_organisation_the_record_only_names_waits_for_a_second_record(self) -> None:
        """KG-13 3b: a deal that names "Stray Co" once must not make it
        searchable at index time, before the threshold allows it."""
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.graph_provider.get_record_organizations = AsyncMock(return_value=[
            {"id": "acme", "name": "Acme"}, {"id": "stray", "name": "Stray Co"},
        ])
        orch.graph_provider.get_organization_record_reach = AsyncMock(return_value={
            "acme": {"records": 0, "inferred": True}, "stray": {"records": 1, "inferred": False},
        })
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_type = "DEAL"

        await orch._sync_record_identity_entities(ctx)

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        linked = next(c for c in calls if c.args[0][0].entity_type == EntityType.ORGANIZATION)
        assert [e.entity_id for e in linked.args[0]] == ["acme"]

    @pytest.mark.asyncio
    async def test_only_account_records_look_up_an_account(self) -> None:
        """One graph round-trip per indexed record is not spent on files."""
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.graph_provider.get_record_organizations = AsyncMock(return_value=[])
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_type = "FILE"

        await orch._sync_record_identity_entities(ctx)

        orch.graph_provider.get_record_organizations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_person_is_named_as_the_rebuild_names_them(self) -> None:
        """Blank names fall back to the email, and a member with neither gets
        no point (the rebuild skips them too), never their id."""
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_people = AsyncMock(return_value=[
            {"id": "u-ann", "name": " ", "email": "ann@acme.com"},
            {"id": "u-nobody", "name": "", "email": None},
        ])
        orch.graph_provider.get_person_nodes = AsyncMock(return_value=[
            {"id": "u-ann", "collection": "users", "name": " ", "email": "ann@acme.com"},
        ])
        ctx = self._make_ctx_with_group(record_group_id="rg-1")

        await orch._sync_record_identity_entities(ctx)

        calls = orch.entity_vector_store.upsert_entities_batch.await_args_list
        people = next(c for c in calls if c.args[0][0].entity_type == EntityType.PERSON)
        assert [(e.entity_id, e.name) for e in people.args[0]] == [("u-ann", "ann@acme.com")]

    @pytest.mark.asyncio
    async def test_a_failed_people_lookup_still_writes_the_title(self) -> None:
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_record_people = AsyncMock(side_effect=RuntimeError("down"))
        ctx = self._make_ctx_with_group(record_group_id="rg-1")
        ctx.record.record_name = "Q3 plan.pdf"

        await orch._sync_record_identity_entities(ctx)

        (call,) = orch.entity_vector_store.upsert_entities_batch.await_args_list
        assert [e.entity_type for e in call.args[0]] == [EntityType.RECORD, EntityType.RECORD_GROUP]

    @pytest.mark.asyncio
    async def test_a_failed_group_lookup_still_writes_the_title(self) -> None:
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_group_by_id = AsyncMock(side_effect=RuntimeError("boom"))
        ctx = self._make_ctx_with_group()
        ctx.record.record_name = "Q3 plan.pdf"

        await orch._sync_record_identity_entities(ctx)

        (entity,) = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        assert entity.entity_type == EntityType.RECORD

    @pytest.mark.asyncio
    async def test_no_entity_vector_store_is_noop(self):
        orch = SinkOrchestrator(
            graphdb=AsyncMock(),
            blob_storage=AsyncMock(),
            vector_store=AsyncMock(),
            graph_provider=AsyncMock(),
            logger=MagicMock(),
            config_service=MagicMock(),
        )
        await orch._sync_record_identity_entities(self._make_ctx_with_group())
        # No exception, and no graph provider lookup attempted.
        orch.graph_provider.get_record_group_by_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_record_group_id_skips_lookup(self):
        orch = self._make_orchestrator_with_evs()
        ctx = self._make_ctx_with_group(record_group_id=None)

        await orch._sync_record_identity_entities(ctx)

        orch.graph_provider.get_record_group_by_id.assert_not_awaited()
        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_group_not_found_skips_sync(self):
        orch = self._make_orchestrator_with_evs(group_doc=None)
        ctx = self._make_ctx_with_group()

        await orch._sync_record_identity_entities(ctx)

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_group_found_syncs_record_group_entity(self):
        orch = self._make_orchestrator_with_evs(
            group_doc={"groupName": "Engineering Space", "connectorId": "conn-1"}
        )
        ctx = self._make_ctx_with_group(record_group_id="rg-42", org_id="org-9")

        await orch._sync_record_identity_entities(ctx)

        orch.graph_provider.get_record_group_by_id.assert_awaited_once_with("rg-42")
        orch.entity_vector_store.upsert_entities_batch.assert_awaited_once()
        (synced_entity,) = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        assert orch.entity_vector_store.upsert_entities_batch.call_args.kwargs == {
            "merge_membership": False,
        }
        assert synced_entity.entity_id == "rg-42"
        assert synced_entity.entity_type == EntityType.RECORD_GROUP
        assert synced_entity.name == "Engineering Space"
        assert synced_entity.org_id == "org-9"
        # Self-reference: a record group entity's own id must be in its
        # own recordGroupIds, or it would only be reachable via the
        # connectorIds should-clause (see search_entities permission plan).
        assert synced_entity.record_group_ids == ["rg-42"]

    @pytest.mark.asyncio
    async def test_record_name_entity_replaces_membership_instead_of_merging(self):
        """A record has one connector and one group; merging kept the old group
        after the record moved, so users of that group kept matching it."""
        orch = self._make_orchestrator_with_evs()
        ctx = self._make_ctx_with_group(record_group_id="rg-new")
        ctx.record.record_name = "Q3 plan.pdf"

        await orch._sync_record_identity_entities(ctx)

        call = orch.entity_vector_store.upsert_entities_batch.call_args
        (entity,) = [e for e in call[0][0] if e.entity_type == EntityType.RECORD]
        assert entity.entity_type == EntityType.RECORD
        assert entity.record_group_ids == ["rg-new"]
        assert call.kwargs == {"merge_membership": False}

    @pytest.mark.asyncio
    async def test_group_with_blank_name_is_skipped(self):
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "   "})
        ctx = self._make_ctx_with_group()

        await orch._sync_record_identity_entities(ctx)

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lookup_failure_is_non_fatal(self):
        orch = self._make_orchestrator_with_evs()
        orch.graph_provider.get_record_group_by_id = AsyncMock(
            side_effect=RuntimeError("boom")
        )
        ctx = self._make_ctx_with_group()

        # Must not raise — this is best-effort.
        await orch._sync_record_identity_entities(ctx)

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lost_by", ["counted", "raised", "group read"])
    async def test_a_lost_point_queues_the_connectors_repair(self, lost_by: str) -> None:
        """Nothing on the record path writes the point again, so the daily sweep must requeue the connector's pass."""
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_document = AsyncMock(return_value={"_key": "conn-1", "orgId": "org-1"})
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        upsert = orch.entity_vector_store.upsert_entities_batch
        if lost_by == "counted":
            upsert.return_value = EntityWriteOutcome(failed=1)
        elif lost_by == "raised":
            upsert.side_effect = RuntimeError("store down")
        else:
            orch.graph_provider.get_record_group_by_id = AsyncMock(side_effect=RuntimeError("graph down"))

        await orch._sync_record_identity_entities(self._make_ctx_with_group())

        orch.graph_provider.update_node.assert_awaited_once_with("conn-1", "apps", {"entityIndexExhausted": True})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("app", [
        None,
        {"_key": "conn-1", "orgId": "org-1", "entityIndexExhausted": True},
        {"_key": "conn-1", "orgId": "org-2"},
    ], ids=["connector gone", "already queued", "another org's"])
    async def test_no_repair_is_queued_where_there_is_none_to_queue(self, app: dict | None) -> None:
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_document = AsyncMock(return_value=app)
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.entity_vector_store.upsert_entities_batch.return_value = EntityWriteOutcome(failed=1)

        await orch._sync_record_identity_entities(self._make_ctx_with_group())

        orch.graph_provider.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_written_points_queue_no_repair(self) -> None:
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])

        await orch._sync_record_identity_entities(self._make_ctx_with_group())

        orch.graph_provider.get_document.assert_not_awaited()
        orch.graph_provider.update_node.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_repair_that_cannot_be_queued_does_not_fail_the_record(self) -> None:
        orch = self._make_orchestrator_with_evs(group_doc={"groupName": "Engineering"})
        orch.graph_provider.get_document = AsyncMock(side_effect=ConnectionError("graph down"))
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.entity_vector_store.upsert_entities_batch.return_value = EntityWriteOutcome(failed=1)

        await orch._sync_record_identity_entities(self._make_ctx_with_group())

        orch.graph_provider.get_record_people.assert_awaited_once()


# =========================================================================
# sync_entities_for_duplicate (MD5-dedup entities-collection reconciliation)
# =========================================================================
class TestSyncEntitiesForDuplicate:
    """Tests for SinkOrchestrator.sync_entities_for_duplicate."""

    _RECORD_DOC = {
        "_key": "rec-dup-1",
        "orgId": "org-9",
        "connectorId": "conn-b",
        "recordGroupId": "rg-2",
        "recordName": "Q3 Plan.pdf",
    }

    def _make_orchestrator(
        self,
        taxonomy_rows=None,
        group_doc=None,
        entity_vector_store=None,
    ):
        graph_provider = AsyncMock()
        graph_provider.get_taxonomy_entities_for_record = AsyncMock(
            return_value=taxonomy_rows or []
        )
        graph_provider.get_record_group_by_id = AsyncMock(return_value=group_doc)
        if entity_vector_store is None:
            entity_vector_store = AsyncMock()
        orch = SinkOrchestrator(
            graphdb=AsyncMock(),
            blob_storage=AsyncMock(),
            vector_store=AsyncMock(),
            graph_provider=graph_provider,
            logger=MagicMock(),
            config_service=MagicMock(),
            entity_vector_store=entity_vector_store,
        )
        return orch

    @pytest.mark.asyncio
    async def test_no_entity_vector_store_is_noop(self):
        orch = SinkOrchestrator(
            graphdb=AsyncMock(),
            blob_storage=AsyncMock(),
            vector_store=AsyncMock(),
            graph_provider=AsyncMock(),
            logger=MagicMock(),
            config_service=MagicMock(),
        )
        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        orch.graph_provider.get_taxonomy_entities_for_record.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_key_or_org_is_noop(self):
        orch = self._make_orchestrator()

        await orch.sync_entities_for_duplicate({"orgId": "org-9"})
        await orch.sync_entities_for_duplicate({"_key": "rec-dup-1"})

        orch.graph_provider.get_taxonomy_entities_for_record.assert_not_called()
        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_that_names_its_org_as_org_id_is_projected(self) -> None:
        """The copy paths read the org with ``org_of`` (``orgId``, else ``org_id``); the projection must not take such a record for one with no org."""
        orch = self._make_orchestrator()
        orch.graph_provider.get_taxonomy_entities_for_record = AsyncMock(return_value=[])

        await orch.sync_entities_for_duplicate({"_key": "rec-dup-1", "org_id": "org-9", "connectorId": "c"})

        orch.graph_provider.get_taxonomy_entities_for_record.assert_awaited_once_with("rec-dup-1")

    @pytest.mark.asyncio
    async def test_people_a_duplicate_names_get_points(self) -> None:
        """A person named only on deduplicated records is still indexed; a
        failed write keeps the reconcile pending so it is retried."""
        store = AsyncMock()
        store.upsert_entities_batch = AsyncMock(return_value=MagicMock(failed=0))
        orch = self._make_orchestrator(entity_vector_store=store)
        orch.graph_provider.get_record_people = AsyncMock(return_value=[
            {"id": "u-ann", "name": "Ann Lee", "email": "ann@acme.com"},
        ])

        assert await orch.sync_entities_for_duplicate(self._RECORD_DOC) is True

        orch.graph_provider.get_record_people.assert_awaited_once_with("rec-dup-1", "org-9")
        people = next(
            c for c in store.upsert_entities_batch.await_args_list
            if c.args[0][0].entity_type == EntityType.PERSON
        )
        assert people.kwargs["merge_membership"] is True
        assert (people.args[0][0].connector_ids, people.args[0][0].record_group_ids) == (["conn-b"], ["rg-2"])

        async def _fail_people_only(entities, **_kwargs) -> MagicMock:
            return MagicMock(failed=int(any(e.entity_type == EntityType.PERSON for e in entities)))

        store.upsert_entities_batch = AsyncMock(side_effect=_fail_people_only)
        assert await orch.sync_entities_for_duplicate(self._RECORD_DOC) is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["counted", "raised"])
    async def test_a_duplicates_lost_point_queues_the_connectors_repair(self, failure: str) -> None:
        store = AsyncMock()
        store.upsert_entities_batch = AsyncMock(
            return_value=EntityWriteOutcome(failed=1),
            side_effect=RuntimeError("store down") if failure == "raised" else None,
        )
        orch = self._make_orchestrator(entity_vector_store=store)
        orch.graph_provider.get_named_entities_for_record = AsyncMock(return_value=[])
        orch.graph_provider.get_record_people = AsyncMock(return_value=[])
        orch.graph_provider.get_document = AsyncMock(return_value={"_key": "conn-b", "orgId": "org-9"})

        assert await orch.sync_entities_for_duplicate(self._RECORD_DOC) is False

        orch.graph_provider.update_node.assert_awaited_once_with("conn-b", "apps", {"entityIndexExhausted": True})

    @pytest.mark.asyncio
    async def test_taxonomy_rows_carry_duplicates_membership(self):
        """Taxonomy entities read from the graph are upserted with *this*
        record's connectorId/recordGroupId, not any other record's."""
        orch = self._make_orchestrator(
            taxonomy_rows=[
                {"entityId": "cat-1", "entityType": "category", "name": "Finance"},
                {"entityId": "sub-1", "entityType": "subcategory", "name": "Budgets"},
            ]
        )

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        orch.graph_provider.get_taxonomy_entities_for_record.assert_awaited_once_with(
            "rec-dup-1"
        )
        taxonomy_call = orch.entity_vector_store.upsert_entities_batch.call_args_list[0]
        synced = taxonomy_call.args[0]
        assert taxonomy_call.kwargs.get("merge_membership", True) is True
        taxonomy_entities = [e for e in synced if e.entity_type != EntityType.RECORD]
        assert len(taxonomy_entities) == 2
        for entity in taxonomy_entities:
            assert entity.org_id == "org-9"
            assert entity.connector_ids == ["conn-b"]
            assert entity.record_group_ids == ["rg-2"]

    @pytest.mark.asyncio
    async def test_record_and_group_points_replace_membership(self) -> None:
        """Merged with the taxonomy batch they would keep a moved record's old
        group, and a failed state read would skip them with the batch."""
        orch = self._make_orchestrator(
            taxonomy_rows=[{"entityId": "cat-1", "entityType": "category", "name": "Finance"}],
            group_doc={"groupName": "Finance Drive"},
        )

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        taxonomy_call, identity_call = orch.entity_vector_store.upsert_entities_batch.call_args_list
        assert {e.entity_type for e in taxonomy_call.args[0]} == {EntityType.CATEGORY}
        assert {e.entity_type for e in identity_call.args[0]} == {
            EntityType.RECORD, EntityType.RECORD_GROUP,
        }
        assert identity_call.kwargs["merge_membership"] is False

    @pytest.mark.asyncio
    async def test_malformed_taxonomy_row_is_skipped(self):
        orch = self._make_orchestrator(
            taxonomy_rows=[
                {"entityId": "cat-1", "entityType": "not-a-real-type", "name": "Bad"},
                {"entityType": "category", "name": "No id"},
            ]
        )

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        synced = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        taxonomy_entities = [e for e in synced if e.entity_type != EntityType.RECORD]
        assert taxonomy_entities == []

    @pytest.mark.asyncio
    async def test_creates_record_point(self):
        orch = self._make_orchestrator()

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        synced = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        record_entities = [e for e in synced if e.entity_type == EntityType.RECORD]
        assert len(record_entities) == 1
        record_entity = record_entities[0]
        assert record_entity.entity_id == "rec-dup-1"
        assert record_entity.name == "Q3 Plan.pdf"
        assert record_entity.connector_ids == ["conn-b"]
        assert record_entity.record_group_ids == ["rg-2"]

    @pytest.mark.asyncio
    async def test_creates_record_group_point_when_group_found(self):
        orch = self._make_orchestrator(
            group_doc={"groupName": "Finance Drive", "connectorId": "conn-b"}
        )

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        orch.graph_provider.get_record_group_by_id.assert_awaited_once_with("rg-2")
        synced = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        group_entities = [e for e in synced if e.entity_type == EntityType.RECORD_GROUP]
        assert len(group_entities) == 1
        assert group_entities[0].entity_id == "rg-2"
        assert group_entities[0].name == "Finance Drive"
        assert group_entities[0].record_group_ids == ["rg-2"]

    @pytest.mark.asyncio
    async def test_no_record_group_id_skips_group_lookup(self):
        doc = dict(self._RECORD_DOC)
        doc.pop("recordGroupId")
        orch = self._make_orchestrator()

        await orch.sync_entities_for_duplicate(doc)

        orch.graph_provider.get_record_group_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_group_not_found_skips_group_point(self):
        orch = self._make_orchestrator(group_doc=None)

        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        synced = orch.entity_vector_store.upsert_entities_batch.call_args[0][0]
        assert all(e.entity_type != EntityType.RECORD_GROUP for e in synced)

    @pytest.mark.asyncio
    async def test_nothing_to_sync_skips_upsert(self):
        doc = {"_key": "rec-dup-1", "orgId": "org-9"}
        orch = self._make_orchestrator()

        await orch.sync_entities_for_duplicate(doc)

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_graph_read_failure_is_non_fatal(self):
        orch = self._make_orchestrator()
        orch.graph_provider.get_taxonomy_entities_for_record = AsyncMock(
            side_effect=RuntimeError("boom")
        )

        # Must not raise — this is best-effort, matching the other
        # entity-vector sync helpers on this class.
        await orch.sync_entities_for_duplicate(self._RECORD_DOC)

        orch.entity_vector_store.upsert_entities_batch.assert_not_awaited()


class TestIndexedWriteWhenEnrichmentFollows:
    """No reader may see a record indexed with an extractionStatus that looks final:
    a duplicate copies it as its own, before the taxonomy exists."""

    @pytest.mark.asyncio
    async def test_marks_enrichment_queued_in_the_same_write_for_the_classify_stage(self) -> None:
        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.settings = {"enrichment_follows": True}

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert row["indexingStatus"] == "COMPLETED"
        assert row["extractionStatus"] == "QUEUED"
        # An indexed record was parsed, whichever pipeline parsed it.
        assert row["parsingStatus"] == "COMPLETED"
        # Nothing on the record path is still running; the stage runtime owns the rest.
        assert row["processingStartedAt"] is None

    @pytest.mark.asyncio
    async def test_classification_left_for_first_use_marks_extraction_not_started(self) -> None:
        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.settings = {"enrichment_follows": True}

        with patch(
            "app.modules.transformers.sink_orchestrator.is_classify_on_first_use_enabled",
            AsyncMock(return_value=True),
        ):
            await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert row["extractionStatus"] == "NOT_STARTED"
        assert row["extractionDeferred"] is True
        # The dispatch reads the same decision, so it cannot queue what this left unqueued.
        assert ctx.settings["enrichment_deferred"] is True
        assert not ctx.settings["enrichment_follows"]

    @pytest.mark.asyncio
    async def test_a_custom_source_leaves_classification_for_first_use_with_the_setting_off(self) -> None:
        """A load of a million items must not make a million model calls."""
        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.record.connector_name = Connectors.CUSTOM_SOURCE
        ctx.settings = {"enrichment_follows": True}

        with patch(
            "app.modules.transformers.sink_orchestrator.is_classify_on_first_use_enabled",
            AsyncMock(return_value=False),
        ):
            await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert (row["extractionStatus"], row["extractionDeferred"]) == ("NOT_STARTED", True)
        assert not ctx.settings["enrichment_follows"]

    @pytest.mark.asyncio
    async def test_without_a_stage_to_follow_extraction_is_left_alone(self) -> None:
        orch = _make_orchestrator()
        ctx = _make_ctx()

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert "extractionStatus" not in row
        assert row["processingStartedAt"] is None

    @pytest.mark.asyncio
    async def test_a_vlm_ocr_parse_is_recorded_with_the_indexed_write(self) -> None:
        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.record.is_vlm_ocr_processed = True

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert row["isVLMOcrProcessed"] is True


class TestTheReplaySetIsWrittenAfterTheCompletedWrite:
    """The delivery that completes the record is remembered once every write of the run is done, as a call of
    its own and best effort, with the lastIndexTimestamp the COMPLETED write gave the record."""

    @pytest.fixture(autouse=True)
    def _no_delivery_left_bound(self) -> Iterator[None]:
        from app.modules.indexing import replay_set

        replay_set.end_delivery()
        yield
        replay_set.end_delivery()

    @staticmethod
    def _bind(remember) -> None:
        from app.modules.indexing import replay_set

        replay_set.begin_delivery(
            replay_set.DeliveryRef(event_id="evt-1", delivery_id="t-0-1", flags="", remember=remember)
        )

    @staticmethod
    def _orchestrator(order: list[str]) -> SinkOrchestrator:
        orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS"}, vector_result=True)
        orch.graph_provider.update_node_fields_if = AsyncMock(side_effect=lambda *a, **k: order.append("completed") or True)
        orch._save_reconciliation_metadata = AsyncMock(side_effect=lambda *a, **k: order.append("metadata"))
        orch._sync_record_identity_entities = AsyncMock(side_effect=lambda *a, **k: order.append("identity"))
        return orch

    @pytest.mark.asyncio
    async def test_the_entry_is_written_after_every_write_of_the_run(self) -> None:
        order: list[str] = []
        remembered: list[tuple[str, int]] = []
        orch = self._orchestrator(order)

        async def remember(record_id: str, completed_at_ms: int) -> None:
            order.append("remember")
            remembered.append((record_id, completed_at_ms))

        self._bind(remember)
        await orch.index(_make_ctx("rec-7"))

        # The record's own entity points go first (a handed-back write leaves the record retryable), the metadata
        # before COMPLETED (a save that fails leaves the record unfinished); the entry is last.
        assert order == ["identity", "metadata", "completed", "remember"]
        written = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert remembered == [("rec-7", written["lastIndexTimestamp"])]
        assert "lastDelivery" not in str(orch.graph_provider.update_node_fields_if.await_args)

    @pytest.mark.asyncio
    async def test_a_failed_metadata_save_leaves_the_record_unfinished_and_no_entry(self) -> None:
        # The redelivery must run again and redo the save, not be acknowledged as a replay, nor find the record COMPLETED.
        order: list[str] = []
        orch = self._orchestrator(order)
        orch._save_reconciliation_metadata = AsyncMock(side_effect=RuntimeError("blob store down"))
        remembered: list[str] = []

        async def remember(record_id: str, completed_at_ms: int) -> None:
            remembered.append(record_id)

        self._bind(remember)
        with pytest.raises(RuntimeError):
            await orch.index(_make_ctx("rec-7"))

        assert order == ["identity"]
        orch.graph_provider.update_node_fields_if.assert_not_awaited()
        assert remembered == []

    @pytest.mark.asyncio
    async def test_a_failing_write_does_not_fail_the_run(self) -> None:
        orch = self._orchestrator([])

        async def broken(record_id: str, completed_at_ms: int) -> None:
            raise ConnectionError("redis down")

        self._bind(broken)
        await orch.index(_make_ctx("rec-8"))

    @pytest.mark.asyncio
    async def test_a_record_that_no_longer_exists_is_not_remembered(self) -> None:
        orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS"}, vector_result=True)
        orch.graph_provider.update_node_fields_if = AsyncMock(return_value=False)
        remembered: list[str] = []

        async def remember(record_id: str, completed_at_ms: int) -> None:
            remembered.append(record_id)

        self._bind(remember)
        with pytest.raises(RecordDeletedError):
            await orch.index(_make_ctx())
        assert remembered == []

    @pytest.mark.asyncio
    async def test_a_cancel_during_the_completed_write_still_writes_the_entry(self) -> None:
        """The COMPLETED write lands although the run is cancelled, and a redelivery of a COMPLETED record does not
        index it again: its metadata was saved before, and the entry is written before the cancel goes on."""
        import asyncio

        order: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()
        orch = self._orchestrator(order)

        async def completed_write(*_a: object, **_k: object) -> bool:
            started.set()
            await release.wait()
            order.append("completed")
            return True

        async def remember(record_id: str, completed_at_ms: int) -> None:
            order.append("remember")

        orch.graph_provider.update_node_fields_if = AsyncMock(side_effect=completed_write)
        self._bind(remember)
        run = asyncio.create_task(orch.index(_make_ctx("rec-9")))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 5)
        finally:
            release.set()

        assert order == ["identity", "metadata", "completed", "remember"]
        orch._save_reconciliation_metadata.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_cleanup_that_dropped_the_runs_points_saves_no_metadata(self) -> None:
        """The save comes after the epoch check. Metadata naming points a cleanup dropped would let the
        redelivery skip re-embedding them."""
        from app.modules.transformers.vectorstore import WRITTEN_UNDER

        order: list[str] = []
        orch = self._orchestrator(order)
        orch.vector_store.require_epochs_current = AsyncMock(side_effect=RuntimeError("epoch moved"))
        ctx = _make_ctx("rec-5")
        ctx.settings = {WRITTEN_UNDER: {"c1": 3}}
        with pytest.raises(RuntimeError, match="epoch moved"):
            await orch.index(ctx)
        assert order == ["identity"]

    @pytest.mark.asyncio
    async def test_a_cancel_during_the_metadata_save_lets_it_land_and_writes_no_completed(self) -> None:
        """The save the store already received lands, and the cancel then goes on before COMPLETED: the record stays
        unfinished, so its redelivery indexes it again, and no COMPLETED stands beside the previous run's metadata."""
        import asyncio

        order: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()
        orch = self._orchestrator(order)

        async def slow_save(*_a: object, **_k: object) -> None:
            started.set()
            await release.wait()
            order.append("metadata")

        orch._save_reconciliation_metadata = AsyncMock(side_effect=slow_save)
        remembered: list[str] = []

        async def remember(record_id: str, completed_at_ms: int) -> None:
            remembered.append(record_id)

        self._bind(remember)
        run = asyncio.create_task(orch.index(_make_ctx("rec-9")))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 5)
        finally:
            release.set()

        assert order == ["identity", "metadata"]
        orch.graph_provider.update_node_fields_if.assert_not_awaited()
        assert remembered == []

    @pytest.mark.asyncio
    async def test_a_cancel_whose_completion_writes_fail_still_ends_as_a_cancel(self) -> None:
        import asyncio

        started = asyncio.Event()
        release = asyncio.Event()
        orch = self._orchestrator([])
        noted: list[str] = []

        async def broken(record_id: str, completed_at_ms: int) -> None:
            noted.append(record_id)
            raise ConnectionError("redis down")

        async def completed_write(*_a: object, **_k: object) -> bool:
            started.set()
            await release.wait()
            return True

        orch.graph_provider.update_node_fields_if = AsyncMock(side_effect=completed_write)
        self._bind(broken)
        run = asyncio.create_task(orch.index(_make_ctx("rec-9")))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 5)
        finally:
            release.set()
        assert noted == ["rec-9"]

    @pytest.mark.asyncio
    async def test_a_stalled_completion_write_does_not_hold_a_single_cancel(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One cancel only: the completion writes made while it is handled start their own deadline."""
        import asyncio

        from app.modules.transformers import sink_orchestrator

        monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.2)
        started = asyncio.Event()
        release = asyncio.Event()
        never = asyncio.Event()
        orch = self._orchestrator([])

        async def completed_write(*_a: object, **_k: object) -> bool:
            started.set()
            await release.wait()
            return True

        stalled: list[str] = []

        async def stalled_entry(record_id: str, completed_at_ms: int) -> None:
            stalled.append(record_id)
            await never.wait()

        orch.graph_provider.update_node_fields_if = AsyncMock(side_effect=completed_write)
        self._bind(stalled_entry)
        run = asyncio.create_task(orch.index(_make_ctx("rec-9")))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            release.set()
            done, _ = await asyncio.wait({run}, timeout=5)
            assert run in done, "a stalled completion write held the cancel past its deadline"
            assert run.cancelled()
        finally:
            never.set()
            release.set()
            if not run.done():
                run.cancel()
                await asyncio.wait({run}, timeout=5)
        assert stalled == ["rec-9"]

    @pytest.mark.asyncio
    async def test_a_cancel_during_a_slow_indexed_notification_still_writes_the_entry(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """COMPLETED has committed; the notification after it outlasts the cancel's deadline and is given up on."""
        import asyncio

        from app.modules.transformers import sink_orchestrator

        monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.2)
        order: list[str] = []
        notifying = asyncio.Event()
        never = asyncio.Event()
        orch = self._orchestrator(order)

        async def slow_notify(**_k: object) -> None:
            notifying.set()
            await never.wait()

        async def remember(record_id: str, completed_at_ms: int) -> None:
            order.append("remember")

        monkeypatch.setattr(sink_orchestrator, "notify_record_indexed", slow_notify)
        self._bind(remember)
        run = asyncio.create_task(orch.index(_make_ctx("rec-9")))
        try:
            await asyncio.wait_for(notifying.wait(), 5)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 5)
        finally:
            never.set()

        assert order == ["identity", "metadata", "completed", "remember"]

    @pytest.mark.asyncio
    async def test_no_delivery_bound_writes_nothing(self) -> None:
        await self._orchestrator([]).index(_make_ctx())

    @pytest.mark.asyncio
    async def test_the_switch_turns_the_write_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("REPLAY_SET", "off")
        remembered: list[str] = []

        async def remember(record_id: str, completed_at_ms: int) -> None:
            remembered.append(record_id)

        self._bind(remember)
        await self._orchestrator([]).index(_make_ctx())
        assert remembered == []


class TestStageEnrichment:
    """What the classify stage calls: resolve, then summary, taxonomy and entity points,
    never extractionStatus and never named entities."""

    @pytest.mark.asyncio
    async def test_resolution_keeps_unknown_lists_unknown(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        metadata = SemanticMetadata(summary="only a summary", categories=[])

        async def resolve(ctx) -> None:
            ctx.record.semantic_metadata.topics = []
            ctx.record.semantic_metadata.languages = []

        orch.entity_resolver = MagicMock()
        orch.entity_resolver.resolve = AsyncMock(side_effect=resolve)
        ctx = _make_ctx()
        ctx.record.semantic_metadata = metadata

        await orch.prepare_enrichment(ctx)

        assert metadata.topics is None and metadata.languages is None

    @pytest.mark.asyncio
    async def test_writes_summary_taxonomy_and_entity_points_without_status(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        orch.entity_vector_store = AsyncMock()
        touched = [MagicMock()]
        orch.graphdb.write_taxonomy = AsyncMock(return_value=touched)
        orch.graphdb.resolution_of = MagicMock(return_value=None)
        orch.persist_named_entities = AsyncMock()
        ctx = _make_ctx()
        ctx.record.semantic_metadata = SemanticMetadata(summary="A plan.", topics=["VPN"])

        await orch.write_enrichment(ctx)

        orch.vector_store.index_record_summary.assert_awaited_once()
        orch.graphdb.write_taxonomy.assert_awaited_once()
        orch.graphdb.apply.assert_not_awaited()
        orch.entity_vector_store.upsert_entities_batch.assert_awaited_once_with(touched)
        orch.persist_named_entities.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_links_the_organisations_the_classification_names(self) -> None:
        """Indexing classifies through this stage, not ``apply``: a record must
        link here to the organisations it names, and their points be written."""
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        orch.entity_vector_store = AsyncMock()
        taxonomy, organisation = MagicMock(), MagicMock()
        resolution = MagicMock()
        orch.graphdb.write_taxonomy = AsyncMock(return_value=[taxonomy])
        orch.graphdb.resolution_of = MagicMock(return_value=resolution)
        orch.graphdb.link_organizations = AsyncMock(return_value=[organisation])
        ctx = _make_ctx()
        ctx.record.semantic_metadata = SemanticMetadata(summary="A plan.", organizations=["Acme"])

        await orch.write_enrichment(ctx)

        orch.graphdb.link_organizations.assert_awaited_once_with(ctx.record, resolution)
        orch.entity_vector_store.upsert_entities_batch.assert_awaited_once_with([taxonomy, organisation])

    @pytest.mark.asyncio
    async def test_no_resolution_leaves_the_organisation_links_alone(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        orch.graphdb.write_taxonomy = AsyncMock(return_value=[])
        orch.graphdb.resolution_of = MagicMock(return_value=None)
        orch.graphdb.link_organizations = AsyncMock(return_value=[])
        ctx = _make_ctx()
        ctx.record.semantic_metadata = SemanticMetadata(summary="A plan.")

        await orch.write_enrichment(ctx)

        orch.graphdb.link_organizations.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_other_records_of_the_content_share_the_owners_summary(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        orch.graphdb.write_taxonomy = AsyncMock(return_value=[])
        orch.graphdb.resolution_of = MagicMock(return_value=None)
        ctx = _make_ctx("rec-2")
        ctx.record.semantic_metadata = SemanticMetadata(summary="A plan.")

        await orch.write_enrichment(ctx, index_summary=False)

        orch.vector_store.index_record_summary.assert_not_awaited()
        orch.graphdb.write_taxonomy.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_summary_point_alone_is_written_for_a_restored_classification(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        orch.graphdb.write_taxonomy = AsyncMock(return_value=[])
        ctx = _make_ctx()
        ctx.record.semantic_metadata = SemanticMetadata(summary="A plan.")

        await orch.write_summary_point(ctx)

        orch.vector_store.index_record_summary.assert_awaited_once()
        orch.graphdb.write_taxonomy.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_summary_point_without_a_summary(self) -> None:
        from app.models.blocks import SemanticMetadata

        orch = _make_orchestrator()
        for metadata in (None, SemanticMetadata(summary="  ")):
            ctx = _make_ctx()
            ctx.record.semantic_metadata = metadata
            await orch.write_summary_point(ctx)

        orch.vector_store.index_record_summary.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_summary_embedding_time_is_counted_once(self) -> None:
        """index_record_summary times its own embed and upsert steps, so a stage
        wrapped around the whole call would count that time twice."""
        import asyncio
        import time

        from app.models.blocks import SemanticMetadata
        from app.utils import indexing_timing as timing

        async def embed_summary(*_args, **_kwargs) -> None:
            with timing.stage("embed.dense"):
                await asyncio.sleep(0.05)

        orch = _make_orchestrator()
        orch.vector_store.index_record_summary = AsyncMock(side_effect=embed_summary)
        orch.graphdb.write_taxonomy = AsyncMock(return_value=[])
        orch.graphdb.resolution_of = MagicMock(return_value=None)
        ctx = _make_ctx()
        ctx.record.semantic_metadata = SemanticMetadata(summary="Timed summary")

        timeline, token = timing.begin_record("rec-123")
        started = time.perf_counter()
        try:
            await orch.write_enrichment(ctx)
        finally:
            wall = time.perf_counter() - started
            timing.end_record(timeline, token, outcome="ok")

        busy = sum(total for _count, total, _max in timeline.stage_totals().values())
        assert busy <= wall
        assert timeline.stage_totals()["embed.dense"][0] == 1


class TestIndexedCopyFlag:
    """Completing a record marks it as holding an indexed copy, which keeps it in
    search when an edit queues it again."""

    @pytest.mark.asyncio
    async def test_the_completed_write_marks_an_indexed_copy(self) -> None:
        orch = _make_orchestrator()
        ctx = _make_ctx()

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert row["indexingStatus"] == "COMPLETED"
        assert row["hasIndexedCopy"] is True


class TestIndexedWriteAnnouncesTheRecord:
    """The twin's own cache invalidation is its indexed write's, whatever a later release of its queued copies does."""

    @pytest.mark.asyncio
    async def test_the_indexed_record_is_announced_once(self, monkeypatch) -> None:
        notify = AsyncMock()
        monkeypatch.setattr(
            "app.modules.transformers.sink_orchestrator.notify_record_indexed", notify
        )
        orch = _make_orchestrator()
        ctx = _make_ctx()

        await orch._update_indexing_status(ctx)

        notify.assert_awaited_once()
        assert notify.await_args.kwargs["org_id"] == ctx.record.org_id
        assert notify.await_args.kwargs["connector_id"] == ctx.record.connector_id


class TestIndexedWriteWhenRecordWasDeleted:
    """A record deleted while it was being indexed must stay deleted: recreated
    as a bare node, it keeps its vectors from the orphan sweep for good."""

    @pytest.mark.asyncio
    async def test_does_not_recreate_or_announce_the_record(self, monkeypatch) -> None:
        notify = AsyncMock()
        monkeypatch.setattr(
            "app.modules.transformers.sink_orchestrator.notify_record_indexed", notify
        )
        orch = _make_orchestrator()
        orch.graph_provider.update_node_fields_if.return_value = False
        ctx = _make_ctx()

        await orch._update_indexing_status(ctx)

        orch.graph_provider.batch_upsert_nodes.assert_not_awaited()
        notify.assert_not_awaited()
        assert ctx.record.indexing_status != "COMPLETED"


def _trashed_ctx() -> MagicMock:
    ctx = _make_ctx("rec-t")
    ctx.record.virtual_record_id = "vr-new"
    ctx.record.org_id = "org-1"
    ctx.record.connector_id = "kb-1"
    return ctx


_TRASHED_DOC = {
    "indexingStatus": "IN_PROGRESS", "isDeleted": True, "virtualRecordId": "vr-old",
    "deleteBatchId": "batch-1", "deleteSource": "USER",
}


class TestRecordTrashedWhileIndexed:
    """A trash that lands while vectors are written: the record is not marked COMPLETED, and its vectors stay for a
    restore until the purge."""

    @pytest.mark.asyncio
    async def test_the_completed_write_is_conditional_on_the_record_not_being_trashed(self) -> None:
        from app.services.graph_db.conditions import NOT_TRUE, Cond

        orch = _make_orchestrator()
        await orch._update_indexing_status(_make_ctx())

        args = orch.graph_provider.update_node_fields_if.await_args.args
        assert args[1] == "records" and "id" not in args[2]
        assert args[3] == [Cond("isDeleted", NOT_TRUE)]
        orch.graph_provider.batch_update_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_completed_write_refused_when_trashed_keeps_the_vectors(self) -> None:
        orch = _make_orchestrator(graph_doc=_TRASHED_DOC)
        orch.graph_provider.update_node_fields_if.return_value = False

        assert await orch._update_indexing_status(_trashed_ctx()) is False

        orch.vector_store.apply.assert_not_awaited()
        assert not hasattr(orch, "trash_cleanup_publisher")

    @pytest.mark.asyncio
    async def test_the_redelivery_that_finds_the_record_trashed_writes_nothing(self) -> None:
        orch = _make_orchestrator(graph_doc=_TRASHED_DOC)

        with pytest.raises(RecordDeletedError):
            await orch.index(_trashed_ctx())

        orch.vector_store.apply.assert_not_awaited()


class TestStoreWritesOutlastACancel:
    """Store writes run in tasks of their own, so a cancelled run waits for a write the store already holds."""

    @pytest.mark.asyncio
    async def test_a_cancel_waits_for_the_blob_write_it_interrupts(self) -> None:
        import asyncio
        import contextlib

        order: list[str] = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def blob_write(_ctx: object) -> None:
            started.set()
            await release.wait()
            order.append("written")

        orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS"})
        orch.blob_storage.apply = AsyncMock(side_effect=blob_write)
        ctx = _make_ctx()
        ctx.settings = {"sink_only": True}
        run = asyncio.create_task(orch.index(ctx))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            for _ in range(10):
                await asyncio.sleep(0)
            assert not run.done()
            release.set()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 5)
            order.append("cancel seen")
        finally:
            release.set()
            if not run.done():
                run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run

        assert order == ["written", "cancel seen"]
        orch.graph_provider.batch_update_nodes.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_write_that_outlasts_the_deadline_is_cancelled_and_the_cancel_goes_on(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A write that keeps trickling would hold a shutdown for ever: past the deadline it is stopped, not left
        running behind the undo, and the line says which write without anything it carried."""
        import asyncio
        import contextlib
        import logging

        from app.modules.transformers import sink_orchestrator
        from app.utils.logger import log_record_fields
        from tests.support.log_capture import assert_text_free

        monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.05)
        caplog.set_level(logging.WARNING, logger="app.modules.transformers.sink_orchestrator")
        started = asyncio.Event()
        write_cancelled = asyncio.Event()

        async def trickling_write(payload: str) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                write_cancelled.set()
                raise

        run = asyncio.create_task(sink_orchestrator._landed(trickling_write("secret-board-minutes")))
        try:
            await asyncio.wait_for(started.wait(), 5)
            run.cancel()
            done, _ = await asyncio.wait({run}, timeout=5)
            assert run in done and run.cancelled()
            await asyncio.wait_for(write_cancelled.wait(), 5)
        finally:
            if not run.done():
                run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run

        [line] = [r for r in caplog.records if r.getMessage() == "sink.store_write"]
        assert line.levelno == logging.WARNING
        fields = log_record_fields(line)
        assert fields["outcome"] == "outlasted_cancel"
        assert fields["handed_to_undo"] is False
        assert "trickling_write" in str(fields["write"])
        assert_text_free(caplog.records, "secret-board-minutes")

    @pytest.mark.asyncio
    async def test_a_write_past_the_deadline_goes_on_to_the_caller_that_undoes_the_run(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cancelling it would not stop a store that already holds it; the caller undoes again once it lands."""
        import asyncio
        import contextlib

        from app.modules.transformers import sink_orchestrator

        monkeypatch.setattr(sink_orchestrator, "_LANDED_DEADLINE_S", 0.05)
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_write() -> str:
            started.set()
            await release.wait()
            return "landed"

        with sink_orchestrator.collecting_late_writes() as late:
            run = asyncio.create_task(sink_orchestrator._landed(slow_write()))
            try:
                await asyncio.wait_for(started.wait(), 5)
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(run, 5)
                [write] = late
                assert not write.done()
                release.set()
                assert await asyncio.wait_for(write, 5) == "landed"
            finally:
                release.set()
                with contextlib.suppress(asyncio.CancelledError):
                    await run
        assert sink_orchestrator._late_writes.get() is None

    @pytest.mark.asyncio
    async def test_a_finished_swap_ends_in_the_run_that_began_it(self) -> None:
        from app.modules.indexing import keep_old_copy

        orch = _make_orchestrator(graph_doc={"indexingStatus": "IN_PROGRESS"})
        orch.swap = MagicMock()
        orch.swap.commit = AsyncMock(return_value=True)
        orch.swap.finish = AsyncMock(side_effect=lambda *_a, **_k: keep_old_copy.end_swap())
        ctx = _make_ctx()
        ctx.record.virtual_record_id = "vr-new"
        ctx.settings = {"sink_only": True}
        keep_old_copy.begin_swap(keep_old_copy.SwapRun("rec-001", "org-1", "vr-old", "vr-new"))
        try:
            await orch.index(ctx)

            orch.swap.finish.assert_awaited_once()
            assert keep_old_copy.current_swap() is None
        finally:
            keep_old_copy.end_swap()


class TestRevisionStampFollowsTheSource:
    """The COMPLETED write stamps the revision the run read from the source; a vector-only rebuild re-embeds the stored blob,
    which may be older, so it leaves the stamp as it is (else a queued content update would look already indexed)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("skip_blob", "stamped"), [(False, True), (True, False)])
    async def test_only_a_run_that_read_the_source_stamps_its_revision(self, skip_blob: bool, stamped: bool) -> None:
        from app.modules.indexing.connector_off_events import (
            INDEXED_REVISION_FIELD,
            begin_run_revision,
        )

        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True} if skip_blob else {}
        begin_run_revision({"_key": "rec-001", "externalRevisionId": "rev-2"})

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        assert (row.get(INDEXED_REVISION_FIELD) == "rev-2") is stamped
        assert (INDEXED_REVISION_FIELD in row) is stamped

    @pytest.mark.asyncio
    @pytest.mark.parametrize("skip_blob", [False, True])
    async def test_the_checksum_of_what_was_indexed_is_stored_with_completed(self, skip_blob: bool) -> None:
        """A save during the run stored a newer checksum; beside this run's COMPLETED it would describe content nobody indexed."""
        from app.modules.indexing.connector_off_events import (
            begin_run_revision,
            note_run_checksum,
        )

        orch = _make_orchestrator()
        ctx = _make_ctx()
        ctx.settings = {"skip_blob": True} if skip_blob else {}
        begin_run_revision({"_key": "rec-001"})
        note_run_checksum("rec-001", "indexed")

        await orch._update_indexing_status(ctx)

        row = orch.graph_provider.update_node_fields_if.await_args.args[2]
        if skip_blob:
            assert "md5Checksum" not in row, "a rebuild reads no source: the record keeps the checksum the next sync compares with"
        else:
            assert row["md5Checksum"] == "indexed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("hashed", "stored"), [("indexed", "indexed"), (None, None)])
    async def test_the_stored_blocks_carry_the_checksum_of_the_bytes_they_were_read_from(
        self, hashed: str | None, stored: str,
    ) -> None:
        """The record is read from the graph after the bytes were hashed and a save came in between; a later rebuild trusts what
        is stored with the blocks. A run that hashed nothing names none: the record's may be of other bytes."""
        from app.models.entities import RecordType
        from app.models.record_convert import convert_record_dict_to_record
        from app.modules.indexing.connector_off_events import (
            begin_run_revision,
            note_run_checksum,
        )

        doc = {
            "_key": "rec-001", "orgId": "o1", "recordName": "file", "recordType": RecordType.FILE.value,
            "externalRecordId": "ext", "version": 1, "origin": "CONNECTOR", "connectorName": "DRIVE", "connectorId": "c1",
            "md5Checksum": "saved-meanwhile", "virtualRecordId": "v1", "mimeType": "text/plain",
        }
        orch = _make_orchestrator(graph_doc=doc)
        ctx = _make_ctx()
        begin_run_revision(doc)
        if hashed:
            note_run_checksum("rec-001", hashed)
        ctx.record = convert_record_dict_to_record(doc)

        written = []
        orch.blob_storage.apply = AsyncMock(side_effect=lambda c: written.append(c.record.md5_hash))

        await orch.write_blob(ctx)

        assert written == [stored]
        # What the record was read with stays: with another checksum than the saved one the vector store takes this run for replaced
        # and doesn't write its missing points again.
        assert ctx.record.md5_hash == "saved-meanwhile"
