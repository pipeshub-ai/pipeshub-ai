import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.config.constants.arangodb import (
    CollectionNames,
    EntityOrigin,
    EntityRelations,
    ProgressStatus,
)
from app.connectors.core.base.data_store.data_store import TransactionStore
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.exceptions.graph_db_exceptions import TaxonomyNodeGoneError
from app.models.blocks import SemanticMetadata
from app.models.entities import EntityRecord, EntityType, EntityTypeCategory
from app.modules.entity_resolution.keys import taxonomy_node_key
from app.modules.entity_resolution.models import (
    CATEGORY,
    LANGUAGE,
    ORGANIZATION,
    SUBCATEGORY_1,
    SUBCATEGORY_2,
    SUBCATEGORY_3,
    TOPIC,
    EntityResolution,
    TaxonomyKind,
)
from app.modules.entity_resolution.normalizer import display_form, normalize_name
from app.modules.entity_resolution.organizations import searchable_organizations
from app.modules.indexing.derived_data import hold_text, text_of
from app.modules.transformers.transformer import TransformContext, Transformer
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.taxonomy import edge_spellings
from app.utils.error_class import error_text
from app.utils.time_conversion import get_epoch_timestamp_in_ms

# Fields an edge read returns that are not edge properties to write back.
_EDGE_READ_ONLY_FIELDS = frozenset({"_from", "_to", "_key", "_id", "_rev", "name"})
# Tries of one record's write when a taxonomy node it links is deleted under it: each of the
# record's nodes can go once, one after the other.
_NODE_GONE_ATTEMPTS = 10


@dataclass
class _TaxonomyNode:
    """A taxonomy node this record links to, however it was resolved."""

    key: str
    name: str
    # None on the legacy path so edges written with the resolver off are
    # unchanged; the resolver always supplies the raw extracted spelling.
    extracted_name: Optional[str] = None
    level: Optional[str] = None
    aliases: List[str] = field(default_factory=list)
    # Every spelling of this record that resolved to the node, first one first.
    extracted_names: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _EdgePlan:
    """What ``_apply_edges`` writes for one edge collection of a record."""

    collection: str
    label: str
    creates: list[dict]
    stale: list[dict]


def _text(record: object) -> str | None:
    return text_of(getattr(record, "connector_name", None), getattr(record, "external_revision_id", None))


class GraphDBTransformer(Transformer):
    def __init__(self, graph_provider: IGraphDBProvider, logger) -> None:
        super().__init__()
        self.logger = logger
        self.graph_provider = graph_provider
        self.graph_data_store = GraphDataStore(logger, graph_provider)

    @staticmethod
    def resolution_of(ctx: TransformContext) -> EntityResolution | None:
        """The apply-mode resolution ``EntityResolver`` attached to ``ctx``, if any."""
        resolution = getattr(ctx, "entity_resolution", None)
        return resolution if isinstance(resolution, EntityResolution) else None

    async def apply(self, ctx: TransformContext) -> List[EntityRecord]:
        """Persist semantic metadata to the graph and update extractionStatus.

        Returns a list of :class:`EntityRecord` objects for every entity that
        was referenced (created or reused) during this run.  The caller
        (:meth:`SinkOrchestrator.enrich`) uses these to sync entities to the
        vector store.

        ``indexingStatus`` is intentionally **not** touched here — that is set
        by :meth:`SinkOrchestrator.index` (via ``_update_indexing_status``)
        *before* this method is called.  Keeping the two statuses independent
        allows the index phase to complete and make the document searchable
        before enrichment runs.
        """
        record = ctx.record
        metadata = record.semantic_metadata
        virtual_record_id = record.virtual_record_id
        record_id = record.id

        if metadata is None:
            skip_reason = getattr(ctx, "extraction_skip_reason", None)
            skip_reason = skip_reason if isinstance(skip_reason, str) and skip_reason else None
            try:
                async with self.graph_data_store.transaction() as tx_store:
                    timestamp = get_epoch_timestamp_in_ms()
                    # Only update extractionStatus — indexingStatus was already
                    # set to COMPLETED by SinkOrchestrator.index().
                    status_doc: dict[str, Any] = {
                        "id": record_id,
                        # Skipped by configuration (no model set up) is not a failure.
                        "extractionStatus": (
                            ProgressStatus.SKIPPED.value
                            if skip_reason
                            else ProgressStatus.FAILED.value
                        ),
                        "lastExtractionTimestamp": timestamp,
                        # Kept through enrichment for stale recovery to age; enrichment has ended.
                        "processingStartedAt": None,
                        "isDirty": False,
                        "virtualRecordId": virtual_record_id,
                    }
                    if skip_reason:
                        status_doc["reason"] = skip_reason
                    self.logger.debug(
                        "Upserting extraction status for document"
                    )
                    # batch_update_nodes returns bool only (not updated docs): True if all
                    # nodes matched, False if any record was missing (see provider warning log).
                    success = await tx_store.batch_update_nodes(
                        [status_doc], CollectionNames.RECORDS.value
                    )
                    if not success:
                        self.logger.warning(
                            "Failed to update indexing status for record %s - record may not exist",
                            record_id,
                        )
                        return []
                    record.extraction_status = status_doc["extractionStatus"]
            except Exception as e:
                self.logger.error(f"Error saving metadata to graph database: {error_text(e)}")
                raise
            return []
        else:
            is_vlm_ocr_processed = getattr(record, 'is_vlm_ocr_processed', False)
            resolution = self.resolution_of(ctx)
            text = _text(record)
            result = await self.save_metadata_to_db(
                record_id, metadata, virtual_record_id, is_vlm_ocr_processed,
                resolution=resolution, **({"text": text} if text is not None else {}),
            )
            record.extraction_status = ProgressStatus.COMPLETED.value
            if resolution is not None:
                result.extend(await self.link_organizations(record, resolution))
            return result

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _node_key(doc: Dict) -> str | None:
        """Extract the node key from a document returned by the graph provider."""
        key = doc.get("_key") or doc.get("id")
        return str(key) if key else None

    def _org_filters(self, org_id: str) -> dict[str, str]:
        """Fields that keep name lookups inside the record's org. None here:
        departments and legacy taxonomy nodes carry no orgId in a single-org
        deployment. A subclass that keeps them per org returns the org."""
        return {}

    async def _find_or_create_node(
        self,
        tx_store,
        collection: str,
        filter_field: str,
        filter_value: str,
        org_filters: Optional[dict[str, str]] = None,
    ) -> str | None:
        """
        Look up a node by a single field (and *org_filters*); create it if it
        does not exist. Returns the node key, or None when every match has no key.
        """
        scope = org_filters or {}
        results = await tx_store.get_nodes_by_filters(
            collection, {filter_field: filter_value, **scope}, raise_on_error=True
        )
        if results:
            # A Neo4j node written without an `id` property comes back with no
            # key; an edge to it would point at "<collection>/None".
            key = next((k for k in map(self._node_key, results) if k), None)
            if key is None:
                self.logger.warning(
                    "%s node(s) matching %s=%r have no key; not linking to them",
                    collection, filter_field, filter_value,
                )
            return key

        new_key = str(uuid.uuid4())
        await tx_store.batch_upsert_nodes(
            [{"id": new_key, "name": filter_value, **scope}],
            collection,
        )
        return new_key

    async def _resolve_taxonomy_node(
        self,
        tx_store,
        kind: TaxonomyKind,
        name: str,
        resolution: Optional[EntityResolution],
        org_filters: Optional[dict[str, str]] = None,
    ) -> _TaxonomyNode | None:
        """The node ``name`` links to in ``kind``'s collection.

        With a resolution from ``EntityResolver`` (apply mode) the canonical
        node is used; ``_write_canonical_nodes`` already created it and added
        this record's aliases. Only without a resolution does the legacy
        exact-name lookup run, scoped by *org_filters*; it returns None when
        the name matches only nodes without a key.
        """
        if resolution is None:
            key = await self._find_or_create_node(
                tx_store, kind.collection, "name", name, org_filters
            )
            if key is None:
                return None
            return _TaxonomyNode(key=key, name=name, level=kind.level)

        entry = resolution.get(kind.collection, name)
        if entry is None:
            # The resolver looked up every metadata name, so a miss is a
            # keying bug; the per-org node is still the right target.
            self.logger.warning(
                "entity_resolution: a %s name is missing from the resolution; "
                "linking its per-org node", kind.collection,
            )
            normalized = normalize_name(name)
            key = taxonomy_node_key(resolution.org_id, kind.collection, normalized)
            # Through the provider, not the transaction, for the same reason as
            # _write_canonical_nodes.
            await self.graph_data_store.graph_provider.create_taxonomy_node_if_absent(
                kind.collection,
                {
                    "id": key,
                    "name": display_form(name),
                    "normalizedName": normalized,
                    "orgId": resolution.org_id,
                    "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                },
            )
            return _TaxonomyNode(
                key=key, name=display_form(name), extracted_name=name, level=kind.level,
                extracted_names=[name],
            )

        return _TaxonomyNode(
            key=entry.key,
            name=entry.name,
            extracted_name=entry.extracted_name,
            level=kind.level,
            aliases=list(entry.aliases),
            extracted_names=list(dict.fromkeys(entry.extracted_names)) or [entry.extracted_name],
        )

    async def _write_canonical_nodes(self, resolution: EntityResolution, *, all_nodes: bool = False) -> None:
        """Create this record's new canonical nodes (``all_nodes``: also the ones it
        found, one of which has been deleted since) and add its new aliases,
        before the record's transaction opens.

        Both writes are idempotent and shared by every record that resolves
        the same name. Inside two open ArangoDB stream transactions, two
        records inserting the same deterministic key conflict (errorNum 1200)
        and one enrichment fails; outside, the second insert is a no-op.
        """
        provider = self.graph_data_store.graph_provider
        for entity in resolution.entries.values():
            if entity.kind is ORGANIZATION:
                continue  # link_organizations
            collection = entity.kind.collection
            if entity.is_new or all_nodes:
                await provider.create_taxonomy_node_if_absent(
                    collection,
                    {
                        "id": entity.key,
                        "name": entity.name,
                        "normalizedName": entity.normalized,
                        "orgId": resolution.org_id,
                        "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                    },
                )
            # A node made again has lost the aliases it had.
            aliases = list(dict.fromkeys([*entity.aliases, *entity.new_aliases])) if all_nodes else list(entity.new_aliases)
            if aliases:
                try:
                    await provider.add_taxonomy_aliases(
                        collection,
                        entity.key,
                        aliases,
                        [normalize_name(alias) for alias in aliases],
                        org_id=resolution.org_id,
                    )
                except Exception as exc:
                    # An alias only saves a later model call; losing the
                    # record's taxonomy over it would cost far more.
                    self.logger.warning(
                        "entity_resolution: aliases not recorded for %s/%s: %s",
                        collection, entity.key, error_text(exc),
                    )

    async def link_organizations(self, record: object, resolution: EntityResolution) -> list[EntityRecord]:
        """Replace the record's EXTRACTED links to the organisations it names,
        after its transaction: a connector's INFERRED links are left alone.
        Returns the points of those now searchable.

        Kept out of the record's transaction and never raised: the edge type
        and the organisation key are new, and an older pod's strict schema
        rejects them during a rolling deploy; the record's taxonomy must not
        be lost over that. A re-extraction writes them again.
        """
        # None is unknown (a fallback summary names nothing): keep the existing links.
        if getattr(getattr(record, "semantic_metadata", None), "organizations", []) is None:
            return []
        provider = self.graph_data_store.graph_provider
        org_id = resolution.org_id
        record_id = getattr(record, "id", "")
        entities = [e for e in resolution.entries.values() if e.kind is ORGANIZATION]
        try:
            now = get_epoch_timestamp_in_ms()
            for entity in entities:
                if entity.is_new:
                    await provider.create_organization_if_absent(
                        org_id, {"id": entity.key, "name": entity.name, "normalizedName": entity.normalized},
                    )
            links = [
                {
                    "_from": f"{CollectionNames.RECORDS.value}/{record_id}",
                    "_to": f"{CollectionNames.ORGS.value}/{entity.key}",
                    "edgeType": EntityRelations.MENTIONS.value,
                    "origin": EntityOrigin.EXTRACTED.value,
                    "source": "extraction",
                    "extractedName": entity.extracted_name,
                    "createdAtTimestamp": now,
                    "updatedAtTimestamp": now,
                }
                for entity in entities
            ]
            text = _text(record)

            async def replace_links(tx_store: TransactionStore) -> None:
                if text is not None:
                    await hold_text(tx_store, record_id, text)
                await tx_store.replace_record_entity_relations(
                    record_id, [CollectionNames.ORGS.value], EntityOrigin.EXTRACTED.value, links,
                )

            # One replace, run again when another writer holds the record: a conflict only logged here would leave the
            # old links until the record's content changes.
            if text is None:
                await self.graph_data_store.execute_idempotent_in_transaction(replace_links)
            else:  # the text is held until the links are written
                await self.graph_data_store.execute_idempotent_in_transaction(replace_links, explicit=True)
            if not entities:
                return []
            searchable = await searchable_organizations(provider, org_id, [e.key for e in entities])
        except Exception as exc:
            self.logger.warning(
                "entity_resolution: organisations of record %s not linked (%d): %s",
                record_id, len(entities), error_text(exc),
            )
            return []
        points = [
            EntityRecord.for_linked(
                EntityType.ORGANIZATION, entity.key, entity.name, org_id,
                getattr(record, "connector_id", None), getattr(record, "record_group_id", None),
            )
            for entity in entities if entity.key in searchable
        ]
        if not points:
            return []
        # An organisation that just crossed the threshold has no point yet to
        # merge into, so its membership comes from every record naming it.
        try:
            membership = await provider.get_taxonomy_entity_membership(
                [{"id": p.entity_id, "type": EntityType.ORGANIZATION.value} for p in points], org_id,
            )
        except Exception as exc:
            self.logger.warning("entity_resolution: organisation membership not read for record %s: %s", record_id, error_text(exc))
            return points
        out = []
        for point in points:
            reach = membership.get((EntityType.ORGANIZATION.value, point.entity_id)) or {}
            out.append(point.model_copy(update={
                "connector_ids": sorted({*point.connector_ids, *(c for c in reach.get("connectorIds") or [] if c)}),
                "record_group_ids": sorted({*point.record_group_ids, *(g for g in reach.get("recordGroupIds") or [] if g)}),
            }))
        return out

    @classmethod
    def _department_for_org(cls, nodes: list[dict] | None, org_id: str) -> dict | None:
        """The org's own department of that name, else the global one; never
        another org's. Ties go to the lowest key, not to row order."""
        usable = [n for n in nodes or [] if n.get("orgId") in (org_id, None) and cls._node_key(n)]
        if not usable:
            return None
        return min(usable, key=lambda n: (n.get("orgId") is None, cls._node_key(n)))

    @staticmethod
    def _primary_category(metadata: SemanticMetadata) -> str | None:
        # An empty category used to create a node named ""; it is skipped,
        # and the subcategory chain hangs off it, so it goes too.
        return next(
            (c for c in (metadata.categories or []) if isinstance(c, str) and c.strip()),
            None,
        )

    async def _write_hierarchy_edges(
        self, metadata: SemanticMetadata, resolution: EntityResolution,
    ) -> None:
        """Link the record's subcategory chain before its transaction opens.

        The edges are shared by every record with the chain; written inside
        each record's transaction, two records that both found no edge each
        inserted one (ArangoDB) or deadlocked on the nodes (Neo4j).
        """
        primary = self._primary_category(metadata)
        if not primary:
            return
        parent = await self._resolve_taxonomy_node(None, CATEGORY, primary, resolution)
        provider = self.graph_data_store.graph_provider
        levels = (
            (SUBCATEGORY_1, metadata.sub_category_level_1),
            (SUBCATEGORY_2, metadata.sub_category_level_2),
            (SUBCATEGORY_3, metadata.sub_category_level_3),
        )
        for kind, name in levels:
            if not name:
                break
            child = await self._resolve_taxonomy_node(None, kind, name, resolution)
            await provider.ensure_taxonomy_hierarchy_edge(kind.collection, child.key, parent.key)
            parent = child

    @staticmethod
    def _taxonomy_entity_record(
        node: _TaxonomyNode,
        entity_type: EntityType,
        org_id: str,
        connector_ids: List[str],
        record_group_ids: List[str],
    ) -> EntityRecord:
        return EntityRecord(
            entity_id=node.key,
            entity_type=entity_type,
            name=node.name,
            org_id=org_id,
            aliases=list(node.aliases),
            level=node.level,
            type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
            connector_ids=connector_ids,
            record_group_ids=record_group_ids,
        )

    @staticmethod
    def _spelling_fields(spellings: list[str] | None) -> dict[str, object]:
        if not spellings:
            return {}
        return {"extractedName": spellings[0], "extractedNames": list(spellings)}

    @classmethod
    def _respelled_edge(
        cls, existing: dict, record_id: str, to_full: str, spellings: list[str] | None,
    ) -> dict | None:
        """The existing edge with this record's spellings, or ``None`` when it
        has nothing to gain.

        An edge that records no spelling (copied by an earlier release) gets
        them all. One that records some keeps them, first one first, and
        gains the record's other spellings. A lone ``extractedName`` written
        before the ``extractedNames`` list existed is left as it is when the
        record has a single spelling: the edge keeps the spelling it was first
        written with."""
        wanted = cls._spelling_fields(spellings)
        if not wanted:
            return None
        recorded = edge_spellings(existing.get("extractedName"), existing.get("extractedNames"))
        if recorded:
            if not existing.get("extractedNames") and len(spellings or []) < 2:
                return None
            known = {normalize_name(name) for name in recorded}
            merged = recorded + [name for name in spellings if normalize_name(name) not in known]
            if len(merged) == len(recorded):
                return None
            wanted = cls._spelling_fields(merged)
        to_collection, to_id = to_full.split("/", 1)
        kept = {k: v for k, v in existing.items() if k not in _EDGE_READ_ONLY_FIELDS}
        return {
            **kept,
            "from_id": record_id,
            "from_collection": CollectionNames.RECORDS.value,
            "to_id": to_id,
            "to_collection": to_collection,
            **wanted,
        }

    async def _reconcile_edges(
        self,
        tx_store,
        record_id: str,
        record_from: str,
        edge_collection: str,
        new_tos: Dict[str, str],
        label: str,
        extracted_names: dict[str, list[str]] | None = None,
    ) -> None:
        """Create the record's new edges in ``edge_collection`` and delete its stale ones (``_plan_edges``, then ``_apply_edges``)."""
        plan = await self._plan_edges(tx_store, record_id, record_from, edge_collection, new_tos, label, extracted_names)
        await self._apply_edges(tx_store, record_id, [plan])

    async def _plan_edges(
        self,
        tx_store: TransactionStore,
        record_id: str,
        record_from: str,
        edge_collection: str,
        new_tos: dict[str, str],
        label: str,
        extracted_names: dict[str, list[str]] | None = None,
    ) -> _EdgePlan:
        """
        Generic reconciliation, reads only: the new edges to create and the stale ones to delete.

        Args:
            tx_store: Transaction store (handles transaction passing automatically)
            record_id: record key (for logging)
            record_from: full from-id, e.g. "records/<key>"
            edge_collection: the edge collection name
            new_tos: mapping of full-to-id -> human-readable name
            label: label for log messages (e.g. "department")
            extracted_names: optional full-to-id -> the raw extracted strings,
                stored as ``extractedNames`` (and the first as
                ``extractedName``) on the edge so a merge can be undone per
                record later and the record's own spellings can be read back.
                An existing edge that records no spelling gets them, keeping
                its other properties; one that does keeps its own.
        """
        # 1. Fetch existing edges for this record
        # A failed read must not look like "no edges": every new link would be
        # re-created and none of the stale ones removed, outside any retry.
        existing_edges = await tx_store.get_edges_from_node_with_target_name(
            record_from, edge_collection, raise_on_error=True
        )
        self.logger.debug("%d existing %s edges for record %s", len(existing_edges), label, record_id)
        existing_by_to: Dict[str, Dict] = {e["_to"]: e for e in existing_edges}

        # 2. Create edges that are new (in new but not in existing)
        edges_to_create: List[Dict] = []
        sorted_new_targets = sorted(
            new_tos.items(),
            key=lambda item: item[1],
        )
        for to_full, _name in sorted_new_targets:
            if to_full not in existing_by_to:
                to_collection, to_id = to_full.split("/", 1)
                edge = {
                    "from_id": record_id,
                    "from_collection": CollectionNames.RECORDS.value,
                    "to_id": to_id,
                    "to_collection": to_collection,
                    "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                }
                edge.update(self._spelling_fields((extracted_names or {}).get(to_full)))
                edges_to_create.append(edge)
                self.logger.debug("Creating %s edge: %s -> %s", label, record_id, to_full)
            else:
                respelled = self._respelled_edge(
                    existing_by_to[to_full], record_id, to_full, (extracted_names or {}).get(to_full),
                )
                if respelled is not None:
                    edges_to_create.append(respelled)
        # 3. Delete edges that are stale (in existing but not in new)
        stale_tos = [
            to_full for to_full in existing_by_to
            if to_full not in new_tos
        ]
        stale_tos = sorted(
            stale_tos,
            key=lambda to_full: existing_by_to[to_full]["name"],
        )
        from_collection, from_id = record_from.split("/", 1)
        stale_edges = []
        for to_full in stale_tos:
            to_collection, to_id = to_full.split("/", 1)
            stale_edges.append(
                {
                    "from_id": from_id,
                    "from_collection": from_collection,
                    "to_id": to_id,
                    "to_collection": to_collection,
                }
            )
        return _EdgePlan(edge_collection, label, edges_to_create, stale_edges)

    async def _apply_edges(self, tx_store: TransactionStore, record_id: str, plans: list[_EdgePlan]) -> None:
        """Write ``plans`` in order, each collection's creates before its deletes."""
        for plan in plans:
            if plan.creates:
                await tx_store.batch_create_edges(plan.creates, plan.collection)
            if plan.stale:
                deleted_count = await tx_store.batch_delete_edges(plan.stale, plan.collection)
                for edge in plan.stale:
                    self.logger.debug(f"Deleted stale {plan.label} edge: {record_id} -> {edge['to_collection']}/{edge['to_id']}")
                self.logger.debug(
                    f"Deleted {deleted_count} stale {plan.label} edges for record {record_id}"
                )

    # ------------------------------------------------------------------
    # main persistence logic
    # ------------------------------------------------------------------

    async def save_metadata_to_db(
        self,
        record_id: str,
        metadata: SemanticMetadata,
        virtual_record_id: str,
        is_vlm_ocr_processed: bool = False,
        *,
        resolution: Optional[EntityResolution] = None,
        write_status: bool = True,
        text: str | None = None,
    ) -> List[EntityRecord]:
        """
        Extract metadata from a document and create department relationships.
        Uses reconciliation logic: fetch existing edges, compare with new, create new ones, delete stale ones.

        A field that is ``None`` is unknown (a fallback summary carries only the
        summary) and leaves that field's existing edges untouched; an empty list
        is a known "none" and removes them. A record with no category keeps its
        category edges for the same reason.

        ``write_status`` False leaves ``extractionStatus`` to the caller: the
        classify stage writes it only while the record is still on the
        revision it classified (``write_taxonomy``).

        ``resolution`` (apply-mode output of ``EntityResolver``) maps each
        metadata name to its canonical per-org node; without it every name
        is looked up by exact spelling as before.

        ``text`` (``derived_data.text_of``) is the pushed text ``metadata`` was read from: with it nothing is written, and
        ``RevisionSuperseded`` raised, once the record holds another one.

        Returns a list of :class:`EntityRecord` objects representing all
        entity nodes referenced during this call (newly created or reused).
        The caller uses these to sync entities to the vector store.
        """
        self.logger.debug("Saving metadata to graph database")
        attempt = 1
        while True:
            if resolution is not None:
                await self._write_canonical_nodes(resolution, all_nodes=attempt > 1)
                await self._write_hierarchy_edges(metadata, resolution)
            # Records sharing taxonomy nodes collide on them (Neo4j deadlocks,
            # ArangoDB errorNum 1200); the write below re-reads the record's edges
            # and writes only the difference, so it is safe to run again.
            try:
                return await self.graph_data_store.execute_idempotent_in_transaction(
                    self._write_record_metadata,
                    record_id, metadata, virtual_record_id,
                    is_vlm_ocr_processed=is_vlm_ocr_processed, resolution=resolution,
                    write_status=write_status, **({"text": text, "explicit": True} if text is not None else {}),
                )
            except TaxonomyNodeGoneError:
                # The delete of a connector takes the nodes only its records linked: one this
                # record had found went before the link to it was written. It is written again.
                if attempt >= _NODE_GONE_ATTEMPTS:
                    raise
                attempt += 1

    async def write_taxonomy(
        self,
        record_id: str,
        metadata: SemanticMetadata,
        *,
        resolution: EntityResolution | None = None,
        text: str | None = None,
    ) -> list[EntityRecord]:
        """Reconcile the record's taxonomy edges only; the caller owns ``extractionStatus``.

        The classify stage's entry point: the same write as ``save_metadata_to_db``,
        canonical nodes and aliases from ``resolution`` included. Returns the
        entities touched, for the entity vector store.
        """
        return await self.save_metadata_to_db(
            record_id, metadata, None, resolution=resolution, write_status=False, text=text,
        )

    async def clear_classification(self, record_id: str) -> None:
        """Remove what a classification with no result would: the record's department, category, language and topic
        edges (the same reconciliation the writer runs, with nothing to keep) and its EXTRACTED organisation links.

        Organisation links are deleted directly: ``link_organizations`` returns before its delete when the summary names
        none (unknown), which would leave them. INFERRED links and ones a connector wrote are untouched. Every step is
        idempotent, so a failed run is repeated whole.
        """
        await self.graph_data_store.execute_idempotent_in_transaction(
            self._clear_classification_edges, record_id,
        )
        await self.graph_data_store.execute_idempotent_in_transaction(
            lambda tx_store: tx_store.delete_record_entity_relations(
                record_id, CollectionNames.ORGS.value, EntityOrigin.EXTRACTED.value,
            ),
        )

    async def _clear_classification_edges(self, tx_store: TransactionStore, record_id: str) -> None:
        record_from = f"{CollectionNames.RECORDS.value}/{record_id}"
        for collection, label in (
            (CollectionNames.BELONGS_TO_DEPARTMENT.value, "department"),
            (CollectionNames.BELONGS_TO_CATEGORY.value, "category"),
            (CollectionNames.BELONGS_TO_LANGUAGE.value, "language"),
            (CollectionNames.BELONGS_TO_TOPIC.value, "topic"),
        ):
            await self._reconcile_edges(tx_store, record_id, record_from, collection, {}, label)

    async def _write_record_metadata(
        self,
        tx_store: TransactionStore,
        record_id: str,
        metadata: SemanticMetadata,
        virtual_record_id: str,
        *,
        is_vlm_ocr_processed: bool,
        resolution: EntityResolution | None,
        write_status: bool = True,
        text: str | None = None,
    ) -> list[EntityRecord]:
        """One attempt at the record's graph write, inside ``tx_store``."""
        await hold_text(tx_store, record_id, text)
        touched_entities: list[EntityRecord] = []
        try:
            # Retrieve the document content from graph database
            record = await tx_store.get_record_by_key(
                record_id
            )

            if record is None:
                self.logger.error(f"Record {record_id} not found in database")
                raise Exception(f"Record {record_id} not found in database")

            # Use orgId stored on the record node for entity metadata
            org_id_placeholder = record.get("orgId", "")
            org_filters = self._org_filters(org_id_placeholder)
            connector_ids_placeholder = (
                [record["connectorId"]] if record.get("connectorId") else []
            )
            record_group_ids_placeholder = (
                [record["recordGroupId"]] if record.get("recordGroupId") else []
            )

            record_from = f"{CollectionNames.RECORDS.value}/{record_id}"
            # Every read first, the edge writes last: on Neo4j a new or deleted edge locks its shared taxonomy node until
            # commit, so each graph call made after it is time other records linking that node wait.
            dept_plan = cat_plan = lang_plan = topic_plan = None
            inter_category_edges: list[dict] = []

            # --- Reconcile department edges ---
            new_dept_tos: Dict[str, str] = {}
            for department in metadata.departments or []:
                results = await tx_store.get_nodes_by_filters(
                    CollectionNames.DEPARTMENTS.value,
                    {"departmentName": department, **org_filters},
                    raise_on_error=True,
                )
                chosen = self._department_for_org(results, org_id_placeholder)
                if chosen:
                    dept_key = self._node_key(chosen)
                    dept_to = f"{CollectionNames.DEPARTMENTS.value}/{dept_key}"
                    new_dept_tos[dept_to] = department
                    touched_entities.append(EntityRecord(
                        entity_id=dept_key,
                        entity_type=EntityType.DEPARTMENT,
                        name=department,
                        org_id=org_id_placeholder,
                        type_category=EntityTypeCategory.GENERIC_SCHEMA_FREE,
                        connector_ids=connector_ids_placeholder,
                        record_group_ids=record_group_ids_placeholder,
                    ))
                else:
                    self.logger.warning(f"No department found for: {department}")

            if metadata.departments is not None:
                dept_plan = await self._plan_edges(
                    tx_store, record_id, record_from,
                    CollectionNames.BELONGS_TO_DEPARTMENT.value, new_dept_tos, "department",
                )

            # --- Reconcile category edges ---
            new_cat_tos: Dict[str, str] = {}
            cat_extracted: dict[str, list[str]] = {}

            primary_category = self._primary_category(metadata)
            category_key: Optional[str] = None
            if primary_category:
                category_node = await self._resolve_taxonomy_node(
                    tx_store, CATEGORY, primary_category, resolution, org_filters
                )
            else:
                category_node = None
                self.logger.warning("No category extracted for record %s", record_id)
            if category_node is not None:
                category_key = category_node.key
                cat_to = f"{CollectionNames.CATEGORIES.value}/{category_node.key}"
                new_cat_tos[cat_to] = category_node.name
                if category_node.extracted_names:
                    cat_extracted[cat_to] = category_node.extracted_names
                touched_entities.append(self._taxonomy_entity_record(
                    category_node, EntityType.CATEGORY, org_id_placeholder,
                    connector_ids_placeholder, record_group_ids_placeholder,
                ))

            # Handle subcategories
            async def handle_subcategory(
                name: str, kind: TaxonomyKind, parent_key: str, parent_collection: str
            ) -> str | None:
                collection_name = kind.collection
                node = await self._resolve_taxonomy_node(
                    tx_store, kind, name, resolution, org_filters
                )
                if node is None:
                    return None
                key = node.key

                sub_to = f"{collection_name}/{key}"
                new_cat_tos[sub_to] = node.name
                if node.extracted_names:
                    cat_extracted[sub_to] = node.extracted_names
                touched_entities.append(self._taxonomy_entity_record(
                    node, EntityType.SUBCATEGORY, org_id_placeholder,
                    connector_ids_placeholder, record_group_ids_placeholder,
                ))

                # With a resolution the chain was linked before the transaction
                # (_write_hierarchy_edges). Without one, create the hierarchy
                # relationship only when it does not already exist: skipping
                # the write for existing edges avoids the UPSERT UPDATE branch
                # that takes a write lock on a shared row (ArangoDB errorNum
                # 1200 under concurrent indexing load).
                if parent_key and resolution is None:
                    existing_edge = await tx_store.get_edge(
                        key, collection_name,
                        parent_key, parent_collection,
                        CollectionNames.INTER_CATEGORY_RELATIONS.value,
                    )
                    if existing_edge is None:
                        inter_category_edges.append({
                            "from_id": key,
                            "from_collection": collection_name,
                            "to_id": parent_key,
                            "to_collection": parent_collection,
                            "createdAtTimestamp": get_epoch_timestamp_in_ms(),
                        })
                return key

            # Process subcategories
            sub1_key: Optional[str] = None
            sub2_key: Optional[str] = None
            if metadata.sub_category_level_1 and category_key:
                sub1_key = await handle_subcategory(
                    metadata.sub_category_level_1, SUBCATEGORY_1,
                    category_key, CollectionNames.CATEGORIES.value,
                )
            if metadata.sub_category_level_2 and sub1_key:
                sub2_key = await handle_subcategory(
                    metadata.sub_category_level_2, SUBCATEGORY_2,
                    sub1_key, CollectionNames.SUBCATEGORIES1.value,
                )
            if metadata.sub_category_level_3 and sub2_key:
                await handle_subcategory(
                    metadata.sub_category_level_3, SUBCATEGORY_3,
                    sub2_key, CollectionNames.SUBCATEGORIES2.value,
                )

            if primary_category:
                cat_plan = await self._plan_edges(
                    tx_store, record_id, record_from,
                    CollectionNames.BELONGS_TO_CATEGORY.value, new_cat_tos, "category", extracted_names=cat_extracted,
                )

            # --- Reconcile language edges ---
            new_lang_tos: Dict[str, str] = {}
            lang_extracted: dict[str, list[str]] = {}
            for language in metadata.languages or []:
                if not isinstance(language, str) or not language.strip():
                    continue
                lang_node = await self._resolve_taxonomy_node(
                    tx_store, LANGUAGE, language, resolution, org_filters
                )
                if lang_node is None:
                    continue
                lang_to = f"{CollectionNames.LANGUAGES.value}/{lang_node.key}"
                new_lang_tos[lang_to] = lang_node.name
                if lang_node.extracted_names:
                    lang_extracted[lang_to] = lang_node.extracted_names
                touched_entities.append(self._taxonomy_entity_record(
                    lang_node, EntityType.LANGUAGE, org_id_placeholder,
                    connector_ids_placeholder, record_group_ids_placeholder,
                ))

            if metadata.languages is not None:
                lang_plan = await self._plan_edges(
                    tx_store, record_id, record_from,
                    CollectionNames.BELONGS_TO_LANGUAGE.value, new_lang_tos, "language", extracted_names=lang_extracted,
                )

            # --- Reconcile topic edges ---
            new_topic_tos: Dict[str, str] = {}
            topic_extracted: dict[str, list[str]] = {}
            for topic in metadata.topics or []:
                if not isinstance(topic, str) or not topic.strip():
                    continue
                topic_node = await self._resolve_taxonomy_node(
                    tx_store, TOPIC, topic, resolution, org_filters
                )
                if topic_node is None:
                    continue
                topic_to = f"{CollectionNames.TOPICS.value}/{topic_node.key}"
                new_topic_tos[topic_to] = topic_node.name
                if topic_node.extracted_names:
                    topic_extracted[topic_to] = topic_node.extracted_names
                touched_entities.append(self._taxonomy_entity_record(
                    topic_node, EntityType.TOPIC, org_id_placeholder,
                    connector_ids_placeholder, record_group_ids_placeholder,
                ))

            if metadata.topics is not None:
                topic_plan = await self._plan_edges(
                    tx_store, record_id, record_from,
                    CollectionNames.BELONGS_TO_TOPIC.value, new_topic_tos, "topic", extracted_names=topic_extracted,
                )

            # Before any edge write, so nothing is linked to a record that is gone. In a real transaction the lock lasts to the
            # commit: a delete of the record waits for it (and then removes these edges too) or has already removed the record, and
            # then nothing here is written. Where each statement commits alone (NEO4J_EXPLICIT_TRANSACTIONS false) the lock lasts
            # only its own statement, so this check finds a record that is already gone but does not hold a later delete off.
            # ArangoDB keeps an edge whose record is gone, PostgreSQL has no foreign key.
            if not await tx_store.lock_record_if_present(record_id, record.get("orgId")):
                raise Exception(f"Record {record_id} not found in database")

            # One collection order for every record, the node most records share (a language, a department) last, so it
            # is locked for the fewest calls. Within a collection creates still come before deletes, as on main, so two
            # re-classified records can still lock in opposite orders; execute_idempotent_in_transaction retries
            # that deadlock.
            inter_plan = _EdgePlan(CollectionNames.INTER_CATEGORY_RELATIONS.value, "category hierarchy", inter_category_edges, [])
            await self._apply_edges(
                tx_store, record_id, [p for p in (topic_plan, inter_plan, cat_plan, dept_plan, lang_plan) if p is not None],
            )

            self.logger.debug(
                "Metadata saved successfully for document"
            )
            if not write_status:
                return touched_entities

            # After the edges: where each statement commits on its own (Neo4j without explicit transactions), a status of
            # COMPLETED must not land before the edges it stands for.
            # Update only extractionStatus — indexingStatus is managed
            # independently by SinkOrchestrator.index().
            timestamp = get_epoch_timestamp_in_ms()
            status_doc = {
                "id": record_id,
                "extractionStatus": "COMPLETED",
                "lastExtractionTimestamp": timestamp,
                "processingStartedAt": None,
                "isDirty": False,
                "virtualRecordId": virtual_record_id,
            }

            if is_vlm_ocr_processed:
                status_doc["isVLMOcrProcessed"] = True

            self.logger.debug(
                "Upserting extraction status (COMPLETED) for document"
            )
            success = await tx_store.batch_update_nodes(
                [status_doc], CollectionNames.RECORDS.value
            )
            if not success:
                self.logger.warning(
                    "Failed to update extraction status for record %s - record may not exist",
                    record_id,
                )
                return touched_entities

        except Exception as e:
            # execute_idempotent_in_transaction retries and logs write conflicts; save_metadata_to_db runs again when a node went.
            if not isinstance(e, TaxonomyNodeGoneError) and not self.graph_data_store.graph_provider.is_write_conflict(e):
                self.logger.error(f"Error saving metadata to graph database: {error_text(e)}")
            raise

        return touched_entities

