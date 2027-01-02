"""The shared half of every connector adapter: definitions pass, values of the first chunk, visibility, coverage.

An adapter (``source.AttributeSource``) says what its source's fields are and how one value reads; everything else
is here, so every connector keys, bounds, hides and writes its attributes the same way:

- keys are ``<connector id>/<source field id>``, or ``<connector id>/<kind>:<source field id>`` for a source with
  several kinds of field, from the field's immutable id, so a rename keeps the key;
- definitions are ordered by the source's stable field order and bounded with a count, never cut silently;
- every key's values chunk is stored on its definition: kept from the stored scope once given, so a field added or
  removed moves no other key between chunks;
- the values of the first chunk come from the payload the sync's list call already returned; the later chunks are read
  after the sync by ``values_passes``;
- a value that cannot be stored whole is stored as the unreadable marker, never as the part that was read;
- visibility is decided by ``visibility.field_visibility`` and fails closed;
- nothing here writes a shared name, a mapping, a person, an organisation or an edge.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, TypeVar

from app.connectors.core.attributes.visibility import field_visibility
from app.core.org_context import spawn_in_request
from app.modules.attributes import keys
from app.modules.attributes.catalog_store import (
    CatalogRolledBack,
    CatalogScopeMoved,
    GenerationalCatalogStore,
)
from app.modules.attributes.claims import (
    MAX_STORED_VALUES,
    Unreadable,
    unreadable,
)
from app.modules.attributes.coverage import (
    BUILDING,
    INDEXED,
    CoverageStore,
    chunk_of,
    plan,
)
from app.modules.attributes.definition import (
    ANY_SOURCE,
    ORG_SCOPE,
    AttributeDefinition,
    AttributeType,
    DefinitionStatus,
    InvalidAttribute,
    Visibility,
)
from app.modules.attributes.values_pass import CHUNK_SIZE, assign_chunks
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterable, Mapping, Sequence

    from app.config.configuration_service import ConfigurationService
    from app.connectors.core.attributes.source import AttributeSource, FieldSpec
    from app.modules.attributes.catalog_store import TypeGenFloor
    from app.modules.attributes.values_pass import ChunkRead

logger = logging.getLogger(__name__)

#: Catalog attributes per connector instance: the catalog is looked up by name, never listed, so a source's every
#: filterable field fits well below it.
MAX_DEFINITIONS_PER_CONNECTOR = 10_000
#: Fields the list call asks for: each one is a field in every record of every page, so one values chunk.
MAX_FETCHED_FIELDS = CHUNK_SIZE
FIRST_CHUNK = 1
_EMPTY = ("", [])

_T = TypeVar("_T")


async def finish_despite_cancel(work: Coroutine[Any, Any, _T]) -> _T:
    """``work``'s result, awaited to its end however often the caller is cancelled meanwhile; a cancel is raised after.
    For a stopping run's last catalog write: a store call may run in a worker thread that a cancel does not stop, so it
    is drained, never abandoned, and ends inside the run's lock and lease. Its bound is the store client's own timeout."""
    task = spawn_in_request(work, name="attributes-last-write")
    cancelled = 0
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled += 1
            log_event(logger, "attributes.cleanup.cancel_deferred", level=logging.DEBUG, cancels=cancelled)
    if cancelled:
        if not task.cancelled():
            task.exception()  # retrieved: the cancel is what the caller sees
        raise asyncio.CancelledError
    return task.result()


class DefinitionsUnreadable(ValueError):
    """The source's definitions answer is not a list of objects. Read as "no fields", it would delete every attribute
    the catalog holds for the connector, so the whole pass is refused instead."""


class NotAList(DefinitionsUnreadable):
    def __init__(self, type_name: str) -> None:
        super().__init__(f"a {type_name}, not a list")
        self.type_name = type_name


class NotObjects(DefinitionsUnreadable):
    def __init__(self, malformed: int, total: int) -> None:
        super().__init__(f"{malformed} of {total} items are not objects")
        self.malformed = malformed
        self.total = total


def read_definitions(pages: Iterable[object]) -> list[Mapping[str, Any]]:
    """Every item of every page of the definitions answer; one page that is not a list of objects refuses them all,
    since skipping items one by one would drop from the catalog fields the source still has."""
    out: list[Mapping[str, Any]] = []
    for page in pages:
        if not isinstance(page, list):
            raise NotAList(type(page).__name__)
        malformed = sum(1 for item in page if not isinstance(item, dict))
        if malformed:
            raise NotObjects(malformed, len(page))
        out.extend(page)
    return out


@dataclass(frozen=True)
class DefinitionsPass:
    """One pass over the source's definitions.

    ``left_out``: attributes past ``MAX_DEFINITIONS_PER_CONNECTOR``. ``refused``: fields whose id the key grammar
    cannot hold, or with no kind in a source whose ids repeat across kinds. ``fetched``: the fields the list call asks
    for, by ``source_field_ref``, in the source's order. ``carried``: the keys whose chunk the stored scope gave them,
    as opposed to one placed by this pass. ``cut``: fetched fields the caller's list call could not carry
    (``register``'s ``fetch_within``). ``values_deferred``: the demotion of a cut field failed, so ``fetched`` is
    empty on purpose and this pass reads no values; an empty ``fetched`` alone can also mean the source has no field.
    ``read_gen``: the scope's type generation, read after the pass's save and before any source call that returns
    values; every ``ChunkRead`` of the sync carries it. ``retyped``: the keys whose type generation this pass's save
    raised (their type or cardinality changed, or every key when the save healed a scope an older build rewrote):
    ``building`` until a pass reads every record again, and unknown on each record until it is read again."""

    definitions: tuple[AttributeDefinition, ...]
    left_out: int = 0
    refused: int = 0
    fetched: Mapping[str, AttributeDefinition] = field(default_factory=dict)
    carried: frozenset[str] = frozenset()
    cut: int = 0
    values_deferred: bool = False
    read_gen: int = 0
    retyped: frozenset[str] = frozenset()

    @property
    def restricted(self) -> int:
        return sum(1 for d in self.definitions if d.fails_closed)


def source_field_id(definition: AttributeDefinition) -> str:
    """The source's own id of a field the kit keyed: the key's last part, after the field's kind if it has one."""
    return keys.parse_key(definition.key).parts[-1]


def field_ref(kind: str, field_id: str) -> str:
    """How a source whose field ids repeat across its kinds names one field: kind and id, spelled as the key spells
    them, so ``record_fields`` and the kit agree. Raises ``keys.InvalidKey`` for a part a key cannot hold."""
    return keys.PART_SEPARATOR.join(keys.encode_part(part) for part in (kind, field_id))


def source_field_ref(source: AttributeSource, definition: AttributeDefinition) -> str:
    """The name ``source`` gives a field the kit keyed: its id, or its ``field_ref`` when ids repeat across kinds."""
    if not source.field_ids_per_kind:
        return source_field_id(definition)
    return keys.parse_key(definition.key).field_id


def spec_ref(source: AttributeSource, spec: FieldSpec) -> str:
    """``source_field_ref`` of a field before it is keyed."""
    if not source.field_ids_per_kind:
        return spec.field_id
    try:
        return field_ref(spec.kind, spec.field_id)
    except keys.InvalidKey:
        # Refused when it is keyed; it still needs a place in the order.
        return spec.field_id


def _plain(source: AttributeSource, raw: Any) -> Any:  # noqa: ANN401
    """One stored value from one non-empty source value: a scalar, None (the source value holds nothing), or the
    ``Unreadable`` reason it cannot be stored: the source's own refusal, or a value that is not a scalar."""
    value = source.plain_value(raw)
    if value is None or isinstance(value, Unreadable):
        return value
    return value if isinstance(value, (str, int, float)) else Unreadable.READ_FAILED


def _whole_value(source: AttributeSource, raw: Any) -> Any:  # noqa: ANN401
    """The stored value of one field, the unreadable marker when it cannot be stored whole, or None to leave it out."""
    if isinstance(raw, Unreadable):
        return unreadable(raw)
    if raw is None or raw in _EMPTY:
        return None
    if not isinstance(raw, list):
        value = _plain(source, raw)
        if isinstance(value, Unreadable):
            return unreadable(value)
        return None if value in (None, "") else value
    out: list[Any] = []
    for item in raw:
        if item is None or item == "":
            continue
        value = _plain(source, item)
        if value is None:
            # The list holds an item the mapper could not read: the rest is not the whole list.
            value = Unreadable.READ_FAILED
        if isinstance(value, Unreadable):
            return unreadable(value)
        if value != "":
            out.append(value)
    if len(out) > MAX_STORED_VALUES:
        return unreadable(Unreadable.OVER_CAP)
    return out or None


def record_values(source: AttributeSource, record: Mapping[str, Any],
                  fetched: Mapping[str, AttributeDefinition]) -> dict[str, Any]:
    """A record's values by catalog key, for the ``fetched`` fields (by ``source_field_ref``). A field the record leaves
    empty is left out, so an empty map clears what the record held.

    A value that cannot be stored whole is stored as the unreadable marker (``claims.unreadable``), never as the items
    that could be read: the source refused it (``record_fields`` or ``plain_value`` gave an ``Unreadable``), an item
    could not be read, or the list is longer than ``MAX_STORED_VALUES``. Left out, it would read as empty."""
    fields = source.record_fields(record)
    out: dict[str, Any] = {}
    for field_id, definition in fetched.items():
        raw = fields[field_id] if field_id in fields else source.unlisted_field(record, field_id)
        value = _whole_value(source, raw)
        if value is not None:
            out[definition.key] = value
    return out


@dataclass(frozen=True)
class AttributeKit:
    source: AttributeSource
    connector_id: str
    connector_name: str

    def __post_init__(self) -> None:
        if self.connector_id in (ANY_SOURCE, ORG_SCOPE):
            # A connector's fields are facts about its source: they never take a shared or an org scope.
            raise InvalidAttribute(f"a connector adapter cannot write scope {self.connector_id!r}")

    def definitions(self, fields: Iterable[Mapping[str, Any]], *, max_definitions: int = MAX_DEFINITIONS_PER_CONNECTOR,
                    max_fetched: int = MAX_FETCHED_FIELDS,
                    stored_chunks: Mapping[str, int] | None = None) -> DefinitionsPass:
        """The definitions of ``fields``, each with its values chunk: the one ``stored_chunks`` (the scope as last
        saved) gives a key that is still there, else the lowest chunk with room, in the source's field order."""
        specs = []
        for raw in fields:
            spec = self.source.field_spec(raw)
            if spec is not None and spec.field_id and spec.label.strip():
                specs.append(spec)
        specs.sort(key=lambda s: self.source.field_order(spec_ref(self.source, s)))
        out: list[AttributeDefinition] = []
        left_out = refused = 0
        for spec in specs:
            if len(out) >= max_definitions:
                left_out += 1
                continue
            if self.source.field_ids_per_kind and not spec.kind:
                # Its id names nothing without the kind: two such fields would share one key.
                refused += 1
                continue
            try:
                key = keys.make_key(self.connector_id, *((spec.kind,) if spec.kind else ()), spec.field_id)
                out.append(AttributeDefinition(
                    key=key, label=spec.label, type=spec.type, connector_name=self.connector_name,
                    connector_id=self.connector_id, aliases=spec.aliases,
                    visibility=field_visibility(spec, self.source.record_audiences),
                    cardinality=spec.cardinality, enum_values=spec.enum_values, row_only=spec.row_only,
                    status=DefinitionStatus.DEPRECATED if spec.deprecated else DefinitionStatus.ACTIVE,
                ))
            except (InvalidAttribute, keys.InvalidKey):
                refused += 1
        held = {k: c for k, c in (stored_chunks or {}).items() if c > 0}
        placed = assign_chunks([d.key for d in out], held)
        out = [replace(d, values_chunk=placed.get(d.key, 0)) for d in out]
        carried = frozenset(d.key for d in out if d.values_chunk > 0 and held.get(d.key) == d.values_chunk)
        return DefinitionsPass(tuple(out), left_out, refused, self.fetched(out, max_fetched=max_fetched), carried)

    def fetched(self, definitions: Iterable[AttributeDefinition], *,
                max_fetched: int = MAX_FETCHED_FIELDS) -> dict[str, AttributeDefinition]:
        """The fields the list call asks for, by ``source_field_ref``, in the source's order: values chunk 1 as stored on
        the definitions, or the first ``max_fetched`` when none carries a chunk (definitions built before chunks were
        stored)."""
        ordered = sorted(definitions, key=lambda d: self.source.field_order(source_field_ref(self.source, d)))
        if any(d.values_chunk > 0 for d in ordered):
            ordered = [d for d in ordered if d.values_chunk == FIRST_CHUNK]
        return {source_field_ref(self.source, d): d for d in ordered[:max_fetched]}

    def values(self, record: Mapping[str, Any], fetched: Mapping[str, AttributeDefinition]) -> dict[str, Any]:
        return record_values(self.source, record, fetched)

    async def register(self, config: ConfigurationService, org_id: str, fields: Iterable[Mapping[str, Any]],
                       fetch_within: Callable[[Mapping[str, AttributeDefinition]], Mapping[str, AttributeDefinition]]
                       | None = None, *, floor: TypeGenFloor | None = None,
                       before_retype: Callable[[frozenset[str]], Awaitable[None]] | None = None,
                       options_lost: Callable[[frozenset[str]], Awaitable[None]] | None = None,
                       before_join: Callable[[frozenset[str]], Awaitable[None]] | None = None,
                       **bounds: int) -> DefinitionsPass:
        """The definitions pass, saved as the connector's catalog scope; each key keeps the chunk the stored scope gave
        it, and a key this pass places in a later chunk loses any ``indexed`` before the placement is saved; when that
        coverage write fails, those keys keep the chunk they were saved with and are placed again next run, and one
        saved with no chunk is RESTRICTED until then. A source
        that deprecates removed fields keeps them, from the same read, appended with no chunk. A key the source no
        longer lists loses ``indexed`` in the same write, and so does a removed key that returns, in any chunk: the
        records read while it was gone hold no value for it. ``fetch_within``: the fetched fields the caller's list
        call can carry; one it leaves out loses ``indexed`` in the same write, since the record writes that follow
        replace each map without it. When that write fails nothing is fetched (``values_deferred``), so those writes keep
        every stored value and the caller must treat the values as unread. A catalog read or save that fails raises: read as empty, the scope would place every key again.
        ``floor``: the scope's type generation floor beside its records (``type_gen_floor``); every connector whose
        values the claim writer stores passes it. A scope with a floor and no pointer lost its history: every key is
        demoted as on a heal, since the save gives every key a new type generation; so is one whose pointer holds no count
        (a build from before the floor saved it). ``before_retype``: called with the keys this save will retype, before
        the save and with their demotion; when it raises nothing is saved, so the next pass sees the change again.
        ``options_lost``: for a source that drops a removed option from its records without marking them changed, so a
        listing from a watermark never reaches them: called, as ``before_retype`` is, with the enum keys that lost an
        option the stored scope listed, which are demoted with the rest until the caller has read their records again.
        ``before_join``: the same for the keys new to a stored scope (not retyped), for a source whose sync reads only
        records that changed: a field added to the source leaves every record it did not touch unknown for the new key
        until something reads that record again."""
        store = GenerationalCatalogStore(config)
        stored: tuple[AttributeDefinition, ...] = ()
        if self.source.deprecates_removed:
            try:
                stored = prior = await store.load_scope(org_id, self.connector_id)
                heals = False
            except CatalogRolledBack:
                # An older build rewrote the scope: what it holds is not this adapter's, and this save heals it. Its
                # generation still holds the placement the save must keep.
                prior = await store.stored_generation(org_id, self.connector_id)
                heals = True
        else:
            prior = await store.stored_generation(org_id, self.connector_id)
            heals = await store.rolled_back(org_id, self.connector_id)
        if floor is not None and not heals and await store.type_gen(org_id, self.connector_id) == 0:
            # No pointer, or one a build from before the floor saved: either way no count bounds the records' stamps.
            heals = await floor.read() is not None
        held = {d.key: d.values_chunk for d in prior if d.values_chunk > 0}
        found = self.definitions(fields, stored_chunks=held, **bounds)
        before = {d.key: d for d in prior}
        # A save that heals a rolled-back scope raises every kept key's type generation, as a type change does.
        retyped = frozenset(d.key for d in found.definitions if heals or (
            (b := before.get(d.key)) is not None and (b.type, b.cardinality) != (d.type, d.cardinality)))
        # A key new to a stored scope takes a new type generation too (a removed key that returns looks new), so its
        # records' old values already read unknown: demoted with the rest, but its failed demotion does not fail the pass.
        joined = frozenset(d.key for d in found.definitions if prior and d.key not in before)
        cut: set[str] = set()
        if fetch_within is not None:
            kept = dict(fetch_within(found.fetched))
            cut = {d.key for fid, d in found.fetched.items() if fid not in kept}
            found = replace(found, fetched=kept, cut=len(cut))
        live = {d.key for d in found.definitions}
        # Saved with no chunk: a key the source had stopped listing (``_keep_removed``), or one whose demotion failed
        # below. Either way no pass read it in chunk 1, so chunk 1 does not carry an ``indexed`` it still holds.
        restored = {d.key for d in stored if d.values_chunk == 0}
        placed = {d.key for d in found.definitions if d.key not in found.carried
                  and (d.values_chunk > FIRST_CHUNK or (d.values_chunk == FIRST_CHUNK and d.key in restored))}
        removed_keys = ({d.key for d in stored} | set(held)) - live
        lost = frozenset() if options_lost is None else frozenset(
            d.key for d in found.definitions if d.key not in retyped and (b := before.get(d.key)) is not None
            and b.type is AttributeType.ENUM and {o for o, _ in b.enum_values} - {o for o, _ in d.enum_values})
        # A retyped key's records hold values read under the old type: none is current until it is read again.
        demoted = placed | removed_keys | cut | retyped | joined | lost
        if retyped and before_retype is not None:
            await before_retype(retyped)
        if lost and options_lost is not None:
            await options_lost(lost)
        if (new := joined - retyped) and before_join is not None:
            await before_join(new)
        if demoted:
            # Before the scope is saved: once saved, the next pass reads a placed key as carried and would keep an
            # ``indexed`` it earned in another chunk, and a removed key keeps an ``indexed`` the records read while it
            # was gone no longer back, should this sync stop before it records coverage. When a source that deprecates
            # removed fields fails this write, the next run demotes the key again, still removed or restored.
            try:
                await CoverageStore(config).update(org_id, self.connector_id, lambda current: {
                    key: BUILDING if key in demoted and state == INDEXED else state for key, state in current.items()})
            except Exception as e:
                if retyped or lost:
                    # Not saved: the next pass would compare against the new type, see no change and leave the key
                    # indexed while its records hold values read under the old one. The caller reads the pass as
                    # failed, as for a failed save, and the next run demotes and saves again.
                    raise
                # The definitions are still saved, so discovery never waits on the coverage store. These keys keep
                # the chunk they were saved with (none for a new key: never chunk 1, whose list request is full), so
                # nothing reads them under a placement their coverage was not demoted for; the next run retries.
                # One left with no chunk is RESTRICTED until a demotion lands: a returning key still reads
                # ``indexed`` and is answered from chunk 1, whose next write keeps its old value under a fresh stamp.
                # One that keeps a stored chunk keeps its visibility: its coverage was earned in that chunk.
                error_class.log_failure(logger, "attributes.adapter.placement_deferred", e, level=logging.WARNING,
                                        include_error_text=False, connector_id=self.connector_id, keys=len(placed),
                                        removed=len(removed_keys), cut=len(cut))
                found = replace(found, definitions=tuple(
                    self._deferred(d, held.get(d.key, 0)) if d.key in placed else d for d in found.definitions),
                    fetched={} if cut else {fid: d for fid, d in found.fetched.items() if d.key not in placed},
                    values_deferred=bool(cut))
        removed = 0
        if self.source.deprecates_removed:
            found, removed = self._keep_removed(
                found, stored, bounds.get("max_definitions", MAX_DEFINITIONS_PER_CONNECTOR))
        await store.save_scope(org_id, self.connector_id, found.definitions, floor=floor)
        # Uncached and after the save: the values this sync reads next are stamped with it, and one taken before the
        # save would leave a key this save retyped unknown on every record the sync reads.
        found = replace(found, read_gen=await store.type_gen(org_id, self.connector_id), retyped=retyped)
        log_event(logger, "attributes.adapter.registered", level=logging.DEBUG, connector_id=self.connector_id,
                  definitions=len(found.definitions), left_out=found.left_out, refused=found.refused,
                  restricted=found.restricted, fetched=len(found.fetched), deprecated_removed=removed,
                  retyped=len(retyped))
        return found

    async def scope_generation(self, config: ConfigurationService, org_id: str) -> str:
        """The generation the stored scope names now: read when a run starts, while its lease is current, and passed to
        ``restrict_stored``. A read the store did not serve raises."""
        return await GenerationalCatalogStore(config).generation(org_id, self.connector_id)

    async def restrict_stored(self, config: ConfigurationService, org_id: str, *, only_over: str,
                              floor: TypeGenFloor | None = None) -> int:
        """After a definitions pass that did not finish: the stored scope saved again with every definition RESTRICTED,
        so no reader is shown a value under a visibility this run could not confirm (the source may have made the field
        staff-only or removed it since). Chunks are kept as stored; the next pass that finishes gives each field the
        visibility the source shows. A scope only v1 holds is restricted too: readers fall back to it, and its
        restricted copy is the scope's first generation.

        ``only_over`` is the generation the run read when it started (``scope_generation``), or the one its own last
        save returned. The scope is restricted only while it still names that generation, checked again in the swap's
        compare-and-set: a scope saved since by anyone else, a run that took the connector over included, is left as it
        is (0 returned). Returns how many definitions were open; a read or save that fails raises."""
        store = GenerationalCatalogStore(config)
        stored, generation = await store.load_scope_generation(org_id, self.connector_id)
        opened = sum(1 for d in stored if d.visibility is not Visibility.RESTRICTED)
        if generation != only_over:
            log_event(logger, "attributes.adapter.restrict_superseded", level=logging.INFO,
                      connector_id=self.connector_id, definitions=len(stored))
            return 0
        if opened:
            try:
                await store.save_scope(org_id, self.connector_id, tuple(
                    d if d.visibility is Visibility.RESTRICTED else dataclasses.replace(d, visibility=Visibility.RESTRICTED)
                    for d in stored), only_over=only_over, floor=floor)
            except CatalogScopeMoved:
                log_event(logger, "attributes.adapter.restrict_superseded", level=logging.INFO,
                          connector_id=self.connector_id, definitions=len(stored))
                return 0
        log_event(logger, "attributes.adapter.restricted_unconfirmed", level=logging.WARNING,
                  connector_id=self.connector_id, definitions=len(stored), restricted=opened)
        return opened

    @staticmethod
    def _deferred(d: AttributeDefinition, chunk: int) -> AttributeDefinition:
        if chunk > 0:
            return replace(d, values_chunk=chunk)
        return replace(d, values_chunk=0, visibility=Visibility.RESTRICTED)

    @staticmethod
    def _keep_removed(found: DefinitionsPass, stored: Iterable[AttributeDefinition],
                      max_definitions: int) -> tuple[DefinitionsPass, int]:
        """``found`` with every stored definition the source no longer lists appended as deprecated. Appended, never
        fetched: the list call cannot return a value of a field the source removed, and placed last it moves no live
        key's chunk; with no chunk, no values pass asks the source for it. RESTRICTED: the source shows a field it no longer lists to nobody, so the values records still hold
        for it must not stay open to every reader. Bounded with the live ones; past the bound one is counted in
        ``left_out``."""
        live = {d.key for d in found.definitions}
        gone = sorted((d for d in stored if d.key not in live), key=lambda d: d.key)
        room = max(0, max_definitions - len(found.definitions))
        kept = [dataclasses.replace(d, status=DefinitionStatus.DEPRECATED, visibility=Visibility.RESTRICTED,
                                    values_chunk=0) for d in gone[:room]]
        return dataclasses.replace(found, definitions=(*found.definitions, *kept),
                                   left_out=found.left_out + len(gone) - len(kept)), len(kept)

    async def write_first_chunk(self, data_store: Any, fetched: Iterable[AttributeDefinition],  # noqa: ANN401
                                reads: Sequence[ChunkRead], log: logging.Logger) -> bool:
        """Values chunk 1 of records just upserted, as connector claims. False when the write failed: the records'
        values are then unknown until a later read writes them, and the chunk stays out of ``indexed``."""
        if not reads:
            return True
        try:
            await data_store.write_claim_chunk(self.connector_id, FIRST_CHUNK, [d.key for d in fetched], reads)
        except Exception as e:
            error_class.log_failure(log, f"{self.source.log_name}.claims.chunk_failed", e, include_error_text=False,
                                    connector_id=self.connector_id, chunk=FIRST_CHUNK, records=len(reads))
            return False
        return True

    async def record_coverage(self, config: ConfigurationService, org_id: str,
                              definitions: Iterable[AttributeDefinition], fetched: Iterable[AttributeDefinition], *,
                              complete: bool, log: logging.Logger, carried: Iterable[str] = (),
                              stale: bool = False) -> bool:
        """The coverage of every defined key, not only the fetched ones, so a filter on any of them is never answered
        as a missing attribute. A key reads ``indexed`` only while every pass since it became indexed read it: chunk 1
        (the ``fetched`` keys) is ``indexed`` once one pass read every record with its values and wrote every claim,
        and a key this pass did not read is ``building`` (or ``not_fetched`` past the last chunk). Places are by
        position, so a field added ahead of others pushes the last one out of the fetched window; records read while it
        is out hold no value for it, so it must neither stay ``indexed`` nor bring ``indexed`` back when it returns. A key
        of a later chunk keeps ``indexed`` its values pass gave it, when its chunk is ``carried`` from the stored scope
        (``DefinitionsPass.carried``): this pass stamped chunk 1 only, so its chunk's stamps still say which records
        hold current values. A key placed by this pass may have been ``indexed`` in another chunk, so it is
        ``building``. ``stale``: this pass's reads cannot show the values current (a listing that starts at a sync
        window never reaches the records last changed before it), so a chunk 1 key that was ``indexed`` goes back to
        ``building`` instead of keeping it through an incomplete pass. A write that fails is logged and answers False:
        ``indexed`` then waits for the next call that says ``complete``."""
        ordered = list(definitions)
        read = {d.key for d in fetched}
        done = {FIRST_CHUNK} if complete else set()
        chunks = chunk_of(ordered)
        kept = set(carried)

        def mutate(current: dict[str, str]) -> dict[str, str]:
            out = {}
            for key, planned in plan(ordered, done).items():
                if key not in read and chunks.get(key, 0) > FIRST_CHUNK and planned == BUILDING:
                    out[key] = INDEXED if key in kept and current.get(key) == INDEXED else BUILDING
                elif key not in read:
                    out[key] = BUILDING if planned == INDEXED else planned
                elif planned == BUILDING and current.get(key) == INDEXED and not stale:
                    out[key] = INDEXED
                else:
                    out[key] = planned
            return out

        try:
            await CoverageStore(config).update(org_id, self.connector_id, mutate)
        except Exception as e:
            error_class.log_failure(log, f"{self.source.log_name}.claims.coverage_failed", e, include_error_text=False,
                                    connector_id=self.connector_id)
            return False
        return True
