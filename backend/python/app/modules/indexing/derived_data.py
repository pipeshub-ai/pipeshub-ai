"""What indexing read out of a pushed item's text, and the text it belongs to.

The write that replaces the text removes it (``drop``), and a job writes it only while the record still names the text
the job read, looked at under the record's lock in the job's own transaction (``hold_text``). Between the two, nothing
read out of an earlier text is on a record, whoever asks for it and by whichever path. A text that comes back is read
again: its finished stage does not count while the graph holds nothing of it (``labels_lost``, ``names_lost``).

Other connectors are not affected: ``text_of`` answers None for them, and None asks for nothing.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, EntityOrigin
from app.modules.indexing.replaced_content import follows_its_content
from app.modules.pipeline.leases import RevisionSuperseded
from app.services.graph_db.common.record_visibility import holds_replaced_text
from app.services.graph_db.taxonomy import RECORD_ENRICHMENT_EDGE_COLLECTIONS

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from app.connectors.core.base.data_store.data_store import TransactionStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

_RECORDS = CollectionNames.RECORDS.value


def text_of(connector_name: object, revision: str | None) -> str | None:
    """The text a job's results are of, for ``hold_text``. A custom source's job that does not know it matches no text."""
    return (revision or "") if follows_its_content(connector_name) else None


async def hold_text(tx: TransactionStore, record_id: str, text: str | None) -> None:
    """Lock the record for ``tx``, or raise ``RevisionSuperseded`` when it no longer holds ``text`` or that text has not
    been indexed: what is stored for it is then still an earlier one's."""
    if text is None:
        return
    await tx.lock_nodes(_RECORDS, [record_id])
    record = await tx.get_record_by_key(record_id, raise_on_error=True)
    if not record or not text or record.get("externalRevisionId") != text or holds_replaced_text(record):
        raise RevisionSuperseded(record_id)


async def drop(graph: IGraphDBProvider, record_ids: Collection[str], transaction: str) -> None:
    """Remove the records' topics, categories, departments, languages, named entities and values. What the source said
    itself (people, links, places) stays. Late in the transaction: a removed edge locks its shared topic until the commit.
    Called by ``GraphTransactionStore.drop_derived_data``."""
    ids = sorted(record_ids)
    if not ids:
        return
    sources = [f"{_RECORDS}/{i}" for i in ids]
    for record_id in ids:
        # A retry that is still due would write the earlier text's names again.
        await graph.clear_named_entity_persist_retry(record_id, None, transaction)
        await graph.replace_named_entity_values(record_id, [], transaction)
    for collection in RECORD_ENRICHMENT_EDGE_COLLECTIONS:
        await graph.delete_edges_by_source_keys(sources, collection, transaction=transaction)
    await graph.delete_edges_by_source_keys(
        sources, CollectionNames.ENTITY_RELATIONS.value, {"origin": EntityOrigin.EXTRACTED.value}, transaction=transaction,
    )


def _pushed(records: Iterable[Mapping[str, object]]) -> list[str]:
    return [str(r.get("_key") or r["id"]) for r in records if follows_its_content(r.get("connectorName"))]


async def labels_lost(graph: IGraphDBProvider, records: Iterable[Mapping[str, object]]) -> bool:
    """Whether one of the pushed ``records``, whose text was classified, has no topic, category, department or language: the
    text was replaced, which removed them, and has come back since."""
    ids = _pushed(records)
    if not ids:
        return False
    rows = await graph.get_record_taxonomy_links(ids, include_departments=True)
    return bool(set(ids) - {row["recordId"] for row in rows})


async def names_lost(graph: IGraphDBProvider, records: Iterable[Mapping[str, object]]) -> bool:
    """``labels_lost`` for named entities."""
    for record_id in _pushed(records):
        if not await graph.get_named_entities_for_record(record_id):
            return True
    return False
