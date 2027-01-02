"""Rebuild the entity index (the ``entities`` vector collection) from the graph.

Entity points are otherwise written only when a record passes through
indexing, so an upgraded deployment starts with an empty or partial index,
and a changed embedding model leaves vectors from the old one. This loop
projects what the graph already holds, with no extraction or LLM call:

- per connector (app document): its record groups, then its records, indexed or not,
  removing the points of trashed ones;
- per org (org document): its canonical taxonomy nodes, departments, people
  and external organisations, then, while named-entity extraction is on, its
  named entities, with membership read from the graph, deleting points no
  record reaches (and named-entity points of merged or non-embeddable kinds);
- per org, every ``SWEEP_INTERVAL_MS``: a sweep deleting points whose node is
  gone, trashed (records), merged or belongs to another org (deleted records,
  record groups, users and named entities, rejected stale winners). Its end
  queues the org's given-up passes, its connectors' and its own, once more;
- per connector, once its projection is done: a payload-only backfill writing
  each record and record group point's facets (``entity_facets``) onto the
  points already there, with no embedding, until its ``entityFacetsState`` is
  ``ENTITY_FACETS_MARKER``. Entity search filters on facets only for
  connectors that are done.

A document is done when its ``entityIndexState`` equals the current marker,
``v<version>:<embedding fingerprint>`` (``ENTITY_INDEX_VERSION`` for
connectors, ``ORG_PASS_VERSION`` for orgs, with ``n`` after it while named
entities are projected), so a model change re-runs every pass, and each
point records the model that embedded it, so a point from another model is
re-embedded whenever it is next written. The marker also carries the collection's stamp (``EntityVectorStore.collection_stamp``),
so a collection dropped, recreated or emptied from outside is refilled the
same way. Mechanics
follow ``vector_membership_backfill``: one Redis leader, one page per tick, a
resumable cursor on the document, bounded attempts, backoff on failure.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import re
import threading
import time
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.config.configuration_service import recording_reads
from app.config.constants.arangodb import FOLDER_MIME_TYPES, CollectionNames
from app.connectors.services.entity_cleanup_intents import (
    clear_pending_entity_cleanup,
    list_pending_entity_cleanups,
    record_pending_entity_cleanup,
    reschedule_pending_entity_cleanup,
)
from app.core.org_context import for_org, system
from app.models.entities import EntityRecord, EntityType, facet_value
from app.modules.entity_resolution.models import KINDS_BY_COLLECTION
from app.modules.indexing.entity_facets import (
    ENTITY_FACETS_MARKER,
    EntityFacetsState,
    has_item_type,
    item_types_of,
)
from app.modules.indexing.entity_projection import project_taxonomy_nodes
from app.modules.indexing.vector_membership_backfill import (
    LeaderLock,
    VectorMembershipBackfillLeaderLock,
)
from app.services.featureflag import platform_settings
from app.services.graph_db.entity_index_queries import (
    APP_STATUS_DELETING,
    ENTITY_FACETS_STATE_FIELD,
)
from app.services.messaging.record_titles import clean_record_title
from app.services.messaging.utils import MessagingUtils
from app.services.model_identity.call_context import ModelCallContext, bind_call_context
from app.services.model_identity.principal import service_principal
from app.services.model_identity.workload import Workload
from app.utils.error_class import log_failure
from app.utils.loop_share import LoopShare
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.modules.transformers.entity_vectorstore import (
        EntityPointRef,
        EntityVectorStore,
    )
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Bump when what a pass writes changes, so its documents are re-projected;
# separate, so a change to one pass does not re-scan every connector.
# 2: records that are not indexed yet get a point too, and trashed ones lose theirs.
ENTITY_INDEX_VERSION = 2
# Orgs carried ENTITY_INDEX_VERSION's marker before the passes split, so 2 is
# taken. 3: people, 4: CRM accounts as organisations, 5: outsiders (person nodes).
ORG_PASS_VERSION = 5

LEADER_KEY = "entity_index_rebuild:leader"
PAGE_SIZE = 200
# Smaller: membership is read per node, and a hub node ("English") reaches
# most of a tenant's records.
TAXONOMY_PAGE_SIZE = 50
MAX_ATTEMPTS = 3
# Consecutive ticks that raised on one document before it is given up, so a
# document that always fails cannot hold the loop. High enough to ride out a
# database outage under backoff.
MAX_TICK_ERRORS = 10
STARTUP_GRACE_SECONDS = 60.0
# Between ticks that did work, and while idle or not leader. A tick that ended a
# pass with failures is followed by a longer, growing wait (``_complete``).
BUSY_INTERVAL_SECONDS = 2.0
# Longest extra wait after a tick while indexing is busy (see LoopShare); the
# leader lease outlasts it many times over.
MAX_TICK_PAUSE_SECONDS = 60.0
IDLE_INTERVAL_SECONDS = 60.0
# While waiting between ticks, how often to check for an embedding model
# switch. The check is a cache read; a switch ends the wait, so the leader's
# next tick recreates a collection every other store refuses until it does.
MODEL_CHECK_SECONDS = 5.0
# How often the org list is read again, and every org's named-entities setting with it while the configuration change
# feed is not shown to deliver. With a live feed an org's setting is read again only when a key its last read used is
# announced changed, on the next tick: a flip reruns that org's pass within an idle interval either way.
NAMED_SETTINGS_RECHECK_MS = int(IDLE_INTERVAL_SECONDS * 1000)
# Settings reads in flight at once, and orgs whose setting one tick reads: the rest wait for the next ticks (a start,
# or a feed not shown to deliver, reads every org), so no tick holds the leader for long.
NAMED_SETTINGS_READ_CONCURRENCY = 32
NAMED_SETTINGS_READS_PER_TICK = 500
_CLEAR_ALL = "__CLEAR_ALL__"
# ENTITY_INDEX_SWEEP_INTERVAL_SECONDS shortens it for tests; never set in production.
SWEEP_INTERVAL_MS = int(float(os.environ.get("ENTITY_INDEX_SWEEP_INTERVAL_SECONDS") or 24 * 60 * 60) * 1000)
# A deleted connector's entity cleanup intent older than this, whose event
# never cleared it, is run here; younger ones are left to the event.
ENTITY_CLEANUP_GRACE_MS = 15 * 60 * 1000
# Wait after a failed run of one, doubled per attempt up to the cap.
ENTITY_CLEANUP_RETRY_MS = 5 * 60 * 1000
ENTITY_CLEANUP_RETRY_CAP_MS = 6 * 60 * 60 * 1000
# Intents are read this often: listing them scans the whole KV store.
ENTITY_CLEANUP_CHECK_MS = 5 * 60 * 1000
# An intent whose app still exists is dropped (its delete was reverted) only
# after this long: a KB has no DELETING status while its delete runs.
ENTITY_CLEANUP_STALE_MS = 24 * 60 * 60 * 1000
SWEEP_POINTS_PER_TICK = 2000
# One graph lookup per collection per this many points.
_SWEEP_LOOKUP_BATCH = 500
_BACKOFF_FACTOR = 2
_MAX_BACKOFF_MULTIPLIER = 16

_APPS = CollectionNames.APPS.value
_ORGS = CollectionNames.ORGS.value
_RECORDS = CollectionNames.RECORDS.value
_RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
_DEPARTMENTS = CollectionNames.DEPARTMENTS.value
_USERS = CollectionNames.USERS.value
_PEOPLE = CollectionNames.PEOPLE.value

CONNECTOR_SOURCES: tuple[str, ...] = (_RECORD_GROUPS, _RECORDS)
ENTITY_INDEX_TAXONOMY_SOURCES: tuple[str, ...] = (
    CollectionNames.CATEGORIES.value,
    _DEPARTMENTS,
    CollectionNames.LANGUAGES.value,
    CollectionNames.SUBCATEGORIES1.value,
    CollectionNames.SUBCATEGORIES2.value,
    CollectionNames.SUBCATEGORIES3.value,
    CollectionNames.TOPICS.value,
    _USERS,
    _PEOPLE,
    _ORGS,
)
# Last in the org pass while named-entity extraction is on, so an org's
# taxonomy and people come before its many named entities. The org candidate
# is one org at a time, so a large org's named phase holds every other org's
# pass and sweep until it ends.
NAMED_ENTITY_SOURCES: tuple[str, ...] = (CollectionNames.NAMED_ENTITIES.value,)

_SWEPT_TYPES: tuple[str, ...] = (
    EntityType.CATEGORY.value,
    EntityType.SUBCATEGORY.value,
    EntityType.TOPIC.value,
    EntityType.LANGUAGE.value,
    EntityType.DEPARTMENT.value,
    EntityType.RECORD_GROUP.value,
    EntityType.PERSON.value,
    EntityType.ORGANIZATION.value,
    EntityType.RECORD.value,
    EntityType.NAMED_ENTITY.value,
)
# Node collections of a swept point, any of which may hold it (a person is
# a member or an outsider); subcategories are resolved by level.
_SWEPT_COLLECTIONS: dict[str, tuple[str, ...]] = {
    EntityType.CATEGORY.value: (CollectionNames.CATEGORIES.value,),
    EntityType.TOPIC.value: (CollectionNames.TOPICS.value,),
    EntityType.LANGUAGE.value: (CollectionNames.LANGUAGES.value,),
    EntityType.DEPARTMENT.value: (_DEPARTMENTS,),
    EntityType.RECORD_GROUP.value: (_RECORD_GROUPS,),
    EntityType.PERSON.value: (_USERS, _PEOPLE),
    EntityType.ORGANIZATION.value: (_ORGS,),
    EntityType.RECORD.value: (_RECORDS,),
    EntityType.NAMED_ENTITY.value: NAMED_ENTITY_SOURCES,
}
# The field naming a swept node's org, where it is not orgId.
_SWEPT_OWNER_FIELDS: dict[str, str] = {_ORGS: "parentOrgId"}
# A node of these collections with the field set true counts as gone: a trashed
# record keeps its node until the purge, but must not be found by title.
_SWEPT_GONE_FLAGS: dict[str, str] = {_RECORDS: "isDeleted"}
_SUBCATEGORY_COLLECTIONS: dict[str, str] = {
    kind.level: collection for collection, kind in KINDS_BY_COLLECTION.items() if kind.level
}


class EntityIndexState:
    """Field names on app and org documents."""

    STATE = "entityIndexState"
    # The marker the cursor and counters below were built for; under any
    # other marker they are stale and the pass restarts.
    TARGET = "entityIndexTarget"
    PHASE = "entityIndexPhase"
    AFTER_KEY = "entityIndexAfterKey"
    ATTEMPTS = "entityIndexAttempts"
    FAILURES = "entityIndexFailures"
    EXHAUSTED = "entityIndexExhausted"
    ERRORS = "entityIndexErrors"
    SWEPT_AT = "entityIndexSweptAt"
    SWEEP_OFFSET = "entityIndexSweepOffset"
    SWEEP_FAILURES = "entityIndexSweepFailures"


def entity_index_marker(
    fingerprint: str, stamp: str = "", *, version: int = ENTITY_INDEX_VERSION, order: str = "",
    named: bool = False,
) -> str:
    """``stamp`` is ``EntityVectorStore.collection_stamp``: a document done
    under another stamp was projected into a collection that is gone.
    ``order`` is the graph store's page order (``IGraphDBProvider.ENTITY_INDEX_PAGE_ORDER``):
    a cursor saved under another order may skip rows, so its pass starts over.
    Empty for a store that pages as it always has, so its marker is unchanged.
    ``named``: the org pass projects named entities (``n``); off, the marker is
    the one from before they joined it, so turning them on or off reruns it."""
    return f"v{version}{'n' if named else ''}{'@' + stamp if stamp else ''}{'.' + order if order else ''}:{fingerprint}"


_MARKER = re.compile(r"v\d+n?(?:@[0-9a-z]+)?(?:\.[0-9a-z]+)?:(.+)", re.DOTALL)


def fingerprint_of(marker: object) -> str | None:
    match = _MARKER.fullmatch(marker) if isinstance(marker, str) else None
    return match.group(1) if match else None


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _name(value: object) -> str:
    """The name as stored, or "" when blank. Not stripped: index time writes
    it as-is, and a different payload would re-embed every unchanged point."""
    return value if isinstance(value, str) and value.strip() else ""


def _int(value: Any) -> int:  # noqa: ANN401
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


@dataclass
class _Pass:
    """One document's pass, as read at the start of a tick."""

    collection: str
    key: str
    doc: dict[str, Any]
    sources: tuple[str, ...]
    marker: str

    @property
    def fresh(self) -> bool:
        """The stored progress belongs to another marker (or none)."""
        return self.doc.get(EntityIndexState.TARGET) != self.marker

    def _progress(self, field: str) -> object:
        return None if self.fresh else self.doc.get(field)

    @property
    def phase(self) -> str:
        phase = self._progress(EntityIndexState.PHASE)
        return phase if phase in self.sources else self.sources[0]

    @property
    def after_key(self) -> str | None:
        if self._progress(EntityIndexState.PHASE) not in self.sources:
            return None
        key = self._progress(EntityIndexState.AFTER_KEY)
        return key if isinstance(key, str) and key else None

    @property
    def attempts(self) -> int:
        return _int(self._progress(EntityIndexState.ATTEMPTS))

    @property
    def failures(self) -> int:
        return _int(self._progress(EntityIndexState.FAILURES))

    @property
    def errors(self) -> int:
        return _int(self._progress(EntityIndexState.ERRORS))


def _stored_org(doc: dict[str, Any]) -> str:
    """The org a stored node belongs to: the data being projected, not the acting org."""
    return _text(doc.get("orgId"))


def _in_org(org_id: str) -> contextlib.AbstractContextManager:
    """The org a pass runs in; an app that names none keeps the caller's scope (the stores that do not need one)."""
    return for_org(org_id, job="entity_index_rebuild") if org_id else contextlib.nullcontext()


class EntityIndexRebuilder:
    """One tick does one unit of work: a page of a connector's pass, else a
    page of an org's taxonomy pass, else a chunk of an org's sweep."""

    def __init__(
        self,
        *,
        logger: Logger,
        graph_provider: IGraphDBProvider,
        store: EntityVectorStore,
        lock: LeaderLock,
        page_size: int = PAGE_SIZE,
        sweep_points_per_tick: int = SWEEP_POINTS_PER_TICK,
        config_service: ConfigurationService | None = None,
        now_ms: Callable[[], int] = get_epoch_timestamp_in_ms,
        extra_swept_collections: dict[str, str] | None = None,
        named_entities_enabled: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self.logger = logger
        self.graph = graph_provider
        self.store = store
        self.lock = lock
        self.page_size = max(1, page_size)
        self.taxonomy_page_size = min(self.page_size, TAXONOMY_PAGE_SIZE)
        self.sweep_points_per_tick = max(1, sweep_points_per_tick)
        self.config_service = config_service
        self.now_ms = now_ms
        # Raised, never "off": an outage read as off would rerun every org pass.
        self.named_entities_enabled = named_entities_enabled or (
            lambda: platform_settings.is_named_entity_extraction_enabled(config_service, raise_on_error=True)
        )
        # How long the loop waits after this tick before the pass it ended with failures runs again; 0 when none did.
        self.retry_wait_seconds = 0.0
        self._cleanup_checked_at: int | None = None
        self._named_by_org: dict[str, bool] = {}
        self._named_read_at: int | None = None
        # The keys each org's setting was last read from, and the orgs that read each key. The config watch thread
        # marks an announced key's readers changed; never held across an await.
        self._named_lock = threading.Lock()
        self._named_keys: dict[str, frozenset[str]] = {}
        self._named_readers: dict[str, set[str]] = {}
        self._named_changed: set[str] = set()
        self._named_all_changed = False
        # Orgs whose setting is still to be read, in order (an ordered set).
        self._named_pending: dict[str, None] = {}
        self._announced_while_reading: set[str] | None = None
        # Each org's (state, sweptAt) as last listed or read, for picking a due org while settings differ.
        self._org_states: dict[str, tuple[Any, Any]] | None = None
        self._org_order: list[str] = []
        self._feed = _change_feed_of(config_service)
        self._heartbeat_sent_at: float | None = None
        self._stop_listening: Callable[[], object] = lambda: None
        if self._feed is not None:
            self._stop_listening = _listen_weakly(self._feed, self, EntityIndexRebuilder._on_config_change)
        if extra_swept_collections is None:
            from app.edition_services import entity_sweep_collections

            extra_swept_collections = entity_sweep_collections()
        self._swept_collections = {
            **_SWEPT_COLLECTIONS, **{kind: (name,) for kind, name in extra_swept_collections.items()},
        }
        self._swept_types = (*_SWEPT_TYPES, *(t for t in extra_swept_collections if t not in _SWEPT_TYPES))

    async def tick(self) -> str:
        """``not_leader``, ``idle``, ``entity_cleanup``, ``connector``,
        ``facets``, ``taxonomy``, ``sweep``, or ``settings`` (only orgs' settings were read, more are to come)."""
        self.retry_wait_seconds = 0.0
        if not await self.lock.try_acquire():
            return "not_leader"
        if await self._reconcile_entity_cleanup():
            return "entity_cleanup"
        # Both calls may load or check the shared embedding model with no org. Bound as the service's own work:
        # unbound, that reads as a request that lost its org.
        with bind_call_context(
            ModelCallContext(principal=service_principal("entity-index-rebuild"), workload=Workload.SYSTEM)
        ):
            # Holding the leader lock, this is the one place a collection another
            # model wrote is dropped (see EntityVectorStore._ensure_initialized).
            fingerprint = await self.store.embedding_fingerprint(recreate=True)
            # Read every tick, after the line above may have recreated the
            # collection: a collection without its stamp gets a new one, which no
            # document has reached, so every pass runs again.
            stamp = await self.store.collection_stamp()
        marker = entity_index_marker(fingerprint, stamp, order=getattr(self.graph, "ENTITY_INDEX_PAGE_ORDER", ""))

        # The candidate is read across orgs; the rest of its work runs in the org that owns it.
        with system("entity_index_rebuild"):
            app = await self.graph.get_entity_index_candidate(_APPS, marker)
        if app and (key := _key_of(app)):
            with _in_org(_stored_org(app)):      # the app's stored owner, not the pass key
                await self._run_page(_Pass(_APPS, key, app, CONNECTOR_SOURCES, marker))
            return "connector"
        with system("entity_index_rebuild"):
            app = await self.graph.get_entity_index_candidate(
                _APPS, ENTITY_FACETS_MARKER, state_field=ENTITY_FACETS_STATE_FIELD,
            )
        if app and (key := _key_of(app)):
            with _in_org(_stored_org(app)):
                await self._facets_page(key, app)
            return "facets"

        # Named entities join an org's pass only while its extraction setting is on,
        # so no name is embedded while an admin has it off. A flip changes that org's
        # marker and reruns its pass, taxonomy pages included. A settings store that
        # cannot answer fails the tick; a settings value that cannot be decrypted
        # still reads as off. HIGH_ACCURACY_MODE turns it on, so it must be the
        # same on every indexing replica, or a leader change flips it.
        picked = await self._org_candidate(fingerprint, stamp)
        if picked is None:
            # Settings still to be read are read on the next ticks, at the busy interval.
            return "settings" if self._named_pending else "idle"
        org, key, marker, named = picked
        sources = ENTITY_INDEX_TAXONOMY_SOURCES + (NAMED_ENTITY_SOURCES if named else ())
        with _in_org(key):
            if org.get(EntityIndexState.STATE) != marker:
                await self._run_page(_Pass(_ORGS, key, org, sources, marker))
                return "taxonomy"
            await self._sweep_chunk(key, org)
        return "sweep"

    async def _org_candidate(self, fingerprint: str, stamp: str) -> tuple[dict[str, Any], str, str, bool] | None:
        """An org whose pass or sweep is due, with its key, its marker and whether its pass projects named entities."""
        named_by_org = await self._named_settings()
        markers = {
            named: entity_index_marker(fingerprint, stamp, version=ORG_PASS_VERSION, named=named) for named in (False, True)
        }
        sweep_before = self.now_ms() - SWEEP_INTERVAL_MS
        settings = set(named_by_org.values())
        if len(settings) <= 1:
            # One marker for every org: the store picks a due one.
            with system("entity_index_rebuild"):
                org = await self.graph.get_entity_index_candidate(
                    _ORGS, markers[next(iter(settings), False)], sweep_before=sweep_before,
                )
            if not org or not (key := _key_of(org)):
                return None
            if key in named_by_org:
                return org, key, markers[named_by_org[key]], named_by_org[key]
            # Created since the orgs were listed: its setting is kept like any other's, and one that differs from
            # every other org's makes the settings mixed, so the org is picked from the list below from now on.
            await self._read_named([key])
            named = self._named_by_org[key]
            if not settings or named in settings:
                return org, key, markers[named], named
            await self._list_orgs()
        return await self._due_listed_org(markers, sweep_before)

    async def _due_listed_org(
        self, markers: dict[bool, str], sweep_before: int,
    ) -> tuple[dict[str, Any], str, str, bool] | None:
        """The first listed org due under its own marker. The list may be a window old, so an org it shows due is read
        again before it is picked; one reset since (a migration clearing its state) is picked at the next listing."""
        if self._org_states is None or not self._named_by_org.keys() <= self._org_states.keys():
            await self._list_orgs()
        states = self._org_states or {}
        for key in self._org_order:
            named = self._named_by_org.get(key)
            if named is None or (held := states.get(key)) is None or not _org_due(*held, markers[named], sweep_before):
                continue
            with _in_org(key):      # an org's own document is in its partition: PostgreSQL refuses it to a system scope
                org = await self.graph.get_document(key, _ORGS, raise_on_error=True)
            if not org:
                states.pop(key, None)
                continue
            states[key] = (org.get(EntityIndexState.STATE), org.get(EntityIndexState.SWEPT_AT))
            if _org_due(*states[key], markers[named], sweep_before):
                return org, key, markers[named], named
        return None

    async def _list_orgs(self) -> None:
        """Every org (active or not; never an external organization, which owns no data) with its pass state."""
        with system("entity_index_rebuild"):
            orgs = await self.graph.get_all_orgs(active=False, raise_on_error=True) or []
        self._org_states = {
            key: (org.get(EntityIndexState.STATE), org.get(EntityIndexState.SWEPT_AT)) for org in orgs if (key := _key_of(org))
        }
        self._org_order = sorted(self._org_states)

    async def _named_settings(self) -> dict[str, bool]:
        """Each org's named-entities setting, read in that org (the setting is the org's own). An org is read when it
        is first listed, and again when the change feed announces a key its last read used; every org is read again
        each window while the feed is not shown to deliver (the heartbeat published a window earlier never came back),
        as a lost notification could otherwise keep a flip from ever reaching its pass."""
        now = self.now_ms()
        with self._named_lock:
            changed, all_changed = self._named_changed, self._named_all_changed
            self._named_changed, self._named_all_changed = set(), False
        # Every announced org this tick does not read stays announced, whatever the tick's outcome: past the bound, not
        # listed yet (read when it came up as due, before the orgs were listed again), or a read that failed. Only the
        # orgs this tick read, or forgot as gone, are taken off.
        done: set[str] = set()
        forgotten: set[str] = set()
        try:
            window = self._named_read_at is None or now - self._named_read_at >= NAMED_SETTINGS_RECHECK_MS
            live = self._feed_live()
            if window:
                await self._heartbeat()
            if window or self._org_states is None:
                await self._list_orgs()
                for gone in (set(self._named_by_org) | set(self._named_pending)) - set(self._org_order):
                    self._forget_named(gone)
                    forgotten.add(gone)
            if window:
                self._named_read_at = now
            listed = set(self._org_order)
            if all_changed or (window and not live):
                self._named_pending.update(dict.fromkeys(self._org_order))
            else:
                self._named_pending.update(dict.fromkeys(org for org in self._org_order if org not in self._named_by_org))
            # Announced changes first, each a setting known to have changed, within the same bound: one announced key
            # can be read by every org (the platform settings).
            batch = sorted(changed & listed)[:NAMED_SETTINGS_READS_PER_TICK]
            for org in batch:
                self._named_pending.pop(org, None)
            for org in list(self._named_pending)[: max(0, NAMED_SETTINGS_READS_PER_TICK - len(batch))]:
                del self._named_pending[org]
                batch.append(org)
            await self._read_named(batch, done)
        except BaseException:
            with self._named_lock:
                self._named_all_changed |= all_changed
            raise
        finally:
            if left := changed - done - forgotten:
                with self._named_lock:
                    self._named_changed |= left
        return self._named_by_org

    async def _read_named(self, org_ids: list[str], done: set[str] | None = None) -> None:
        """Read each org's setting in that org, a bounded number at a time, noting the keys each read used and adding
        each org read to ``done`` when given. A failed read raises after the others are kept, and its org is read again on the
        next tick."""
        if not org_ids:
            return
        limit = asyncio.Semaphore(NAMED_SETTINGS_READ_CONCURRENCY)

        async def read(org_id: str) -> tuple[bool, frozenset[str]]:
            async with limit:
                with recording_reads() as keys, _in_org(org_id):
                    named = await self.named_entities_enabled()
                return bool(named), frozenset(keys)

        with self._named_lock:
            self._announced_while_reading = set()
        try:
            results = await asyncio.gather(*(read(org_id) for org_id in org_ids), return_exceptions=True)
        finally:
            with self._named_lock:
                announced, self._announced_while_reading = self._announced_while_reading or set(), None
        failure: BaseException | None = None
        with self._named_lock:
            for org_id, result in zip(org_ids, results, strict=True):
                if isinstance(result, BaseException):
                    failure = failure or result
                    self._named_changed.add(org_id)
                    continue
                named, keys = result
                if done is not None:
                    done.add(org_id)
                self._named_by_org[org_id] = named
                self._unlink_named(org_id)
                self._named_keys[org_id] = keys
                for key in keys:
                    self._named_readers.setdefault(key, set()).add(org_id)
                if keys & announced:  # announced after this read may have read it: read again
                    self._named_changed.add(org_id)
        if failure is not None:
            raise failure

    def _forget_named(self, org_id: str) -> None:
        self._named_pending.pop(org_id, None)
        with self._named_lock:
            self._named_by_org.pop(org_id, None)
            self._unlink_named(org_id)

    def _unlink_named(self, org_id: str) -> None:
        for key in self._named_keys.pop(org_id, ()):
            readers = self._named_readers.get(key)
            if readers is not None:
                readers.discard(org_id)
                if not readers:
                    del self._named_readers[key]

    def _on_config_change(self, key: str) -> None:
        """The config watch thread: a key announced changed marks the orgs whose setting was read from it."""
        with self._named_lock:
            if self._announced_while_reading is not None:
                self._announced_while_reading.add(key)
            if key == _CLEAR_ALL:
                self._named_all_changed = True
            elif readers := self._named_readers.get(key):
                self._named_changed |= readers

    def close(self) -> None:
        """Stop following the change feed. A rebuilder that is dropped without it stops when it is collected."""
        self._stop_listening()

    def _feed_live(self) -> bool:
        """Whether the change feed delivered the heartbeat this rebuilder published a window ago."""
        seen_at = getattr(self._feed, "change_feed_seen_at", None)
        seen = seen_at() if callable(seen_at) else None
        sent = self._heartbeat_sent_at
        return isinstance(seen, (int, float)) and sent is not None and seen >= sent

    async def _heartbeat(self) -> None:
        publish = getattr(self._feed, "publish_change_heartbeat", None)
        if not callable(publish):
            return
        self._heartbeat_sent_at = time.monotonic()
        # Bounded, and never fails the tick: a heartbeat that is not delivered only means "not live".
        with contextlib.suppress(Exception):
            await asyncio.wait_for(publish(), 5.0)

    # ------------------------------------------------------------------
    # Deleted connectors' entity cleanup
    # ------------------------------------------------------------------

    async def _reconcile_entity_cleanup(self) -> bool:
        """Settle one deleted connector's entity cleanup intent that its
        event did not clear. Returns whether one was settled; a failure is
        logged and backed off, so the rest of the loop still runs."""
        if self.config_service is None:
            return False
        now = self.now_ms()
        if self._cleanup_checked_at is not None and now - self._cleanup_checked_at < ENTITY_CLEANUP_CHECK_MS:
            return False
        self._cleanup_checked_at = now
        try:
            intents = await list_pending_entity_cleanups(self.config_service)
        except Exception:
            self.logger.warning("entity_index_rebuild: cleanup intents unreadable", exc_info=True)
            return False
        for intent in intents:
            if int(intent.get("requestedAt") or 0) > now - ENTITY_CLEANUP_GRACE_MS:
                continue
            if int(intent.get("nextAttemptAt") or 0) > now:
                continue
            org_id, connector_id = str(intent["orgId"]), str(intent["connectorId"])
            try:
                with _in_org(org_id):
                    # Raised, not None: a failed read must never pass for a gone app.
                    app = await self.graph.get_document(connector_id, _APPS, raise_on_error=True)
                    if app and (
                        app.get("status") == APP_STATUS_DELETING
                        or int(intent.get("requestedAt") or 0) > now - ENTITY_CLEANUP_STALE_MS
                    ):
                        continue  # its delete may still be running
                    if app is None:
                        await self.store.delete_entities_by_connector(
                            org_id=org_id,
                            connector_id=connector_id,
                            # The graph rows are gone; the store reads the
                            # connector's groups from its own points.
                            record_group_ids=None,
                            membership_lookup=lambda refs, org=org_id: self.graph.get_taxonomy_entity_membership(
                                refs, org,
                            ),
                        )
                        self.logger.info(
                            "entity_index_rebuild: entity cleanup reconciled | org=%s connector=%s",
                            org_id, connector_id,
                        )
                    else:
                        # Its delete failed and was reverted: nothing to clean.
                        self.logger.info(
                            "entity_index_rebuild: stale cleanup intent dropped | connector=%s", connector_id,
                        )
            except Exception:
                attempts = int(intent.get("attempts") or 0)
                wait = min(ENTITY_CLEANUP_RETRY_MS * (2 ** attempts), ENTITY_CLEANUP_RETRY_CAP_MS)
                self.logger.warning(
                    "entity_index_rebuild: entity cleanup failed | org=%s connector=%s attempts=%d",
                    org_id, connector_id, attempts + 1, exc_info=True,
                )
                try:
                    await reschedule_pending_entity_cleanup(self.config_service, intent, next_attempt_at=now + wait)
                except Exception:
                    self.logger.warning("entity_index_rebuild: cleanup intent not rescheduled", exc_info=True)
                return False
            if not await clear_pending_entity_cleanup(self.config_service, intent):
                self.logger.warning("entity_index_rebuild: cleanup intent not cleared | connector=%s", connector_id)
                # Settled, but still listed: it must not be what every later check finds first.
                continue
            return True
        return False

    # ------------------------------------------------------------------
    # Passes
    # ------------------------------------------------------------------

    async def _run_page(self, run: _Pass) -> None:
        try:
            await self._pass_page(run)
        except _LostLeadership:
            # The next leader re-reads this page from the same cursor; counting
            # its failures here would charge them twice.
            self.logger.warning(
                "entity_index_rebuild: lost leadership | %s=%s phase=%s; state not recorded",
                run.collection, run.key, run.phase,
            )
        except Exception:
            await self._charge_error(run)
            raise

    async def _charge_error(self, run: _Pass) -> None:
        errors = run.errors + 1
        update: dict[str, Any] = dict(_FRESH_PROGRESS) if run.fresh else {}
        update |= {EntityIndexState.TARGET: run.marker, EntityIndexState.ERRORS: errors}
        if errors >= MAX_TICK_ERRORS:
            self.logger.error(
                "entity_index_rebuild: giving up after %d consecutive errors | %s=%s phase=%s",
                errors, run.collection, run.key, run.phase,
            )
            update |= {
                EntityIndexState.STATE: run.marker,
                EntityIndexState.PHASE: None,
                EntityIndexState.AFTER_KEY: None,
                EntityIndexState.EXHAUSTED: True,
                EntityIndexState.ERRORS: 0,
            }
        try:
            await self.graph.update_node(run.key, run.collection, update)
        except Exception:
            self.logger.warning(
                "entity_index_rebuild: could not record the error | %s=%s",
                run.collection, run.key, exc_info=True,
            )

    async def _pass_page(self, run: _Pass) -> None:
        phase, after_key = run.phase, run.after_key
        # Named entities are long-tailed (a few mentions each), unlike taxonomy hubs.
        limit = self.page_size if run.collection == _APPS or phase in NAMED_ENTITY_SOURCES else self.taxonomy_page_size
        rows = await self.graph.page_entity_index_source(phase, run.key, after_key, limit)
        # A store that keeps a collection per org cannot recreate them all in
        # ``embedding_fingerprint``; each is recreated when its org comes up.
        orgs = {run.key} if run.collection == _ORGS else {_text(row.get("orgId")) for row in rows}
        for org_id in sorted(orgs - {""}):
            await self.store.recreate_stale_collection(org_id)
        if run.collection == _APPS:
            failed = await self._project_connector_rows(run, phase, rows)
        else:
            failed = await self._project_taxonomy_rows(run, phase, rows)
        self.logger.info(
            "entity_index_rebuild: page done | %s=%s phase=%s after=%s rows=%d failed=%d",
            run.collection, run.key, phase, after_key, len(rows), failed,
        )
        try:
            if not await self.lock.refresh():
                raise _LostLeadership
            if run.collection == _APPS and await self._connector_deleted_meanwhile(run):
                return
        except Exception:
            # The page is written but not checked: a deleted connector is no longer a candidate, so
            # nothing would look at these points again. The intent has the reconcile pass look; it drops
            # the intent when the connector is still there.
            if run.collection == _APPS:
                try:
                    await self._record_cleanup_intent(run)
                except Exception:
                    self.logger.warning(
                        "entity_index_rebuild: cleanup intent not recorded | connector=%s", run.key, exc_info=True,
                    )
            raise
        await self._advance(run, phase, rows, failed, limit)

    @staticmethod
    def _owner_org(run: _Pass) -> str:
        # The app's stored owner, which the cleanup must name; data being cleaned up, not the acting org.
        return _stored_org(run.doc)

    async def _record_cleanup_intent(self, run: _Pass) -> None:
        org_id = self._owner_org(run)
        if self.config_service is None or not org_id:
            return
        await record_pending_entity_cleanup(
            self.config_service, org_id=org_id, connector_id=run.key,
            connector_name=_text(run.doc.get("name")) or None, now_ms=self.now_ms(),
        )

    async def _connector_deleted_meanwhile(self, run: _Pass) -> bool:
        """Whether the connector is gone or being deleted after this page was written; if gone, remove what it wrote.

        The page was read before the delete and written after the delete's own entity cleanup, which
        then had nothing of these points to remove and cleared its intent. Checked after the write: an
        app still there has not had its cleanup yet, and that cleanup, which runs once the graph delete
        commits, removes these points too. A delete that fails is reverted and keeps the connector, so
        nothing is removed while it is only deleting; the page is read again from the same cursor.
        """
        # Raised, not None: a failed read must never pass for a gone app.
        app = await self.graph.get_document(run.key, _APPS, raise_on_error=True)
        if app:
            return app.get("status") == APP_STATUS_DELETING
        org_id = self._owner_org(run)
        self.logger.warning(
            "entity_index_rebuild: connector deleted during its page; removing the page's points | connector=%s",
            run.key,
        )
        if org_id:
            try:
                await self.store.delete_entities_by_connector(
                    org_id=org_id,
                    connector_id=run.key,
                    record_group_ids=None,
                    membership_lookup=lambda refs, org=org_id: self.graph.get_taxonomy_entity_membership(refs, org),
                )
            except Exception:
                # The delete event cleared its own intent and this app is not a candidate any more, so
                # without an intent nothing would retry. The reconcile pass runs it, and keeps retrying.
                if self.config_service is None:
                    raise
                self.logger.warning(
                    "entity_index_rebuild: removal failed; leaving a cleanup intent | connector=%s", run.key,
                    exc_info=True,
                )
                await self._record_cleanup_intent(run)
        return True

    async def _advance(
        self, run: _Pass, phase: str, rows: list[dict], failed: int, limit: int,
    ) -> None:
        failures = run.failures + failed
        update: dict[str, Any] = dict(_FRESH_PROGRESS) if run.fresh else {}
        update |= {
            EntityIndexState.TARGET: run.marker,
            EntityIndexState.FAILURES: failures,
            EntityIndexState.ERRORS: 0,
        }
        last_key = _key_of(rows[-1]) if rows else None
        if len(rows) >= limit and last_key:
            update |= {EntityIndexState.PHASE: phase, EntityIndexState.AFTER_KEY: last_key}
            await self.graph.update_node(run.key, run.collection, update)
            return
        if len(rows) >= limit:
            self.logger.error(
                "entity_index_rebuild: full page without a key | %s=%s phase=%s; "
                "skipping the rest of the phase",
                run.collection, run.key, phase,
            )
            failures += 1
            update[EntityIndexState.FAILURES] = failures
        index = run.sources.index(phase)
        if index + 1 < len(run.sources):
            update |= {
                EntityIndexState.PHASE: run.sources[index + 1],
                EntityIndexState.AFTER_KEY: None,
            }
            await self.graph.update_node(run.key, run.collection, update)
            return
        await self._complete(run, failures)

    async def _complete(self, run: _Pass, failures: int) -> None:
        reset: dict[str, Any] = dict(_FRESH_PROGRESS) if run.fresh else {}
        reset |= {
            EntityIndexState.TARGET: run.marker,
            EntityIndexState.PHASE: None,
            EntityIndexState.AFTER_KEY: None,
            EntityIndexState.ERRORS: 0,
        }
        if not failures:
            self.logger.info(
                "entity_index_rebuild: pass complete | %s=%s marker=%s",
                run.collection, run.key, run.marker,
            )
            # EXHAUSTED is cleared where a pass starts (_FRESH_PROGRESS), not here: set by now, it was set during this
            # pass for a point lost behind the cursor (mark_connector_for_repair), and the next sweep must see it.
            await self.graph.update_node(run.key, run.collection, reset | {
                EntityIndexState.STATE: run.marker,
                EntityIndexState.ATTEMPTS: 0,
                EntityIndexState.FAILURES: 0,
            })
            return
        attempts = run.attempts + 1
        if attempts < MAX_ATTEMPTS:
            self.logger.warning(
                "entity_index_rebuild: pass had %d failure(s); retrying | %s=%s attempt=%d/%d",
                failures, run.collection, run.key, attempts, MAX_ATTEMPTS,
            )
            await self.graph.update_node(run.key, run.collection, reset | {
                EntityIndexState.ATTEMPTS: attempts,
                EntityIndexState.FAILURES: 0,
            })
            # At the busy interval every attempt of a short pass would be spent within seconds of one outage.
            # MAX_ATTEMPTS keeps the longest wait inside the leader lease, so no other replica retries early.
            self.retry_wait_seconds = IDLE_INTERVAL_SECONDS * _BACKOFF_FACTOR ** attempts
            return
        # Recorded as done so the loop moves on, with the evidence kept. The
        # org's next sweep queues the pass again (_requeue_given_up_passes);
        # indexing a record also rewrites its entities.
        self.logger.error(
            "entity_index_rebuild: giving up after %d attempts with %d failure(s) | %s=%s",
            attempts, failures, run.collection, run.key,
        )
        await self.graph.update_node(run.key, run.collection, reset | {
            EntityIndexState.STATE: run.marker,
            EntityIndexState.ATTEMPTS: attempts,
            EntityIndexState.FAILURES: failures,
            EntityIndexState.EXHAUSTED: True,
        })

    async def _project_connector_rows(self, run: _Pass, phase: str, rows: list[dict]) -> int:
        entities = []
        trashed: dict[str, list[str]] = {}
        for row in rows:
            key, name, org_id = _key_of(row), _name(row.get("name")), _text(row.get("orgId"))
            if not key or not org_id:
                continue
            if phase == _RECORDS and row.get("isDeleted"):
                # Its point, written while it was live, would keep it findable by name.
                trashed.setdefault(org_id, []).append(key)
                continue
            if phase == _RECORDS:
                # Same cut as the live title path, so both write identical text.
                name = clean_record_title(row.get("name")) or ""
            if not name:
                continue
            # The live path gives these no point.
            if phase == _RECORDS and (
                row.get("isInternal") or row.get("isPlaceholder") or row.get("mimeType") in FOLDER_MIME_TYPES
            ):
                continue
            if phase == _RECORD_GROUPS:
                entities.append(EntityRecord.for_record_group(
                    key, name, org_id, run.key, group_type=row.get("groupType"),
                ))
                continue
            # Every live record, indexed or not: a record is findable by name before its content is indexed.
            entities.append(EntityRecord.for_record(
                key, name, org_id, run.key, _text(row.get("recordGroupId")) or None,
                record_type=row.get("recordType"),
            ))
        if phase == _RECORDS:
            item_types = await item_types_of(
                self.graph, (e.entity_id for e in entities if has_item_type(e.record_type)),
            )
            entities = [
                e.model_copy(update={"item_type": item_types[e.entity_id]}) if e.entity_id in item_types else e
                for e in entities
            ]
        failed = 0
        for org_id, ids in trashed.items():
            try:
                await self.store.delete_entities(org_id, EntityType.RECORD.value, ids)
            except Exception:
                self.logger.warning(
                    "entity_index_rebuild: could not remove the points of %d trashed record(s) | connector=%s",
                    len(ids), run.key, exc_info=True,
                )
                failed += len(ids)
        if not entities:
            return failed
        # Replace mode: a record's and a group's membership is exactly their
        # own connector and group, as on the index path.
        return failed + (await self.store.upsert_entities_batch(entities, merge_membership=False)).failed

    async def _project_taxonomy_rows(self, run: _Pass, phase: str, rows: list[dict]) -> int:
        async def _still_leader() -> None:
            # A hub node's membership read can take minutes; writing after the
            # lease lapsed would race the next leader on the same page.
            if not await self.lock.refresh():
                raise _LostLeadership

        return await project_taxonomy_nodes(
            graph=self.graph, store=self.store, org_id=run.key, collection=phase,
            rows=rows, logger=self.logger, before_write=_still_leader,
        )

    # ------------------------------------------------------------------
    # Facet backfill
    # ------------------------------------------------------------------

    async def _facets_page(self, key: str, app: dict[str, Any]) -> None:
        """One page of an app's facet backfill: record groups, then records,
        keyset-paged by key from the cursor on the app document."""
        phase = app.get(EntityFacetsState.PHASE)
        phase = phase if phase in CONNECTOR_SOURCES else CONNECTOR_SOURCES[0]
        after_key = app.get(EntityFacetsState.AFTER_KEY) if app.get(EntityFacetsState.PHASE) == phase else None
        after_key = after_key if isinstance(after_key, str) and after_key else None
        try:
            rows = await self.graph.page_entity_index_source(phase, key, after_key, self.page_size)
            written = await self._write_facets(phase, rows)
            if not await self.lock.refresh():
                raise _LostLeadership
        except _LostLeadership:
            self.logger.warning("entity_index_rebuild: lost leadership during facets | app=%s; state not recorded", key)
            return
        except Exception:
            errors = _int(app.get(EntityFacetsState.ERRORS)) + 1
            update: dict[str, Any] = {EntityFacetsState.ERRORS: errors}
            if errors >= MAX_TICK_ERRORS:
                self.logger.error(
                    "entity_index_rebuild: facets given up after %d consecutive errors | app=%s phase=%s; "
                    "searches of this app keep reading kinds from the graph",
                    errors, key, phase,
                )
                update |= {
                    EntityFacetsState.STATE: ENTITY_FACETS_MARKER, EntityFacetsState.EXHAUSTED: True,
                    EntityFacetsState.PHASE: None, EntityFacetsState.AFTER_KEY: None, EntityFacetsState.ERRORS: 0,
                }
            try:
                await self.graph.update_node(key, _APPS, update)
            except Exception:
                self.logger.warning("entity_index_rebuild: could not record the facets error | app=%s", key,
                                    exc_info=True)
            raise
        self.logger.info(
            "entity_index_rebuild: facets page done | app=%s phase=%s after=%s rows=%d writes=%d",
            key, phase, after_key, len(rows), written,
        )
        last_key = _key_of(rows[-1]) if rows else None
        if len(rows) >= self.page_size and last_key:
            await self.graph.update_node(key, _APPS, {
                EntityFacetsState.PHASE: phase, EntityFacetsState.AFTER_KEY: last_key, EntityFacetsState.ERRORS: 0,
            })
            return
        index = CONNECTOR_SOURCES.index(phase)
        if index + 1 < len(CONNECTOR_SOURCES):
            await self.graph.update_node(key, _APPS, {
                EntityFacetsState.PHASE: CONNECTOR_SOURCES[index + 1], EntityFacetsState.AFTER_KEY: None,
                EntityFacetsState.ERRORS: 0,
            })
            return
        self.logger.info("entity_index_rebuild: facets complete | app=%s marker=%s", key, ENTITY_FACETS_MARKER)
        await self.graph.update_node(key, _APPS, {
            EntityFacetsState.STATE: ENTITY_FACETS_MARKER, EntityFacetsState.EXHAUSTED: False,
            EntityFacetsState.PHASE: None, EntityFacetsState.AFTER_KEY: None, EntityFacetsState.ERRORS: 0,
        })

    async def _write_facets(self, phase: str, rows: list[dict]) -> int:
        field = "groupType" if phase == _RECORD_GROUPS else "recordType"
        by_org: dict[str, dict[str, dict[str, str]]] = {}
        for row in rows:
            key, org_id, value = _key_of(row), _stored_org(row), facet_value(row.get(field))
            if key and org_id and value:
                by_org.setdefault(org_id, {})[key] = {field: value}
        if phase == _RECORDS:
            typed = {k: facets for of_org in by_org.values() for k, facets in of_org.items()
                     if has_item_type(facets["recordType"])}
            for record_id, item_type in (await item_types_of(self.graph, typed)).items():
                typed[record_id]["itemType"] = item_type
        entity_type = EntityType.RECORD_GROUP.value if phase == _RECORD_GROUPS else EntityType.RECORD.value
        written = 0
        for org_id, facets_by_id in sorted(by_org.items()):
            written += await self.store.update_entity_facets(org_id, entity_type, facets_by_id)
        return written

    # ------------------------------------------------------------------
    # Sweep
    # ------------------------------------------------------------------

    async def _sweep_chunk(self, org_id: str, org: dict[str, Any]) -> None:
        offset = org.get(EntityIndexState.SWEEP_OFFSET)
        offset = offset if isinstance(offset, str) and offset else None
        try:
            # No pass re-runs for a model the org was already projected under
            # (switched away and back), so this is where its collection is checked.
            await self.store.recreate_stale_collection(org_id)
            # Scrolling fails too, not only lookups: Redis refuses offsets
            # past its 10,000-result window on a large org.
            refs, next_offset = await self._scan(org_id, offset)
            stale = await self._stale(org_id, refs)
            if not await self.lock.refresh():
                self.logger.warning(
                    "entity_index_rebuild: lost leadership during sweep | org=%s; nothing deleted",
                    org_id,
                )
                return
            # Counted too: a delete one backend always rejects would otherwise
            # keep this org first in line and starve every other org.
            for entity_type, ids in sorted(stale.items()):
                await self.store.delete_entities(org_id, entity_type, ids)
        except Exception:
            failures = _int(org.get(EntityIndexState.SWEEP_FAILURES)) + 1
            if failures < MAX_ATTEMPTS:
                await self.graph.update_node(org_id, _ORGS, {
                    EntityIndexState.SWEEP_FAILURES: failures,
                })
            else:
                self.logger.error(
                    "entity_index_rebuild: sweep abandoned after %d failures | org=%s; "
                    "retried after the next interval", failures, org_id,
                )
                await self.graph.update_node(org_id, _ORGS, {
                    EntityIndexState.SWEPT_AT: self.now_ms(),
                    EntityIndexState.SWEEP_OFFSET: None,
                    EntityIndexState.SWEEP_FAILURES: 0,
                })
                # Here too: a sweep that fails every time (a large org on Redis) never reaches the end below.
                await self._requeue_given_up_passes(org_id, org)
            raise
        stale_keys = {(t, i) for t, ids in stale.items() for i in ids}
        deleted = sum((r.entity_type, r.entity_id) in stale_keys for r in refs)
        if next_offset is not None and deleted:
            # On a positional cursor (Redis) the deleted points no longer hold
            # their places, so the stored offset would skip that many.
            next_offset = self.store.offset_after_delete(next_offset, deleted)
        self.logger.info(
            "entity_index_rebuild: sweep chunk | org=%s offset=%s scanned=%d stale=%d "
            "next=%s done=%s",
            org_id, offset, len(refs), deleted, next_offset, next_offset is None,
        )
        if next_offset is not None:
            await self.graph.update_node(org_id, _ORGS, {
                EntityIndexState.SWEEP_OFFSET: next_offset,
                EntityIndexState.SWEEP_FAILURES: 0,
            })
            return
        await self.graph.update_node(org_id, _ORGS, {
            EntityIndexState.SWEPT_AT: self.now_ms(),
            EntityIndexState.SWEEP_OFFSET: None,
            EntityIndexState.SWEEP_FAILURES: 0,
        })
        await self._requeue_given_up_passes(org_id, org)

    async def _requeue_given_up_passes(self, org_id: str, org: dict[str, Any]) -> None:
        """Make the org's own given-up pass, and those of its connectors, due again. Called once the sweep's end is
        stored, so a failure here costs them one interval and never holds the org's sweep."""
        await self._requeue_if_given_up(org_id, _ORGS, org, org_id=org_id)
        requeued = 0
        try:
            for app in await self.graph.get_org_apps(org_id, active_only=False, raise_on_error=True):
                key = _key_of(app)
                if not key or _stored_org(app) not in ("", org_id):
                    continue
                requeued += await self._requeue_if_given_up(key, _APPS, app, org_id=org_id, connector_id=key)
        except Exception as e:
            log_failure(
                self.logger, "entity_index_rebuild.requeue_failed", e, level=logging.WARNING,
                include_error_text=False, org_id=org_id,
            )
        if requeued:
            self.logger.info(
                "entity_index_rebuild: %d given-up connector pass(es) queued again | org=%s", requeued, org_id,
            )

    async def _requeue_if_given_up(self, key: str, collection: str, doc: dict[str, Any], **ids: str) -> bool:
        """Reset ``doc``'s pass only while it is still the given-up one that was read: a new leader may have started
        another meanwhile. True when it was reset; a failure is logged with ``ids``."""
        update = _requeued_if_given_up(doc)
        if not update:
            return False
        read = {
            EntityIndexState.EXHAUSTED: True,
            EntityIndexState.STATE: doc.get(EntityIndexState.STATE),
            EntityIndexState.TARGET: doc.get(EntityIndexState.TARGET),
        }
        try:
            return await self.graph.update_node_fields_if_match(key, collection, update, read)
        except Exception as e:
            log_failure(
                self.logger, "entity_index_rebuild.requeue_failed", e, level=logging.WARNING,
                include_error_text=False, **ids,
            )
            return False

    async def _scan(
        self, org_id: str, offset: str | None,
    ) -> tuple[list[EntityPointRef], str | None]:
        refs: list[EntityPointRef] = []
        while len(refs) < self.sweep_points_per_tick:
            page, offset = await self.store.page_entity_points(
                org_id, list(self._swept_types), offset=offset,
                limit=min(_SWEEP_LOOKUP_BATCH, self.sweep_points_per_tick - len(refs)),
            )
            refs.extend(page)
            if offset is None:
                break
        return refs, offset

    async def _stale(self, org_id: str, refs: list[EntityPointRef]) -> dict[str, list[str]]:
        """Points whose node is gone, trashed (records), merged into another,
        or belongs to another org, by type.

        A node without an org is kept: departments are global, and legacy
        taxonomy nodes still carry records until they are migrated."""
        by_collections: dict[tuple[str, ...], list[EntityPointRef]] = {}
        for ref in refs:
            if ref.entity_type == EntityType.SUBCATEGORY.value:
                level = _SUBCATEGORY_COLLECTIONS.get(ref.level or "")
                collections = (level,) if level else ()
            else:
                collections = self._swept_collections.get(ref.entity_type, ())
            if collections:
                by_collections.setdefault(collections, []).append(ref)

        stale: dict[str, list[str]] = {}
        for collections, group in by_collections.items():
            for start in range(0, len(group), _SWEEP_LOOKUP_BATCH):
                batch = group[start:start + _SWEEP_LOOKUP_BATCH]
                owner: dict[str | None, Any] = {}
                for collection in collections:
                    owner_field = _SWEPT_OWNER_FIELDS.get(collection, "orgId")
                    gone_flag = _SWEPT_GONE_FLAGS.get(collection)
                    rows = await self.graph.get_nodes_by_field_in(
                        collection, "id", sorted({r.entity_id for r in batch} - set(owner)),
                        return_fields=["id", owner_field, "mergedInto", *([gone_flag] if gone_flag else [])],
                        raise_on_error=True,
                    )
                    owner.update(
                        (_key_of(row), row.get(owner_field)) for row in rows or []
                        if not row.get("mergedInto") and not (gone_flag and row.get(gone_flag) is True)
                    )
                for ref in batch:
                    if ref.entity_id not in owner or owner[ref.entity_id] not in (None, org_id):
                        stale.setdefault(ref.entity_type, []).append(ref.entity_id)
        return stale


class _LostLeadership(Exception):
    """Another replica may now hold this document; record nothing."""


_FRESH_PROGRESS: dict[str, Any] = {
    EntityIndexState.PHASE: None,
    EntityIndexState.AFTER_KEY: None,
    EntityIndexState.ATTEMPTS: 0,
    EntityIndexState.FAILURES: 0,
    EntityIndexState.EXHAUSTED: False,
}

# A given-up pass gets one more attempt per sweep interval, not a full budget: a document that fails every time
# would otherwise hold the loop, which runs connectors first, for all its retries and backoffs every day.
_ONE_MORE_ATTEMPT: dict[str, Any] = _FRESH_PROGRESS | {
    EntityIndexState.STATE: None,
    EntityIndexState.ATTEMPTS: MAX_ATTEMPTS - 1,
    EntityIndexState.ERRORS: MAX_TICK_ERRORS - 1,
}


def _requeued_if_given_up(doc: dict[str, Any]) -> dict[str, Any]:
    """The update that makes a given-up document due again; empty for any other."""
    return dict(_ONE_MORE_ATTEMPT) if doc.get(EntityIndexState.EXHAUSTED) is True else {}


async def mark_connector_for_repair(graph: IGraphDBProvider, org_id: str, connector_id: str) -> bool:
    """Have the org's next sweep queue the connector's pass once more, for a record or record group point that indexing
    could not write. Only the flag is set, so a pass under way goes on. True when it was newly set; raises when the
    graph cannot be read."""
    app = await graph.get_document(connector_id, _APPS, raise_on_error=True)
    if not app or app.get(EntityIndexState.EXHAUSTED) is True or _stored_org(app) not in ("", org_id):
        return False
    return await graph.update_node(connector_id, _APPS, {EntityIndexState.EXHAUSTED: True})


def _org_due(state: object, swept: Any, marker: str, sweep_before: int) -> bool:  # noqa: ANN401
    return state != marker or swept is None or swept < sweep_before


def _change_feed_of(config_service: object) -> Any:  # noqa: ANN401
    """The configuration service whose change notifications reach this process, or None. A service that scopes keys
    per organisation exposes the one it wraps as ``get_raw_service()``; notifications name the stored key."""
    if config_service is None:
        return None
    raw = getattr(config_service, "get_raw_service", None)
    service = raw() if callable(raw) and not inspect.iscoroutinefunction(raw) else config_service
    listen = getattr(service, "add_change_listener", None)
    return service if callable(listen) and not inspect.iscoroutinefunction(listen) else None


def _listen_weakly(feed: Any, owner: object, on_change: Callable[[Any, str], None]) -> Callable[[], object]:  # noqa: ANN401
    """Add a listener to ``feed`` that calls ``on_change(owner, key)`` without keeping ``owner`` alive, and is removed
    when ``owner`` is collected or the returned function is called: the feed outlives every rebuilder the loop makes."""
    ref = weakref.ref(owner)

    def listener(key: str) -> None:
        if (alive := ref()) is not None:
            on_change(alive, key)

    feed.add_change_listener(listener)
    remove = getattr(feed, "remove_change_listener", None)
    return weakref.finalize(owner, remove, listener) if callable(remove) else lambda: None


def _key_of(doc: dict[str, Any]) -> str | None:
    key = doc.get("_key") or doc.get("id")
    return key if isinstance(key, str) and key else None


async def resolve_entity_store(app_container: Any) -> EntityVectorStore | None:  # noqa: ANN401
    getter = getattr(app_container, "entity_vector_store", None)
    if getter is None:
        return None
    store = getter() if callable(getter) else getter
    if inspect.isawaitable(store):
        store = await store
    return store


async def _sleep_watching_model(store: EntityVectorStore | None, seconds: float, since: object = None) -> None:
    """Sleep ``seconds``, returning early once the configured embedding model
    changes, so the next tick runs the passes under the new marker. ``since``:
    the version read before the tick, so a change during it or the pause after
    it ends the sleep too; without one, the version now."""
    start = since
    if start is None and store is not None:
        start = await store.embedding_config_version()
    remaining = seconds
    while remaining > 0:
        step = min(MODEL_CHECK_SECONDS, remaining)
        await asyncio.sleep(step)
        remaining -= step
        if store is None:
            continue
        version = await store.embedding_config_version()
        if version is not None and version != start:
            return


async def run_entity_index_rebuild_loop(
    app_container: Any,  # noqa: ANN401
    graph_provider: IGraphDBProvider,
) -> None:
    logger = app_container.logger()
    logger.info("entity_index_rebuild: starting in %.0fs", STARTUP_GRACE_SECONDS)
    await asyncio.sleep(STARTUP_GRACE_SECONDS)

    owner = f"entity-index:{uuid4().hex}"
    lock: VectorMembershipBackfillLeaderLock | None = None
    rebuilder: EntityIndexRebuilder | None = None
    backoff = 1
    # Runs on the indexing worker loop on Neo4j: a page embeds and writes up
    # to 200 entities, and pages came every two seconds whatever else the loop
    # had to do.
    pacer = LoopShare(max_pause_seconds=MAX_TICK_PAUSE_SECONDS)
    try:
        while True:
            interval = IDLE_INTERVAL_SECONDS
            model = None
            try:
                if lock is None:
                    redis_config = await MessagingUtils._get_redis_config(app_container)
                    lock = VectorMembershipBackfillLeaderLock(
                        logger, redis_config, owner, key=LEADER_KEY,
                    )
                    if rebuilder is not None:
                        # Kept across a failed tick, with the new lock and the store as resolved now: its orgs'
                        # settings, and the changes announced for them, carry on, where a new rebuilder would read
                        # every org's setting again.
                        store = await resolve_entity_store(app_container)
                        if store is None:
                            rebuilder.close()
                            rebuilder = None
                        else:
                            rebuilder.lock = lock
                            rebuilder.store = store
                if rebuilder is None:
                    store = await resolve_entity_store(app_container)
                    if store is not None:
                        rebuilder = EntityIndexRebuilder(
                            logger=logger, graph_provider=graph_provider, store=store, lock=lock,
                            config_service=app_container.config_service(),
                        )
                if rebuilder is None:
                    logger.warning("entity_index_rebuild: entity store unavailable; skipping tick")
                else:
                    pacer.begin()
                    model = await rebuilder.store.embedding_config_version()
                    outcome = await rebuilder.tick()
                    backoff = 1
                    if outcome not in ("idle", "not_leader"):
                        interval = rebuilder.retry_wait_seconds or BUSY_INTERVAL_SECONDS
                        await pacer.pause()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log_failure(logger, "entity_index_rebuild.tick_failed", e, include_error_text=False)
                if lock is not None:
                    await lock.close()
                    lock = None
                backoff = min(backoff * _BACKOFF_FACTOR, _MAX_BACKOFF_MULTIPLIER)
                interval = IDLE_INTERVAL_SECONDS * backoff
            await _sleep_watching_model(rebuilder.store if rebuilder else None, interval, since=model)
    finally:
        if rebuilder is not None:
            rebuilder.close()
        if lock is not None:
            await lock.release()
            await lock.close()


__all__ = [
    "ENTITY_INDEX_TAXONOMY_SOURCES",
    "ENTITY_INDEX_VERSION",
    "NAMED_ENTITY_SOURCES",
    "ORG_PASS_VERSION",
    "EntityIndexRebuilder",
    "EntityIndexState",
    "entity_index_marker",
    "fingerprint_of",
    "mark_connector_for_repair",
    "resolve_entity_store",
    "run_entity_index_rebuild_loop",
]
