"""Unit tests for app.services.vector_db.collection_registry.CollectionRegistry."""

import asyncio
import logging
from dataclasses import asdict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.vector_db.collection_manifest import (
    MANIFEST_CONFIG_KEY,
    MANIFEST_ENTRY_PREFIX,
    CollectionManifestStore,
    ManagedCollection,
    ManifestConflictError,
)
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.const.const import CONTENT_REV_FIELD, EMBED_KEY_FIELD
from app.services.vector_db.embedder_fingerprint import (
    EmbedderLabelMissingError,
    EmbedderMismatchError,
)
from app.services.vector_db.models import CollectionConfig, VectorCollectionInfo
from app.services.vector_db.strategies.single import SingleCollectionStrategy
from app.services.vector_db.strategy import (
    DeleteAction,
    DeleteContext,
    DeleteScope,
    QueryContext,
    RecordContext,
)
from tests.support.config_double import bridge_cas
from tests.support.log_capture import assert_text_free, failure_line


def _make_config_service(*, down: bool = False):
    """In-memory fake ConfigurationService: enough of get_config/set_config
    for the manifest persistence CollectionRegistry relies on.

    ``down=True`` is an unreadable KV store, answered the way the real
    get_config answers it: ``default``, unless asked to raise."""
    store: dict = {}

    async def get_config(key, default=None, raise_on_error=False, use_cache=False):
        if down:
            if raise_on_error:
                raise RuntimeError("KV store unreachable")
            return default
        return store.get(key, default)

    async def set_config(key, value, **_):  # ttl_seconds, keep_in_cache: no expiry and no cache here
        store[key] = value
        return True

    svc = MagicMock()
    svc.get_config = AsyncMock(side_effect=get_config)
    svc.set_config = AsyncMock(side_effect=set_config)
    bridge_cas(svc)
    svc.list_keys_in_directory = AsyncMock(side_effect=lambda d: [k for k in store if k.startswith(d)])

    async def delete_config(key, **_):  # noqa: ANN202
        return store.pop(key, None) is not None

    svc.delete_config = AsyncMock(side_effect=delete_config)

    async def create_if_absent(key, value, **_k):  # noqa: ANN202
        if key in store:
            return False
        store[key] = value
        return True

    async def create_key(key, value, overwrite=True, ttl=None):  # noqa: ANN202
        store[key] = value
        return True

    svc.create_config_if_absent = AsyncMock(side_effect=create_if_absent)
    svc.store.create_key = AsyncMock(side_effect=create_key)
    return svc


def _make_vdb(exists=False, dimension=None, name="records"):
    """A vector DB double whose collection state is stated explicitly.

    A bare AsyncMock returns a truthy MagicMock for ``get_collection_info``,
    which reads as "the collection exists" and silently changes what a test is
    actually asserting — so every test says which it wants.

    ``exists`` applies to ``name`` only. Answering "yes" for every name would
    make adoption look like it found an entities collection on a deployment
    that has never had one.
    """
    vdb = AsyncMock()

    async def get_collection_info(collection_name):
        present = exists and collection_name == name
        return VectorCollectionInfo(
            name=collection_name,
            exists=present,
            dense_dimension=dimension if present else None,
        )

    async def collection_exists(collection_name):
        return exists and collection_name == name

    vdb.get_collection_info = AsyncMock(side_effect=get_collection_info)
    vdb.collection_exists = AsyncMock(side_effect=collection_exists)
    return vdb


def _make_registry(
    vector_db_service=None, strategy=None, config_service=None, liveness_probe=None
):
    return CollectionRegistry(
        vector_db_service=vector_db_service or _make_vdb(),
        strategy=strategy or SingleCollectionStrategy(),
        collection_config_factory=lambda size: CollectionConfig(
            embedding_size=size
        ),
        manifest_store=CollectionManifestStore(
            config_service or _make_config_service(), MagicMock()
        ),
        logger=MagicMock(),
        liveness_probe=liveness_probe,
    )


# ---------------------------------------------------------------------------
# strategy_name
# ---------------------------------------------------------------------------


class TestRegistryBasics:
    def test_strategy_name_property(self):
        registry = _make_registry()
        assert registry.strategy_name == "single"


class TestOllamaUpgradeDimensions:
    @pytest.mark.parametrize("stored_dimension", [512, "512"])
    async def test_existing_collection_keeps_native_width(self, stored_dimension) -> None:
        registry = _make_registry(_make_vdb(exists=True, dimension=768))
        config = {"provider": "ollama", "configuration": {
            "model": "embeddinggemma", "dimensions": stored_dimension,
        }}

        effective = await registry.resolve_embedding_config(config)
        # Simulate the width Ollama returns for the effective request. Before
        # the upgrade this saved setting was ignored and vectors were 768 wide.
        width = int(effective["configuration"]["dimensions"])
        assert await registry.ensure_collection(RecordContext(org_id="org"), width) == "records"
        assert width == 768
        assert config["configuration"]["dimensions"] == stored_dimension
        registry._vector_db_service.create_collection.assert_not_called()
        registry._vector_db_service.delete_collection.assert_not_called()

    async def test_new_installation_uses_configured_width(self) -> None:
        registry = _make_registry()
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        assert await registry.resolve_embedding_config(config) == config

    @pytest.mark.parametrize("provider,dimensions", [("openAI", 512), ("ollama", None)])
    async def test_unaffected_settings_do_not_probe_storage(self, provider, dimensions) -> None:
        registry = _make_registry()
        config = {"provider": provider, "configuration": {"dimensions": dimensions}}
        assert await registry.resolve_embedding_config(config) is config
        registry._vector_db_service.get_collection_info.assert_not_called()

    async def test_explicitly_migrated_collection_uses_new_width(self) -> None:
        registry = _make_registry(_make_vdb(exists=True, dimension=512))
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        assert await registry.resolve_embedding_config(config) == config

    async def test_storage_failure_does_not_apply_new_dimension(self) -> None:
        vdb = _make_vdb()
        vdb.get_collection_info.side_effect = RuntimeError("vector DB unreachable")
        registry = _make_registry(vdb)
        with pytest.raises(RuntimeError, match="unreachable"):
            await registry.resolve_embedding_config({
                "provider": "ollama", "configuration": {"dimensions": 512},
            })

    async def test_conflicting_record_widths_require_explicit_migration(self) -> None:
        registry = _make_registry()
        registry.list_managed_collections = AsyncMock(return_value=[
            ManagedCollection("records_a", "records", 768, "per_connector"),
            ManagedCollection("records_b", "records", 512, "per_connector"),
        ])
        registry._vector_db_service.get_collection_info.side_effect = [
            VectorCollectionInfo(name="records_a", exists=True, dense_dimension=768),
            VectorCollectionInfo(name="records_b", exists=True, dense_dimension=512),
        ]
        with pytest.raises(VectorStoreError, match="different dimensions"):
            await registry.resolve_embedding_config({
                "provider": "ollama", "configuration": {"dimensions": 512},
            })

    async def test_unreadable_collection_does_not_hide_the_readable_width(self) -> None:
        registry = _make_registry()
        registry.list_managed_collections = AsyncMock(return_value=[
            ManagedCollection("records_a", "records", 768, "per_connector"),
            ManagedCollection("records_b", "records", 768, "per_connector"),
        ])

        async def info(name):
            if name == "records_b":
                raise RuntimeError("vector DB unreachable")
            return VectorCollectionInfo(name=name, exists=True, dense_dimension=768)

        registry._vector_db_service.get_collection_info = AsyncMock(side_effect=info)
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        with patch("app.services.vector_db.collection_registry.log_failure") as log:
            effective = await registry.resolve_embedding_config(config)
        assert effective["configuration"]["dimensions"] == 768
        log.assert_called_once()
        assert log.call_args.kwargs == {"include_error_text": False, "collection": "records_b"}

    async def test_a_scan_overtaken_by_a_rebuild_is_not_used(self) -> None:
        registry = _make_registry()
        widths = [768]

        async def scan() -> int:
            width = widths[0]
            if width == 768:  # a rebuild finishes while this read is in flight
                widths[0] = 512
                registry._resolved_dimensions = {}
            return width

        registry._scan_records_dimension = scan
        assert await registry._existing_records_dimension() == 512
        assert await registry._existing_records_dimension() == 512

    async def test_the_width_of_one_org_space_does_not_answer_for_another(self, monkeypatch) -> None:
        registry = _make_registry()
        registry._vector_db_service.get_capabilities = MagicMock(return_value=MagicMock(spaces_per_org=True))
        org = [None]
        monkeypatch.setattr("app.services.vector_db.collection_registry.ambient_org", lambda: org[0])
        widths = {None: None, "a": 768, "b": 512}
        registry._scan_records_dimension = AsyncMock(side_effect=lambda: widths[org[0]])
        for _ in range(2):
            for org[0], width in widths.items():
                assert await registry._existing_records_dimension() == width
        assert registry._scan_records_dimension.await_count == 3  # one read per org

    async def test_rebuild_requests_the_configured_width(self) -> None:
        registry = _make_registry(_make_vdb(exists=True, dimension=768))
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        assert await registry.resolve_embedding_config(config, rebuild=True) is config
        registry._vector_db_service.get_collection_info.assert_not_called()

    async def test_resolution_is_reused_until_a_rebuild_clears_it(self) -> None:
        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(vdb)
        registry.list_managed_collections = AsyncMock(return_value=[
            ManagedCollection("records", "records", 768, "single"),
        ])
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        first = await registry.resolve_embedding_config(config)
        await registry.resolve_embedding_config(config)
        assert first["configuration"]["dimensions"] == 768
        assert vdb.get_collection_info.await_count == 1

        # The rebuild recreates the collection at the configured width; the next
        # resolution in this process must see it without waiting for the TTL.
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=True, dense_dimension=512)
        )
        await registry.recreate_records_collections(512)
        again = await registry.resolve_embedding_config(config)
        assert again["configuration"]["dimensions"] == 512

    async def test_stale_manifest_does_not_pin_a_removed_collection(self) -> None:
        registry = _make_registry()
        registry.list_managed_collections = AsyncMock(return_value=[
            ManagedCollection("records", "records", 768, "single"),
            ManagedCollection("entities", "entities", 1024, "single"),
        ])
        config = {"provider": "ollama", "configuration": {"dimensions": 512}}
        assert await registry.resolve_embedding_config(config) is config
        registry._vector_db_service.get_collection_info.assert_awaited_once_with("records")


# ---------------------------------------------------------------------------
# ensure_collection
# ---------------------------------------------------------------------------


class TestEnsureCollection:
    @pytest.mark.asyncio
    async def test_creates_collection_when_missing(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        registry = _make_registry(vector_db_service=vdb)

        name = await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)

        assert name == "records"
        vdb.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_idempotent_when_collection_already_exists_same_dim(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=True, dense_dimension=768)
        )
        registry = _make_registry(vector_db_service=vdb)

        name = await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)

        assert name == "records"
        vdb.create_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_dimension_mismatch_raises(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=True, dense_dimension=512)
        )
        registry = _make_registry(vector_db_service=vdb)

        with pytest.raises(VectorStoreError):
            await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)

    @pytest.mark.asyncio
    async def test_second_call_uses_existence_cache_not_vector_db(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        registry = _make_registry(vector_db_service=vdb)

        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        vdb.get_collection_info.reset_mock()

        name = await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)

        assert name == "records"
        vdb.get_collection_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_cached_existence_does_not_skip_the_dimension_check(self):
        """A model swap mid-process must not ride the existence cache.

        The cache proves "this collection exists", not "at your width". If a
        hit short-circuited the check, points of the new width would be
        upserted into the old collection until the TTL expired.
        """
        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)

        with pytest.raises(VectorStoreError):
            await registry.ensure_collection(
                RecordContext(org_id="org-1"), embedding_size=1024
            )

    @pytest.mark.asyncio
    async def test_read_path_cache_entry_does_not_satisfy_the_write_path(self):
        """resolve_for_query records existence without a dimension; ensure_collection
        must still verify rather than trust that entry."""
        vdb = _make_vdb(exists=True, dimension=512)
        registry = _make_registry(vector_db_service=vdb)
        await registry.resolve_for_query(QueryContext(org_id="org-1"))
        vdb.get_collection_info.reset_mock()

        with pytest.raises(VectorStoreError):
            await registry.ensure_collection(
                RecordContext(org_id="org-1"), embedding_size=768
            )
        vdb.get_collection_info.assert_awaited()

    @pytest.mark.asyncio
    async def test_concurrent_creation_race_treated_as_success(self):
        """Two callers racing to create the same collection: the loser's
        "already exists" from the vector DB must not surface as an error."""
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        vdb.create_collection = AsyncMock(side_effect=Exception("Collection already exists"))
        registry = _make_registry(vector_db_service=vdb)

        # Re-check after the race loses reports the collection now exists
        # with a matching dimension.
        vdb.get_collection_info.side_effect = [
            VectorCollectionInfo(name="records", exists=False),
            VectorCollectionInfo(name="records", exists=True, dense_dimension=768),
        ]

        name = await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        assert name == "records"

    @pytest.mark.asyncio
    async def test_records_entry_in_manifest(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        registry = _make_registry(vector_db_service=vdb)

        await registry.ensure_collection(
            RecordContext(org_id="org-1", embedding_model="text-embed-3"), embedding_size=768
        )

        managed = await registry.list_managed_collections()
        assert len(managed) == 1
        assert managed[0] == ManagedCollection(
            name="records",
            collection_type="records",
            embedding_dimension=768,
            strategy_name="single",
            embedding_model="text-embed-3",
        )


# ---------------------------------------------------------------------------
# resolve_for_query
# ---------------------------------------------------------------------------


class TestResolveForQuery:
    @pytest.mark.asyncio
    async def test_returns_existing_collections_only(self):
        vdb = AsyncMock()
        vdb.collection_exists = AsyncMock(return_value=True)
        registry = _make_registry(vector_db_service=vdb)

        result = await registry.resolve_for_query(QueryContext(org_id="org-1"))

        assert result == ["records"]

    @pytest.mark.asyncio
    async def test_skips_nonexistent_collection_without_error(self):
        vdb = AsyncMock()
        vdb.collection_exists = AsyncMock(return_value=False)
        registry = _make_registry(vector_db_service=vdb)

        result = await registry.resolve_for_query(QueryContext(org_id="org-1"))

        assert result == []

    @pytest.mark.asyncio
    async def test_a_collection_the_store_could_not_be_asked_about_is_kept(self):
        """Leaving it out would answer "nothing found" for a store that is down; the search itself says it is."""
        vdb = AsyncMock()
        vdb.collection_exists = AsyncMock(side_effect=[Exception("boom"), True])
        registry = _make_registry(vector_db_service=vdb)

        assert await registry.resolve_for_query(QueryContext(org_id="org-1")) == ["records"]
        # A failed check is not remembered as an answer.
        assert await registry.resolve_for_query(QueryContext(org_id="org-1")) == ["records"]
        assert vdb.collection_exists.await_count == 2


# ---------------------------------------------------------------------------
# resolve_delete_scope
# ---------------------------------------------------------------------------


class _DroppingStrategy(SingleCollectionStrategy):
    """Stands in for a future per-connector-type strategy that wants a drop."""

    def __init__(self) -> None:
        self.seen_contexts: list = []

    def resolve_delete_scope(self, ctx):
        self.seen_contexts.append(ctx)
        return DeleteScope(
            action=DeleteAction.DROP_COLLECTION,
            collection_names=["Google Drive Records"],
        )


class TestResolveDeleteScope:
    @pytest.mark.asyncio
    async def test_delegates_to_strategy_and_sanitizes_names(self):
        registry = _make_registry()
        ctx = DeleteContext(org_id="org-1", connector_id="conn-1")

        scope = await registry.resolve_delete_scope(ctx)

        assert scope.action == DeleteAction.FILTERED_DELETE
        assert scope.collection_names == ["records"]
        assert scope.filter_field == "connectorIds"
        assert scope.filter_values == ["conn-1"]

    @pytest.mark.asyncio
    async def test_drop_is_downgraded_when_liveness_is_unproven(self):
        """No probe configured => the flag stays None => never drop.

        Dropping a collection another connector still writes to would delete
        that connector's vectors, so an unproven flag must read as unsafe.
        """
        strategy = _DroppingStrategy()
        registry = _make_registry(strategy=strategy)

        scope = await registry.resolve_delete_scope(
            DeleteContext(org_id="org-1", connector_id="conn-1")
        )

        assert scope.action == DeleteAction.FILTERED_DELETE
        # A drop scope carries no filter; the downgrade must supply one rather
        # than hand the executor a predicate-less delete.
        assert scope.filter_field == "connectorIds"
        assert scope.filter_values == ["conn-1"]
        assert scope.collection_names == ["google_drive_records"]

    @pytest.mark.asyncio
    async def test_drop_is_honoured_when_probe_proves_last_writer(self):
        strategy = _DroppingStrategy()
        probe = AsyncMock(return_value=True)
        registry = _make_registry(strategy=strategy, liveness_probe=probe)

        scope = await registry.resolve_delete_scope(
            DeleteContext(org_id="org-1", connector_id="conn-1")
        )

        assert scope.action == DeleteAction.DROP_COLLECTION
        assert strategy.seen_contexts[-1].is_last_writer_to_collection is True
        # The probe is asked about the sanitized collection the connector writes to.
        assert probe.await_args.args[1] == "records"

    @pytest.mark.asyncio
    async def test_drop_is_downgraded_when_probe_says_not_last_writer(self):
        registry = _make_registry(
            strategy=_DroppingStrategy(), liveness_probe=AsyncMock(return_value=False)
        )

        scope = await registry.resolve_delete_scope(
            DeleteContext(org_id="org-1", connector_id="conn-1")
        )

        assert scope.action == DeleteAction.FILTERED_DELETE

    @pytest.mark.asyncio
    async def test_probe_failure_degrades_to_filtered_delete(self):
        registry = _make_registry(
            strategy=_DroppingStrategy(),
            liveness_probe=AsyncMock(side_effect=Exception("graph down")),
        )

        scope = await registry.resolve_delete_scope(
            DeleteContext(org_id="org-1", connector_id="conn-1")
        )

        assert scope.action == DeleteAction.FILTERED_DELETE

    @pytest.mark.asyncio
    async def test_caller_supplied_flag_is_not_reprobed(self):
        probe = AsyncMock(return_value=False)
        registry = _make_registry(strategy=_DroppingStrategy(), liveness_probe=probe)

        scope = await registry.resolve_delete_scope(
            DeleteContext(
                org_id="org-1", connector_id="conn-1", is_last_writer_to_collection=True
            )
        )

        assert scope.action == DeleteAction.DROP_COLLECTION
        probe.assert_not_awaited()


# ---------------------------------------------------------------------------
# delete_collection
# ---------------------------------------------------------------------------


class TestDeleteCollection:
    @pytest.mark.asyncio
    async def test_drop_is_idempotent_on_missing_collection(self):
        vdb = AsyncMock()
        vdb.delete_collection = AsyncMock(side_effect=Exception("collection not found"))
        registry = _make_registry(vector_db_service=vdb)

        await registry.delete_collection("records")  # must not raise

    @pytest.mark.asyncio
    async def test_drop_reraises_unexpected_errors(self):
        vdb = AsyncMock()
        vdb.delete_collection = AsyncMock(side_effect=Exception("connection refused"))
        registry = _make_registry(vector_db_service=vdb)

        with pytest.raises(Exception, match="connection refused"):
            await registry.delete_collection("records")

    @pytest.mark.asyncio
    async def test_drop_again_is_noop_removes_from_manifest(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        assert len(await registry.list_managed_collections()) == 1

        await registry.delete_collection("records")

        assert await registry.list_managed_collections() == []


# ---------------------------------------------------------------------------
# recreate_records_collections
# ---------------------------------------------------------------------------


class TestRecreateRecordsCollections:
    @pytest.mark.asyncio
    async def test_drops_and_recreates_every_managed_collection(self):
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(
            return_value=VectorCollectionInfo(name="records", exists=False)
        )
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        vdb.create_collection.reset_mock()

        recreated = await registry.recreate_records_collections(records_dimension=1024)

        assert recreated == ["records"]
        vdb.delete_collection.assert_awaited_once_with("records")
        vdb.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_rebuilt_collections_keyword_indexes_are_created_on_disk(self) -> None:
        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=False))
        vdb.existing_payload_indexes = AsyncMock(return_value=frozenset())
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        vdb.create_index.reset_mock()

        await registry.recreate_records_collections(records_dimension=1024)

        schemas = [c.kwargs["field_schema"] for c in vdb.create_index.await_args_list]
        assert schemas and all(s.get("on_disk") is True for s in schemas if s.get("type") == "keyword")

    @pytest.mark.asyncio
    async def test_noop_when_nothing_managed_and_nothing_live(self):
        registry = _make_registry(vector_db_service=_make_vdb(exists=False))
        recreated = await registry.recreate_records_collections(records_dimension=1024)
        assert recreated == []

    @pytest.mark.asyncio
    async def test_adopts_and_rebuilds_a_pre_manifest_collection(self):
        """The upgrade path: a live collection created before the manifest existed.

        The manifest is only written by the indexing write path, so a
        deployment that upgraded into the registry has data and an empty
        manifest. Without adoption the model-change rebuild would drop
        nothing, leave the old-dimension collection in place, and wedge
        indexing on a dimension mismatch forever.
        """
        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(vector_db_service=vdb)
        assert await registry.list_managed_collections() != []

        recreated = await registry.recreate_records_collections(records_dimension=1024)

        assert recreated == ["records"]
        vdb.delete_collection.assert_awaited_once_with("records")
        vdb.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_entity_index_is_left_alone_when_the_manifest_lists_it(self) -> None:
        """An earlier release adopted the entity index into the manifest on
        some deployments. Rebuilt here it stayed empty: the loop that fills it
        had every pass recorded as done."""
        vdb = _make_vdb()
        registry = _make_registry(vector_db_service=vdb)
        entities = ManagedCollection(
            name="entities",
            collection_type="entities",
            embedding_dimension=768,
            strategy_name="single",
        )
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        await registry.manifest_store.record(entities)
        vdb.create_collection.reset_mock()

        recreated = await registry.recreate_records_collections(records_dimension=1024)

        assert recreated == ["records"]
        vdb.delete_collection.assert_awaited_once_with("records")
        assert [
            call.kwargs["collection_name"] for call in vdb.create_collection.await_args_list
        ] == ["records"]
        managed = {e.name: e for e in await registry.list_managed_collections(fresh=True)}
        assert managed["entities"] == entities
        assert managed["records"].embedding_dimension == 1024

    @pytest.mark.asyncio
    async def test_a_manifest_listing_only_the_entity_index_rebuilds_nothing(self) -> None:
        vdb = _make_vdb()
        registry = _make_registry(vector_db_service=vdb)
        await registry.manifest_store.record(
            ManagedCollection(
                name="entities",
                collection_type="entities",
                embedding_dimension=768,
                strategy_name="single",
            )
        )

        assert await registry.recreate_records_collections(records_dimension=1024) == []

        vdb.delete_collection.assert_not_awaited()
        vdb.create_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_unreadable_manifest_fails_the_rebuild(self) -> None:
        """The KV store answers a failed read as "empty". Taken as that, the
        rebuild recreated nothing and reported success, after the cleanup had
        reset every record to be indexed again."""
        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(
            vector_db_service=vdb, config_service=_make_config_service(down=True)
        )

        with pytest.raises(RuntimeError, match="KV store unreachable"):
            await registry.recreate_records_collections(records_dimension=1024)

        vdb.delete_collection.assert_not_awaited()
        vdb.create_collection.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_adoption_probe_fails_the_rebuild(self) -> None:
        """An empty manifest and a vector DB that cannot be asked what it holds
        is not "nothing to rebuild" either."""
        vdb = _make_vdb()
        vdb.get_collection_info = AsyncMock(side_effect=Exception("connection refused"))
        registry = _make_registry(vector_db_service=vdb)

        with pytest.raises(Exception, match="connection refused"):
            await registry.recreate_records_collections(records_dimension=1024)

    @pytest.mark.asyncio
    async def test_an_unreadable_manifest_raises_when_strict(self):
        """The manifest lives in the KV store, and a failed read there answers
        "empty" -- so without strict reaching it, a delete path asking for
        every collection gets [] from an unreadable store and drops mappings
        whose points it never deleted. strict used to cover only the adoption
        probe, which runs after that read and does not see the failure."""
        registry = _make_registry(config_service=_make_config_service(down=True))

        with pytest.raises(RuntimeError):
            await registry.list_managed_collections(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_an_unreadable_manifest_still_reads_as_empty_without_strict(self):
        registry = _make_registry(config_service=_make_config_service(down=True))

        assert await registry.list_managed_collections(fresh=True) == []

    @pytest.mark.asyncio
    async def test_an_unreadable_manifest_raises_for_a_caller_that_asks(self) -> None:
        vdb = _make_vdb(exists=True, dimension=768)
        registry = _make_registry(vector_db_service=vdb, config_service=_make_config_service(down=True))

        with pytest.raises(RuntimeError, match="KV store unreachable"):
            await registry.list_managed_collections(fresh=True, raise_if_unreadable=True)

        vdb.get_collection_info.assert_not_awaited()  # no adoption on a read that failed

    @pytest.mark.asyncio
    async def test_a_malformed_entry_does_not_fail_a_caller_that_asks_only_for_read_failures(self) -> None:
        config = _make_config_service()
        good = ManagedCollection("records", "records", 768, "single", "m")
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", asdict(good))
        await config.set_config(MANIFEST_ENTRY_PREFIX + "other", {"collection_type": "records"})
        registry = _make_registry(config_service=config)

        assert await registry.list_managed_collections(fresh=True, raise_if_unreadable=True) == [good]
        with pytest.raises(ValueError, match="not in the current shape"):
            await registry.list_managed_collections(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_adoption_survives_an_unreachable_vector_db(self):
        vdb = _make_vdb()
        vdb.get_collection_info = AsyncMock(side_effect=Exception("connection refused"))
        registry = _make_registry(vector_db_service=vdb)

        assert await registry.list_managed_collections() == []


class TestAdoptionLeavesTheEntityIndexOut:
    """Adoption runs when the manifest is found empty and used to take every
    collection that existed at that instant, so whether the entity index
    became "managed" (and was dropped by each records rebuild) depended on
    start-up timing."""

    @staticmethod
    def _vdb(*existing: str) -> AsyncMock:
        vdb = AsyncMock()

        async def get_collection_info(collection_name: str) -> VectorCollectionInfo:
            present = collection_name in existing
            return VectorCollectionInfo(
                name=collection_name,
                exists=present,
                dense_dimension=768 if present else None,
            )

        vdb.get_collection_info = AsyncMock(side_effect=get_collection_info)
        return vdb

    @pytest.mark.asyncio
    async def test_only_the_records_collection_is_adopted(self) -> None:
        registry = _make_registry(vector_db_service=self._vdb("records", "entities"))

        managed = await registry.list_managed_collections(fresh=True)

        assert [(e.name, e.collection_type) for e in managed] == [("records", "records")]

    @pytest.mark.asyncio
    async def test_an_entity_index_on_its_own_is_not_adopted(self) -> None:
        registry = _make_registry(vector_db_service=self._vdb("entities"))

        assert await registry.list_managed_collections(fresh=True) == []

    @pytest.mark.asyncio
    async def test_a_rebuild_after_adoption_leaves_the_entity_index(self) -> None:
        vdb = self._vdb("records", "entities")
        registry = _make_registry(vector_db_service=vdb)

        recreated = await registry.recreate_records_collections(records_dimension=1024)

        assert recreated == ["records"]
        vdb.delete_collection.assert_awaited_once_with("records")


class TestAdoptionAfterAFailedReadKeepsTheModel:
    """A non-strict listing answers a store that failed as an empty manifest, and adoption followed it. Once the store
    answered again, adoption wrote an entry that names no model over the one that named the collection's model: on a
    Private install every search of the collection was then refused as built by another model."""

    MODEL = "BAAI/bge-m3"

    async def _world(self, *, legacy: bool) -> CollectionRegistry:
        config = _make_config_service()
        stored = asdict(ManagedCollection("records", "records", 1024, "single", self.MODEL))
        if legacy:  # an earlier release's whole-map value, under no key of the collection's own
            await config.set_config(MANIFEST_CONFIG_KEY, {"records": stored})
        else:
            await config.set_config(MANIFEST_ENTRY_PREFIX + "records", stored)
        reads = config.get_config.side_effect
        failures = [ConnectionError("the configuration store did not answer in time")]

        async def get_config(key, *args, **kwargs):  # noqa: ANN202
            if key == MANIFEST_CONFIG_KEY and failures:  # one read fails; the store answers again after it
                raise failures.pop()
            return await reads(key, *args, **kwargs)

        config.get_config.side_effect = get_config
        vdb = _make_vdb(exists=True, dimension=1024)

        async def holding_points(name):  # noqa: ANN202
            present = name == "records"
            return VectorCollectionInfo(name, exists=present, dense_dimension=1024 if present else None, points_count=235 * present)

        vdb.get_collection_info.side_effect = holding_points
        return _make_registry(vector_db_service=vdb, config_service=config)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("legacy", [False, True], ids=["own-entry", "whole-map-entry"])
    async def test_the_entry_keeps_its_model_and_search_is_served(self, legacy, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        registry = await self._world(legacy=legacy)

        await registry.list_managed_collections(fresh=True)

        registry._logger.warning.assert_not_called()  # the adoption ran to the end, and found the entry there
        entry = await registry._manifest_store.get("records", fresh=True, raise_if_unreadable=True)
        assert entry.embedding_model == self.MODEL
        assert await registry.resolve_for_query(QueryContext(org_id="org-1", embedding_model=self.MODEL)) == ["records"]


@pytest.mark.parametrize("legacy", [False, True], ids=["own-entry", "whole-map-entry"])
class TestAnUnreadableEntryThatNamesItsModel:
    """The entry has no dimension, so it cannot be read as an entry, but it says which model built the collection."""

    MODEL = "BAAI/bge-m3"
    OTHER = "BAAI/bge-large-en-v1.5"

    async def _world(self, legacy: bool, *, points: int = 235):  # noqa: ANN202
        config = _make_config_service()
        damaged = {"name": "records", "embedding_model": self.MODEL}
        if legacy:
            await config.set_config(MANIFEST_CONFIG_KEY, {"records": damaged})
        else:
            await config.set_config(MANIFEST_ENTRY_PREFIX + "records", damaged)
        vdb = _make_vdb(exists=True, dimension=1024)
        vdb.get_collection_info.side_effect = None
        vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=points)
        return _make_registry(vector_db_service=vdb, config_service=config)

    @staticmethod
    def _ctx(model: str) -> RecordContext:
        return RecordContext(org_id="org-1", embedding_model=model)

    @pytest.mark.asyncio
    async def test_the_same_model_searches_and_its_write_replaces_the_entry(self, legacy, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        registry = await self._world(legacy)
        query = QueryContext(org_id="org-1", embedding_model=self.MODEL)
        assert await registry.resolve_for_query(query) == ["records"]

        assert await registry.ensure_collection(self._ctx(self.MODEL), 1024) == "records"

        entries = await registry._manifest_store.list(fresh=True, strict=True)  # raises while the damaged value counts
        assert entries == [ManagedCollection("records", "records", 1024, "single", self.MODEL)]
        assert registry._manifest_store.kept() == {}
        assert await registry.resolve_for_query(query) == ["records"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", [None, "cpu"], ids=["no-mode", "cpu-mode"])
    async def test_another_model_is_refused_and_the_entry_stays(self, legacy, mode, monkeypatch) -> None:
        if mode:
            monkeypatch.setenv("PIPESHUB_AI_MODE", mode)
        else:
            monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
        registry = await self._world(legacy)
        for refused in (
            lambda: registry.ensure_collection(self._ctx(self.OTHER), 1024),
            lambda: registry.check_writer_model("records", self.OTHER),
            lambda: registry.resolve_for_query(QueryContext(org_id="org-1", embedding_model=self.OTHER)),
        ):
            with pytest.raises(EmbedderMismatchError) as raised:
                await refused()
            assert not isinstance(raised.value, EmbedderLabelMissingError)  # the model is known, so its label is not missing
        await registry._manifest_store.get("records", fresh=True)
        assert registry._manifest_store.kept()["records"].embedding_model == self.MODEL

    @pytest.mark.asyncio
    async def test_an_empty_collection_is_relabelled_for_another_model(self, legacy, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        registry = await self._world(legacy, points=0)
        await registry.ensure_collection(self._ctx(self.OTHER), 1024)
        entry = await registry._manifest_store.get("records", fresh=True)
        assert entry.embedding_model == self.OTHER

    @pytest.mark.asyncio
    async def test_deleting_the_collection_removes_the_entry(self, legacy) -> None:
        registry = await self._world(legacy)
        await registry._manifest_store.forget("records")
        assert await registry._manifest_store.list(fresh=True, strict=True) == []
        assert registry._manifest_store.kept() == {}

    @pytest.mark.asyncio
    async def test_a_write_for_another_collection_type_is_refused(self, legacy) -> None:
        store = (await self._world(legacy))._manifest_store
        with pytest.raises(ManifestConflictError):
            await store.record(ManagedCollection("records", "memory", 1024, "single", self.MODEL))
        assert store.kept()["records"].embedding_model == self.MODEL

    @pytest.mark.asyncio
    @pytest.mark.parametrize("readable", [False, True], ids=["unreadable", "readable"])
    async def test_a_model_recorded_after_the_check_is_not_overwritten(self, legacy, readable, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        registry = await self._world(legacy)
        if readable:
            await registry._manifest_store.record(ManagedCollection("records", "records", 1024, "single", self.MODEL))
        theirs = ManagedCollection("records", "records", 1024, "single", self.OTHER)
        epochs = registry._pins().epochs
        read = epochs.bound_model
        raced = []

        async def recorded_meanwhile(name: str) -> str | None:
            bound = await read(name)
            if not raced:
                raced.append(name)
                other = CollectionManifestStore(registry._manifest_store.config_service, MagicMock())
                await other.record(theirs)
            return bound

        monkeypatch.setattr(epochs, "bound_model", recorded_meanwhile)
        monkeypatch.setattr(registry, "_pins", lambda: MagicMock(epochs=epochs))
        with pytest.raises(EmbedderMismatchError):
            await registry._record_in_manifest("records", self._ctx(self.MODEL), 1024)
        assert raced and await registry._manifest_store.list(fresh=True, strict=True) == [theirs]


@pytest.mark.asyncio
@pytest.mark.parametrize("points", [0, 5], ids=["still-empty", "already-written"])
async def test_the_second_of_two_first_writers_is_judged_by_the_entry_of_the_first(monkeypatch: pytest.MonkeyPatch, points: int) -> None:
    """Both saw a collection without an entry. The first recorded its model, and maybe wrote a vector, before the second recorded."""
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    config = _make_config_service()
    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info.side_effect = None
    vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=0)
    registry = _make_registry(vector_db_service=vdb, config_service=config)
    first = ManagedCollection("records", "records", 1024, "single", "BAAI/bge-m3")
    epochs = registry._pins().epochs
    read = epochs.bound_model
    raced = []

    async def recorded_meanwhile(name: str) -> str | None:
        bound = await read(name)
        if not raced:
            raced.append(name)
            await CollectionManifestStore(config, MagicMock()).record(first)
            vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=points)
        return bound

    monkeypatch.setattr(epochs, "bound_model", recorded_meanwhile)
    begun = []
    begin = epochs.begin_reset

    async def begin_reset(name: str, model: str) -> object:
        begun.append(model)
        return await begin(name, model)

    monkeypatch.setattr(epochs, "begin_reset", begin_reset)
    monkeypatch.setattr(registry, "_pins", lambda: MagicMock(epochs=epochs))
    second = RecordContext(org_id="org-1", embedding_model="BAAI/bge-large-en-v1.5")
    if points:
        with pytest.raises(EmbedderMismatchError):
            await registry._record_in_manifest("records", second, 1024)
        assert await registry._manifest_store.list(fresh=True, strict=True) == [first]
    else:  # an empty collection is relabelled, but in a new epoch, so a batch of the first is not kept under the new label
        await registry._record_in_manifest("records", second, 1024)
        assert begun == ["BAAI/bge-large-en-v1.5"]
    assert raced


@pytest.mark.asyncio
async def test_an_entry_that_names_no_model_is_replaced_by_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    config = _make_config_service()
    await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records"})
    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info.side_effect = None
    vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=0)
    registry = _make_registry(vector_db_service=vdb, config_service=config)
    await registry._record_in_manifest("records", RecordContext(org_id="org-1", embedding_model="BAAI/bge-m3"), 1024)
    entries = await registry._manifest_store.list(fresh=True, strict=True)
    assert entries == [ManagedCollection("records", "records", 1024, "single", "BAAI/bge-m3")]


@pytest.mark.asyncio
async def test_two_writers_over_an_entry_that_names_no_model_never_both_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each reads the malformed entry before the other writes: the one that loses is judged by the other's entry, so it
    relabels the empty collection in a new epoch instead of writing over it."""
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    config = _make_config_service()
    await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records"})
    read = config.get_config.side_effect

    async def read_in_turns(*args: object, **kwargs: object) -> object:
        await asyncio.sleep(0)
        return await read(*args, **kwargs)

    config.get_config.side_effect = read_in_turns
    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info.side_effect = None
    vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=0)
    registries = [_make_registry(vector_db_service=vdb, config_service=config) for _ in range(2)]
    epochs = type(registries[0]._pins().epochs)
    begin = epochs.begin_reset
    begun = []

    async def begin_reset(self: object, name: str, model: str) -> object:
        begun.append(model)
        return await begin(self, name, model)

    monkeypatch.setattr(epochs, "begin_reset", begin_reset)
    models = ["BAAI/bge-m3", "BAAI/bge-large-en-v1.5"]
    await asyncio.gather(*(
        registry._record_in_manifest("records", RecordContext(org_id="org-1", embedding_model=model), 1024)
        for registry, model in zip(registries, models, strict=True)
    ))
    assert len(begun) == 1
    entries = await registries[0]._manifest_store.list(fresh=True, strict=True)
    assert [entry.embedding_model for entry in entries] == begun


@pytest.mark.asyncio
async def test_an_entry_whose_model_is_not_a_name_is_refused_without_an_error_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    config = _make_config_service()
    entry = asdict(ManagedCollection("records", "records", 1024, "single"))
    await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {**entry, "embedding_model": {"name": "BAAI/bge-m3"}})
    vdb = _make_vdb(exists=True, dimension=1024)
    vdb.get_collection_info.side_effect = None
    vdb.get_collection_info.return_value = VectorCollectionInfo("records", exists=True, dense_dimension=1024, points_count=5)
    registry = _make_registry(vector_db_service=vdb, config_service=config)
    with pytest.raises(EmbedderMismatchError):
        await registry.resolve_for_query(QueryContext(org_id="org-1", embedding_model="BAAI/bge-m3"))


class TestSearchingEveryCollectionOfAType:
    """One collection per connector type, with no connector types given: the manifest alone says what to search."""

    MODEL = "BAAI/bge-m3"

    async def _registry(self, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
        from app.services.vector_db.strategies.per_connector_type import (
            PerConnectorTypeStrategy,
        )

        monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
        config = _make_config_service()
        for name, payload in {
            "slack_records": {"name": "slack_records", "embedding_model": self.MODEL},
            "drive_records": {"collection_type": "records", "embedding_model": self.MODEL},
            "slack_entities": {"name": "slack_entities", "embedding_model": "BAAI/bge-large-en-v1.5"},
        }.items():
            await config.set_config(MANIFEST_ENTRY_PREFIX + name, payload)
        vdb = _make_vdb(exists=True, dimension=1024)
        vdb.collection_exists = AsyncMock(return_value=True)
        registry = _make_registry(vector_db_service=vdb, config_service=config)
        registry._strategy = PerConnectorTypeStrategy()
        return registry

    @pytest.mark.asyncio
    async def test_unreadable_entries_that_name_their_model_are_searched(self, monkeypatch) -> None:
        registry = await self._registry(monkeypatch)
        # slack_entities is another type, of another model: it is neither searched nor compared.
        found = await registry.resolve_for_query(QueryContext(org_id="org-1", embedding_model=self.MODEL))
        assert sorted(found) == ["drive_records", "slack_records"]

    @pytest.mark.asyncio
    async def test_a_search_with_another_model_is_refused(self, monkeypatch) -> None:
        registry = await self._registry(monkeypatch)
        with pytest.raises(EmbedderMismatchError):
            await registry.resolve_for_query(QueryContext(org_id="org-1", embedding_model="BAAI/bge-large-en-v1.5"))


# ---------------------------------------------------------------------------
# Provider collection-count advisory
# ---------------------------------------------------------------------------


class TestAdvisoryCeiling:
    """A soft guideline (shard budgets, per-index memory), not a hard limit.

    It is reached gradually as connectors are added, so refusing to create the
    collection would fail indexing for whichever record happened to arrive at
    the boundary. Warn, and keep the data flowing.
    """

    def _registry_with_ceiling(self, vdb, ceiling):
        from app.services.vector_db.collection_manifest import CollectionManifestStore
        from app.services.vector_db.strategies.per_connector_type import (
            PerConnectorTypeStrategy,
        )

        logger = MagicMock()
        return (
            CollectionRegistry(
                vector_db_service=vdb,
                strategy=PerConnectorTypeStrategy(),
                collection_config_factory=lambda size: CollectionConfig(
                    embedding_size=size
                ),
                manifest_store=CollectionManifestStore(_make_config_service(), MagicMock()),
                logger=logger,
                max_collections_advisory=ceiling,
            ),
            logger,
        )

    @pytest.mark.asyncio
    async def test_warns_when_a_new_collection_crosses_the_ceiling(self):
        registry, logger = self._registry_with_ceiling(_make_vdb(), ceiling=1)

        await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="SLACK"), 1024
        )
        await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="JIRA"), 1024
        )

        assert any(
            "recommends" in str(c) for c in logger.warning.call_args_list
        ), logger.warning.call_args_list

    @pytest.mark.asyncio
    async def test_creates_the_collection_anyway(self):
        vdb = _make_vdb()
        registry, _ = self._registry_with_ceiling(vdb, ceiling=1)

        await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="SLACK"), 1024
        )
        name = await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="JIRA"), 1024
        )

        assert name == "jira_records"

    @pytest.mark.asyncio
    async def test_stays_quiet_below_the_ceiling(self):
        registry, logger = self._registry_with_ceiling(_make_vdb(), ceiling=100)

        await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="SLACK"), 1024
        )

        assert not any(
            "recommends" in str(c) for c in logger.warning.call_args_list
        )

    @pytest.mark.asyncio
    async def test_no_ceiling_configured_never_warns(self):
        registry, logger = self._registry_with_ceiling(_make_vdb(), ceiling=None)

        await registry.ensure_collection(
            RecordContext(org_id="o", connector_name="SLACK"), 1024
        )

        assert not any(
            "recommends" in str(c) for c in logger.warning.call_args_list
        )


class TestARejectedManifestWriteIsRetried:
    """record() raises when the store rejects the manifest write. The retry only
    records if ensure_collection runs record() again -- but it marked the
    existence cache *before* record(), so a retry inside the cache TTL hit
    matches_dimension and returned without recording. The retried message then
    stored points in a collection the manifest does not list, and a collection
    that received nothing after the TTL was never recorded at all.
    """

    @staticmethod
    def _registry(vdb):
        from app.services.vector_db.collection_manifest import MANIFEST_ENTRY_PREFIX

        stored: dict = {}
        state = {"reject_next_write": True}

        async def get_config(key, default=None, raise_on_error=False, use_cache=False) -> object:
            return stored.get(key, default)

        async def set_config(key, value, **_) -> bool:
            if state["reject_next_write"]:
                state["reject_next_write"] = False
                return False  # what set_config answers on a store failure
            stored[key] = value
            return True

        async def create_config_if_absent(key, value, **_) -> bool:
            if state["reject_next_write"]:
                state["reject_next_write"] = False
                raise ConnectionError("the store rejected the write")  # create-if-absent raises on a store failure
            if key in stored:
                return False
            stored[key] = value
            return True

        svc = MagicMock()
        svc.get_config = AsyncMock(side_effect=get_config)
        svc.set_config = AsyncMock(side_effect=set_config)
        bridge_cas(svc)
        svc.create_config_if_absent = AsyncMock(side_effect=create_config_if_absent)
        svc.list_keys_in_directory = AsyncMock(side_effect=lambda d: [k for k in stored if k.startswith(d)])
        return _make_registry(vector_db_service=vdb, config_service=svc), stored, MANIFEST_ENTRY_PREFIX + "records"

    @pytest.mark.asyncio
    async def test_retry_records_an_existing_collection_after_a_rejected_write(self):
        registry, stored, key = self._registry(_make_vdb(exists=True, dimension=1024))
        ctx = RecordContext(org_id="org-1")

        with pytest.raises(ConnectionError):
            await registry.ensure_collection(ctx, embedding_size=1024)
        await registry.ensure_collection(ctx, embedding_size=1024)  # the retry, inside the TTL

        assert key in stored, "the retry did not record the collection"

    @pytest.mark.asyncio
    async def test_retry_records_a_new_collection_after_a_rejected_write(self):
        registry, stored, key = self._registry(_make_vdb(exists=False))
        ctx = RecordContext(org_id="org-1")

        with pytest.raises(ConnectionError):
            await registry.ensure_collection(ctx, embedding_size=1024)
        await registry.ensure_collection(ctx, embedding_size=1024)

        assert key in stored, "the retry did not record the collection"


# ---------------------------------------------------------------------------
# fence_ready
# ---------------------------------------------------------------------------


class TestFenceReady:
    @staticmethod
    def _vdb(fail_fence: list[bool]) -> AsyncMock:
        vdb = _make_vdb(exists=True, dimension=8)

        async def create_index(collection_name, field_name, field_schema) -> None:
            if field_name in (CONTENT_REV_FIELD, EMBED_KEY_FIELD) and fail_fence[0]:
                raise RuntimeError("Unknown field")

        vdb.create_index = AsyncMock(side_effect=create_index)
        return vdb

    @pytest.mark.asyncio
    async def test_not_ready_when_a_fence_index_failed_and_ready_after_a_later_success(self) -> None:
        import asyncio

        fail = [True]
        vdb = self._vdb(fail)
        made: set[str] = set()
        create = vdb.create_index.side_effect

        async def create_and_note(collection_name, field_name, field_schema) -> None:
            await create(collection_name, field_name, field_schema)
            made.add(field_name)

        vdb.create_index.side_effect = create_and_note
        vdb.existing_payload_indexes = AsyncMock(side_effect=lambda name, fields: frozenset(made & set(fields)))
        registry = _make_registry(vector_db_service=vdb)
        now = [0.0]
        registry._index_retry._clock = lambda: now[0]
        ctx = RecordContext(org_id="org-1")

        await registry.ensure_collection(ctx, embedding_size=8)
        assert registry.fence_ready("records") is False

        fail[0] = False
        vdb.create_index.reset_mock()
        await registry.ensure_collection(ctx, embedding_size=8)  # inside the backoff: not tried again
        assert vdb.create_index.await_count == 0 and not registry._index_retries
        now[0] = 61.0
        await registry.ensure_collection(ctx, embedding_size=8)  # due: retried beside the write, only what is missing
        await asyncio.gather(*list(registry._index_retries.values()))
        assert registry.fence_ready("records") is True
        assert {c.kwargs["field_name"] for c in vdb.create_index.await_args_list} == {
            "metadata.contentRev", "metadata.embedKey",
        }

    @pytest.mark.asyncio
    async def test_a_duplicate_field_counts_as_indexed(self) -> None:
        vdb = _make_vdb(exists=True, dimension=8)
        vdb.create_index = AsyncMock(side_effect=RuntimeError("Index already exists"))
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=8)
        assert registry.fence_ready("records") is True

    def test_a_collection_never_seen_is_ready(self) -> None:
        assert _make_registry().fence_ready("records") is True


# ---------------------------------------------------------------------------
# The drop moves the epoch again once the delete has returned
# ---------------------------------------------------------------------------


class TestDropMovesTheEpochTwice:
    @staticmethod
    async def _registry_with_collection(vdb):  # noqa: ANN205
        registry = _make_registry(vector_db_service=vdb)
        await registry.ensure_collection(RecordContext(org_id="org-1"), embedding_size=768)
        vdb.create_collection.reset_mock()
        return registry

    @pytest.mark.asyncio
    async def test_a_writer_that_began_during_the_delete_can_no_longer_confirm(self) -> None:
        from app.services.vector_db.collection_epoch import CollectionEpochs

        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=False))
        registry = await self._registry_with_collection(vdb)
        epochs = registry._pins().epochs
        captured: dict = {}

        async def delete(name):  # noqa: ANN202
            captured["fence"] = await epochs.capture(name)  # accepted under the first reset's token, while the delete runs

        vdb.delete_collection = AsyncMock(side_effect=delete)
        calls: list[str] = []
        real = CollectionEpochs.begin_reset

        async def counting(self, collection):  # noqa: ANN202
            calls.append("begin")
            return await real(self, collection)

        with patch.object(CollectionEpochs, "begin_reset", counting):
            await registry.recreate_records_collections(records_dimension=1024)
        assert calls == ["begin", "begin"]
        assert await epochs.moved(captured["fence"])  # fails its confirmation and the record-end check

    @pytest.mark.asyncio
    async def test_a_second_epoch_that_fails_twice_is_made_the_third_time(self) -> None:
        from app.services.vector_db import collection_registry as module
        from app.services.vector_db.collection_epoch import CollectionEpochs

        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=False))
        registry = await self._registry_with_collection(vdb)
        real, state = CollectionEpochs.begin_reset, {"n": 0}

        async def flaky(self, collection):  # noqa: ANN202
            state["n"] += 1
            if state["n"] in (2, 3):
                raise RuntimeError("kv down")
            return await real(self, collection)

        with patch.object(CollectionEpochs, "begin_reset", flaky), patch.object(module, "_SECOND_RESET_WAITS", (0.0, 0.0)):
            assert await registry.recreate_records_collections(records_dimension=1024) == ["records"]
        assert state["n"] == 4
        vdb.create_collection.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_second_epoch_that_cannot_be_made_confirms_the_first_reset_and_raises_before_recreating(self) -> None:
        from app.services.vector_db import collection_registry as module
        from app.services.vector_db.collection_epoch import CollectionEpochs

        vdb = AsyncMock()
        vdb.get_collection_info = AsyncMock(return_value=VectorCollectionInfo(name="records", exists=False))
        registry = await self._registry_with_collection(vdb)
        real, state = CollectionEpochs.begin_reset, {"n": 0}
        confirmed: list = []
        real_confirm = CollectionEpochs.confirm_reset

        async def failing_after_first(self, collection):  # noqa: ANN202
            state["n"] += 1
            if state["n"] > 1:
                raise RuntimeError("kv down")
            return await real(self, collection)

        async def confirm(self, ticket):  # noqa: ANN202
            confirmed.append(ticket)
            return await real_confirm(self, ticket)

        with patch.object(CollectionEpochs, "begin_reset", failing_after_first), patch.object(
            CollectionEpochs, "confirm_reset", confirm
        ), patch.object(module, "_SECOND_RESET_WAITS", (0.0, 0.0)):
            with pytest.raises(RuntimeError, match="kv down"):
                await registry.recreate_records_collections(records_dimension=1024)
        assert state["n"] == 4  # the first, then three attempts at the second
        assert len(confirmed) == 1  # the drop did happen: its reset is confirmed, so its old token is retired
        vdb.create_collection.assert_not_awaited()  # not created over a cleanup that is reported failed; the next writer creates it


class TestAMemoryDropFollowsTheKeysNotTheNames:
    """The drop of the memory collections acts on what the manifest lists; no other collection goes with it."""

    ENTITIES = asdict(ManagedCollection("entities", "entities", 1024, "single", None))

    async def _dropped(self, key: str, value: dict) -> tuple[list[str], bool]:
        """What a drop deleted, and whether it refused, with ``value`` stored under ``key`` beside the entity index."""
        config = _make_config_service()
        await config.set_config(MANIFEST_ENTRY_PREFIX + "entities", dict(self.ENTITIES))
        await config.set_config(MANIFEST_ENTRY_PREFIX + key, value)
        vdb = _make_vdb(exists=True, dimension=1024, name=key)
        refused = False
        try:
            await _make_registry(vector_db_service=vdb, config_service=config).drop_memory_collections()
        except ValueError:
            refused = True
        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "entities") == self.ENTITIES
        return [call.args[0] for call in vdb.delete_collection.await_args_list], refused

    @pytest.mark.asyncio
    async def test_an_entry_that_names_another_collection_stops_it(self) -> None:
        value = asdict(ManagedCollection("entities", "memory", 1024, "single", None))
        assert await self._dropped("memory", value) == ([], True)

    @pytest.mark.asyncio
    async def test_with_a_model_the_entry_is_rebuilt_as_its_keys_and_only_memory_goes(self) -> None:
        value = asdict(ManagedCollection("entities", "memory", 1024, "single", "BAAI/bge-m3"))
        assert await self._dropped("memory", value) == (["memory"], False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["memory", "entities"])
    async def test_an_entry_of_a_type_this_release_does_not_know_stops_it(self, name) -> None:
        value = asdict(ManagedCollection(name, "future_type", 1024, "single", "BAAI/bge-m3"))
        assert await self._dropped("memory", value) == ([], True)

    @pytest.mark.asyncio
    async def test_an_entry_that_gives_the_type_to_another_collection_stops_it(self) -> None:
        value = asdict(ManagedCollection("records", "memory", 1024, "single", "BAAI/bge-m3"))
        assert await self._dropped("records", value) == ([], True)

    @pytest.mark.asyncio
    async def test_the_memory_collection_itself_is_dropped(self) -> None:
        value = asdict(ManagedCollection("memory", "memory", 1024, "single", "BAAI/bge-m3"))
        assert await self._dropped("memory", value) == (["memory"], False)


class TestAKeptEntryIsRebuiltWithItsModel:
    """An entry the manifest cannot read but that names its model is kept, and strict readers refuse while it is there.
    The registry rebuilds it, with that model and the collection's width, on its next listing (a strict caller's
    included), so it never blocks deletes, rebuilds and model changes for good, and nobody has to edit the store."""

    MODEL = "BAAI/bge-m3"
    DAMAGED = {"name": "records", "embedding_model": "BAAI/bge-m3"}  # no dimension: this release cannot read it

    async def _world(self, *, exists: bool = True):  # noqa: ANN202
        config = _make_config_service()
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", dict(self.DAMAGED))
        vdb = _make_vdb(exists=exists, dimension=1024)
        return _make_registry(vector_db_service=vdb, config_service=config), config

    @pytest.mark.asyncio
    @pytest.mark.parametrize("strict", [False, True], ids=["periodic-listing", "strict-reader"])
    async def test_a_listing_rebuilds_it(self, strict) -> None:
        registry, _config = await self._world()

        managed = await registry.list_managed_collections(fresh=True, strict=strict)

        assert [(m.name, m.collection_type, m.embedding_model, m.embedding_dimension) for m in managed] == [
            ("records", "records", self.MODEL, 1024)
        ]
        assert await registry._manifest_store.list(fresh=True, strict=True) == managed
        assert registry._manifest_store.kept() == {}

    @pytest.mark.asyncio
    async def test_without_its_collection_a_strict_reader_still_refuses(self) -> None:
        registry, config = await self._world(exists=False)

        with pytest.raises(ValueError):
            await registry.list_managed_collections(fresh=True, strict=True)
        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "records") == self.DAMAGED

    @pytest.mark.asyncio
    async def test_a_value_written_since_the_read_is_not_replaced(self) -> None:
        registry, config = await self._world()
        writer = {"name": "records", "collection_type": "records", "embedding_dimension": 768,
                  "strategy_name": "single", "embedding_model": self.MODEL}
        width = registry._existing_dimension

        async def writer_lands_first(name):  # noqa: ANN202
            await config.set_config(MANIFEST_ENTRY_PREFIX + "records", dict(writer))  # after the listing read the value
            return await width(name)

        registry._existing_dimension = writer_lands_first
        await registry.list_managed_collections(fresh=True)

        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "records") == writer


class TestAKeptEntryRebuildLeavesTheRestAlone:
    """What a rebuild of a kept entry must not do: hide other unreadable content from a strict reader, change the
    strategy the entry names, or probe the vector store on every listing."""

    MODEL = "BAAI/bge-m3"

    @pytest.mark.asyncio
    async def test_a_strict_reader_still_refuses_on_other_unreadable_content_and_both_values_stay(self) -> None:
        config = _make_config_service()
        damaged = {"name": "records", "embedding_model": self.MODEL}
        junk = {"name": "other", "junk": 1}  # unreadable and names no model
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", dict(damaged))
        await config.set_config(MANIFEST_ENTRY_PREFIX + "other", dict(junk))
        registry = _make_registry(vector_db_service=_make_vdb(exists=True, dimension=1024), config_service=config)

        with pytest.raises(ValueError):
            await registry.list_managed_collections(fresh=True, strict=True)  # an org erase must not skip "other"
        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "other") == junk
        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "records") == damaged

    @pytest.mark.asyncio
    async def test_the_strategy_the_entry_names_is_kept(self) -> None:
        config = _make_config_service()
        await config.set_config(
            MANIFEST_ENTRY_PREFIX + "records",
            {"name": "records", "embedding_model": self.MODEL, "strategy_name": "per_connector_type"},
        )
        registry = _make_registry(vector_db_service=_make_vdb(exists=True, dimension=1024), config_service=config)

        managed = await registry.list_managed_collections(fresh=True)

        assert [(m.name, m.strategy_name) for m in managed] == [("records", "per_connector_type")]

    @pytest.mark.asyncio
    async def test_a_kept_entry_that_cannot_be_rebuilt_is_probed_once_per_retry_period(self) -> None:
        config = _make_config_service()
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records", "embedding_model": self.MODEL})
        # A readable entry too, so the listing is not empty and adoption (which probes on its own) does not run.
        await config.set_config(MANIFEST_ENTRY_PREFIX + "entities", {
            "name": "entities", "collection_type": "entities", "embedding_dimension": 1024, "strategy_name": "single",
        })
        vdb = _make_vdb(exists=False)  # the kept entry's collection is gone: nothing to rebuild it from
        registry = _make_registry(vector_db_service=vdb, config_service=config)

        for _ in range(4):
            await registry.list_managed_collections(fresh=True)
        assert vdb.get_collection_info.await_count == 1
        with pytest.raises(ValueError):
            await registry.list_managed_collections(fresh=True, strict=True)  # a strict caller always tries
        assert vdb.get_collection_info.await_count == 2

    @pytest.mark.asyncio
    async def test_a_periodic_rebuild_leaves_other_unreadable_content_for_strict_readers(self) -> None:
        config = _make_config_service()
        junk = {"name": "other_records", "junk": 1}  # unreadable and names no model
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records", "embedding_model": self.MODEL})
        await config.set_config(MANIFEST_ENTRY_PREFIX + "other_records", dict(junk))
        await config.set_config(MANIFEST_ENTRY_PREFIX + "entities", {
            "name": "entities", "collection_type": "entities", "embedding_dimension": 1024, "strategy_name": "single",
        })
        registry = _make_registry(vector_db_service=_make_vdb(exists=True, dimension=1024), config_service=config)

        await registry.list_managed_collections(fresh=True)  # the rebuild of "records" runs here

        assert (await registry._manifest_store.get("records", fresh=True)).embedding_model == self.MODEL
        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "other_records") == junk
        with pytest.raises(ValueError):
            await registry.list_managed_collections(fresh=True, strict=True)

    @pytest.mark.asyncio
    async def test_a_type_the_entry_names_but_this_release_does_not_know_is_not_rebuilt(self) -> None:
        config = _make_config_service()
        stored = {"name": "archive_records", "collection_type": "future_type", "embedding_model": self.MODEL}
        await config.set_config(MANIFEST_ENTRY_PREFIX + "archive_records", dict(stored))
        registry = _make_registry(
            vector_db_service=_make_vdb(exists=True, dimension=1024, name="archive_records"), config_service=config
        )

        await registry.list_managed_collections(fresh=True)

        assert await config.get_config(MANIFEST_ENTRY_PREFIX + "archive_records") == stored
        assert registry._manifest_store.kept()["archive_records"].collection_type == ""


class TestAKeptEntryRebuildFailureAndRetry:
    MODEL = "BAAI/bge-m3"

    @pytest.mark.asyncio
    async def test_a_failed_rebuild_is_one_text_free_failure_line_and_the_listing_goes_on(self, caplog) -> None:
        config = _make_config_service()
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records", "embedding_model": self.MODEL})
        vdb = _make_vdb(exists=True, dimension=1024)
        vdb.get_collection_info.side_effect = ConnectionError("vector store at 10.0.0.9 refused SENTINEL-7")
        registry = _make_registry(vector_db_service=vdb, config_service=config)
        registry._logger = logging.getLogger("test.registry.kept_rebuild")

        with caplog.at_level(logging.DEBUG, logger="test.registry.kept_rebuild"):
            await registry.list_managed_collections(fresh=True)

        failure_line(
            caplog.records, "vector.manifest.entry_rebuild_failed", "unavailable", logging.WARNING, "SENTINEL-7", "10.0.0.9"
        )
        assert_text_free(caplog.records, "SENTINEL-7", "10.0.0.9")  # nor in any other line of the same listing

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cause", "error_class", "level"),
        [
            ("our-bug", "internal", logging.ERROR),
            ("grpc-unavailable", "unavailable", logging.WARNING),
        ],
        ids=["our-bug", "qdrant-grpc-unavailable"],
    )
    async def test_a_failed_rebuild_logs_at_its_failure_class_level(self, caplog, cause, error_class, level) -> None:
        if cause == "our-bug":
            cause = TypeError("a bug of ours at 10.0.0.9 SENTINEL-8")
        else:
            grpc = pytest.importorskip("grpc")
            cause = grpc.aio.AioRpcError(grpc.StatusCode.UNAVAILABLE, details="connect to 10.0.0.9:6334 SENTINEL-8")
        config = _make_config_service()
        await config.set_config(MANIFEST_ENTRY_PREFIX + "records", {"name": "records", "embedding_model": self.MODEL})
        vdb = _make_vdb(exists=True, dimension=1024)
        vdb.get_collection_info.side_effect = cause
        registry = _make_registry(vector_db_service=vdb, config_service=config)
        registry._logger = logging.getLogger("test.registry.kept_rebuild_level")

        with caplog.at_level(logging.DEBUG, logger="test.registry.kept_rebuild_level"):
            await registry.list_managed_collections(fresh=True)

        failure_line(caplog.records, "vector.manifest.entry_rebuild_failed", error_class, level, "SENTINEL-8", "10.0.0.9")
        assert_text_free(caplog.records, "SENTINEL-8", "10.0.0.9")

    @pytest.mark.asyncio
    async def test_after_a_rebuild_a_new_damaged_value_is_rebuilt_without_waiting(self) -> None:
        config = _make_config_service()
        key = MANIFEST_ENTRY_PREFIX + "records"
        await config.set_config(key, {"name": "records", "embedding_model": self.MODEL})
        registry = _make_registry(vector_db_service=_make_vdb(exists=True, dimension=1024), config_service=config)
        await registry.list_managed_collections(fresh=True)
        assert (await registry._manifest_store.get("records", fresh=True)).embedding_dimension == 1024

        await config.set_config(key, {"name": "records", "embedding_model": self.MODEL, "damaged": True})
        await registry.list_managed_collections(fresh=True)  # within the retry period, but nothing failed before

        assert (await registry._manifest_store.get("records", fresh=True)).embedding_dimension == 1024



class TestTheAdoptionProbeFailureLine:
    @pytest.mark.asyncio
    async def test_one_text_free_line_for_repeated_listings_of_an_empty_manifest(self, caplog) -> None:
        vdb = _make_vdb()
        vdb.get_collection_info.side_effect = ConnectionError("vector store at 10.0.0.9 refused SENTINEL-9")
        registry = _make_registry(vector_db_service=vdb, config_service=_make_config_service())  # an empty manifest
        registry._logger = logging.getLogger("test.registry.adoption_probe")

        with caplog.at_level(logging.DEBUG, logger="test.registry.adoption_probe"):
            assert await registry.list_managed_collections(fresh=True) == []
            assert await registry.list_managed_collections(fresh=True) == []  # probed again, not logged again

        failure_line(
            caplog.records, "vector.manifest.adoption_probe_failed", "unavailable", logging.WARNING, "SENTINEL-9", "10.0.0.9"
        )
        assert vdb.get_collection_info.await_count == 2
