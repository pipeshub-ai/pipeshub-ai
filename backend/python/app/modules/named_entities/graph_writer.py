"""Create named-entity nodes outside the record transaction, then reconcile edges inside it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.entities import EntityRecord
from app.modules.indexing.derived_data import hold_text
from app.modules.named_entities.domain.kinds import (
    ALIAS_KINDS,
    VALUE_KINDS,
    EntityKind,
    gets_vector_point,
    spec_for,
)
from app.modules.named_entities.domain.models import (
    EXTRACTOR_VERSION,
    SCHEMA_VERSION,
    NamedEntity,
)
from app.modules.named_entities.domain.values import (
    DateRangeValue,
    DurationValue,
    MoneyValue,
    PercentValue,
    QuantityValue,
)
from app.modules.named_entities.keys import KEY_SCHEME, value_mention_key
from app.modules.named_entities.normalizers.names import canonical_name, norm_key_for
from app.modules.named_entities.resolution import ResolvedEntity
from app.modules.named_entities.write_retry import retry_named_entity_write
from app.modules.pipeline.leases import RevisionSuperseded
from app.modules.transformers.edge_reconciler import EdgeReconciler
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_EDGE = CollectionNames.MENTIONS_ENTITY.value
_NODES = CollectionNames.NAMED_ENTITIES.value
def _value_fields(entity: NamedEntity) -> dict[str, Any]:
    value = entity.value
    if isinstance(value, DateRangeValue) and not value.ambiguous and value.start_ms is not None:
        return {
            "startMs": value.start_ms,
            "endMs": value.end_ms,
            "granularity": value.granularity,
            "timex": value.timex,
        }
    if isinstance(value, MoneyValue):
        return {
            "amount": str(value.amount),
            "amountFloat": value.amount_float,
            "amountHighFloat": None if value.amount_high is None else float(value.amount_high),
            "currency": value.currency,
            "numericValue": value.amount_float,
        }
    if isinstance(value, QuantityValue):
        return {
            "numericValue": float(value.value),
            "unit": value.unit,
            "dimension": value.dimension,
            "siValue": value.si_value,
        }
    if isinstance(value, PercentValue):
        return {"numericValue": float(value.value)}
    if isinstance(value, DurationValue):
        fields = {"durationIso": value.iso, "durationSeconds": value.seconds}
        if value.seconds is not None:
            # A quantity of time in seconds, so "latency above 200 ms" is a quantity filter.
            # "3 days" filed under kind date is a duration too, and matches it the same way.
            fields |= {"dimension": "time", "siValue": float(value.seconds)}
        return fields
    return {}


def node_document(org_id: str, resolved: ResolvedEntity, now: int) -> dict[str, Any]:
    entity = resolved.entity
    spec = spec_for(entity.kind)
    return {
        "id": resolved.graph_key,
        "orgId": org_id,
        "kind": entity.kind.value,
        "category": spec.category.value if spec else "",
        "tags": list(entity.tags)[:8],
        "name": entity.display_name[:256],
        "normKey": entity.norm_key,
        "aliases": [entity.display_name[:256]],
        "normalizedAliases": [entity.norm_key],
        "schemaVersion": SCHEMA_VERSION,
        "keyScheme": KEY_SCHEME,
        "createdAtTimestamp": now,
        "updatedAtTimestamp": now,
    }


_ALIAS_WRITES_AT_ONCE = 8
# Two-letter acronyms ("IT", "HR") stand for too many things to link records by.
_MIN_ACRONYM_ALIAS = 3


def _aliases_to_write(item: ResolvedEntity) -> tuple[list[str], list[str]]:
    displays, keys = learned_aliases(item.entity)
    if item.merged_into:
        # A resolver merge: the merged name is an alias of the node it joined.
        return [item.entity.display_name, *displays], [item.entity.norm_key, *keys]
    return displays, keys


def learned_aliases(entity: NamedEntity) -> tuple[list[str], list[str]]:
    """The short forms this record wrote the entity under (``coref`` folded them in:
    extraction otherwise groups mentions by key), as display names and their keys."""
    if entity.kind not in ALIAS_KINDS:
        return [], []
    displays: list[str] = []
    keys: list[str] = []
    for mention in entity.mentions:
        display = canonical_name(mention.surface, entity.kind)
        letters = display.replace("&", "").replace(".", "")
        if letters.isupper() and len(letters) < _MIN_ACRONYM_ALIAS:
            continue
        key = norm_key_for(entity.kind, display, None)
        if key != entity.norm_key and key not in keys:
            displays.append(display[:256])
            keys.append(key)
    return displays, keys


def edge_payload(org_id: str, entity: NamedEntity, now: int) -> dict[str, Any]:
    mentions = entity.mentions
    names = []
    for mention in mentions:
        if mention.surface not in names:
            names.append(mention.surface[:256])
        if len(names) >= 10:
            break
    if entity.kind is EntityKind.URL:
        # A raw link can carry credentials; the graph keeps only the canonical one.
        names = [entity.display_name[:256]]
    blocks = []
    block_ids = []
    for mention in mentions:
        if mention.block_index not in blocks:
            blocks.append(mention.block_index)
            if mention.block_id:
                block_ids.append(mention.block_id)
        if len(blocks) >= 50:
            break
    extractors = sorted({mention.extractor for mention in mentions})
    evidence = max((mention.evidence_score for mention in mentions), default=0.0)
    return {
        "orgId": org_id,
        "updatedAtTimestamp": now,
        "mentionCount": len(mentions),
        "maxEvidence": evidence,
        "extractors": extractors,
        "extractedNames": names,
        "blockIndexes": blocks,
        # Block ids survive a partial reindex that shifts block indexes.
        "blockIds": block_ids,
        "extractorVersion": EXTRACTOR_VERSION,
    }


def value_document(org_id: str, record_id: str, entity: NamedEntity, now: int) -> dict[str, Any]:
    doc = {
        "id": value_mention_key(record_id, entity.kind.value, entity.norm_key),
        "recordId": record_id,
        "kind": entity.kind.value,
        "normKey": entity.norm_key,
        "name": entity.display_name[:256],
        "schemaVersion": SCHEMA_VERSION,
        "createdAtTimestamp": now,
    }
    doc.update(edge_payload(org_id, entity, now))
    doc.update(_value_fields(entity))
    return doc


def mention_snapshot(org_id: str, resolved: list[ResolvedEntity], now: int) -> dict[str, Any]:
    """What a settle of another record on the same content needs to write the owner's mentions by key:
    per named-entity node, its document and the edge properties the owner's edge carries, and each value
    row without its record binding. Plain JSON, kept additively in the entities stage's output."""
    nodes = []
    for item in sorted((i for i in resolved if i.entity.kind not in VALUE_KINDS), key=lambda i: i.graph_key):
        edge = edge_payload(org_id, item.entity, now)
        edge.pop("updatedAtTimestamp", None)
        nodes.append({"key": item.graph_key, "display": item.entity.display_name, "node": node_document(org_id, item, now), "edge": edge})
    values = []
    for item in resolved:
        if item.entity.kind in VALUE_KINDS:
            doc = value_document(org_id, "", item.entity, now)
            for field in ("id", "recordId", "updatedAtTimestamp", "createdAtTimestamp"):
                doc.pop(field, None)
            values.append(doc)
    return {"nodes": nodes, "values": values}


class PersistRetrySupersededError(Exception):
    """A retry's write found its retry gone or rescheduled: a newer write of the
    record committed first, so the retry's older extraction must not land."""


class _RetryClaim:
    """A retry's claim on its marker, across the attempts of one write.

    Where the claim auto-commits (Neo4j without explicit transactions), an attempt
    that claimed and then hit a deadlock leaves the marker gone. The next attempt
    must not read that as a newer write, so after a successful claim the later
    attempts only drop the marker, which also covers a rolled-back claim. The
    caller holds the record's lease, so no other write lands between attempts."""

    def __init__(self, due: int | None) -> None:
        self._due = due

    async def take(self, graph: IGraphDBProvider, record_id: str, transaction: str | None) -> None:
        claimed = await graph.clear_named_entity_persist_retry(record_id, self._due, transaction)
        if self._due is not None:
            if not claimed:
                raise PersistRetrySupersededError(record_id)
            self._due = None


class NamedEntityGraphWriter:
    """Writes a record's mention edges, value rows and its persist-retry marker in
    one transaction. A normal write supersedes a pending retry; a retry's write
    commits only while its retry is still the one it read."""

    def __init__(self, graph_provider, graph_data_store, logger_=None) -> None:
        self._graph = graph_provider
        self._store = graph_data_store
        self._logger = logger_ or logger

    async def write(
        self, org_id: str, record_id: str, resolved: list[ResolvedEntity], *, retry_due: int | None = None,
        connector_id: str | None = None, record_group_id: str | None = None, text: str | None = None,
    ) -> list[EntityRecord]:
        """Write the record's named entities to the graph; return the points to
        embed, each carrying the record's connector and group. ``text``: see ``_reconcile_edges``."""
        now = get_epoch_timestamp_in_ms()
        values = [value_document(org_id, record_id, item.entity, now) for item in resolved if item.entity.kind in VALUE_KINDS]
        resolved = [item for item in resolved if item.entity.kind not in VALUE_KINDS]
        docs = [node_document(org_id, item, now) for item in resolved]
        claim = _RetryClaim(retry_due)

        async def claim_and_link() -> None:
            # Claiming the nodes takes back any orphan mark, so it collides with a
            # sweep deleting one of them; it runs again with the link on that conflict.
            if docs:
                await self._graph.create_named_entities_if_absent(docs)
                # Several at a time, so a record with many aliased names stays inside a retry's
                # time budget without opening a connection per name; a node that already has
                # every alias is not written (each query checks first).
                writes = [(item, aliases) for item in resolved if (aliases := _aliases_to_write(item))[1]]
                slots = asyncio.Semaphore(_ALIAS_WRITES_AT_ONCE)

                async def add(item: ResolvedEntity, displays: list[str], keys: list[str]) -> None:
                    async with slots:
                        await self._graph.add_named_entity_aliases(
                            org_id, item.entity.kind.value, item.graph_key, displays, keys,
                        )

                await asyncio.gather(*(add(item, *aliases) for item, aliases in writes))
            await self._reconcile(org_id, record_id, resolved, values, now, claim, text)

        await self._with_retry(claim_and_link)
        return _embeddable(org_id, resolved, connector_id, record_group_id)

    async def write_snapshot(
        self, org_id: str, record_id: str, snapshot: dict[str, Any], *, text: str | None = None,
    ) -> None:
        """The owner's mentions written onto another record by key: the same edges, edge properties and value rows
        ``write`` produced for the owner, with no resolver call. The nodes already exist; any that an orphan sweep
        took meanwhile are created again from the snapshot."""
        now = get_epoch_timestamp_in_ms()
        nodes = snapshot.get("nodes", [])
        docs = []
        for item in nodes:
            doc = dict(item["node"])
            doc["createdAtTimestamp"] = doc["updatedAtTimestamp"] = now
            docs.append(doc)
        values = []
        for raw in snapshot.get("values", []):
            doc = dict(raw)
            doc["id"] = value_mention_key(record_id, doc["kind"], doc["normKey"])
            doc["recordId"] = record_id
            doc["createdAtTimestamp"] = doc["updatedAtTimestamp"] = now
            values.append(doc)
        new_tos = {f"{_NODES}/{item['key']}": item["display"] for item in nodes}
        properties = {f"{_NODES}/{item['key']}": {**item["edge"], "updatedAtTimestamp": now} for item in nodes}
        claim = _RetryClaim(None)

        async def link() -> None:
            if docs:
                await self._graph.create_named_entities_if_absent(docs)
            await self._reconcile_edges(record_id, dict(sorted(new_tos.items())), properties, values, claim, text)

        await self._with_retry(link)

    async def clear_for_record(self, record_id: str, *, retry_due: int | None = None) -> None:
        now = get_epoch_timestamp_in_ms()
        claim = _RetryClaim(retry_due)
        await self._with_retry(lambda: self._reconcile("", record_id, [], [], now, claim))

    async def _with_retry(self, step: Callable[[], Awaitable[None]]) -> None:
        await retry_named_entity_write(self._graph, step)

    async def _reconcile(
        self,
        org_id: str,
        record_id: str,
        resolved: list[ResolvedEntity],
        values: list[dict[str, Any]],
        now: int,
        claim: _RetryClaim,
        text: str | None = None,
    ) -> None:
        # The record's entity-extraction fields are not written: a build older than
        # their schema rejects every later update to a record that carries them.
        # One order for every writer, so two records locking the same entities do not
        # lock them in opposite orders.
        ordered = sorted(resolved, key=lambda item: item.graph_key)
        new_tos = {f"{_NODES}/{item.graph_key}": item.entity.display_name for item in ordered}
        properties = {
            f"{_NODES}/{item.graph_key}": edge_payload(org_id, item.entity, now) for item in ordered
        }
        await self._reconcile_edges(record_id, new_tos, properties, values, claim, text)

    async def _reconcile_edges(
        self,
        record_id: str,
        new_tos: dict[str, str],
        properties: dict[str, dict[str, Any]],
        values: list[dict[str, Any]],
        claim: _RetryClaim,
        text: str | None = None,
    ) -> None:
        """One transaction: the record's mention edges (``new_tos`` with their ``properties``) and value rows. ``text``
        (``derived_data.text_of``) is the pushed text they were read from: once the record holds another one this write is
        superseded."""
        record_from = f"{CollectionNames.RECORDS.value}/{record_id}"
        # A real transaction even where NEO4J_EXPLICIT_TRANSACTIONS is false (Neo4j opens one on request unless
        # NEO4J_CREATE_TRANSACTIONS is false too).
        async with self._store.transaction(explicit=True) as tx:
            # First, so it holds even where a "transaction" is a series of auto-commits
            # (Neo4j without explicit transactions): a normal write drops any pending
            # retry, and a retry's write goes on only while its retry is still the one
            # it read. A claimed write that then fails is queued again by the caller.
            try:
                await hold_text(tx, record_id, text)
            except RevisionSuperseded as exc:
                raise PersistRetrySupersededError(record_id) from exc
            await claim.take(self._graph, record_id, tx.txn)

            async def link() -> None:
                await EdgeReconciler(self._logger).reconcile(
                    tx,
                    record_id=record_id,
                    record_from=record_from,
                    edge_collection=_EDGE,
                    new_tos=new_tos,
                    label="named entity",
                    edge_properties=properties,
                    update_existing=True,
                )

            if getattr(tx, "explicit", True) is False:
                # Each statement commits alone: read the mention edges before the values change, so a failed read leaves both
                # as they were. shortcut: a failed edge write still leaves part of the edges with the old values, as before.
                await link()
                await self._graph.replace_named_entity_values(record_id, values, tx.txn)
            else:
                # Before the mention edges: on Neo4j a new or deleted edge locks its shared entity node until commit.
                await self._graph.replace_named_entity_values(record_id, values, tx.txn)
                await link()


def _embeddable(
    org_id: str, resolved: list[ResolvedEntity], connector_id: str | None, record_group_id: str | None,
) -> list[EntityRecord]:
    # A merged mention links to a node that already has its vector; embedding
    # it here would rename that node's point to the alias.
    return [
        EntityRecord.for_named_entity(
            item.graph_key, item.entity.display_name, org_id, item.entity.kind.value, connector_id, record_group_id,
        )
        for item in resolved
        if gets_vector_point(item.entity.kind, item.merged_into)
    ]
