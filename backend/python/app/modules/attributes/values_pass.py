"""The values pass: a connector's field values, written as claims one chunk of fields at a time.

A connector with more custom fields than one request can carry reads their values in chunks of ``CHUNK_SIZE`` fields,
up to ``MAX_VALUE_PASSES`` chunks. Chunk 1 comes with the basic sync's own request; the others are read by a pass of
their own over the records the sync changed. A field's chunk is assigned once and never moved (``assign_chunks``), so
a record's chunk stamps keep meaning the same fields.

Each chunk's write is read-merge-CAS per record (``write_chunk``): the keys of the chunk are replaced (a key the source
left empty is removed), every other key is kept, and ``valuesAsOf[chunk]`` records the source version the values were
read at. The connector's upsert writes ``sourceVersion`` with the core fields, so a chunk read at an older version is
stale (``chunk_is_current`` false) until it is read again: its keys are unknown, never answered from old values.

Beside each chunk's version, ``valuesAsOf`` holds ``"g<chunk>"``: the scope's type generation (``catalog_store``) the
writer took before the source call that returned the values (``ChunkRead.read_gen``). A key whose type or cardinality
changed since (``AttributeDefinition.type_gen`` above the stamp) holds a value read under the old type, which may parse
under the new one as another value: it is unknown until read again (``connector_stale``). A writer that does not know
the entry keeps it as it was, never raised, so what it writes after a type change reads unknown too.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.modules.attributes.claims import (
    SOURCE_ATTRIBUTES,
    SOURCE_VERSION,
    VALUES_AS_OF,
    ClaimsUnreadable,
    ClaimWriteOutcome,
    decode_map,
    encode_map,
    write_claims,
)
from app.modules.attributes.definition import ClaimMethod
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Collection,
        Iterable,
        Mapping,
        Sequence,
    )

    from app.modules.attributes.definition import AttributeDefinition
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

#: Fields per chunk: each is a field in every record of every page the source returns (the bound on fetched attributes per page).
CHUNK_SIZE = 500
#: Chunks per connector; a field past them is not fetched (``not_fetched`` in coverage).
MAX_VALUE_PASSES = 4
#: The chunk the sync's own list request reads.
FIRST_VALUES_CHUNK = 1


def assign_chunks(keys: Iterable[str], assigned: Mapping[str, int], *,
                  pinned: Collection[str] = ()) -> dict[str, int]:
    """The chunk of every key: ``assigned`` (a key's chunk from an earlier save) is kept; a new key goes to the lowest
    chunk with room, up to ``MAX_VALUE_PASSES``. A key that fits nowhere is left out. Lowest, because chunk 1 rides the
    sync's own list request: a place there costs no request of its own.

    A ``pinned`` key is always in chunk 1 and takes no room there: it is a fixed property the source's list payload
    always carries (``AttributeSource.pinned_fields``), so it adds nothing to what the list request asks for, the limit
    ``CHUNK_SIZE`` is about. Counting it would let the source's own fields, placed first on an older catalog, push it
    into a chunk no pass of that source reads."""
    out: dict[str, int] = {}
    sizes: dict[int, int] = {}
    ordered = [k for k in dict.fromkeys(keys) if k not in pinned]
    out.update(dict.fromkeys((k for k in dict.fromkeys(keys) if k in pinned), FIRST_VALUES_CHUNK))
    for key in ordered:
        chunk = assigned.get(key)
        if isinstance(chunk, int) and 1 <= chunk <= MAX_VALUE_PASSES:
            out[key] = chunk
            sizes[chunk] = sizes.get(chunk, 0) + 1
    for key in ordered:
        if key in out:
            continue
        chunk = next((c for c in range(1, MAX_VALUE_PASSES + 1) if sizes.get(c, 0) < CHUNK_SIZE), None)
        if chunk is None:
            continue
        out[key] = chunk
        sizes[chunk] = sizes.get(chunk, 0) + 1
    return out


def chunks_of(assignment: Mapping[str, int]) -> dict[int, list[str]]:
    """``{chunk: [key, ...]}`` in chunk order."""
    out: dict[int, list[str]] = {}
    for key, chunk in assignment.items():
        out.setdefault(chunk, []).append(key)
    return dict(sorted(out.items()))


def chunk_is_current(node: Mapping[str, Any], chunk: int) -> bool:
    """Whether the node's values of ``chunk`` were read at its current source version (otherwise every key of the
    chunk is unknown on the record)."""
    as_of = decode_map(node, VALUES_AS_OF).get(str(chunk))
    version = node.get(SOURCE_VERSION)
    if not isinstance(as_of, (int, float)):
        return False
    return not isinstance(version, (int, float)) or as_of >= version


def gen_entry(chunk: int) -> str:
    """The ``valuesAsOf`` entry holding the type generation ``chunk``'s values were read under. Not a number, so no
    reader takes it for a chunk, and a store's stamp text (``"<chunk>":``) never matches it."""
    return f"g{chunk}"


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def connector_stale(node: Mapping[str, Any], definition: AttributeDefinition) -> bool:
    """Whether the source's value of ``definition``'s key on ``node`` cannot be trusted now: the one test every reader
    of claims uses (the record query, the projector), handed to ``resolver.resolve``.

    Stale when the key was retyped since the value was read (``definition.type_gen`` above the chunk's ``g`` entry, or
    no entry), or when the chunk was read at an older source version than the record holds. A key with no stored chunk
    is read in chunk 1, the only chunk a pass marks ``indexed`` without one. A record whose map was written with the
    record itself (no source version, no stamps) holds the values of that write, so only a type change makes it stale.
    A ``valuesAsOf`` that cannot be read says nothing current."""
    chunk = definition.values_chunk or 1
    try:
        as_of = decode_map(node, VALUES_AS_OF)
    except ClaimsUnreadable:
        return True
    if definition.type_gen > 0:
        read_gen = as_of.get(gen_entry(chunk))
        if not _number(read_gen) or read_gen < definition.type_gen:
            return True
    if node.get(SOURCE_VERSION) is None and not as_of:
        return False
    return not chunk_is_current(node, chunk)


def chunk_token(chunk: int) -> str:
    """A stale chunk's entry in a record's unknown list (``attr_unknown``, ``rv_unknown``): every key of the chunk the
    record holds no claim on is unknown there, not absent. Listing those keys would cost up to ``CHUNK_SIZE`` entries per
    changed record, on the document and on the graph node; one token per chunk costs at most ``MAX_VALUE_PASSES``. It is
    not a key (``keys.is_well_formed`` refuses it), so it never names an attribute."""
    return f"#c{chunk}"


def key_is_unknown(unknown: Iterable[str], definition: AttributeDefinition, *, present: Iterable[str] = ()) -> bool:
    """The one test of "unknown" for a reader of a record's lists (``attr_unknown``/``rv_unknown`` and ``attr_present``):
    the key is listed as unknown, or the record holds no value for it and the chunk it is read in is listed as stale.
    A reader that checks only for the key reads an unclaimed key of a stale chunk as absent. A chunk token speaks only for
    a key the source claims: one whose value comes only from extraction or a verdict was resolved on its own."""
    held = unknown if isinstance(unknown, (set, frozenset)) else set(unknown)
    if definition.key in held:
        return True
    chunk = definition.values_chunk
    return (ClaimMethod.CONNECTOR in definition.claim_methods and 1 <= chunk <= MAX_VALUE_PASSES
            and chunk_token(chunk) in held and definition.key not in set(present))


def _older(as_of: Mapping[str, Any], chunk: int, read_at: int, read_gen: int) -> bool:
    """Whether the node holds ``chunk`` read at a later source version, or at the same one under a later type
    generation: either way the held read is the newer one."""
    held = as_of.get(str(chunk))
    if not _number(held) or held < read_at:
        return False
    if held > read_at:
        return True
    held_gen = as_of.get(gen_entry(chunk))
    return _number(held_gen) and held_gen > read_gen


def merge_chunk(
    node: Mapping[str, Any], chunk: int, chunk_keys: Sequence[str], values: Mapping[str, Any], read_at: int,
    read_gen: int,
) -> dict[str, Any] | None:
    """The claim fields after writing ``values`` (read at source version ``read_at``, under type generation
    ``read_gen``) as ``chunk``: the chunk's keys are replaced, the other keys kept. ``None`` when the node already holds
    a newer read of the chunk (``_older``), so an older read never replaces it."""
    as_of = decode_map(node, VALUES_AS_OF)
    if _older(as_of, chunk, read_at, read_gen):
        return None
    keys = set(chunk_keys)
    attrs = {k: v for k, v in decode_map(node, SOURCE_ATTRIBUTES).items() if k not in keys}
    attrs.update({k: v for k, v in values.items() if k in keys})
    as_of[str(chunk)] = read_at
    as_of[gen_entry(chunk)] = read_gen
    return {SOURCE_ATTRIBUTES: encode_map(attrs), VALUES_AS_OF: encode_map(as_of)}


def clear_claims(node: Mapping[str, Any], chunk: int, read_at: int, read_gen: int) -> dict[str, Any] | None:
    """The claim fields of a record read at ``read_at`` as no longer a subject of the connector's claims (a row moved
    out of its table): every claim is removed and ``chunk`` is stamped, so its keys read as absent, not as current
    values of what the record was. A move need not change the source's version, so the upsert's version alone may leave
    the old claims current. ``None`` when there is nothing to clear (a record that never held claims is not written on
    each save) or the node holds the chunk read at a later version."""
    attrs = decode_map(node, SOURCE_ATTRIBUTES)
    as_of = decode_map(node, VALUES_AS_OF)
    if _older(as_of, chunk, read_at, read_gen):
        return None
    held = as_of.get(str(chunk))
    if not attrs and (held is None or (held == read_at and as_of.get(gen_entry(chunk)) == read_gen)):
        return None
    as_of[str(chunk)] = read_at
    as_of[gen_entry(chunk)] = read_gen
    return {SOURCE_ATTRIBUTES: None, VALUES_AS_OF: encode_map(as_of)}


@dataclass(frozen=True)
class ChunkRead:
    """One record's values of one chunk, as the source returned them, the source version they were read at, and the
    scope's type generation taken before the source call (``DefinitionsPass.read_gen``): required, so no writer stamps
    values with a number it took after reading them. ``clears``: the read found the record holds no claims of the
    connector at all (``clear_claims``)."""

    record_id: str
    values: Mapping[str, Any]
    read_at: int
    read_gen: int
    clears: bool = False


async def write_chunk(
    graph: IGraphDBProvider,
    collection: str,
    chunk: int,
    chunk_keys: Sequence[str],
    reads: Sequence[ChunkRead],
    *,
    connector_id: str,
    api_calls: int = 0,
) -> ClaimWriteOutcome:
    """Write one chunk's values for ``reads`` (read-merge-CAS per record, one statement per round)."""
    started = time.monotonic()
    by_record = {r.record_id: r for r in reads}

    def mutate(key: str, node: Mapping[str, Any]) -> dict[str, Any] | None:
        read = by_record[key]
        if read.clears:
            return clear_claims(node, chunk, read.read_at, read.read_gen)
        return merge_chunk(node, chunk, chunk_keys, read.values, read.read_at, read.read_gen)

    outcome = await write_claims(graph, collection, by_record, mutate, writer=f"values_pass.{chunk}")
    log_event(logger, "values_pass.chunk.end", connector_id=connector_id, chunk=chunk, records=len(outcome.written),
              missing=len(outcome.missing), api_calls=api_calls, cas_retries=outcome.cas_retries,
              ms=int((time.monotonic() - started) * 1000))
    return outcome


@dataclass
class PassStats:
    """What one pass over a chunk did: the budget gate counts ``api_calls`` per record read."""

    chunk: int
    api_calls: int = 0
    records: int = 0
    written: int = 0
    missing: int = 0
    cas_retries: int = 0


class ClaimWriter(Protocol):
    """What writes a chunk's claims for a connector: the data store's ``write_claim_chunk``."""

    async def write_claim_chunk(self, connector_id: str, chunk: int, chunk_keys: Sequence[str],
                                reads: Sequence[ChunkRead]) -> Any: ...  # noqa: ANN401


async def run_chunk_pass(
    graph: IGraphDBProvider | None,
    chunk: int,
    chunk_keys: Sequence[str],
    fetch_page: Callable[[str | None], Awaitable[tuple[Sequence[ChunkRead], str | None]]],
    *,
    connector_id: str,
    writer: ClaimWriter | None = None,
) -> PassStats:
    """One pass of ``chunk`` (2 to ``MAX_VALUE_PASSES``; chunk 1 rides the basic sync): ``fetch_page(cursor)`` is one source
    call answering the page's reads and the next cursor (``None`` after the last page); each page is written before the
    next is fetched, so a pass holds one page in memory whatever the connector's size. A failed call or write raises: the
    pass is run again from the start, and a record already written is skipped by the older-read rule of ``merge_chunk``."""
    if not 1 < chunk <= MAX_VALUE_PASSES:
        raise ValueError("a values pass runs chunks 2 to MAX_VALUE_PASSES")
    stats = PassStats(chunk=chunk)
    cursor: str | None = None
    started = time.monotonic()
    while True:
        reads, cursor = await fetch_page(cursor)
        stats.api_calls += 1
        stats.records += len(reads)
        if reads:
            # A connector passes its data store: it holds no graph client of its own.
            outcome = (await writer.write_claim_chunk(connector_id, chunk, chunk_keys, reads) if writer is not None
                       else await write_chunk(graph, CollectionNames.RECORDS.value, chunk, chunk_keys, reads,
                                              connector_id=connector_id, api_calls=1))
            stats.written += len(outcome.written)
            stats.missing += len(outcome.missing)
            stats.cas_retries += outcome.cas_retries
        if cursor is None:
            break
    log_event(logger, "values_pass.pass.end", connector_id=connector_id, chunk=chunk, api_calls=stats.api_calls,
              records=stats.records, written=stats.written, missing=stats.missing, cas_retries=stats.cas_retries,
              ms=int((time.monotonic() - started) * 1000))
    return stats
