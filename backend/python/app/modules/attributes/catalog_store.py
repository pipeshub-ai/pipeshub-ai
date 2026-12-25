"""The attribute catalog in the config store, version 2: immutable generations behind one pointer per scope.

Layout, under ``/services/attributeCatalog/v2/<org>/<scope>/`` (scope ``*`` is stored as ``any``):

- ``g/<generation>/<page>``: pages of definition rows (``rows.py``), each with its key's epoch, written once and never
  rewritten;
- ``pointer``: ``{"gen", "pages", "count", "digest", "retired", "epoch_floor", "fence"}``, swapped with ``compare_and_set_config``.
  It holds nothing per key, so its size does not grow with the scope or its history. While a save that closes keys is
  in flight it also holds ``closing`` (below), bounded by ``CATALOG_CLOSING_MAX_STORED_BYTES``.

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

A scope with no v2 pointer is read from the v1 layout (``record_index.stores``), so the reader can ship before the
writers move. Saves also rewrite the v1 pages while a release that reads only v1 may still be rolled back to. v1 never holds a
fail-closed definition (restricted or row-only), and it moves only in the safe direction first: before the swap it is
narrowed to definitions plain in both the old and the new generation, and only after the swap does it gain the ones the
save made plain. Before it narrows, a save that closes a key v2 still has plain lists it in the pointer's ``closing``,
and every v1 write leaves those keys out until the swap drops the list: otherwise another save writing v1 from the
older generation could reopen the key after the narrowing. A crash or a failed write anywhere leaves v1 at most as open
as v2. A ``closing`` list past ``CATALOG_CLOSING_MAX_STORED_BYTES`` is written as ``["*"]``, which every v1 write
reads as "leave out every key" until the swap; a ``closing`` a crashed save left behind keeps v1 narrower than v2 until the next save that changes the scope.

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
from typing import TYPE_CHECKING, Any

from app.modules.attributes import keys
from app.modules.attributes.definition import AttributeDefinition, InvalidAttribute
from app.modules.attributes.rows import (
    CatalogRowError,
    definition_from_row,
    definition_to_row,
)
from app.modules.record_index.catalog import definitions_from_rows
from app.modules.record_index.stores import (
    CATALOG_PAGE_MAX_STORED_BYTES as CATALOG_PAGE_MAX_STORED_BYTES,
)
from app.modules.record_index.stores import CATALOG_PAGE_SIZE as CATALOG_PAGE_SIZE
from app.modules.record_index.stores import CATALOG_ROOT as V1_ROOT
from app.modules.record_index.stores import (
    ConfigCatalogStore,
    StoreWriteFailed,
)
from app.modules.record_index.stores import paginate as paginate
from app.modules.record_index.stores import stored_page_bytes as stored_page_bytes
from app.utils.logging_fields import log_event
from harness_core.contracts.canonical_json import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

V2_ROOT = "/services/attributeCatalog/v2"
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
#: Pointer field: keys a save in flight is closing in v1, which no other v1 write may list until that save publishes.
_CLOSING = "closing"
#: Pointer field ``collect`` raises with a compare-and-set before it deletes, so every save that read the pointer
#: before then loses its swap.
_FENCE = "fence"
#: ``closing`` value that stands for every key of the scope; no key can be ``*`` (a key has a scope and a field id).
_CLOSING_ALL = "*"
#: Bytes ``closing`` may take as stored. Past it the list is written as ``[_CLOSING_ALL]``: a pointer near etcd's 1.5 MiB
#: request limit would stop the save that closes the keys from ever publishing.
CATALOG_CLOSING_MAX_STORED_BYTES = 65_536


class CatalogUnreadable(RuntimeError):
    """A stored catalog could not be read whole; never read as empty."""


class CatalogWriteConflict(RuntimeError):
    """Other writers kept winning the pointer swap."""


def _slug(scope: str) -> str:
    return "any" if scope == keys.ANY_SOURCE else scope


def _unslug(slug: str) -> str:
    return keys.ANY_SOURCE if slug == "any" else slug


def _json_bytes(value: object) -> int:
    return len(json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8"))


def _digest(rows: list[dict[str, Any]]) -> str:
    return canonical_digest(rows)


def _closing(pointer: dict[str, Any] | None) -> frozenset[str]:
    return frozenset((pointer or {}).get(_CLOSING) or ())


def _open_in_v1(key: str, closing: frozenset[str]) -> bool:
    return _CLOSING_ALL not in closing and key not in closing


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
                 clock: Callable[[], float] = time.time, write_v1: bool = True) -> None:
        self._config = config
        self._cache = cache if cache is not None else CatalogReadCache()
        self._clock = clock
        self._v1 = ConfigCatalogStore(config) if write_v1 else None

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    @staticmethod
    def _scope_dir(org_id: str, scope: str) -> str:
        return f"{V2_ROOT}/{org_id}/{_slug(scope)}/"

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
        listed = await self._config.list_keys_in_directory(f"{V2_ROOT}/{org_id}/")
        v2_scopes = sorted({_unslug(k[len(V2_ROOT) + len(org_id) + 2:].split("/", 1)[0])
                            for k in listed if k.endswith("/" + _POINTER)})
        out: list[AttributeDefinition] = []
        for scope in v2_scopes:
            out.extend(await self.load_scope(org_id, scope))
        out.extend(await self._load_v1(org_id, skip=set(v2_scopes)))
        return out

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

    async def _load_scope_from(self, org_id: str, scope: str,
                               pointer: dict[str, Any] | None) -> tuple[AttributeDefinition, ...]:
        for attempt in range(2):
            if pointer is None:
                return ()
            loaded = await self._read_generation(org_id, scope, pointer)
            if loaded is not None:
                return loaded
            if attempt == 0:
                # A page went missing: the generation was collected under a slow reader. Read the new pointer once.
                pointer = await self._pointer(org_id, scope)
        raise CatalogUnreadable(f"catalog scope {scope} has a generation with missing pages")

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
                    fields = {k: v for k, v in row.items() if k != _EPOCH}
                    definitions.append(replace(definition_from_row(fields), key_epoch=int(row.get(_EPOCH, 0))))
            except (CatalogRowError, TypeError, ValueError, AttributeError) as exc:
                raise CatalogUnreadable(f"catalog scope {scope} holds a definition this release cannot read") from exc
        loaded = tuple(definitions)
        self._cache.put(org_id, scope, gen, loaded, size)
        return loaded

    async def _load_v1_scope(self, org_id: str, scope: str) -> list[AttributeDefinition]:
        out: list[AttributeDefinition] = []
        for key in await self._config.list_keys_in_directory(f"{V1_ROOT}/{org_id}/{_slug(scope)}/"):
            out.extend(definitions_from_rows(await self._config.get_config(key, use_cache=False, raise_on_error=True)))
        return out

    async def _load_v1(self, org_id: str, *, skip: set[str]) -> list[AttributeDefinition]:
        out: list[AttributeDefinition] = []
        prefix = f"{V1_ROOT}/{org_id}/"
        for key in await self._config.list_keys_in_directory(prefix):
            if _unslug(key[len(prefix):].split("/", 1)[0]) in skip:
                continue
            out.extend(definitions_from_rows(await self._config.get_config(key, use_cache=False, raise_on_error=True)))
        return out

    # ---- writes ------------------------------------------------------------------------------------------------

    async def save_scope(self, org_id: str, scope: str, definitions: Sequence[AttributeDefinition]) -> None:
        """Store the scope as a new generation and swap the pointer to it; a save whose definitions did not change
        writes nothing. A definition whose key is over ``keys.MAX_KEY_CHARS`` is left out and counted, as source data
        the grammar cannot hold; any other malformed key raises ``InvalidAttribute``. Raises ``StoreWriteFailed`` when a
        page is not saved and ``CatalogWriteConflict`` when other writers keep winning the swap."""
        kept = self._admitted(org_id, scope, definitions)
        rows = sorted((definition_to_row(d) for d in kept), key=lambda r: str(r["key"]))
        if len({r["key"] for r in rows}) != len(rows):
            raise InvalidAttribute(f"scope {scope} defines a key twice")
        digest = _digest(rows)
        new_shapes = {d.key: d.projection_shape() for d in kept}
        directory = self._scope_dir(org_id, scope)
        for attempt in range(MAX_CAS_RETRIES):
            pointer = await self._pointer(org_id, scope)
            if pointer is not None and pointer.get("digest") == digest:
                break
            if pointer is not None:
                loaded = await self._read_generation(org_id, scope, pointer)
                if loaded is None:
                    # Read as empty, the scope's epochs would restart at 0 and a reader could take a new shape for old.
                    if await self._pointer(org_id, scope) == pointer:
                        raise CatalogUnreadable(f"catalog scope {scope} has a generation with missing pages")
                    continue
                old = loaded
            else:
                # The first v2 save compares with what v1 held: documents may have been projected under that shape.
                old = await self._load_v1_scope(org_id, scope)
            floor = (pointer or {}).get("epoch_floor")
            epochs, floor = _next_epochs(old, new_shapes, None if floor is None else int(floor))
            pages = paginate([{**row, _EPOCH: epochs[row["key"]]} if epochs[row["key"]] else row for row in rows])
            marked, pointer = await self._mark_closing(org_id, scope, pointer, kept, old)
            if not marked or not await self._narrow_v1(org_id, scope, kept, old, pointer):
                await asyncio.sleep(0)
                continue
            now = self._now_ms()
            gen = f"{now:013d}-{secrets.token_hex(4)}"
            await self._write_pages(org_id, scope, gen, pages)
            grace_ms = CATALOG_GC_GRACE_S * 1000
            retired = [r for r in (pointer or {}).get("retired") or [] if now - int(r.get("at", 0)) < grace_ms]
            if pointer is not None:
                retired.append({"gen": pointer["gen"], "at": now})
            new_pointer: dict[str, Any] = {"v": 2, "gen": gen, "pages": len(pages), "count": len(rows),
                                           "digest": digest, "retired": retired[-MAX_RETIRED:]}
            if floor is not None:
                new_pointer["epoch_floor"] = floor
            if pointer is not None and _FENCE in pointer:
                new_pointer[_FENCE] = pointer[_FENCE]
            if await self._config.compare_and_set_config(directory + _POINTER, copy.deepcopy(pointer), new_pointer):
                # target_org_id, not org_id: syncs and backfills save outside a bound org, where org_id is dropped.
                log_event(logger, "attribute_catalog.saved", level=logging.DEBUG, target_org_id=org_id, scope=scope,
                          definitions=len(rows), pages=len(pages), attempt=attempt + 1)
                break
            # Lost to another writer or to a collect's fence: this generation is never pointed at; collect takes it.
            await asyncio.sleep(0)
        else:
            raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id}: pointer kept changing")
        # Widen after the swap: a field this save made plain reaches v1 only once v2 says so.
        await self._widen_v1(org_id, scope)
        await self.collect(org_id, scope)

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

    async def _mark_closing(self, org_id: str, scope: str, pointer: dict[str, Any] | None,
                            kept: Sequence[AttributeDefinition],
                            old: Sequence[AttributeDefinition]) -> tuple[bool, dict[str, Any] | None]:
        """Record in the pointer the keys this save closes that ``old`` has plain, before v1 is narrowed. Every v1 write
        leaves them out until a generation is published, so a save that wrote v1 from ``old`` cannot reopen one after
        this save narrowed it, and leave it open in v1 once this save publishes. The swap drops the record. Returns whether
        the pointer still is this save's to swap from, and that pointer."""
        if self._v1 is None or pointer is None:
            return True, pointer
        held = set(pointer.get(_CLOSING) or [])
        closing = {d.key for d in kept if d.fails_closed} - {d.key for d in old if d.fails_closed} - held
        if not closing or _CLOSING_ALL in held:
            return True, pointer
        listed = sorted(held | closing)
        if stored_page_bytes(listed) > CATALOG_CLOSING_MAX_STORED_BYTES:
            listed = [_CLOSING_ALL]
        marked = {**copy.deepcopy(pointer), _CLOSING: listed}
        if not await self._config.compare_and_set_config(self._scope_dir(org_id, scope) + _POINTER,
                                                         copy.deepcopy(pointer), marked):
            return False, pointer
        return True, marked

    async def _narrow_v1(self, org_id: str, scope: str, kept: Sequence[AttributeDefinition],
                         old: Sequence[AttributeDefinition], pointer: dict[str, Any] | None) -> bool:
        """Narrow v1 before the swap, so a crash between the two leaves v1 no more open than v2: a field that ``kept`` or
        ``old`` (the generation ``pointer`` names) closes, or that another save in flight is closing, is left out. False
        when another save moved the pointer, before the write or during it: ``old`` no longer says what is closed, and
        this save's swap would lose anyway. A write already made from it is then corrected from the newest generation."""
        v1 = self._v1
        if v1 is None:
            return True
        if await self._pointer(org_id, scope) != pointer:
            return False
        closing = _closing(pointer)
        closed = {d.key for d in (*old, *kept) if d.fails_closed}
        await v1.save_scope(org_id, scope, [d for d in kept if d.key not in closed and _open_in_v1(d.key, closing)])
        if await self._pointer(org_id, scope) == pointer:
            return True
        await self._widen_v1(org_id, scope)
        return False

    async def _widen_v1(self, org_id: str, scope: str) -> None:
        """Write v1 from the generation the pointer names now, not from this save's definitions: a later save may have
        closed a field since this one swapped (or found its digest), and v1 rows carry no ``rowOnly``. The pointer is
        read again after the write; if it moved, a later save swapped meanwhile and v1 is written again from it, so the
        last v1 write of the scope follows the newest generation."""
        v1 = self._v1
        if v1 is None:
            return
        for _ in range(MAX_CAS_RETRIES):
            pointer = await self._pointer(org_id, scope)
            if pointer is None:
                return
            current = await self._read_generation(org_id, scope, pointer)
            if current is not None:
                closing = _closing(pointer)
                await v1.save_scope(org_id, scope, [d for d in current
                                                    if not d.fails_closed and _open_in_v1(d.key, closing)])
                if await self._pointer(org_id, scope) == pointer:
                    return
            await asyncio.sleep(0)
        raise CatalogWriteConflict(f"catalog scope {scope} of org {org_id}: pointer kept changing")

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
        for key in sorted(await self._config.list_keys_in_directory(base)):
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
