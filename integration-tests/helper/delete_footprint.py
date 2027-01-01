"""What a delete must remove, and what it must leave alone, across all four stores.

A delete test needs two snapshots taken *before* the delete: the footprint of
what is being deleted (so each piece can be checked gone) and the footprint of
everything that must survive (so nothing about it can change unnoticed). Both
are taken up front because the delete destroys the graph data that says which
vectors, files and documents belonged to what.

Where a record's data lives:

* graph: its node, its type node (File, ...) and every edge touching them. Edges
  are counted by their ends, so an edge left pointing at a deleted node is seen;
  walking out from nodes that still exist would miss it.
* vector database: points whose ``metadata.virtualRecordId`` is the record's.
* blob storage and MongoDB: the processed-record envelope, filed under the
  record's place in its collection or connector
  (``{orgId}/PipesHub/records/{connectorId}/<folders>/<name>``, or the flat
  ``records/{virtualRecordId}`` when indexing cannot work that out) and found the
  way ``MongoStoreProbe.envelope_path`` finds it; and for a knowledge-base upload
  the original file, a storage document whose id is the record's
  ``externalRecordId`` and whose bytes sit under ``{documentPath}/{id}``.

Records with identical content share one virtual record id (MD5 dedup is
org-wide), so the vector, blob and envelope data of a shared id belong to every
record that carries it, even though the envelope is filed under the name of the
copy indexed first. What a survivor check expects of that envelope depends on
the delete:

* a record or folder delete leaves storage alone, so ``assert_unchanged``
  counts the envelope where it was before the delete: "unchanged" means those
  bytes are still there.
* a connector or collection delete first hands each shared envelope over to
  one surviving holder (``StorageCleanupHelper.release_connector_storage``),
  moving it under the holder's own place, then removes the rest of its
  ``records/{id}`` tree. ``assert_handed_over`` checks the content is whole there.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Iterable

from app.config.constants.arangodb import CollectionNames
from helper.cleanup_errors import StoreNotEmptied
from helper.mongo_store import is_within, records_folder

if TYPE_CHECKING:
    from helper.blob_store import BlobStoreProbe
    from helper.graph_provider import GraphProviderProtocol
    from helper.mongo_store import MongoStoreProbe
    from helper.vector_store import VectorStoreProbe

logger = logging.getLogger("delete-footprint")

POLL = 5
RECORDS_COLLECTION = "records"

# Enrichment writes these from what the LLM reads in a document, so two runs over the
# same text can differ by a topic or a sub-category.
CLASSIFICATION_EDGES = tuple(
    c.value
    for c in (
        CollectionNames.BELONGS_TO_DEPARTMENT,
        CollectionNames.BELONGS_TO_CATEGORY,
        CollectionNames.BELONGS_TO_LANGUAGE,
        CollectionNames.BELONGS_TO_TOPIC,
    )
)

# Statuses after which indexing will not touch a record again on its own.
SETTLED_STATUSES = frozenset({
    "COMPLETED", "FAILED", "FILE_TYPE_NOT_SUPPORTED", "EMPTY",
    "AUTO_INDEX_OFF", "ENABLE_MULTIMODAL_MODELS", "CONNECTOR_DISABLED",
})
# Enrichment runs after indexingStatus is already COMPLETED and still writes the
# record's summary vector and its taxonomy edges, so a COMPLETED record is only
# final once its extractionStatus is one of these. A same-collection duplicate
# copies its twin's extractionStatus once and never runs enrichment itself, so
# a wait on enrichment is only for records that own their content.
ENRICHMENT_FINISHED = frozenset({"COMPLETED", "FAILED"})


async def envelope_location(
    mongo: "MongoStoreProbe", org_id: str, virtual_record_id: str, *, within: str
) -> tuple[str, str]:
    """The folder a record's envelope was filed in, and which backend holds it."""
    path = await mongo.envelope_path(org_id, virtual_record_id, within=within)
    return path, await mongo.storage_vendor_under_path(path) or "local"


async def storage_vendor(
    mongo: "MongoStoreProbe", org_id: str, virtual_record_id: str, *, within: str
) -> str:
    """Which backend holds a record's envelope, read from where it was filed."""
    return (await envelope_location(mongo, org_id, virtual_record_id, within=within))[1]


@dataclass(frozen=True)
class Tracked:
    """One record and the keys the other three stores file its data under."""

    name: str
    record_id: str
    virtual_record_id: str | None
    upload_document_id: str | None = None
    status: str | None = None


def tracked_from_graph(record: dict[str, Any]) -> Tracked:
    return Tracked(
        name=str(record.get("recordName") or record.get("name")),
        record_id=str(record.get("id") or record.get("_key")),
        virtual_record_id=record.get("virtualRecordId"),
        status=record.get("indexingStatus"),
    )


def _still_in_flight(record: dict[str, Any] | None, *, enriched: bool) -> str | None:
    """What the record is still waiting on, or None once it is settled."""
    status = (record or {}).get("indexingStatus")
    if status not in SETTLED_STATUSES:
        return f"indexing {status}"
    extraction = (record or {}).get("extractionStatus")
    if enriched and status == "COMPLETED" and extraction not in ENRICHMENT_FINISHED:
        return f"indexed, enrichment {extraction}"
    return None


async def wait_for_connector_records(
    graph: "GraphProviderProtocol",
    connector_id: str,
    names: Iterable[str],
    *,
    timeout: int = 480,
    enriched: bool = False,
) -> dict[str, Tracked]:
    """Block until each named record is in the graph and done indexing.

    ``enriched`` also waits for enrichment of each indexed record, for callers
    that compare its edges or vector count.
    """
    wanted = set(names)
    deadline = asyncio.get_event_loop().time() + timeout
    found: dict[str, dict[str, Any]] = {}
    while True:
        for name in wanted:
            record = await graph.get_record_by_name(connector_id, name)
            if record is not None:
                found[name] = record
        unsettled = {
            name: waiting
            for name in wanted
            if (waiting := _still_in_flight(found.get(name), enriched=enriched)) is not None
        }
        if not unsettled:
            return {name: tracked_from_graph(found[name]) for name in wanted}
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"Records of {connector_id} not settled after {timeout}s "
                f"(name -> what it is waiting on): {unsettled}"
            )
        await asyncio.sleep(POLL)


async def wait_for_processing(graph: "GraphProviderProtocol", connector_id: str, *, timeout: int = 480) -> None:
    """Block until no processing step of the connector's content is queued or running.

    Entity extraction runs beside classification and sets no status on the record, so its edges can still be on
    their way when ``wait_for_connector_records(enriched=True)`` returns; call this after it. A step has no state until it
    is queued, and one is queued after the other, so two scans in a row must find nothing.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    quiet = 0
    while True:
        running = {}
        for handle in await graph.connector_node_handles(connector_id):
            if handle.startswith(("StageState/", "stageStates/")):
                key = handle.split("/", 1)[1]
                # A read that failed is raised: as None it would pass for a step that is done.
                status = (await graph.get_document(key, "stageStates", raise_on_error=True) or {}).get("status")
                if status in ("QUEUED", "IN_PROGRESS", "PAUSED"):
                    running[key] = status
        quiet = 0 if running else quiet + 1
        if quiet == 2:
            return
        assert not running or asyncio.get_event_loop().time() < deadline, (
            f"Processing of {connector_id} not finished after {timeout}s: {running}"
        )
        await asyncio.sleep(POLL)


@dataclass(frozen=True)
class GraphFootprint:
    handles: tuple[str, ...]
    edges: int

    def __str__(self) -> str:
        return f"{len(self.handles)} node(s), {self.edges} edge(s)"


def processing_states(handles: Iterable[str], virtual_record_id: str) -> tuple[str, ...]:
    """The nodes among *handles* that keep how far one content's processing came (its key starts with the content's id)."""
    return tuple(
        h for h in handles if h.startswith((f"StageState/{virtual_record_id}:", f"stageStates/{virtual_record_id}:"))
    )


async def graph_footprint_of_connector(
    graph: "GraphProviderProtocol",
    connector_id: str,
    *,
    excluding_records: Iterable[str] = (),
    shared_content: Iterable[str] = (),
) -> GraphFootprint:
    """*excluding_records* leaves out records checked on their own, with their type nodes. *shared_content* names content
    (by virtual record id) that another connector holds too: a delete hands its processing states to that one, so they are
    left out here (``assert_states_handed_over``)."""
    handles = await graph.connector_node_handles(connector_id)
    assert handles, f"Nothing in the graph belongs to {connector_id}; a delete test must start from something."
    excluded = sorted(set(excluding_records))
    skip = set(await graph.record_node_handles(excluded)) if excluded else set()
    skip.update(h for vrid in shared_content for h in processing_states(handles, vrid))
    kept = tuple(h for h in handles if h not in skip)
    assert kept, f"Excluding {excluded} leaves nothing of {connector_id} to check."
    return GraphFootprint(kept, await graph.count_edges_touching(kept))


async def graph_footprint_of_records(
    graph: "GraphProviderProtocol", record_ids: Iterable[str]
) -> GraphFootprint:
    ids = sorted(set(record_ids))
    handles = tuple(await graph.record_node_handles(ids))
    # By id, not by count: a found record's type node would make up for a missing one.
    found = {h.split("/", 1)[1] for h in handles if h.split("/", 1)[0] in ("records", "Record")}
    missing = [i for i in ids if i not in found]
    assert not missing, (
        f"Records {missing} are not in the graph; every record should be there before it is deleted."
    )
    return GraphFootprint(handles, await graph.count_edges_touching(handles))


@dataclass(frozen=True)
class StoresFootprint:
    """Counts per store, keyed so the same keys can be asked again after the delete."""

    graph: GraphFootprint
    connector_points: int | None
    points: dict[str, int] = field(default_factory=dict)
    blobs: dict[str, int] = field(default_factory=dict)
    documents: dict[str, int] = field(default_factory=dict)
    # Storage document id -> path of its bytes, read while the document exists.
    upload_paths: dict[str, str] = field(default_factory=dict)
    # Virtual record id -> folder its envelope was filed in, read before the delete.
    envelope_paths: dict[str, str] = field(default_factory=dict)


async def _upload_path(mongo: "MongoStoreProbe", document_id: str) -> str:
    doc = await mongo.assert_document_present(document_id)
    return f"{doc['documentPath']}/{document_id}"


async def _document_count(mongo: "MongoStoreProbe", key: str) -> int:
    kind, _, value = key.partition(":")
    if kind == "prefix":
        return await mongo.count_documents_under_path(value)
    return 0 if await mongo.find_document(value) is None else 1


async def capture(
    graph_fp: GraphFootprint,
    vector: "VectorStoreProbe",
    blob: "BlobStoreProbe",
    mongo: "MongoStoreProbe",
    *,
    org_id: str,
    records: Iterable[Tracked],
    within: str | None = None,
    connector_id: str | None = None,
    vendor: str = "local",
    upload_paths: dict[str, str] | None = None,
    envelope_paths: dict[str, str] | None = None,
) -> StoresFootprint:
    """Count what each store holds for *records*.

    *within* is the collection or connector folder the records' envelopes are
    filed in; each one's exact folder is read from MongoDB. *envelope_paths*
    supplies folders already known, as a re-count after a delete must look where
    the content was before it.
    """
    records = list(records)
    vrids = sorted({r.virtual_record_id for r in records if r.virtual_record_id})
    paths = dict(upload_paths or {})
    for record in records:
        if record.upload_document_id and record.upload_document_id not in paths:
            paths[record.upload_document_id] = await _upload_path(mongo, record.upload_document_id)
    envelopes = dict(envelope_paths or {})
    for vrid in vrids:
        if vrid not in envelopes:
            assert within, f"No folder to look for {vrid}'s envelope in; pass the collection or connector folder."
            envelopes[vrid] = await mongo.envelope_path(org_id, vrid, within=within)

    points = {v: await vector.count_for_virtual_record(v) for v in vrids}
    blob_keys = [envelopes[v] for v in vrids] + sorted(paths.values())
    blobs = {p: await blob.count_under(p, vendor) for p in blob_keys}
    doc_keys = [f"prefix:{envelopes[v]}" for v in vrids] + [f"id:{d}" for d in sorted(paths)]
    documents = {k: await _document_count(mongo, k) for k in doc_keys}
    # Records only, as in the recreate check: entity points carry connectorIds too, and
    # enrichment and the entity index rebuild write them after a record reads COMPLETED.
    connector_points = (
        await vector.count_for_connector(connector_id, collection=RECORDS_COLLECTION) if connector_id else None
    )
    footprint = StoresFootprint(graph_fp, connector_points, points, blobs, documents, paths, envelopes)
    logger.info("Captured footprint: %s", footprint)
    return footprint


async def capture_when_stable(*args: Any, attempts: int = 12, **kwargs: Any) -> StoresFootprint:
    """Capture until two reads a poll apart agree: blob and envelope writes trail the embeddings."""
    previous = await capture(*args, **kwargs)
    for _ in range(attempts):
        await asyncio.sleep(POLL)
        current = await capture(*args, **kwargs)
        if current == previous:
            return current
        previous = current
    raise AssertionError(f"Store counts kept changing; last read: {previous}")


def assert_shared_envelope_counted(fp: StoresFootprint, virtual_record_id: str) -> None:
    """Precondition: shared content counted as zero before the delete would pass "unchanged" with nothing there."""
    path = fp.envelope_paths.get(virtual_record_id)
    counts = {
        "embeddings": fp.points.get(virtual_record_id, 0),
        "blob files": fp.blobs.get(path, 0) if path else 0,
        "storage documents": fp.documents.get(f"prefix:{path}", 0) if path else 0,
    }
    empty = [store for store, count in counts.items() if not count]
    assert path and not empty, (
        f"The shared content {virtual_record_id} has nothing in {empty or 'any store'} "
        f"under {path!r} before the delete, so checking it is unchanged would prove nothing."
    )


def assert_every_store_holds_it(fp: StoresFootprint) -> None:
    """Precondition: a store that was already empty would make "gone" prove nothing."""
    empty = [
        f"{store} {key}"
        for store, counts in (("embeddings", fp.points), ("blob files", fp.blobs), ("storage documents", fp.documents))
        for key, count in counts.items()
        if count == 0
    ]
    assert fp.points and not empty, (
        f"Nothing to delete in: {empty or 'every store (no indexed records)'}. "
        "Indexing may not have finished."
    )
    assert fp.graph.edges > 0, "The graph footprint has no edges; the fixture built nothing."


async def _wait_until_empty(read, timeout: int) -> dict:
    deadline = asyncio.get_event_loop().time() + timeout
    left = await read()
    while left and asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(POLL)
        left = await read()
    return left


async def assert_graph_gone(
    graph: "GraphProviderProtocol", fp: GraphFootprint, *, timeout: int = 180
) -> None:
    async def read() -> dict:
        nodes = await graph.count_existing_nodes(fp.handles)
        edges = await graph.count_edges_touching(fp.handles)
        return {"nodes": nodes, "edges": edges} if nodes or edges else {}

    left = await _wait_until_empty(read, timeout)
    assert not left, (
        f"{left['nodes']} of {len(fp.handles)} node(s) and {left['edges']} edge(s) are "
        f"still in the graph {timeout}s after the delete (before: {fp})."
    )


async def assert_states_handed_over(graph: "GraphProviderProtocol", states: Iterable[str], connector_id: str) -> None:
    """The processing states of shared content name the connector that still holds it, so its copy stays processed."""
    states = tuple(states)
    assert states, "The shared content had no processing state before the delete; nothing to check."
    owners = {}
    for handle in states:
        key = handle.split("/", 1)[1]
        owners[key] = (await graph.get_document(key, "stageStates") or {}).get("connectorId")
    wrong = {key: owner for key, owner in owners.items() if owner != connector_id}
    assert not wrong, f"Processing states of the shared content were not handed to {connector_id}: {wrong}"


async def assert_embeddings_gone(
    vector: "VectorStoreProbe", fp: StoresFootprint, vrids: Iterable[str], *, timeout: int = 180
) -> None:
    wanted = sorted(set(vrids))
    assert wanted and all(fp.points.get(v) for v in wanted), (
        f"No embeddings recorded before the delete for {wanted}; nothing to check."
    )

    async def read() -> dict:
        counts = {v: await vector.count_for_virtual_record(v) for v in wanted}
        return {v: c for v, c in counts.items() if c}

    left = await _wait_until_empty(read, timeout)
    assert not left, f"Embeddings still present {timeout}s after the delete: {left}"


async def assert_blobs_gone(
    blob: "BlobStoreProbe", fp: StoresFootprint, paths: Iterable[str], *, vendor: str = "local", timeout: int = 60
) -> None:
    wanted = sorted(set(paths))
    assert wanted and all(fp.blobs.get(p) for p in wanted), (
        f"No blob files recorded before the delete under {wanted}; nothing to check."
    )

    async def read() -> dict:
        counts = {p: await blob.count_under(p, vendor) for p in wanted}
        return {p: c for p, c in counts.items() if c}

    left = await _wait_until_empty(read, timeout)
    if left:
        raise StoreNotEmptied(f"Blob files still present {timeout}s after the delete: {left}")


async def assert_documents_gone(
    mongo: "MongoStoreProbe", fp: StoresFootprint, keys: Iterable[str], *, timeout: int = 60
) -> None:
    wanted = sorted(set(keys))
    assert wanted and all(fp.documents.get(k) for k in wanted), (
        f"No storage documents recorded before the delete for {wanted}; nothing to check."
    )

    async def read() -> dict:
        counts = {k: await _document_count(mongo, k) for k in wanted}
        return {k: c for k, c in counts.items() if c}

    left = await _wait_until_empty(read, timeout)
    if left:
        raise StoreNotEmptied(f"Storage documents still present {timeout}s after the delete: {left}")


def blob_keys_for(fp: StoresFootprint, records: Iterable[Tracked]) -> list[str]:
    records = list(records)
    return [fp.envelope_paths[r.virtual_record_id] for r in records if r.virtual_record_id] + [
        fp.upload_paths[r.upload_document_id] for r in records if r.upload_document_id
    ]


def document_keys_for(fp: StoresFootprint, records: Iterable[Tracked]) -> list[str]:
    records = list(records)
    return [f"prefix:{fp.envelope_paths[r.virtual_record_id]}" for r in records if r.virtual_record_id] + [
        f"id:{r.upload_document_id}" for r in records if r.upload_document_id
    ]


async def assert_unchanged(
    before: StoresFootprint,
    graph: "GraphProviderProtocol",
    vector: "VectorStoreProbe",
    blob: "BlobStoreProbe",
    mongo: "MongoStoreProbe",
    *,
    org_id: str,
    records: Iterable[Tracked],
    connector_id: str | None = None,
    vendor: str = "local",
    what: str,
    handed_over: dict[str, Handover] | None = None,
) -> None:
    """Every count taken before the delete is the same after it, store by store.

    *handed_over* names shared content (by virtual record id) whose envelope the
    delete may have handed to a surviving holder: it is compared where it is filed
    now, and must have left its old folder.
    """
    moved: dict[str, str] = {}
    for vrid, handover in (handed_over or {}).items():
        moved[before.envelope_paths[vrid]] = await settled_envelope_path(
            blob, mongo, org_id=org_id, virtual_record_id=vrid, within=handover.within,
            vendor=vendor, leaving=handover.leaving,
        )
    envelopes = {v: moved.get(p, p) for v, p in before.envelope_paths.items()}
    nodes_now = await graph.count_existing_nodes(before.graph.handles)
    after_graph = GraphFootprint(before.graph.handles, await graph.count_edges_touching(before.graph.handles))
    after = await capture(
        after_graph, vector, blob, mongo,
        org_id=org_id, records=records, connector_id=connector_id, vendor=vendor,
        upload_paths=before.upload_paths, envelope_paths=envelopes,
    )
    changes = [] if nodes_now == len(before.graph.handles) else [
        f"graph nodes {len(before.graph.handles)} -> {nodes_now}"
    ]
    if after.graph.edges != before.graph.edges:
        changes.append(f"graph edges {before.graph.edges} -> {after.graph.edges}")
    if after.connector_points != before.connector_points:
        changes.append(f"connector points {before.connector_points} -> {after.connector_points}")
    changes += store_changes(before, after, moved=moved)
    changes += await _left_behind(blob, mongo, moved, vendor)
    assert not changes, f"The delete changed {what}: " + "; ".join(changes)


async def _left_behind(
    blob: "BlobStoreProbe", mongo: "MongoStoreProbe", moved: dict[str, str], vendor: str
) -> list[str]:
    """What is still in a moved folder's old place: counts at the new place cannot tell a move from a copy."""
    left: list[str] = []
    for old, new in moved.items():
        if old == new:
            continue
        counts = {
            f"blob files {old}": await blob.count_under(old, vendor),
            f"storage documents prefix:{old}": await mongo.count_documents_under_path(old),
        }
        left += [f"{where}: {count} left where it was" for where, count in counts.items() if count]
    return left


def relocated(fp: StoresFootprint, moved: dict[str, str]) -> StoresFootprint:
    """*fp* with each moved envelope folder's counts keyed by the folder it is filed in now."""
    renamed = {**moved, **{f"prefix:{old}": f"prefix:{new}" for old, new in moved.items()}}
    return replace(
        fp,
        blobs={renamed.get(k, k): v for k, v in fp.blobs.items()},
        documents={renamed.get(k, k): v for k, v in fp.documents.items()},
        envelope_paths={v: moved.get(p, p) for v, p in fp.envelope_paths.items()},
    )


@dataclass(frozen=True)
class Handover:
    """Shared content a delete may hand to a surviving holder.

    *within* is the collection folder it stays in. *leaving* is the folder it was filed
    in when that folder belongs to the deleted record, so the content has to leave it;
    None when it was filed under a holder that remains, and may stay where it is.
    """

    within: str
    leaving: str | None = None


def filed_under(path: str, record: Tracked) -> bool:
    """Whether an envelope folder is *record*'s: the folder is named after the record it is filed under."""
    return path.rsplit("/", 1)[-1] == record.name


async def settled_envelope_path(
    blob: "BlobStoreProbe",
    mongo: "MongoStoreProbe",
    *,
    org_id: str,
    virtual_record_id: str,
    within: str,
    vendor: str = "local",
    leaving: str | None = None,
    attempts: int = 36,
) -> str:
    """Where shared content is filed once a delete of one of its holders has settled.

    The delete's event hands content filed under the deleted record to a surviving
    holder some time after the record leaves the graph, and a read during the move can
    see it in neither place. Two reads a poll apart must agree on the folder and on what
    is in it; with *leaving*, the content must also have left that folder, since two
    reads before the handover runs would agree on it too.
    """

    async def read() -> tuple[str, int, int]:
        path = await mongo.envelope_path(org_id, virtual_record_id, within=within)
        return path, await blob.count_under(path, vendor), await mongo.count_documents_under_path(path)

    previous = await read()
    for _ in range(attempts):
        await asyncio.sleep(POLL)
        current = await read()
        if current == previous and current[0] != leaving:
            return current[0]
        previous = current
    if previous[0] == leaving:
        raise AssertionError(
            f"The shared content {virtual_record_id} is still filed under the deleted record's "
            f"folder {leaving!r}; it was not handed to a holder that remains."
        )
    raise AssertionError(f"The shared content {virtual_record_id} kept moving; last read: {previous}")


async def assert_content_whole_at(
    before: StoresFootprint,
    vector: "VectorStoreProbe",
    blob: "BlobStoreProbe",
    mongo: "MongoStoreProbe",
    *,
    virtual_record_id: str,
    new: str,
    vendor: str = "local",
    what: str,
) -> None:
    """Shared content *before* counted is all filed at *new* now, and none of it is left where it was."""
    old = before.envelope_paths[virtual_record_id]
    then = {
        "embeddings": before.points[virtual_record_id],
        "blob files": before.blobs[old],
        "storage documents": before.documents[f"prefix:{old}"],
    }
    now = {
        "embeddings": await vector.count_for_virtual_record(virtual_record_id),
        "blob files": await blob.count_under(new, vendor),
        "storage documents": await mongo.count_documents_under_path(new),
    }
    changes = [f"{store}: {then[store]} -> {now[store]}" for store in then if then[store] != now[store]]
    changes += await _left_behind(blob, mongo, {old: new}, vendor)
    where = new if new == old else f"{new!r} (filed at {old!r} before)"
    assert not changes, f"{what} is not whole under {where}: " + "; ".join(changes)


def store_changes(
    before: StoresFootprint, after: StoresFootprint, moved: dict[str, str] | None = None
) -> list[str]:
    """Each embedding, blob and document count that differs, reading a *moved* folder's count at its new place."""
    moved = moved or {}
    renamed = {**moved, **{f"prefix:{old}": f"prefix:{new}" for old, new in moved.items()}}
    changes: list[str] = []
    for store, was, now in (
        ("embeddings", before.points, after.points),
        ("blob files", before.blobs, after.blobs),
        ("storage documents", before.documents, after.documents),
    ):
        for key in was:
            new_key = renamed.get(key, key)
            if was[key] != now.get(new_key):
                where = key if new_key == key else f"{key} (now {new_key})"
                changes.append(f"{store} {where}: {was[key]} -> {now.get(new_key)}")
    return changes


async def wait_for_handover(
    graph: "GraphProviderProtocol",
    mongo: "MongoStoreProbe",
    *,
    org_id: str,
    connector_id: str,
    holder: Tracked,
    timeout: int = 480,
) -> str:
    """The folder the shared content was handed over to under the survivor, once its record has settled."""
    folder = records_folder(org_id, connector_id)
    path = await mongo.envelope_path(org_id, str(holder.virtual_record_id), within=folder, timeout=timeout)
    assert is_within(path, folder), (
        f"The shared content {holder.virtual_record_id} was filed at {path!r}, not under "
        f"{folder!r} where its surviving holder {holder.name} lives."
    )
    # The summary vector is counted against the one the deleted copy had; a
    # holder still being enriched when the delete ran has none yet.
    await wait_for_connector_records(graph, connector_id, [holder.name], timeout=timeout, enriched=True)
    return path


async def assert_handed_over(
    before: StoresFootprint,
    graph: "GraphProviderProtocol",
    vector: "VectorStoreProbe",
    blob: "BlobStoreProbe",
    mongo: "MongoStoreProbe",
    *,
    org_id: str,
    connector_id: str,
    holder: Tracked,
    vendor: str = "local",
    what: str,
) -> None:
    """Shared content whose envelope went with a connector or collection is whole again under *holder*.

    *before* counted it where it was filed before the delete. Edges are not
    compared: the holder's own category and topic edges are its own.
    """
    vrid = str(holder.virtual_record_id)
    old = before.envelope_paths.get(vrid)
    assert old, f"{what}: no envelope of {vrid} was counted before the delete, so there is nothing to compare."
    new = await wait_for_handover(graph, mongo, org_id=org_id, connector_id=connector_id, holder=holder)
    nodes_now = await graph.count_existing_nodes(before.graph.handles)
    after = await capture_when_stable(
        before.graph, vector, blob, mongo,
        org_id=org_id, records=[holder], vendor=vendor,
        upload_paths=before.upload_paths, envelope_paths={vrid: new},
    )
    changes = [] if nodes_now == len(before.graph.handles) else [
        f"graph nodes {len(before.graph.handles)} -> {nodes_now}"
    ]
    changes += store_changes(before, after, moved={old: new})
    changes += await _left_behind(blob, mongo, {old: new}, vendor)
    assert not changes, f"{what} is not whole under {new!r}: " + "; ".join(changes)


async def settle(check, what: str) -> None:
    """Give a delete time to finish before survivors are compared; the tests assert the outcome."""
    try:
        await check
    except AssertionError as exc:
        logger.warning("Delete of %s not finished; the tests will report it: %s", what, exc)
