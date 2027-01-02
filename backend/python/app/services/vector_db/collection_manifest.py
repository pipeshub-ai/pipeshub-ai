"""The set of vector DB collections this deployment is responsible for.

Derived, self-healing state — never the source of truth for whether a
collection *exists* (the provider is), only for which ones we manage. It
exists because ``IVectorDBService.get_collections()`` returns a
provider-specific shape, so there is no portable way to ask "which of these
are ours" without one.

Two properties matter, and both come from the manifest's consumers being the
most destructive paths in the system — the embedding-model-change guard and
the rebuild flow:

*Freshness.* Entries are TTL-cached, not memoised for the process lifetime.
A query-service process must be able to see a collection the indexing service
created after it started, or the guard waves through a model change while
that collection still holds vectors from the outgoing model.

*No lost updates between processes.* The manifest is not one value: each
collection has its own key under ``MANIFEST_ENTRY_PREFIX``, and a write to one collection never rewrites
another's. A collection's first entry is created with create-if-absent, so two
processes that name one collection for two collection types cannot both win;
the loser re-reads (a bounded number of times) and refuses. Changing an entry
(a new model, a new width) is one write of that key: the registry orders
concurrent relabels through the collection's epoch.

The whole-map value an earlier release wrote at ``MANIFEST_CONFIG_KEY`` is still
read, under the per-collection keys, and is never written again: an entry it
holds is replaced by writing the collection's own key, and forgotten by writing
a tombstone there.
"""

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import asdict, dataclass, fields

from app.config.configuration_service import (
    NO_CHANGE,
    ConfigConflict,
    delete_config_or_raise,
)
from app.core.org_context import spawn_in_request
from app.services.vector_db.collections import (
    CollectionType,
    is_fixed_name_of_another_type,
)
from app.utils.logging_fields import log_event

# The whole-map value of earlier releases: read, never written.
MANIFEST_CONFIG_KEY = "/services/vectordb/collection_manifest"
MANIFEST_ENTRY_PREFIX = f"{MANIFEST_CONFIG_KEY}/"
# A forgotten collection the whole-map value still names.
_FORGOTTEN = {"forgotten": True}
# Creations of a collection's first entry that another process beat, before the write gives up.
_CREATE_ATTEMPTS = 3

# Long enough that steady-state indexing does not re-read per record, short
# enough that a collection created by another service becomes visible to this
# one well inside a human's "did my model change get rejected?" loop.
_MANIFEST_TTL_SECONDS = 30
# How long ``known_names`` may go on without listing the keys again.
_NAMES_TTL_SECONDS = 60


class ManifestConflictError(Exception):
    """Two logical collection types claim one physical collection name.

    A strategy bug, not a transient condition: silently overwriting the entry
    would make the rebuild flow recreate the collection at the wrong dimension
    for one of the two datasets.
    """


@dataclass(frozen=True)
class _Seen:
    """What one read found besides the entries: the collections' own keys (raw), the names the whole-map value holds,
    whether that value was unusable, each malformed entry's own value (None when only the whole-map value holds it),
    and the unreadable entries that name an embedding model, which nothing but a write that knows the model replaces."""

    own_raw: dict[str, object]
    legacy_names: set[str]
    legacy_unusable: bool
    malformed: dict[str, object]
    kept: dict[str, "ManagedCollection"]


@dataclass(frozen=True)
class ManagedCollection:
    """One entry of the persisted collection manifest."""

    name: str
    collection_type: str
    embedding_dimension: int
    strategy_name: str
    embedding_model: str | None = None


_ENTRY_FIELDS = frozenset(f.name for f in fields(ManagedCollection))


def _is_of_another(name: str, payload: dict) -> bool:
    """Whether the value under ``name`` says it is another collection's: another name, or another type under a name that
    is a type's own. Every release writes an entry under its own name."""
    return payload.get("name", name) != name or is_fixed_name_of_another_type(name, payload.get("collection_type", name))


def _entry_from(name: str, payload: object) -> ManagedCollection:
    """The entry of ``name`` from its stored value. A field this release does not know (a newer release wrote it, and this
    one runs after a rollback) is ignored, so the entry, and the model it names, is still read; raises when it cannot be."""
    if not isinstance(payload, dict):
        raise TypeError(f"a {type(payload).__name__}, not a mapping")
    if _is_of_another(name, payload):
        raise ValueError("a manifest entry's name must match its key")
    if not isinstance(payload.get("embedding_model"), str | None):
        raise TypeError("an embedding model that is not a name")
    return ManagedCollection(**{key: value for key, value in payload.items() if key in _ENTRY_FIELDS})


def _kept_entry(name: str, payload: object) -> ManagedCollection | None:
    """What an unreadable entry still says, when it names its model: the model, the collection type (the one ``name`` ends
    with when the entry names none, or is another collection's with a type this release knows; none when it names a type
    this release does not know) and the strategy it names, if any. It has no dimension, so it never equals a stored entry."""
    model = payload.get("embedding_model") if isinstance(payload, dict) else None
    if not isinstance(model, str) or not model:
        return None
    types = [t.value for t in CollectionType]
    stored = payload.get("collection_type")
    if stored in types and _is_of_another(name, payload):
        stored = None
    # A type the entry names that this release does not know stays unknown, whatever name the entry has, so nothing
    # rebuilds or recreates it as a type it is not.
    if stored is None:
        collection_type = next((t for t in types if f"_{name}".endswith(f"_{t}")), "")
    else:
        collection_type = stored if stored in types else ""
    strategy = payload.get("strategy_name")
    return ManagedCollection(name, collection_type, 0, strategy if isinstance(strategy, str) else "", model)


class CollectionManifestStore:
    """KV-backed, TTL-cached set of managed collections, one key per collection."""

    def __init__(self, config_service, logger) -> None:
        self._config_service = config_service
        self._logger = logger
        self._cache: dict[str, ManagedCollection] | None = None
        self._cached_at: float = 0.0
        self._lock = asyncio.Lock()
        self._loading: asyncio.Future | None = None
        self._legacy_names: set[str] = set()
        # The collections' own keys as the last read found them (raw), and what it could not use, for the next write
        # to drop: a malformed entry's own value as read (None when only the whole-map value holds it); see _repair.
        self._own_raw: dict[str, object] = {}
        # The names with a key of their own as the last listing found them, and when that listing began.
        self._names: frozenset[str] | None = None
        self._names_at: float = 0.0
        self._legacy_unusable = False
        self._malformed: dict[str, object] = {}
        self._kept: dict[str, ManagedCollection] = {}
        # The unreadable values already warned about: the manifest is read every few seconds, one line per value is enough.
        self._warned: set[str] = set()

    @property
    def config_service(self):  # noqa: ANN201
        return self._config_service

    async def list(
        self, *, fresh: bool = False, strict: bool = False, raise_if_unreadable: bool = False, known_names: bool = False
    ) -> list[ManagedCollection]:
        """Every managed collection.

        ``fresh=True`` bypasses the TTL cache. Use it on paths that drop or
        recreate collections, where acting on a stale view destroys data.

        ``strict=True`` raises when the KV store cannot be read, instead of
        answering as if the manifest were empty. A delete path needs it.
        ``raise_if_unreadable=True`` raises only on a failed read (``_read``).

        ``known_names=True`` (with ``fresh``) is for a frequent poll: it reads every entry from the store, but finds
        the entries by listing only once in ``_NAMES_TTL_SECONDS``, because a listing walks every key of a Redis. A
        changed or forgotten entry is seen at once; one another process added may be missing for that long. Never use
        it on a path that drops, recreates or deletes.
        """
        entries = await self._read(
            fresh=fresh, strict=strict, raise_if_unreadable=raise_if_unreadable, known_names=known_names,
        )
        return list(entries.values())

    async def get(
        self, name: str, *, fresh: bool = False, raise_if_unreadable: bool = False
    ) -> ManagedCollection | None:
        """One entry. ``raise_if_unreadable`` raises when the store cannot be read: a caller that acts on absence needs it.

        A fresh one reads only what the store holds of ``name``: the indexing write path asks before every batch, and
        listing the keys scans the whole keyspace on Redis."""
        only = name if fresh else None
        return (await self._read(fresh=fresh, raise_if_unreadable=raise_if_unreadable, only=only)).get(name)

    def unusable_besides_kept(self) -> bool:
        """Whether the last read found content it could not use other than kept entries: an unreadable entry that names
        no model, or an unusable whole-map value. A strict reader must refuse on that, whatever is rebuilt."""
        return bool(self._malformed) or self._legacy_unusable

    def kept(self) -> dict[str, ManagedCollection]:
        """The entries the last read could not read but that name their model (``_kept_entry``). ``get`` and ``list``
        leave them out, so whoever compares models or searches asks here too, right after them (no await between):
        the model is known, and a write of the same one replaces the entry."""
        return dict(self._kept)

    async def record(
        self, entry: ManagedCollection, *, only_if_absent: bool = False, over_malformed: bool = False,
        only_if_still: ManagedCollection | None = None, repair: bool = True,
    ) -> bool:
        """Add or update one entry, never touching another collection's. Answers whether it wrote.

        No-ops when the stored entry is already identical, so the steady-state
        re-record from ``ensure_collection`` does not write to the KV store on
        every existence-cache miss.

        ``only_if_absent`` adds the entry only when the manifest has none for the collection (adoption): whoever
        decided the entry was missing may have read a store that failed, and replacing the entry would erase the
        embedding model it names. A stored value this release cannot read (a newer release's shape, say) counts as an
        entry: it may name the model, and ``ensure_collection``, which knows the model, is the one to replace it.
        That one adds ``over_malformed``: an unreadable value that names no model then counts as absent.

        ``only_if_still`` writes only while the stored entry is exactly that one, checked in the write itself (a
        compare-and-set on the collection's key, or its create-if-absent), so another process's write since the
        caller looked is never replaced: restoring a lost model must not overwrite a model a writer just recorded.
        It may be an unreadable entry as ``kept`` gives it.

        ``repair=False`` writes this entry without first dropping other content the read could not use (``_repair``):
        for a rebuild of a kept entry, so that content still makes a strict reader refuse rather than go unseen.
        """
        async with self._lock:
            for _ in range(_CREATE_ATTEMPTS):
                # A read that failed raises: acting on it would take a stored entry for an absent one.
                entries = await self._read(fresh=True, raise_if_unreadable=True)
                # Taken before any await: a concurrent fresh read on this store replaces the shared copy.
                seen = self._seen()
                stored = entries.get(entry.name) or seen.kept.get(entry.name)
                if (
                    stored == entry
                    or (only_if_still is not None and stored != only_if_still)
                    or (only_if_absent and (stored is not None or (entry.name in seen.malformed and not over_malformed)))
                ):
                    return False
                if stored is not None and stored.collection_type not in ("", entry.collection_type):
                    raise ManifestConflictError(
                        f"Collection '{entry.name}' is already managed as "
                        f"'{stored.collection_type}' and cannot also be "
                        f"'{entry.collection_type}'."
                    )
                if repair:
                    await self._repair(seen)
                key = MANIFEST_ENTRY_PREFIX + entry.name
                if seen.own_raw.get(entry.name) is None:
                    # No key of its own at the read: only one process creates it, and one that loses reads again,
                    # so the type it finds there is checked above before anything is written.
                    if await self._config_service.create_config_if_absent(key, asdict(entry)):
                        self._remember(entry.name, entry)
                        return True
                    continue
                # Its own key holds an entry being replaced or, for adoption, a tombstone. A conditional write goes through
                # only while the key still holds the value as read, not as this release would write it: a key stored
                # without a field (an older shape, a hand edit) parses as the entry and would never equal its asdict().
                conditional = only_if_absent or only_if_still is not None
                if not await self._put(key, asdict(entry), only_if=seen.own_raw[entry.name] if conditional else None):
                    self._cache = None  # another process wrote the key since the read: the next read is fresh
                    if only_if_still is not None:
                        return False
                    continue
                self._remember(entry.name, entry)
                return True
            raise RuntimeError(
                f"The collection manifest entry for '{entry.name}' kept changing while it was written; it will be retried."
            )

    async def forget(self, name: str) -> None:
        """Remove one entry, never touching another collection's."""
        async with self._lock:
            # A read that failed raises rather than report a forget that did not happen.
            entries = await self._read(fresh=True, raise_if_unreadable=True)
            seen = self._seen()
            if name not in entries and name not in seen.kept:
                return
            await self._repair(seen)
            key = MANIFEST_ENTRY_PREFIX + name
            if name in seen.legacy_names:
                await self._put(key, dict(_FORGOTTEN))  # the whole-map value still names it, and is never rewritten
            else:
                await delete_config_or_raise(self._config_service, key)
            self._remember(name, None)

    async def _put(self, key: str, value: dict, *, only_if: dict | None = None) -> bool:
        """Write ``value``; with ``only_if``, only while the key still holds exactly that. Answers whether it wrote.

        ``update_config`` is a compare-and-set on the stored bytes on every store, across processes, so the check and
        the write cannot be split by another writer."""
        wrote = True

        def mutate(current: object) -> object:
            nonlocal wrote
            wrote = only_if is None or current == only_if
            return value if wrote else NO_CHANGE

        # set_config answers False on any store failure rather than raising. Ignoring it made record()
        # succeed while nothing was stored, and left the cache claiming the new state: a collection in
        # use that the manifest does not list, which is what makes a delete miss its points.
        if await self._config_service.update_config(key, mutate) is False:
            raise RuntimeError(
                f"Could not save the collection manifest entry {key}; "
                "the configuration store rejected the write. It will be retried."
            )
        return wrote

    def _seen(self) -> "_Seen":
        return _Seen(
            dict(self._own_raw), set(self._legacy_names), self._legacy_unusable, dict(self._malformed), dict(self._kept)
        )

    async def _repair(self, seen: "_Seen") -> None:
        """Drop what the last read could not use, as rewriting the whole map used to: a strict reader (a delete) raises
        on it for as long as it is there. A name the whole-map value holds gets a tombstone, so dropping its own key
        cannot uncover the old entry. Each change is made only while the value is still the one read: a value another
        process repaired or wrote since is left for the next read to judge."""
        if seen.legacy_unusable:
            snapshot = await self._config_service.read_config_for_update(MANIFEST_CONFIG_KEY)
            if not isinstance(snapshot.value, dict | type(None)):
                with contextlib.suppress(ConfigConflict):  # changed since: the next read judges it
                    await self._config_service.delete_config_if_unchanged(MANIFEST_CONFIG_KEY, snapshot)
        for name, observed in seen.malformed.items():
            # Each change is conditional on the value still being the malformed one: a writer that recorded the
            # collection since (with its model) must not be deleted or tombstoned, or adoption then adds it without one.
            key = MANIFEST_ENTRY_PREFIX + name
            snapshot = await self._config_service.read_config_for_update(key)
            if snapshot.value != observed:
                continue
            if name in seen.legacy_names:
                if observed is None:  # only the whole-map value holds it: tombstone only while the key is still absent
                    await self._config_service.create_config_if_absent(key, dict(_FORGOTTEN))
                else:
                    await self._put(key, dict(_FORGOTTEN), only_if=observed)
                continue
            try:
                await self._config_service.delete_config_if_unchanged(key, snapshot)
            except ConfigConflict:
                continue

    def _remember(self, name: str, entry: ManagedCollection | None) -> None:
        self._kept.pop(name, None)
        if entry is not None and self._names is not None:
            self._names |= {name}
        if self._cache is None:
            return
        if entry is None:
            self._cache.pop(name, None)
        else:
            self._cache[name] = entry

    # ------------------------------------------------------------------

    async def _own_names(self, *, known: bool) -> frozenset[str]:
        """The collections that have a key of their own; with ``known``, as a recent listing found them."""
        started = time.monotonic()
        if known and self._names is not None and started - self._names_at < _NAMES_TTL_SECONDS:
            return self._names
        keys = await self._config_service.list_keys_in_directory(MANIFEST_ENTRY_PREFIX) or []
        names = frozenset(
            key[len(MANIFEST_ENTRY_PREFIX):]
            for key in keys
            if key.startswith(MANIFEST_ENTRY_PREFIX) and "/" not in key[len(MANIFEST_ENTRY_PREFIX):]
        )
        if self._names is None or started >= self._names_at:
            self._names, self._names_at = names, started
        return names

    async def _load(self, only: str | None = None, *, known_names: bool = False) -> tuple[object, dict[str, object]]:
        """The whole-map value and the collections' own keys, as stored; with ``only``, that collection's key alone,
        read without listing (None when it has none)."""
        raw = await self._config_service.get_config(MANIFEST_CONFIG_KEY, default={}, raise_on_error=True)
        if only is not None:
            key = MANIFEST_ENTRY_PREFIX + only
            return raw, {only: await self._config_service.get_config(key, use_cache=False, raise_on_error=True)}
        own = {
            name: await self._config_service.get_config(MANIFEST_ENTRY_PREFIX + name, use_cache=False, raise_on_error=True)
            for name in sorted(await self._own_names(known=known_names))
        }
        return raw, own

    async def _shared_load(self) -> tuple[object, dict[str, object]]:
        """``_load``, shared by the readers that accept the TTL'd view.

        When the cache expires under load every concurrent request misses at once, and a listing scans the
        whole keyspace, so each would run its own. A fresh reader never joins: a read started before it asked
        may miss a write it must see.
        """
        if self._loading is None or self._loading.done():
            self._loading = spawn_in_request(self._load())
            # Retrieved here too, so a failure every waiter stopped waiting for is not logged as unretrieved.
            self._loading.add_done_callback(lambda task: task.cancelled() or task.exception())
        # A waiter that is cancelled must not cancel the read the others wait on.
        return await asyncio.shield(self._loading)

    async def _read(
        self, *, fresh: bool, strict: bool = False, raise_if_unreadable: bool = False, only: str | None = None,
        known_names: bool = False,
    ) -> dict[str, ManagedCollection]:
        """The manifest as stored.

        ``only`` (with ``fresh``) reads and answers that collection alone. It updates what is remembered of that one,
        and leaves the rest, and the age of the cached view, as the last whole read left them.

        ``strict`` raises on a store that cannot be read *and* on malformed
        content -- for a delete, which acts on what is missing.

        ``raise_if_unreadable`` raises only on the first. It is for a
        write: acting on a read that failed would take a stored entry for an
        absent one. Malformed content stays permissive there, because the next
        write drops it (``_repair``), which is how a bad manifest repairs itself,
        unless it names an embedding model: only a write of that collection replaces it.
        """
        if not fresh and self._cache is not None:
            if (time.monotonic() - self._cached_at) < _MANIFEST_TTL_SECONDS:
                return dict(self._cache)

        try:
            raw, own = await (self._load(only, known_names=known_names) if fresh else self._shared_load())
        except Exception:
            if strict or raise_if_unreadable:
                raise
            # Answered as empty but not cached: a later strict reader within the TTL would take it for the manifest.
            return {}
        # Only a missing value becomes {}. `or {}` would also turn a stored
        # [] / "" / 0 / false into {} before the check below, and a strict
        # reader would take a malformed manifest for an empty one.
        if raw is None:
            raw = {}
        legacy_unusable = False
        if not isinstance(raw, dict):
            # The per-entry guard below only covers a malformed *entry*; a
            # non-mapping here would raise on .items() and fail every read
            # until someone edits the KV store by hand. Treat it as empty so
            # enumeration keeps working and the next ensure_collection
            # rewrites it in the current shape -- except for a strict reader,
            # which acts on what is missing: a delete would drop mappings for
            # collections it could not see.
            if strict:
                raise ValueError(
                    f"Collection manifest at {MANIFEST_CONFIG_KEY} is a "
                    f"{type(raw).__name__}, not a mapping"
                )
            self._logger.warning(
                "Collection manifest at %s is a %s, not a mapping; treating it as empty",
                MANIFEST_CONFIG_KEY,
                type(raw).__name__,
            )
            raw = {}
            legacy_unusable = True
        if only is not None:
            raw = {name: payload for name, payload in raw.items() if name == only}
        legacy_names = set(raw)
        malformed: dict[str, object] = {}
        kept: dict[str, ManagedCollection] = {}
        # A collection's own key replaces what the whole-map value says of it; a tombstone removes it.
        merged = {**raw, **{name: payload for name, payload in own.items() if payload is not None}}
        entries: dict[str, ManagedCollection] = {}
        for name, payload in merged.items():
            if payload == _FORGOTTEN:
                continue
            try:
                entries[name] = _entry_from(name, payload)
            except (TypeError, ValueError) as e:
                # A manifest written by a newer/older shape. Dropping the entry
                # here rather than raising keeps enumeration working; the next
                # ensure_collection re-records it in the current shape. A strict
                # reader cannot drop it: the collection still exists, and a
                # delete that never saw it would leave its points behind while
                # dropping the mapping that finds them.
                if strict:
                    raise ValueError(
                        f"Collection manifest entry {name!r} is not in the "
                        f"current shape: {e}"
                    ) from e
                if unreadable := _kept_entry(name, payload):
                    # It may be the only statement of which model built the collection: never removed by a write
                    # that does not know the model, and a strict reader (a model change, a delete) keeps refusing.
                    warned = f"{name}\0{json.dumps(payload, sort_keys=True, default=str)}"
                    if warned not in self._warned:
                        self._warned.add(warned)
                        log_event(self._logger, "vector.manifest.entry_kept", level=logging.WARNING, collection=name)
                    kept[name] = unreadable
                    continue
                self._logger.warning(
                    "Dropping malformed collection manifest entry for %s", name
                )
                malformed[name] = own.get(name)
        if only is not None:
            # The cached entries and the kept ones change together: a search reads both, and an entry that moved from
            # one to the other must not be missing from both.
            self._remember(only, entries.get(only))
            self._kept.update(kept)
            return entries
        if known_names and self._names is not None and not self._names.issubset(own):
            return entries  # a newer listing found more: what it left remembered is the better view
        self._legacy_names, self._legacy_unusable, self._malformed = legacy_names, legacy_unusable, malformed
        self._kept = kept
        self._own_raw = own
        self._cache = entries
        # Only as recent as the names in it, so the readers of the cached view wait no longer for a new collection.
        self._cached_at = self._names_at if known_names else time.monotonic()
        return dict(entries)
