"""``find_records`` over attribute catalog keys: binding the keys a query names, the lazy check that the asker reads a
record holding one, ``describe`` of an attribute's values in scope, and the hint when a value matched nothing.

The catalog is never listed. ``describe`` finds an attribute by name (``AttributeCatalog.search``) among the sources the
asker can read, then shows at most ``MAX_DESCRIBED_ATTRIBUTES`` of them, each only when a record the asker can read holds
a value for it, with at most ``attributes.MAX_ATTRIBUTE_VALUES`` values, each counted over those records. A key nobody
the asker can read holds answers exactly as a key that does not exist (``UnknownAttribute``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.core.org_context import spawn_in_request
from app.models.entities import stores_values
from app.modules.attributes.coverage import INDEXED, CoverageStore
from app.modules.attributes.definition import AttributeType
from app.modules.record_index.catalog import (
    AttributeCatalog,
    closest_by_spelling,
)
from app.modules.record_index.lookup import (
    LOOKUP_UNAVAILABLE,
    catalog_cache,
    catalog_store,
    not_declared_line,
    unread_lines,
    unread_scopes,
)
from app.modules.record_index.packs import pack_registry
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query import policy as query_policy
from app.modules.retrieval.record_query.engine import (
    DEADLINE_SECONDS,
    SCAN_CAP,
    run_record_query,
)
from app.modules.retrieval.record_query.model import (
    EntityCondition,
    FieldCondition,
    PersonCondition,
    RecordQuery,
)
from app.utils import clock
from app.utils.logging_fields import log_event
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.attributes.definition import AttributeDefinition
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.model import Condition
    from app.modules.retrieval.record_query.relative_time import TimeAnchor

logger = logging.getLogger(__name__)

#: Attributes one ``describe`` name shows with their values: each costs one scan of its holders.
MAX_DESCRIBED_ATTRIBUTES = 5
#: Attributes named like a ``describe`` name that one holder scan checks at once, best match first.
HELD_PROBE_BATCH = 100
#: Readable records one batch holder scan admits before it rescans for the keys it has not seen held yet.
HELD_SCAN_CAP = 200
#: How much a single-key probe's scan cap grows each time every readable record it admitted held no value for the key.
PROBE_SCAN_GROWTH = 4
#: Seconds one read of a connector's coverage, or of a catalog scope's pointer, may take (one KV document). Never the
#: question's whole deadline: what a failed read may answer is decided by a holder check, which needs time left.
COVERAGE_READ_SECONDS = 2
CATALOG_UNREADABLE_MSG = "The attribute catalog could not be read - try again. This is not an empty result."
COVERAGE_UNREADABLE_MSG = ("Whether the attribute's values have been read could not be checked - try again. This is not "
                           "an empty result.")
NOT_FOUND_IN_SCOPE_MSG = (
    'No attribute "{key}" found on the records you can open that were checked; narrow the question to a project, '
    "space, team, person or date range to look further."
)
NAME_NOT_FOUND_IN_SCOPE_MSG = (
    'No attribute named like "{name}" found on the records you can open that were checked before the time ran out; '
    "narrow the question to a project, space, team, person or date range to look further."
)


class CatalogUnreadable(RuntimeError):
    pass


class CoverageUnavailable(RuntimeError):
    """A connector's attribute coverage could not be read: the question fails, never read as nothing indexed."""

    def __init__(self, connector_id: str) -> None:
        super().__init__("attribute coverage could not be read")
        self.connector_id = connector_id


class NotFoundInScope(attr.AttributeQueryError):
    """The check for a holder reached the deadline before it found one: not read as "no such attribute", never cached."""

    def __init__(self, key: str) -> None:
        super().__init__(NOT_FOUND_IN_SCOPE_MSG.format(key=key))
        self.key = key


@dataclass(frozen=True)
class Catalog:
    """The definitions the asker may name, and each connector's coverage, read when a key of it is first bound.

    ``load_coverage`` reads one connector's coverage; it is called at most once per connector for the whole question
    (its holder checks included), and only for a connector whose key the question binds.

    ``definitions`` starts as the process's cached copy, which only finds candidates: ``confirm`` replaces a scope's
    definitions with the stored ones before any label, type or value of them is used (``load_scopes`` reads them fresh,
    once per scope for the whole question). Without ``load_scopes`` the definitions were not cached."""

    definitions: dict[str, AttributeDefinition]
    all_definitions: Sequence[AttributeDefinition]
    load_coverage: Callable[[str], Awaitable[Mapping[str, str]]]
    load_scopes: Callable[[Sequence[str]], Awaitable[Sequence[AttributeDefinition]]] | None = None
    #: The connectors the asker reads (``EntityAccessContext.app_ids``): a confirmed definition is shown as ``visible``.
    readable: frozenset[str] = frozenset()
    #: Keys served by this process (domain packs, core keys): not in the store, so never confirmed.
    local: frozenset[str] = frozenset()
    #: Scopes the asker could see whose stored catalog could not be read: a key or name of theirs is never "not found".
    unread: frozenset[str] = frozenset()
    #: Drops the process's cached catalog of the org, once a confirmed scope differs from it.
    drop_cached: Callable[[], None] | None = None
    _coverage: dict[str, asyncio.Future[Mapping[str, str]]] = field(default_factory=dict, compare=False, repr=False)
    _scopes: dict[str, asyncio.Future[Sequence[AttributeDefinition]]] = field(default_factory=dict, compare=False,
                                                                             repr=False)
    _confirmed: set[str] = field(default_factory=set, compare=False, repr=False)

    def require_read(self, keys: Iterable[str]) -> None:
        """Raise when a key belongs to a scope that could not be read. Any key of that scope answers alike, so the
        answer tells none that exists apart from one that does not.

        Raises:
            CatalogUnreadable: the scope of a key is in ``unread``.
        """
        if any(k not in self.definitions and k.split("/", 1)[0] in self.unread for k in keys):
            raise CatalogUnreadable("CatalogUnreadable")

    async def _coverage_of(self, connector_id: str, deadline: float | None) -> Mapping[str, str]:
        task = self._coverage.get(connector_id)
        if task is None:
            task = self._coverage[connector_id] = spawn_in_request(self.load_coverage(connector_id))
        try:
            # Shielded: a waiter that times out must not cancel the read the others wait on.
            return await asyncio.wait_for(asyncio.shield(task), timeout=_read_limit(deadline))
        except Exception as exc:
            raise CoverageUnavailable(connector_id) from exc

    async def confirm(self, keys: Iterable[str], *, deadline: float | None = None) -> None:
        """Replace the definitions of the scopes of ``keys`` with their scope's current stored ones: a key closed or
        removed since the catalog was cached leaves ``definitions`` and answers as one that never existed.

        Raises:
            CatalogUnreadable: a scope could not be read; the cached copy is never used in its place.
        """
        load = self.load_scopes
        if load is None:
            return
        scopes = sorted({self.definitions[k].connector_id for k in keys
                         if k in self.definitions and k not in self.local} - self._confirmed)
        stored = await asyncio.gather(*(self._scope_of(load, s, deadline) for s in scopes))
        for scope, definitions in zip(scopes, stored, strict=True):
            if scope not in self._confirmed:
                self._replace(scope, definitions)

    async def _scope_of(self, load: Callable[[Sequence[str]], Awaitable[Sequence[AttributeDefinition]]], scope: str,
                        deadline: float | None) -> Sequence[AttributeDefinition]:
        task = self._scopes.get(scope)
        if task is None:
            task = self._scopes[scope] = spawn_in_request(load([scope]))
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=_read_limit(deadline))
        except Exception as exc:
            raise CatalogUnreadable(type(exc).__name__) from exc

    def _replace(self, scope: str, stored: Sequence[AttributeDefinition]) -> None:
        self._confirmed.add(scope)
        fresh = {d.key: d for d in stored if d.connector_id == scope and d.key not in self.local}
        cached = {d.key: d for d in self.all_definitions if d.connector_id == scope and d.key not in self.local}
        if fresh != cached and self.drop_cached is not None:
            self.drop_cached()
        for key in [k for k, d in self.definitions.items() if d.connector_id == scope and k not in self.local]:
            del self.definitions[key]
        self.definitions.update(attr.visible(fresh.values(), self.readable))

    async def covered(self, binding: attr.AttributeBinding, *, deadline: float | None = None) -> attr.AttributeBinding:
        """``binding`` with its ``indexed`` keys: a connector key answers only while its coverage says ``indexed`` and
        its connector's values are kept current (``stores_values``). A connector taken off the writers list no longer
        refreshes what it stored, so its keys read as unknown, never as answered, whatever its stored coverage still
        says. ``deadline`` is the question's (``question_deadline``).

        Raises:
            CoverageUnavailable: a connector's coverage could not be read before the deadline.
        """
        needing = [d for d in binding.definitions.values() if attr.needs_coverage(d) and stores_values(d.connector_name)]
        connectors = sorted({d.connector_id for d in needing})
        states = dict(zip(connectors, await asyncio.gather(*(self._coverage_of(c, deadline) for c in connectors)),
                          strict=True))
        indexed = frozenset(d.key for d in needing if states[d.connector_id].get(d.key) == INDEXED)
        return dataclasses.replace(binding, indexed=indexed)

    async def binding(self, keys: Iterable[str], *, deadline: float | None = None) -> attr.AttributeBinding:
        return await self.covered(self.holder_binding(keys), deadline=deadline)

    def holder_binding(self, keys: Iterable[str]) -> attr.AttributeBinding:
        """``keys`` bound with no key ``indexed``, for a holder check: whether a readable record holds a key is read from
        its stored claims (``Holders.held``), which coverage does not change, so the check reads no coverage."""
        return attr.AttributeBinding({k: self.definitions[k] for k in keys if k in self.definitions})


async def load_catalog(state: ChatState, context: EntityAccessContext) -> Catalog:
    """The asker's view of the org's catalog: definitions of sources they can read, none restricted or row-only. A scope
    of theirs that could not be read is in ``unread``; one of a source they cannot open is not told.

    Raises:
        CatalogUnreadable: no configuration service, or the catalog could not be read (never read as "no attributes").
    """
    config = state.get("config_service")
    if config is None:
        raise CatalogUnreadable("no configuration service")
    try:
        catalog = await catalog_cache(config).catalog(context.org_id)
    except Exception as exc:
        raise CatalogUnreadable(type(exc).__name__) from exc
    local = list(pack_registry().attributes(context.org_id))
    catalog.add(local)
    every = list(catalog.definitions.values())
    coverage = CoverageStore(config)
    definitions = catalog_store(config)

    async def load_coverage(connector_id: str) -> Mapping[str, str]:
        return await coverage.load(context.org_id, connector_id)

    async def load_scopes(scopes: Sequence[str]) -> Sequence[AttributeDefinition]:
        return await definitions.load_scopes(context.org_id, scopes)

    def drop_cached() -> None:
        catalog_cache(config).invalidate(context.org_id)

    return Catalog(attr.visible(every, context.app_ids), every, load_coverage, load_scopes,
                   readable=frozenset(context.app_ids), local=frozenset(d.key for d in local),
                   unread=unread_scopes(catalog.unreadable, context.app_ids), drop_cached=drop_cached)


@dataclass
class Holders:
    summary: attr.AttributeSummary
    #: The scan decided every candidate: a zero is "none", not "none among those read". Of the sources that were read, when
    #: one was left out (``EntityAccessContext.leaves_out``): whoever says "none" then says that too.
    complete: bool
    #: More may hold a value than were counted.
    approximate: bool
    #: Readable records whose stored claims name the key with a value (``RecordQueryResult.named``).
    named: int = 0
    #: The values held too many different values to read who each names: one person may be counted apart.
    counted_apart: bool = False

    @property
    def held(self) -> bool:
        """A readable record's own claims name the key. An unknown value is no evidence: a key whose values are still
        being read is unknown on every record of its connector, those that never had it included, so counting it would
        show the label and type of a key only records the asker cannot read hold."""
        return bool(self.summary.holders or self.named)


def question_deadline() -> float:
    """When a question that starts now must have its answer, holder checks included (``clock.monotonic`` seconds)."""
    return clock.monotonic() + DEADLINE_SECONDS


def _left(deadline: float | None) -> float:
    return DEADLINE_SECONDS if deadline is None else max(0.0, deadline - clock.monotonic())


def _read_limit(deadline: float | None) -> float:
    return min(COVERAGE_READ_SECONDS, _left(deadline))


async def holders(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, key: str, *,
    where: Sequence[Condition] = (), apps: Sequence[str] | None = None, anchor: TimeAnchor | None = None,
    scan_cap: int = SCAN_CAP, correlation_id: str = "", deadline: float | None = None, until_deadline: bool = False,
    turn_window: Mapping[str, int] | None = None, holders_only: bool = False,
) -> Holders:
    """The records the asker can read that hold a value for ``key`` under ``where``, counted with the top values or the
    range, the readable records whose claims name the key, and those where its value is not known yet. ``deadline`` is
    the question's (``question_deadline``); ``until_deadline`` as ``run_record_query``'s. ``turn_window`` holds the count
    to the turn's dates, as the question's own total is; a visibility check passes none, since a key is visible whatever
    the dates. ``holders_only`` (a visibility check) reads only records whose claim text names the key, so the unknown
    count is then not the scope's, and reads no coverage (``Catalog.holder_binding``)."""
    present = FieldCondition.model_validate({"field": key, "missing": False})
    query = RecordQuery.model_validate({"where": [*where, present], "describe": [key], "limit": 0})
    query.hold_to_turn_window(turn_window)
    # Every key the conditions read is bound and the request's people policy holds, as for the main query: an unbound
    # key or a person condition evaluated over rows stripped of people matches nothing, and the holders read as none.
    result = await run_record_query(
        state["graph_provider"], context, query, apps=apps, correlation_id=correlation_id,
        user_id=knowledge_user_id_of(state),
        attributes=(catalog.holder_binding(query.attribute_keys) if holders_only
                    else await catalog.binding(query.attribute_keys, deadline=deadline)),
        anchor=anchor,
        scan_cap=scan_cap, deadline_seconds=_left(deadline), until_deadline=until_deadline, holders_only=holders_only,
        pointers=False,
        people_and_companies=knowledge_graph_policy_in(state).people_and_companies,
    )
    summary = result.attribute_summaries.get(key) or attr.AttributeSummary(key)
    # Counted for the summary's "not known yet" (the query's ``missing: false`` leaves them out of the matches); never
    # the evidence that a readable record holds the key (``Holders.held``).
    summary.unknown += result.unknown.get(key, 0)
    more = result.approximate or (result.sources_left_out and query_policy.NO_LOWER_BOUND.isdisjoint(result.not_exact))
    return Holders(summary, complete=result.read_to_end, approximate=more, named=result.named.get(key, 0),
                   counted_apart=query_policy.PEOPLE_COUNTED_APART in result.not_exact)


async def probe(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, key: str, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None,
    narrowing: Sequence[Condition] = (),
) -> Holders:
    """Whether a record the asker can read holds ``key``, over their whole scope. No count of candidates stops it, so the
    answer never depends on how many records the asker cannot read hold the key: it ends at the first readable holder,
    when the candidates run out (``complete``), or at the deadline (not ``complete``).

    ``narrowing`` (the question's own conditions, ``narrowing_of``) is tried first: a readable holder under it is one in
    the asker's scope, and a narrow question finds it long before a whole-scope scan would. Only the whole scope decides
    that none holds the key."""
    deadline = question_deadline() if deadline is None else deadline

    async def first_holder(where: Sequence[Condition]) -> Holders:
        # Only records whose claim text names the key are read, whatever its coverage: a key still being read is
        # unknown on every record of its connector, and reading those would scan the asker's whole scope. The engine
        # stops at the scan cap's count of readable records, held or not: a readable record whose stored text names the
        # key with no value is admitted and holds nothing. So the cap grows until a holder is read, the candidates run
        # out, or the deadline.
        cap = 1
        while True:
            found = await holders(state, context, catalog, key, where=where, apps=apps, anchor=anchor, scan_cap=cap,
                                  correlation_id=correlation_id, deadline=deadline, until_deadline=True,
                                  holders_only=True)
            if found.held or found.complete or _left(deadline) <= 0:
                return found
            cap *= PROBE_SCAN_GROWTH

    if narrowing:
        near = await first_holder(narrowing)
        if near.held:
            log_event(logger, "catalog.visibility", level=logging.DEBUG, query_id=correlation_id, path="narrowed",
                      outcome="held")
            return near
    held = await first_holder(())
    outcome = "held" if held.held else "not_held" if held.complete else "deadline"
    log_event(logger, "catalog.visibility", level=logging.DEBUG, query_id=correlation_id, path="scan", outcome=outcome)
    return held


def narrowing_of(query: RecordQuery) -> list[Condition]:
    """The question's top-level conditions that read no attribute (a project, a person, a date range): every record
    they keep is in the asker's scope, so a readable holder among them proves a key visible."""
    return [c for c in query.where
            if isinstance(c, (EntityCondition, PersonCondition)) or (isinstance(c, FieldCondition) and not c.attribute)]


def _positive_top_level(query: RecordQuery) -> set[str]:
    return {c.field for c in query.where
            if isinstance(c, FieldCondition) and c.attribute and c.missing is not True}


async def check_visible(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, query: RecordQuery, total: int, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
) -> None:
    """The lazy check that every key the query reads is held by a record the asker can read, over their whole scope
    (never only inside the question's narrowing, so a field held elsewhere is not denied). A key a positive condition
    matched on is held by construction.

    Raises:
        UnknownAttribute: no record the asker can read holds the key.
        NotFoundInScope: the check stopped before it found one.
    """
    proven = _positive_top_level(query) if total > 0 else set()
    keys = [k for k in query.attribute_keys if k not in proven and k not in query.describe]
    await require_held(state, context, catalog, keys, apps=apps, anchor=anchor, correlation_id=correlation_id,
                       deadline=deadline, narrowing=narrowing_of(query))


async def require_held(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, keys: Sequence[str], *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
    narrowing: Sequence[Condition] = (),
) -> None:
    """Raise unless a record the asker can read holds each key, checked over their whole scope (``probe``).

    The error names the first key, in the order given, that no readable record holds. A key outside the asker's view
    is such a key without a probe, but every key before it is probed first: which key the error names never tells a key
    that exists apart from one that does not.

    Raises:
        UnknownAttribute: the first key no record the asker can read holds, by a check that decided every candidate.
        NotFoundInScope: the check of that key reached the deadline before it found one.
    """
    keys = list(dict.fromkeys(keys))
    outside = next((i for i, k in enumerate(keys) if k not in catalog.definitions), len(keys))
    probed = keys[:outside]
    found = await asyncio.gather(*(
        probe(state, context, catalog, k, apps=apps, anchor=anchor, correlation_id=correlation_id, deadline=deadline,
              narrowing=narrowing)
        for k in probed
    ))
    for key, held in zip(probed, found, strict=True):
        if held.held:
            continue
        # Only a check that decided every candidate says the key is held by none: a stopped one never does.
        raise attr.UnknownAttribute(key) if held.complete else NotFoundInScope(key)
    if outside < len(keys):
        raise attr.UnknownAttribute(keys[outside])


async def bind_held(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, query: RecordQuery, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
) -> attr.AttributeBinding:
    """The query's keys bound to their definitions. A misuse (a range on a keyword, a sum of a date, a group on a
    number) names the attribute's label and type, so it is answered only once a record the asker can read is shown to
    hold every key the query names: until then any key answers as one that does not exist.

    Raises:
        AttributeQueryError: as ``attributes.bind``, after the holder check when the query misuses a key.
        CoverageUnavailable: the coverage of a bound key's connector could not be read.
    """
    try:
        bound = attr.bind(query, catalog.definitions)
    except attr.AttributeQueryError:
        # Raises for the first key no readable record holds; a key outside the view only after the keys before it.
        await require_held(state, context, catalog, query.attribute_keys, apps=apps, anchor=anchor,
                           correlation_id=correlation_id, deadline=deadline, narrowing=narrowing_of(query))
        raise
    return await catalog.covered(bound, deadline=deadline)


def _day(epoch_ms: float) -> str:
    return dt.datetime.fromtimestamp(epoch_ms / 1000, tz=dt.UTC).date().isoformat()


def _number(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


#: What a condition on a PERSON or REFERENCE key takes, said where ``describe`` names the key: no key is listed
#: otherwise, so this is where the model learns it.
TAKES = {
    AttributeType.PERSON: '"in" takes me, an email, a full name or ids from search_entities; "missing" for none',
    AttributeType.REFERENCE: ('"in" takes record ids from an earlier result, of the same source; to find the records '
                              'that point at one record, filter this key by that record\'s id'),
}


def definition_line(d: AttributeDefinition, app_names: Mapping[str, str]) -> str:
    source = app_names.get(d.connector_id) or d.connector_name or "every source"
    takes = f"; {TAKES[d.type]}" if d.type in TAKES else ""
    return f"{d.label} ({d.type.value}, from {source}; key {d.key}{takes})"


def summary_text(d: AttributeDefinition, held: Holders, *, scope: str) -> str:
    s = held.summary
    least = "at least " if held.approximate else ""
    parts = [f"{least}{s.holders} {scope} hold a value"]
    if s.unknown:
        parts.append(f"{s.unknown} not known yet")
    if s.values:
        # An enum's values are labels already; a PERSON or REFERENCE value never shows in its stored form.
        show = (lambda v: attr.shown_value(d, v)) if d.type in TAKES else (lambda v: v)
        parts.append("values: " + ", ".join(f"{show(v)} ({n})" for v, n in s.values))
        if held.counted_apart:
            parts.append(query_policy.PEOPLE_COUNTED_APART)
    elif s.low is not None and s.high is not None:
        show = _day if d.type is AttributeType.DATE else _number
        parts.append(f"from {show(s.low)} to {show(s.high)}")
    return "; ".join(parts)


async def describe_lines(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, query: RecordQuery, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
) -> list[str]:
    """``describe``: each attribute key named, and each name looked up, with its values over the query's matches."""
    names = query.attribute_lookups
    keys = [n for n in query.describe if n in catalog.definitions]
    lines: list[str] = unread_lines(catalog.unread, context.app_names) if names else []
    where = "in the sources that could be read" if catalog.unread or context.leaves_out else "on records you can open"
    found = await _confirmed_by_name(state, context, catalog, names, apps=apps, anchor=anchor,
                                     correlation_id=correlation_id, deadline=deadline)
    wanted = list(dict.fromkeys([*keys, *(k for hits, _ in found.values() for k in hits)]))
    scope = "matches" if query.where else "records you can open"
    held = dict(zip(wanted, await asyncio.gather(*(
        holders(state, context, catalog, k, where=query.where, apps=apps, anchor=anchor, correlation_id=correlation_id,
                deadline=deadline, turn_window=query.turn_window)
        for k in wanted
    )), strict=True))
    # A key named outright answers as binding it does: one no readable record holds reads as one that does not exist.
    await require_held(state, context, catalog, [k for k in keys if not held[k].held],
                       apps=apps, anchor=anchor, correlation_id=correlation_id, deadline=deadline,
                       narrowing=narrowing_of(query))
    for key in keys:
        d = catalog.definitions[key]
        lines.append(f"{definition_line(d, context.app_names)}: {summary_text(d, held[key], scope=scope)}")
    for name, (hits, complete) in found.items():
        if not hits:
            lines.append(not_declared_line(name))
            # Only a check that read every candidate may say none is held.
            lines.append(f'No attribute named like "{name}" {where}.' if complete
                         else NAME_NOT_FOUND_IN_SCOPE_MSG.format(name=name))
            continue
        lines.append(f'Attributes named like "{name}" (filter, group or total on one by its key):')
        lines += [f"- {definition_line(catalog.definitions[k], context.app_names)}: "
                  f"{summary_text(catalog.definitions[k], held[k], scope=scope)}" for k in hits]
    log_event(logger, "record_query.attributes.describe", level=logging.DEBUG, query_id=correlation_id,
              names=len(names), keys=len(wanted))
    return lines


async def _confirmed_by_name(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, names: Sequence[str], *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None,
) -> dict[str, tuple[list[str], bool]]:
    """``held_by_name`` of each name, its hits confirmed against their scopes (``Catalog.confirm``). A name whose hit
    was closed since the catalog was cached is looked up once more without it, so it answers as the name would had
    that field never existed. Each step runs for every name before the next, so no lookup reads ``definitions`` while
    a confirm changes them."""

    async def lookup(todo: Sequence[str]) -> dict[str, tuple[list[str], bool]]:
        found = dict(zip(todo, await asyncio.gather(*(
            held_by_name(state, context, catalog, name, apps=apps, anchor=anchor, correlation_id=correlation_id,
                         deadline=deadline)
            for name in todo
        )), strict=True))
        await catalog.confirm([k for hits, _ in found.values() for k in hits], deadline=deadline)
        return found

    def gone(key: str) -> bool:
        # A key the stored catalog now types as people is one the cached copy offered wrongly where people are not.
        d = catalog.definitions.get(key)
        return d is None or not _offered(state, d)

    found = await lookup(names)
    closed = [name for name, (hits, _) in found.items() if any(gone(k) for k in hits)]
    if closed:
        found |= {name: (hits, complete and found[name][1]) for name, (hits, complete) in (await lookup(closed)).items()}
    return {name: ([k for k in hits if not gone(k)], complete) for name, (hits, complete) in found.items()}


def _offered(state: ChatState, d: AttributeDefinition) -> bool:
    """A mode that offers no people finds no PERSON attribute: its values would name people, and a condition on its
    key is refused in that mode."""
    return d.type is not AttributeType.PERSON or knowledge_graph_policy_in(state).people_and_companies


async def held_by_name(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, name: str, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
) -> tuple[list[str], bool]:
    """The keys of at most ``MAX_DESCRIBED_ATTRIBUTES`` attributes named like ``name`` that a record the asker can read
    holds, best match first, and whether every check finished. Only held keys are ranked and cut, and the spelling
    fallback runs when no held attribute matches the name, so a definition only hidden records hold never pushes one
    out or stands in for one. Only attributes the mode offers are found (``_offered``)."""
    offered = {k: d for k, d in catalog.definitions.items() if _offered(state, d)}
    view = AttributeCatalog("", offered)
    readable = {d.connector_id for d in offered.values()}
    every = len(offered)
    complete = True
    for ranked in (lambda: view.search(name, readable, limit=every),
                   lambda: closest_by_spelling(name, offered.values(), limit=every)):
        held, finished = await _first_held(state, context, catalog, [m.definition.key for m in ranked()], apps=apps,
                                           anchor=anchor, correlation_id=correlation_id, deadline=deadline)
        complete = complete and finished
        if held:
            return held, complete
    return [], complete


async def _first_held(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, ranked: Sequence[str], *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None,
) -> tuple[list[str], bool]:
    """The first ``MAX_DESCRIBED_ATTRIBUTES`` of ``ranked`` a readable record holds, a batch of keys per scan, and
    whether every batch checked was finished."""
    out: list[str] = []
    complete = True
    for start in range(0, len(ranked), HELD_PROBE_BATCH):
        batch = ranked[start:start + HELD_PROBE_BATCH]
        found, finished = await held_keys(state, context, catalog, batch, apps=apps, anchor=anchor,
                                          correlation_id=correlation_id, deadline=deadline)
        complete = complete and finished
        out += [k for k in batch if k in found]
        if len(out) >= MAX_DESCRIBED_ATTRIBUTES or not finished:
            break
    return out[:MAX_DESCRIBED_ATTRIBUTES], complete


async def held_keys(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, keys: Sequence[str], *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None,
) -> tuple[set[str], bool]:
    """Which of ``keys`` a record the asker can read holds, by scans of the records holding any of them, and whether the
    check finished: every key found held, or a scan decided every candidate. Each scan admits up to ``HELD_SCAN_CAP``
    readable records with no count of candidates stopping it, and the next asks only for the keys not seen held yet, so
    the answer depends on readable records alone. A key left when the deadline stops the scans is not counted held, and
    the check is then unfinished: no key may be called absent from it."""
    deadline = question_deadline() if deadline is None else deadline
    left, held = list(dict.fromkeys(keys)), set()
    scans, cap, finished = 0, HELD_SCAN_CAP, False
    while left and _left(deadline) > 0:
        query = RecordQuery.model_validate({
            "where": [{"any_of": [{"field": k, "missing": False} for k in left]}], "describe": left, "limit": 0,
        })
        result = await run_record_query(
            state["graph_provider"], context, query, apps=apps, correlation_id=correlation_id,
            user_id=knowledge_user_id_of(state), attributes=catalog.holder_binding(left), anchor=anchor,
            scan_cap=cap, deadline_seconds=_left(deadline), until_deadline=True, holders_only=True, pointers=False,
        )
        scans += 1
        # Only a readable record whose claims name the key: an unknown one may never have held it (``Holders.held``).
        found = {k for k in left if (s := result.attribute_summaries.get(k)) is not None and s.holders}
        found |= {k for k in left if result.named.get(k, 0)}
        held |= found
        left = [k for k in left if k not in found]
        if result.read_to_end:
            finished = True
            break
        # Every record admitted held none of the keys left (a needle in text the values do not bear out): read further.
        cap = cap if found else cap * 4
    finished = finished or not left
    log_event(logger, "catalog.visibility", level=logging.DEBUG, query_id=correlation_id, path="batch",
              keys=len(keys), held=len(held), scans=scans, outcome="complete" if finished else "deadline")
    return held, finished


#: How a condition value matches, as the values a condition that matched nothing could have matched say.
VALUES_MATCH = "matched exactly, case included"
#: An option is matched by its name in any case; an unknown option cannot be asked for by name, so the line says so.
OPTIONS_MATCH = "options, matched by name in any case; an unknown or removed option cannot be asked for"


async def unmatched_value_lines(
    state: ChatState, context: EntityAccessContext, catalog: Catalog, query: RecordQuery, *,
    apps: Sequence[str] | None, anchor: TimeAnchor | None, correlation_id: str, deadline: float | None = None,
) -> list[str]:
    """For a query that matched nothing, each top-level attribute value condition's values in the asker's scope: a value
    is compared exactly (case included), so the model can retry with one that exists."""
    # Named values are no words "in" takes back (what it takes is said by describe), so theirs are never read.
    conds = [c for c in query.where if isinstance(c, FieldCondition) and c.attribute and c.in_
             and c.field in catalog.definitions and catalog.definitions[c.field].type not in TAKES]
    found = await asyncio.gather(*(
        holders(state, context, catalog, c.field, apps=apps, anchor=anchor, correlation_id=correlation_id,
                deadline=deadline, turn_window=query.turn_window)
        for c in conds
    ))
    lines = []
    for cond, held in zip(conds, found, strict=True):
        if not held.summary.values:
            continue
        d = catalog.definitions[cond.field]
        how = OPTIONS_MATCH if d.type is AttributeType.ENUM else VALUES_MATCH
        lines.append(f"Values of {d.label} on records you can open ({how}): "
                     + ", ".join(f"{v} ({n})" for v, n in held.summary.values))
    return lines


__all__ = [
    "COVERAGE_UNREADABLE_MSG", "CoverageUnavailable",
    "CATALOG_UNREADABLE_MSG", "LOOKUP_UNAVAILABLE", "MAX_DESCRIBED_ATTRIBUTES", "Catalog", "CatalogUnreadable",
    "Holders", "NotFoundInScope", "held_keys", "narrowing_of", "probe", "question_deadline", "bind_held", "held_by_name", "check_visible", "require_held", "definition_line", "describe_lines", "holders", "load_catalog",
    "summary_text", "unmatched_value_lines",
]
