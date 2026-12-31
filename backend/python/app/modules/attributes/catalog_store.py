"""The attribute catalog in the config store, version 2: immutable generations behind one pointer per scope.

Layout, under ``/services/attributeCatalog/v2/<org>/<scope>/`` (scope ``*`` is stored as ``any``):

- ``g/<generation>/<page>``: pages of definition rows (``rows.py``), each with its key's epoch, written once and never
  rewritten;
- ``pointer``: ``{"gen", "pages", "count", "digest", "retired", "epoch_floor", "type_gen", "fence", "v1_sealed"}``,
  swapped with ``compare_and_set_config``. It holds nothing per key, so its size does not grow with the scope or its
  history.

A reader reads the pointer, then that generation's pages, so it sees one whole save or the one before it, never a
mix of two (the v1 layout rewrote pages in place, so a reader between two page writes could miss a definition).
A generation id starts with its creation time, so garbage collection can tell an abandoned write (old, not pointed
at) from one in flight (young). A generation the pointer moved away from is kept for ``CATALOG_GC_GRACE_S`` in case a
reader that read the old pointer is still reading its pages.

Each row carries its key's ``key_epoch``: a save that changes a field that shapes index documents (row-only,
visibility, capabilities, ...) bumps that key's epoch in the generation the swap publishes, so the projector can tell
which documents need re-projecting. A removed key leaves no row; ``epoch_floor`` is the highest epoch any
removed key had, and a key that is new to the scope starts above it, so a key that comes back never reuses an epoch
documents may still carry for it.

``type_gen`` counts the scope's changes of type: a save in which a kept key's type or cardinality changed, or a key
joined a scope that already has a pointer (a removed key that returns looks new), raises it by one and writes the new
number on each such key's row (``_type_gen``), in the generation the same swap publishes, so a
reader never sees the new type without its number. A record's values stamped with an older number were read under the
old type and read as unknown (``values_pass.connector_stale``). A scope's first pointer starts the count at the time in
seconds.

The pointer lives in the config store and the stamps in the graph store, so a lost pointer must not lose the bound on
the stamps. A save given a ``TypeGenFloor`` (a connector's scope, whose records carry stamps) keeps one beside the
records: it raises the floor to the count it is about to publish before the pointer swap, so floor >= count >= every
stamp, a writer that took its number before the loss included. A save that finds a floor under no pointer, or under a
pointer with no count (a build from before the floor saved the scope and dropped every number), reads it as a lost
history: every key takes a new number above ``max(floor, now)``, so every key's ``type_gen`` is above 0, the check is
on and every old stamp is below it. Every key's epoch is raised too: with no pointer the projector still holds the
epochs the lost pointer named, and under an uncounted pointer the older build's projector, which has no guard, may have
projected a value read under an old type as current. With no pointer and no floor the save cannot tell a lost scope from a new one and
starts at the time, as before. A floor read or raise the store did not serve fails the save (an outage is not "no
floor"), with one exception: a floor read the store did not serve, in a save over a pointer that holds a count that
publishes that same count, a save that changes nothing included. That save issues no number, so the unread floor
decides nothing in it: it goes on without raising the floor, so an unreadable floor does not hold back a visibility
change or fail an unchanged run's register (which would send the connector to restrict every field). The same holds
for a raise the store did not serve in such a save: one that finds the floor missing or below the count still tries to
put it back, and when the store refuses the write it logs ``attribute_catalog.type_gen_floor_unraised`` and goes on,
since the gap was there before the save and stays after it, and failing would only keep a field made staff-only open.
A raise the store did not serve fails every save that publishes a higher count. A floor lost on its own is put back by
the next save the store serves; that matters only if the pointer is lost too before then, and then the clock seed
below applies. Residual: a
scope whose pointer and floor are both lost while its records stay starts again at the time with every key at 0, so its
old values read as current until each key is retyped; a save with no floor (a scope no connector stamps) keeps that
clock seed.

v1 (``V1_ROOT``, pages rewritten in place) is read only for a scope with no pointer, and never written. No release tag
holds code that reads it (it first exists in ``V1_FIRST_COMMIT``), but an untagged main build from before the seal may
still run against the store (docs/record-index.md, "Rollback"). After a save publishes, it deletes the v1 pages it
read before its swap (each only if unchanged since) and leaves one key, the seal ``<V1_ROOT>/<org>/<scope>/v2`` =
``{"v": 2, "seal": <token>}``, with a random token made for each create call. It then reads the seal back and marks the
pointer ``v1_sealed`` with the token it read (its create is a no-op when another sealer's seal is there). A v1-only
build reads the seal as no definitions, and its own save of the scope deletes it, since it deletes every key of the
directory that is not one of its pages. So a sealed pointer over a directory that is not exactly the seal, or over a
seal whose token is not the pointer's, means a v1-only build wrote the scope after v2 marked it: a sealer that paused
before its create can put a seal back after a v1 save deleted it, but never the marked token. The scope is then read
as ``CatalogRolledBack`` (never as the stale generation, which may hold a field the v1 build closed), and the next save
logs ``attribute_catalog.v1_write_after_v2``, publishes even when its definitions did not change, raises every key's
epoch above any the old generation had (documents may carry shapes no generation recorded) and seals again. A v1 page
written after that save read the directory stays, and the save after it finds it. Detection is one directory listing
and one uncached read of the seal per sealed scope, the same on every store; a seal read the store did not serve raises
the store's error, like any other read here. A pointer an older build left with a ``closing`` list is still read; the
next swap drops it.

Deleting is safe because of the pointer's compare-and-set, not because of clocks. Before its first delete, ``collect``
swaps the pointer it read to the same pointer with ``fence`` one higher, and deletes only if that swap wins. A save that
read the pointer before the fence can then no longer publish (its swap expects the old pointer), so no generation
``collect`` deletes can become the pointed one; a save that published first makes the fence swap lose, and nothing is
deleted. The grace only spares a reader still reading a generation the pointer has left.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Protocol

from app.config.configuration_service import ConfigConflict
from app.modules.attributes import keys
from app.modules.attributes.definition import AttributeDefinition, InvalidAttribute
from app.modules.attributes.rows import (
    CatalogRowError,
    definition_from_row,
    definition_to_row,
)
from app.modules.record_index.catalog import ScopedDefinitions, definitions_from_rows
from app.modules.record_index.stores import (
    CATALOG_PAGE_MAX_STORED_BYTES as CATALOG_PAGE_MAX_STORED_BYTES,
)
from app.modules.record_index.stores import CATALOG_PAGE_SIZE as CATALOG_PAGE_SIZE
from app.modules.record_index.stores import CATALOG_ROOT as V1_ROOT
from app.modules.record_index.stores import StoreWriteFailed
from app.modules.record_index.stores import paginate as paginate
from app.modules.record_index.stores import stored_page_bytes as stored_page_bytes
from app.utils import error_class
from app.utils.logging_fields import log_event
from harness_core.contracts.canonical_json import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.config.configuration_service import ConfigSnapshot, ConfigurationService

logger = logging.getLogger(__name__)

V2_ROOT = "/services/attributeCatalog/v2"
#: The commit that first wrote the v1 layout. No release tag holds it: v1 was only ever written by untagged main builds.
V1_FIRST_COMMIT = "c2c731c50c"
#: The last commit that changed how v1 pages are written; every build from it up to the seal writes them the same way.
V1_LAST_WRITER = "812fa1e006"
#: The key, in a scope's v1 directory, that seals it. Its value is ``{"v": V1_SEAL_VERSION, "seal": <token>}`` with a
#: token made per create call: a mapping, which a v1-only reader parses as no definitions.
V1_SEAL = "v2"
V1_SEAL_VERSION = 2
#: Parsed definitions take about twice their JSON size in memory (measured 1.9x); the cache counts that.
_PARSED_FACTOR = 2
#: Seconds a generation outlives the pointer moving away from it, and an unpointed one its creation.
CATALOG_GC_GRACE_S = 3_600
#: Bytes of parsed definitions the read cache keeps across orgs; generations never change, so a hit is never stale.
CATALOG_CACHE_BYTES = 268_435_456
#: Pointer swaps tried before a save gives up to a concurrent writer.
MAX_CAS_RETRIES = 5
#: Retired generations a pointer remembers at most; one retired less than the grace ago is kept up to this many.
MAX_RETIRED = 256
_POINTER = "pointer"
_GENERATIONS = "g"
#: A page row's epoch; a leading underscore keeps it apart from every definition field name.
_EPOCH = "_epoch"
#: A page row's type generation (``AttributeDefinition.type_gen``), beside its epoch.
_TYPE_GEN = "_type_gen"
#: Pointer field: the scope's type generation, the number a writer stamps on the values it reads.
TYPE_GEN = "type_gen"
#: Row fields only the catalog writes.
_ROW_MACHINERY = (_EPOCH, _TYPE_GEN)
#: Pointer field an older build wrote while a save was in flight; still read, never written.
_CLOSING = "closing"
#: Pointer field: the token of the seal the scope's v1 directory held when it was marked. Anything beside that seal
#: since, or another seal in its place, is a v1-only build's write.
_V1_SEALED = "v1_sealed"
_SEAL_TOKEN = "seal"
#: Pointer field ``collect`` raises with a compare-and-set before it deletes, so every save that read the pointer
#: before then loses its swap.
_FENCE = "fence"


class CatalogUnreadable(RuntimeError):
    """What the store served is not a catalog this build can trust (malformed, missing pages, rolled back); never read
    as empty. A read the store did not serve raises the store's own error instead, so containing this to one scope
    never hides an outage."""


class CatalogRolledBack(CatalogUnreadable):
    """A build that reads only v1 wrote the scope after v2 sealed it; the scope is unreadable until its next save."""


class CatalogPagesMissing(CatalogUnreadable):
    """The pointer names a generation whose pages are gone. Only a save asked to ``rebuild`` writes over it."""


class CatalogWriteConflict(RuntimeError):
    """Other writers kept winning the pointer swap."""


class TypeGenFloor(Protocol):
    """A bound on every ``type_gen`` a scope's records can hold, kept in the store that holds the records, so it is lost
    only with them. ``read`` answers None when there is none; ``raise_to`` never lowers it. Both raise when the store did
    not answer."""

    async def read(self) -> int | None: ...

    async def raise_to(self, count: int) -> None: ...


#: ``generation``'s answer for a scope no v2 save wrote (generation ids are never empty): a save
#: ``only_over`` it is made only while the scope still has no pointer.
NO_GENERATION = ""


class CatalogScopeMoved(RuntimeError):
    """A save made only over the generation its caller loaded found the scope pointing at another one: a later save
    published since, and what the caller built from the older generation must not replace it."""


def _seal_token(value: object) -> str | None:
    token = value.get(_SEAL_TOKEN) if isinstance(value, dict) else None
    return token if isinstance(token, str) and token else None


def _rows_of(definitions: Sequence[AttributeDefinition]) -> str:
    return _digest(sorted((definition_to_row(d) for d in definitions), key=lambda r: str(r["key"])))


def _slug(scope: str) -> str:
    return "any" if scope == keys.ANY_SOURCE else scope


def _unslug(slug: str) -> str:
    return keys.ANY_SOURCE if slug == "any" else slug


def _json_bytes(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _digest(rows: list[dict[str, Any]]) -> str:
    return canonical_digest(rows)


def _page_row(row: dict[str, Any], epoch: int, type_gen: int) -> dict[str, Any]:
    """A definition row as a page holds it: with its epoch and type generation when they are not 0."""
    extra = {k: v for k, v in ((_EPOCH, epoch), (_TYPE_GEN, type_gen)) if v}
    return {**row, **extra} if extra else row


def generation_created_ms(gen: str) -> int | None:
    head = gen.partition("-")[0]
    return int(head) if head.isdigit() else None


def _next_epochs(old: Sequence[AttributeDefinition], new_shapes: dict[str, object],
                 floor: int | None) -> tuple[dict[str, int], int | None]:
    """Each new key's epoch and the scope's floor after a save from ``old``. A kept key is bumped when its shape
    changed; a removed key raises the floor to its epoch; a key new to the scope starts above the floor (0 while no key
    was ever removed), so a key that comes back always differs from the epoch it left with."""
    old_by_key = {d.key: d for d in old}
    for key, d in old_by_key.items():
        if key not in new_shapes:
            floor = max(floor if floor is not None else 0, d.key_epoch)
    epochs: dict[str, int] = {}
    for key, shape in new_shapes.items():
        before = old_by_key.get(key)
        if before is None:
            epochs[key] = 0 if floor is None else floor + 1
        else:
            epochs[key] = before.key_epoch + (1 if before.projection_shape() != shape else 0)
    return epochs, floor


def _retyped(before: AttributeDefinition, after: AttributeDefinition) -> bool:
    """A value read under ``before`` may parse under ``after`` as another value: its type or its cardinality changed."""
    return (before.type, before.cardinality) != (after.type, after.cardinality)


def _count_of(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _next_type_gens(old: Sequence[AttributeDefinition], kept: Sequence[AttributeDefinition], held: object,
                    now_s: int, *, every_key: bool, joined_count: bool) -> tuple[dict[str, int], int]:
    """Each kept key's type generation and the scope's after a save from ``old``. ``held`` is the pointer's count (none
    on a first pointer, or one an older build wrote: the time in seconds then). A retyped key, or every key with
    ``every_key`` (a history no generation recorded), takes the count one higher; any other key keeps its own.
    ``joined_count``: a key new to a scope that already has a pointer takes it too. A removed key leaves no row, so
    one that returns looks new, and its records may still hold values read under the type it had before."""
    base = _count_of(held) or now_s
    old_by_key = {d.key: d for d in old}
    retyped = {d.key for d in kept if every_key or (
        (b := old_by_key.get(d.key)) is not None and _retyped(b, d)) or (joined_count and b is None)}
    count = base + 1 if retyped else base
    gens = {d.key: count if d.key in retyped else (old_by_key[d.key].type_gen if d.key in old_by_key else 0)
            for d in kept}
    return gens, count


async def _read_floor(floor: TypeGenFloor | None, held_count: int | None) -> tuple[int | None, Exception | None]:
    """The floor, and the error of a read the store did not serve when the save may still go on without it: over a
    pointer that holds a count, a save that publishes the same count leaves floor >= count >= every stamp as it found
    it, so a visibility change (a field made staff-only) is not held back by the graph store. Any other save raises."""
    if floor is None:
        return None, None
    try:
        return await floor.read(), None
    except Exception as e:
        if held_count is None:
            raise
        return None, e


def _log_floor_unread(error: Exception, org_id: str, scope: str) -> None:
    error_class.log_failure(logger, "attribute_catalog.type_gen_floor_unread", error, level=logging.WARNING,
                            include_error_text=False, target_org_id=org_id, scope=scope)


async def _keep_floor(floor: TypeGenFloor | None, held: int | None, count: int | None, *, excused: bool,
                      org_id: str, scope: str) -> None:
    """Raise the floor to ``count`` when it is below. The raise is always tried; with ``excused`` (a save that publishes
    the count the pointer already holds, so issues no number) a raise the store did not serve is logged and the save goes
    on: the gap was there before the save and stays after it, and failing would only keep a field made staff-only open.
    Any other save fails on it, since writers stamp the count it publishes."""
    if floor is None or count is None or count <= (held or 0):
        return
    try:
        await floor.raise_to(count)
    except Exception as e:
        if not excused:
            raise
        error_class.log_failure(logger, "attribute_catalog.type_gen_floor_unraised", e, level=logging.WARNING,
                                include_error_text=False, target_org_id=org_id, scope=scope, count=count,
                                held_floor=held)


class CatalogReadCache:
    """Parsed generations by (org, scope, generation), least recently used dropped first past ``max_bytes``."""

    def __init__(self, max_bytes: int = CATALOG_CACHE_BYTES) -> None:
        self._max = max_bytes
        self._bytes = 0
        self._items: OrderedDict[tuple[str, str, str], tuple[tuple[AttributeDefinition, ...], int]] = OrderedDict()

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def get(self, org_id: str, scope: str, gen: str) -> tuple[AttributeDefinition, ...] | None:
        hit = self._items.get((org_id, scope, gen))
        if hit is None:
            return None
        self._items.move_to_end((org_id, scope, gen))
        return hit[0]

    def put(self, org_id: str, scope: str, gen: str, definitions: tuple[AttributeDefinition, ...], size: int) -> None:
        if size > self._max:
            return
        key = (org_id, scope, gen)
        if key in self._items:
            self._bytes -= self._items.pop(key)[1]
        self._items[key] = (definitions, size)
        self._bytes += size
        while self._bytes > self._max:
            _, (_, dropped) = self._items.popitem(last=False)
            self._bytes -= dropped


class GenerationalCatalogStore:
    """``CatalogStore`` over v2 generations, reading v1 for a scope not yet written as v2."""

    def __init__(self, config: ConfigurationService, *, cache: CatalogReadCache | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._config = config
        self._cache = cache if cache is not None else CatalogReadCache()
        self._clock = clock

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    @staticmethod
    def _scope_dir(org_id: str, scope: str) -> str:
        return f"{V2_ROOT}/{org_id}/{_slug(scope)}/"

    @staticmethod
    def _v1_dir(org_id: str, scope: str) -> str:
        return f"{V1_ROOT}/{org_id}/{_slug(scope)}/"

    async def _list(self, org_id: str, directory: str) -> list[str]:
        """The keys under ``directory``, each starting with it. A configuration service may list a key with the
        organization's id ahead of it; only ``org_id``'s is taken off. Any other form raises: such a key is never
        read or deleted, and its directory is never taken for empty."""
        keys = []
        for listed in await self._config.list_keys_in_directory(directory):
            key = listed if listed.startswith(directory) else listed.removeprefix(org_id)
            if not key.startswith(directory):
                raise CatalogUnreadable("the catalog's key listing has a key of an unknown form")
            keys.append(key)
        return keys

    async def _read_seal(self, org_id: str, scope: str) -> object:
        """The seal's value, read uncached. A read the store did not serve raises the store's error: never a clean
        scope, never a rollback, and never ``CatalogUnreadable``, which ``load_by_scope`` contains to the scope."""
        return await self._config.get_config(self._v1_dir(org_id, scope) + V1_SEAL, use_cache=False,
                                             raise_on_error=True, keep_in_cache=False)

    async def _rolled_back(self, org_id: str, scope: str, pointer: dict[str, Any],
                           listed: set[str] | None = None) -> bool:
        """For a sealed pointer: a v1-only build wrote the scope since it was marked. The directory must be exactly the
        seal, and the seal must carry the token the pointer was marked with: a seal a v1 save deleted can be put back
        by a sealer that paused before its create, but only with another token. A mark this build cannot read (the
        boolean an earlier build wrote, or a seal with no token) counts as rolled back, so the next save heals it."""
        token = pointer.get(_V1_SEALED)
        if not isinstance(token, str) or not token:
            return True
        directory = self._v1_dir(org_id, scope)
        if listed is None:
            listed_keys, seal = await asyncio.gather(self._list(org_id, directory),
                                                     self._read_seal(org_id, scope))
            listed = set(listed_keys)
        elif listed == {directory + V1_SEAL}:
            seal = await self._read_seal(org_id, scope)
        else:
            return True
        return listed != {directory + V1_SEAL} or _seal_token(seal) != token

    async def _pointer(self, org_id: str, scope: str) -> dict[str, Any] | None:
        raw = await self._config.get_config(self._scope_dir(org_id, scope) + _POINTER, use_cache=False,
                                            raise_on_error=True)
        if raw is None:
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("gen"), str) or not isinstance(raw.get("pages"), int):
            raise CatalogUnreadable(f"catalog pointer of scope {scope} is malformed")
        closing = raw.get(_CLOSING, [])
        if not isinstance(closing, list) or not all(isinstance(k, str) for k in closing):
            raise CatalogUnreadable(f"catalog pointer of scope {scope} is malformed")
        fence = raw.get(_FENCE, 0)
        if not isinstance(fence, int) or isinstance(fence, bool):
            raise CatalogUnreadable(f"catalog pointer of scope {scope} is malformed")
        return raw

    # ---- reads -------------------------------------------------------------------------------------------------

    async def load(self, org_id: str) -> list[AttributeDefinition]:
        """Every scope of the org. A store failure or an unreadable page raises: a scope read as empty would answer
        "no such attribute" for a source whose attributes exist."""
        scoped = await self.load_by_scope(org_id)
        if scoped.unreadable:
            raise scoped.unreadable[min(scoped.unreadable)]
        return scoped.definitions()

    async def load_by_scope(self, org_id: str) -> ScopedDefinitions:
        """Every scope of the org, each read on its own, so a scope whose stored content cannot be trusted
        (``CatalogUnreadable``: a rollback, a malformed pointer or page, missing pages) is named in ``unreadable`` and
        the others still answer. A listing or a read the store did not serve, a scope's seal included, raises: an outage
        is not an unreadable scope. Only content this module judged raises ``CatalogUnreadable``."""
        prefix = f"{V2_ROOT}/{org_id}/"
        listed = await self._list(org_id, prefix)
        v2_scopes = sorted({_unslug(k[len(prefix):].split("/", 1)[0])
                            for k in listed if k.endswith("/" + _POINTER)})
        scopes: dict[str, tuple[AttributeDefinition, ...]] = {}
        unreadable: dict[str, Exception] = {}
        for scope in v2_scopes:
            try:
                scopes[scope] = await self.load_scope(org_id, scope)
            except CatalogUnreadable as exc:
                unreadable[scope] = exc
        for scope, defs in (await self._load_v1(org_id, skip=set(v2_scopes))).items():
            scopes[scope] = tuple(defs)
        return ScopedDefinitions(scopes, unreadable)

    async def load_scopes(self, org_id: str, scopes: Sequence[str]) -> list[AttributeDefinition]:
        """``scopes`` only, each from its generation or, for a scope with no pointer, from v1: what ``load`` answers for
        them, read without listing the org's other scopes."""
        out: list[AttributeDefinition] = []
        for scope in dict.fromkeys(scopes):
            pointer = await self._pointer(org_id, scope)
            if pointer is not None:
                # The pointer just read decides the generation: a scope whose generation is cached costs this one read.
                out.extend(await self._load_scope_from(org_id, scope, pointer))
            else:
                out.extend(await self._load_v1_scope(org_id, scope))
        return out

    async def load_scope(self, org_id: str, scope: str) -> tuple[AttributeDefinition, ...]:
        return await self._load_scope_from(org_id, scope, await self._pointer(org_id, scope))

    async def generation(self, org_id: str, scope: str) -> str:
        """The generation the scope's pointer names now, ``NO_GENERATION`` for a scope no v2 save wrote. A read the store
        did not serve raises."""
        pointer = await self._pointer(org_id, scope)
        return NO_GENERATION if pointer is None else pointer["gen"]

    async def load_scope_generation(self, org_id: str, scope: str) -> tuple[tuple[AttributeDefinition, ...], str]:
        """The scope as readers see it and the generation it was read from. A scope no v2 save wrote is read from v1, as
        ``load_scopes`` and ``load_by_scope`` read it, with ``NO_GENERATION``."""
        pointer = await self._pointer(org_id, scope)
        if pointer is None:
            return tuple(await self._load_v1_scope(org_id, scope)), NO_GENERATION
        loaded, read_from = await self._load_scope_with_pointer(org_id, scope, pointer)
        return loaded, NO_GENERATION if read_from is None else read_from["gen"]

    async def type_gen(self, org_id: str, scope: str) -> int:
        """The scope's type generation as the pointer holds it now, read uncached; 0 for a scope with no pointer or one
        an older build wrote. A writer takes it before the source call whose values it stamps: a number read earlier is
        lower, which only makes the values read as unknown. A read the store did not serve raises."""
        pointer = await self._pointer(org_id, scope)
        return 0 if pointer is None else (_count_of(pointer.get(TYPE_GEN)) or 0)

    async def rolled_back(self, org_id: str, scope: str) -> bool:
        """Whether a v1-only build wrote the scope after v2 sealed it: the next save heals it and gives every kept key a
        new type generation. A read the store did not serve raises."""
        pointer = await self._pointer(org_id, scope)
        return pointer is not None and _V1_SEALED in pointer and await self._rolled_back(org_id, scope, pointer)

    async def stored_chunks(self, org_id: str, scope: str) -> dict[str, int]:
        """Each key's values chunk in the generation the scope's pointer names; empty for a scope no v2 save wrote. Read
        even when a v1-only build wrote the scope since: that build stores no chunk, so the generation still holds the
        placement the next save must keep. A store failure or a generation with missing pages raises."""
        return {d.key: d.values_chunk for d in await self.stored_generation(org_id, scope) if d.values_chunk > 0}

    async def stored_generation(self, org_id: str, scope: str) -> tuple[AttributeDefinition, ...]:
        """The definitions of the generation the scope's pointer names, read as ``stored_chunks`` reads them: even when a
        v1-only build wrote the scope since; empty for a scope no v2 save wrote."""
        for _ in range(2):
            pointer = await self._pointer(org_id, scope)
            if pointer is None:
                return ()
            loaded = await self._read_generation(org_id, scope, pointer)
            if loaded is not None:
                return loaded
        raise CatalogPagesMissing(f"catalog scope {scope} has a generation with missing pages")

    async def _load_scope_from(self, org_id: str, scope: str,
                               pointer: dict[str, Any] | None) -> tuple[AttributeDefinition, ...]:
        return (await self._load_scope_with_pointer(org_id, scope, pointer))[0]

    async def _load_scope_with_pointer(
            self, org_id: str, scope: str, pointer: dict[str, Any] | None,
    ) -> tuple[tuple[AttributeDefinition, ...], dict[str, Any] | None]:
        for attempt in range(2):
            if pointer is None:
                return (), None
            if _V1_SEALED in pointer and await self._rolled_back(org_id, scope, pointer):
                raise CatalogRolledBack(f"catalog scope {scope} was written by a v1-only build after v2 sealed it")
            loaded = await self._read_generation(org_id, scope, pointer)
            if loaded is not None:
                return loaded, pointer
            if attempt == 0:
                # A page went missing: the generation was collected under a slow reader. Read the new pointer once.
                pointer = await self._pointer(org_id, scope)
        raise CatalogPagesMissing(f"catalog scope {scope} has a generation with missing pages")

    async def _read_generation(self, org_id: str, scope: str,
                               pointer: dict[str, Any]) -> tuple[AttributeDefinition, ...] | None:
        gen = pointer["gen"]
        cached = self._cache.get(org_id, scope, gen)
        if cached is not None:
            return cached
        base = f"{self._scope_dir(org_id, scope)}{_GENERATIONS}/{gen}/"
        definitions: list[AttributeDefinition] = []
        size = 0
        for n in range(pointer["pages"]):
            page = await self._config.get_config(f"{base}{n:05d}", use_cache=False, raise_on_error=True,
                                                 keep_in_cache=False)
            if page is None:
                return None
            if not isinstance(page, list):
                raise CatalogUnreadable(f"catalog scope {scope} has a malformed page")
            size += _json_bytes(page) * _PARSED_FACTOR
            try:
                for row in page:
                    fields = {k: v for k, v in row.items() if k not in _ROW_MACHINERY}
                    definitions.append(replace(definition_from_row(fields), key_epoch=int(row.get(_EPOCH, 0)),
                                               type_gen=int(row.get(_TYPE_GEN, 0))))
            except (CatalogRowError, TypeError, ValueError, AttributeError) as exc:
                raise CatalogUnreadable(f"catalog scope {scope} holds a definition this release cannot read") from exc
        loaded = tuple(definitions)
        self._cache.put(org_id, scope, gen, loaded, size)
        return loaded

    async def _load_v1_scope(self, org_id: str, scope: str) -> list[AttributeDefinition]:
        out: list[AttributeDefinition] = []
        for key in await self._list(org_id, self._v1_dir(org_id, scope)):
            out.extend(definitions_from_rows(await self._config.get_config(key, use_cache=False, raise_on_error=True)))
        return out

    async def _load_v1(self, org_id: str, *, skip: set[str]) -> dict[str, list[AttributeDefinition]]:
        out: dict[str, list[AttributeDefinition]] = {}
        prefix = f"{V1_ROOT}/{org_id}/"
        for key in await self._list(org_id, prefix):
            scope = _unslug(key[len(prefix):].split("/", 1)[0])
            if scope in skip:
                continue
            rows = await self._config.get_config(key, use_cache=False, raise_on_error=True)
            out.setdefault(scope, []).extend(definitions_from_rows(rows))
        return out

    # ---- writes ------------------------------------------------------------------------------------------------

    async def save_scope(
        self, org_id: str, scope: str, definitions: Sequence[AttributeDefinition], *,
        expected: Sequence[AttributeDefinition] | None = None, rebuild: bool = False,
        only_over: str | None = None, on_published: Callable[[str], None] | None = None,
        floor: TypeGenFloor | None = None,
    ) -> str:
        """Store the scope as a new generation and swap the pointer to it, then seal its v1 directory; a save whose
        definitions did not change on a sealed scope writes nothing but ``collect``'s deletes of generations past their
        grace. A definition whose key is over
        ``keys.MAX_KEY_CHARS`` is left out and counted, as source data the grammar cannot hold; any other malformed key
        raises ``InvalidAttribute``. Raises ``StoreWriteFailed`` when a page is not saved and ``CatalogWriteConflict``
        when other writers keep winning the swap or the seal's mark, or when ``expected``, the scope as the caller read it,
        is no longer what is stored. A generation with missing pages raises ``CatalogPagesMissing``; with ``rebuild``
        it is written over as holding nothing, every key above any epoch it can have had. Returns the generation the
        pointer names after it. With ``only_over`` (from ``generation``, or the return of an earlier save), the save is
        made only while the pointer still names that generation (for ``NO_GENERATION``, while the scope still has none;
        that first save seals v1 as any first save does), checked in the same compare-and-set as the swap, and raises
        ``CatalogScopeMoved`` otherwise. ``on_published`` is called with the new generation as soon as the pointer names
        it, before the seal and ``collect``: a caller that fences later writes on its own saves still learns a
        generation it published when what follows the swap raises or is cancelled. ``floor``: the scope's type
        generation floor beside its records (module docstring); raised before every swap that publishes a higher count,
        and on a save that keeps the pointer's count when it is below it (a raise the store refuses there is logged,
        not raised)."""
        # ``floor`` is also the name of the epoch floor below.
        gen_floor = floor
        kept = self._admitted(org_id, scope, definitions)
        rows = sorted((definition_to_row(d) for d in kept), key=lambda r: str(r["key"]))
        if len({r["key"] for r in rows}) != len(rows):
            raise InvalidAttribute(f"scope {scope} defines a key twice")
        digest = _digest(rows)
        new_shapes = {d.key: d.projection_shape() for d in kept}
        directory = self._scope_dir(org_id, scope)
        seal = self._v1_dir(org_id, scope) + V1_SEAL
        for attempt in range(MAX_CAS_RETRIES):
            pointer = await self._pointer(org_id, scope)
            if only_over is not None and (NO_GENERATION if pointer is None else pointer["gen"]) != only_over:
                raise CatalogScopeMoved(f"catalog scope {scope} of org {org_id} was saved since it was read")
            held_count = _count_of((pointer or {}).get(TYPE_GEN))
            held_floor, floor_unread = await _read_floor(gen_floor, held_count)
            listed = set(await self._list(org_id, self._v1_dir(org_id, scope)))
            sealed = pointer is not None and _V1_SEALED in pointer
            rolled_back = sealed and await self._rolled_back(org_id, scope, pointer, listed)
            # A floor under no count: what an older build saved must take new numbers even when it saved these definitions.
            uncounted = held_floor is not None and held_count is None
            if (pointer is not None and pointer.get("digest") == digest and not rolled_back and not rebuild
                    and not uncounted):
                if floor_unread is None:
                    # A floor lost on its own (the sync point deleted) is put back under the count before anything else.
                    await _keep_floor(gen_floor, held_floor, held_count, excused=True, org_id=org_id, scope=scope)
                else:
                    # Publishes no number, so the floor decides nothing here. Failing would send the connector to
                    # restrict every field for a run whose fields did not change.
                    _log_floor_unread(floor_unread, org_id, scope)
                if sealed:
                    # Writes nothing unless a generation is past its grace: a settled scope's syncs are its only
                    # collection trigger.
                    await self.collect(org_id, scope)
                    return pointer["gen"]
                # A pointer an older build swapped: same definitions, v1 not yet sealed.
                await self._seal_v1(org_id, scope, pointer, await self._read_v1(listed - {seal}))
                await self.collect(org_id, scope)
                return pointer["gen"]
            if rolled_back:
                log_event(logger, "attribute_catalog.v1_write_after_v2", level=logging.WARNING, target_org_id=org_id,
                          scope=scope, pages=len(listed - {seal}))
            v1_read = await self._read_v1(listed - {seal})
            lost = False
            if pointer is not None:
                loaded = await self._read_generation(org_id, scope, pointer)
                if loaded is None:
                    # Read as empty, the scope's epochs would restart at 0 and a reader could take a new shape for old.
                    if await self._pointer(org_id, scope) != pointer:
                        continue
                    if not rebuild:
                        raise CatalogPagesMissing(f"catalog scope {scope} has a generation with missing pages")
                    lost = True
                old: Sequence[AttributeDefinition] = loaded or ()
            else:
                # The first v2 save compares with what v1 held: documents may have been projected under that shape.
                old = [d for snapshot in v1_read.values() for d in definitions_from_rows(snapshot.value)]
            # Against the pointer's definitions only: a first save cut off may have left some in v1 alone.
            stored = old if pointer is not None else ()
            if expected is not None and _rows_of(stored) != _rows_of(expected):
                raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id} changed since it was read")
            now = self._now_ms()
            # A floor under no pointer, or under one with no count (a build from before the floor wrote it over this
            # build's): records keep stamps up to the floor that no pointer bounds.
            lost_history = uncounted
            seed_s = max(held_floor or 0, now // 1000)
            if lost_history:
                log_event(logger, "attribute_catalog.type_gen_floor_recovered", level=logging.WARNING,
                          target_org_id=org_id, scope=scope, floor=held_floor, had_pointer=pointer is not None)
            old_floor = (pointer or {}).get("epoch_floor")
            epochs, floor = _next_epochs(old, new_shapes, None if old_floor is None else int(old_floor))
            # A lost pointer took the epochs with it while the projector kept the ones it last saw, and read as empty
            # the scope would restart at 0: an unchanged key's documents would keep values read under its old type.
            # A lost history under a pointer moves them too: ``type_gen`` is not in the projection shape, so a save that
            # renumbers every key without retyping one moves no epoch, and a document an older build's projector
            # projected (it has no guard) would keep a value read under an old type as current.
            epochs_lost = lost or lost_history
            every_key = rolled_back or epochs_lost
            if every_key:
                # The v1 build may have projected documents under shapes no generation recorded, and lost pages held
                # epochs no one can read: no epoch is trusted. The time in seconds is above any count of saves.
                seen = [d.key_epoch for d in old] + [int(old_floor or 0), floor or 0]
                above = max(seen + ([now // 1000, held_floor or 0] if epochs_lost else [])) + 1
                epochs = dict.fromkeys(epochs, above)
                floor = above
            type_gens, type_gen = _next_type_gens(old, kept, (pointer or {}).get(TYPE_GEN), seed_s,
                                                  every_key=every_key,
                                                  joined_count=pointer is not None)
            if floor_unread is not None:
                if type_gen != held_count:
                    raise floor_unread
                _log_floor_unread(floor_unread, org_id, scope)
            pages = paginate([_page_row(row, epochs[row["key"]], type_gens[row["key"]]) for row in rows])
            gen = f"{now:013d}-{secrets.token_hex(4)}"
            await self._write_pages(org_id, scope, gen, pages)
            grace_ms = CATALOG_GC_GRACE_S * 1000
            retired = [r for r in (pointer or {}).get("retired") or [] if now - int(r.get("at", 0)) < grace_ms]
            if pointer is not None:
                retired.append({"gen": pointer["gen"], "at": now})
            new_pointer: dict[str, Any] = {"v": 2, "gen": gen, "pages": len(pages), "count": len(rows),
                                           "digest": digest, "retired": retired[-MAX_RETIRED:], TYPE_GEN: type_gen}
            if floor is not None:
                new_pointer["epoch_floor"] = floor
            if pointer is not None and _FENCE in pointer:
                new_pointer[_FENCE] = pointer[_FENCE]
            if sealed:
                # Clean on this attempt: the seal stays as it is. Rolled back: the mark the v1 write broke is kept until
                # this save's seal replaces it, so a save that dies before then leaves the scope refused, not unsealed.
                new_pointer[_V1_SEALED] = pointer[_V1_SEALED]
            # Before the swap: once the pointer names the count, writers stamp it, and the floor must already hold it.
            # A swap that then loses leaves the floor higher than any count, which only costs a larger number later.
            if floor_unread is None:
                await _keep_floor(gen_floor, held_floor, type_gen,
                                  excused=held_count is not None and type_gen == held_count, org_id=org_id, scope=scope)
            if await self._config.compare_and_set_config(directory + _POINTER, copy.deepcopy(pointer), new_pointer):
                # target_org_id, not org_id: syncs and backfills save outside a bound org, where org_id is dropped.
                log_event(logger, "attribute_catalog.saved", level=logging.DEBUG, target_org_id=org_id, scope=scope,
                          definitions=len(rows), pages=len(pages), attempt=attempt + 1)
                if on_published is not None:
                    on_published(gen)
                break
            # Lost to another writer or to a collect's fence: this generation is never pointed at; collect takes it.
            await asyncio.sleep(0)
        else:
            raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id}: pointer kept changing")
        if rolled_back or not sealed:
            await self._seal_v1(org_id, scope, new_pointer, v1_read)
        await self.collect(org_id, scope)
        return gen

    async def _write_pages(self, org_id: str, scope: str, gen: str, pages: list[list[dict[str, Any]]]) -> None:
        """Create the generation's pages; never overwrites one."""
        base = f"{self._scope_dir(org_id, scope)}{_GENERATIONS}/{gen}/"
        for n, page in enumerate(pages):
            key = f"{base}{n:05d}"
            try:
                created = await self._config.create_config_if_absent(key, page, keep_in_cache=False)
            except ConnectionError as exc:
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} was not saved") from exc
            if not created:
                # A fresh generation id is random: a page already there is another write's, never this one's.
                raise StoreWriteFailed(f"catalog scope {scope} of org {org_id} was not saved")

    async def _read_v1(self, page_keys: set[str]) -> dict[str, ConfigSnapshot]:
        """The scope's v1 pages as read before the swap, with the bytes a delete checks against."""
        return {key: await self._config.read_config_for_update(key) for key in sorted(page_keys)}

    async def _seal_v1(self, org_id: str, scope: str, published: dict[str, Any],
                       v1_read: dict[str, ConfigSnapshot]) -> None:
        """After ``published`` is the pointer: delete the v1 pages read before the swap, put the seal, mark the pointer.
        A crash before the mark leaves the pointer as published: a first seal's unsealed and readable, a heal's still
        carrying the mark the v1 write broke, so still refused; the next save seals it either way. Raises
        ``CatalogWriteConflict`` when the generation stays current but the mark keeps losing, or when a later save's
        generation replaced it and is not marked yet, so a save never returns with its scope unsealed."""
        for key, snapshot in v1_read.items():
            try:
                await self._config.delete_config_if_unchanged(key, snapshot)
            except ConfigConflict:
                # Written since it was read: a v1-only build saved the scope during this save. It stays, and the next
                # read or save finds it beside the seal.
                continue
        token = await self._put_seal(org_id, scope)
        current = published
        for _ in range(MAX_CAS_RETRIES):
            marked = {k: v for k, v in copy.deepcopy(current).items() if k != _CLOSING}
            marked[_V1_SEALED] = token
            if await self._config.compare_and_set_config(self._scope_dir(org_id, scope) + _POINTER,
                                                         copy.deepcopy(current), marked):
                return
            current = await self._pointer(org_id, scope)
            if current is None or current.get(_V1_SEALED) != published.get(_V1_SEALED):
                # The scope is gone, or its pointer was marked since (by this generation's other sealer or a later
                # save). Never re-marked from here: a mark that differs from the seal this read is how a v1 save after
                # that mark is seen.
                return
            if current["gen"] != published["gen"]:
                if _V1_SEALED in current and not await self._rolled_back(org_id, scope, current):
                    # A later save published with the mark this save kept, over a seal that carries it: it is sealed.
                    return
                # A later save published and has not marked yet, and may never (it can die first). This save's
                # snapshots do not cover that generation, so it is not marked from here: the save reports a conflict.
                break
            # Only a collect's fence moved: the generation is still current, and left unmarked its reads would not
            # check the v1 directory, so a v1-only write would go unseen.
        raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id}: the seal could not be marked")

    async def _put_seal(self, org_id: str, scope: str) -> str:
        """Create the seal with a token of this call, then read back what the directory holds and return its token:
        the create is a no-op when another sealer's seal is there, and that one is adopted. A seal with no token (an
        earlier build's) is replaced. Raises ``CatalogWriteConflict`` when no tokened seal stays to be read."""
        key = self._v1_dir(org_id, scope) + V1_SEAL
        for _ in range(MAX_CAS_RETRIES):
            await self._config.create_config_if_absent(
                key, {"v": V1_SEAL_VERSION, _SEAL_TOKEN: secrets.token_hex(8)}, keep_in_cache=False)
            snapshot = await self._config.read_config_for_update(key)
            token = _seal_token(snapshot.value)
            if token is not None:
                return token
            if snapshot.value is not None:
                try:
                    await self._config.delete_config_if_unchanged(key, snapshot)
                except ConfigConflict:
                    continue
            # Gone since the create (a v1-only save deleted it) or just replaced: create again, with a new token.
        raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id}: the seal could not be put")

    @staticmethod
    def _admitted(org_id: str, scope: str, definitions: Sequence[AttributeDefinition]) -> list[AttributeDefinition]:
        kept: list[AttributeDefinition] = []
        refused = 0
        for d in definitions:
            if d.connector_id != scope:
                raise InvalidAttribute(f"{d.key!r} is not in scope {scope!r}")
            try:
                keys.parse_key(d.key)
            except keys.KeyTooLong:
                # A source field id the grammar cannot hold must not cost the connector its whole catalog.
                refused += 1
                continue
            except keys.InvalidKey as exc:
                raise InvalidAttribute(f"{d.key!r} does not follow the key grammar") from exc
            kept.append(d)
        if refused:
            log_event(logger, "attribute_catalog.keys_refused", level=logging.WARNING, target_org_id=org_id,
                      scope=scope, refused=refused, reason="key_too_long")
        return kept

    async def collect(self, org_id: str, scope: str) -> int:
        """Delete generations no reader can still be on; returns how many pages it deleted. A generation is kept while
        the pointer names it, while it is retired for less than the grace, and while it is younger than the grace. The
        deletes run only after this call wins a swap of the pointer it read (``fence`` one higher), so a save that read
        that pointer cannot publish a generation deleted here; with no pointer, nothing is deleted."""
        pointer = await self._pointer(org_id, scope)
        if pointer is None:
            return 0
        now = self._now_ms()
        grace_ms = CATALOG_GC_GRACE_S * 1000
        keep = {pointer["gen"]} if pointer else set()
        keep |= {r["gen"] for r in (pointer or {}).get("retired") or [] if now - int(r.get("at", 0)) < grace_ms}
        base = f"{self._scope_dir(org_id, scope)}{_GENERATIONS}/"
        candidates = []
        for key in sorted(await self._list(org_id, base)):
            gen = key[len(base):].split("/", 1)[0]
            created = generation_created_ms(gen)
            if gen in keep or created is None or now - created < grace_ms:
                continue
            candidates.append(key)
        if not candidates:
            return 0
        fenced = {**copy.deepcopy(pointer), _FENCE: int(pointer.get(_FENCE, 0)) + 1}
        if not await self._config.compare_and_set_config(self._scope_dir(org_id, scope) + _POINTER,
                                                         copy.deepcopy(pointer), fenced):
            # A save (or another collect) moved the pointer since it was read: the candidates may include its generation.
            return 0
        deleted = 0
        for key in candidates:
            if await self._config.delete_config(key):
                deleted += 1
        if deleted:
            log_event(logger, "attribute_catalog.collected", level=logging.DEBUG, target_org_id=org_id, scope=scope,
                      pages=deleted)
        return deleted
