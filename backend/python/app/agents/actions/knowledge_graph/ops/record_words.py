"""What the words of a record query name among the records the asker can open: a container, a person, a field's value.

One rule: a word no record they can open holds is said ("I do not know ...; known are ..."), never counted as 0. A count
over a word nobody uses is no fact about the records, and an answer repeats it as one. What is listed as known comes from
the containers the asker reaches and from admitted records alone, so a word that only records they cannot open hold reads
exactly as one found nowhere.
"""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

from app.agents.actions.knowledge_graph.ops import people as people_op
from app.agents.actions.knowledge_graph.ops import people_named as named_op
from app.agents.actions.knowledge_graph.views import _trunc
from app.config.constants.arangodb import CollectionNames, RecordTypes
from app.models.entities import RecordType
from app.modules.agents.context.named_sources import nameable_source_ids
from app.modules.agents.privacy.ledger import note_named
from app.modules.attributes.canonical import Case, canonical_keyword
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.modules.retrieval.person_identity import Viewer, labels_for
from app.modules.retrieval.record_fields import (
    PERSON_EDGES,
    ROLE_EDGES,
    FieldKind,
)
from app.modules.retrieval.record_fields import field as field_spec
from app.modules.retrieval.record_query import policy
from app.modules.retrieval.record_query.engine import SELF_ID, readable_records
from app.modules.retrieval.record_query.extensions import registry
from app.modules.retrieval.record_query.model import (
    AllOf,
    AnyOf,
    EntityCondition,
    ExtensionCondition,
    FieldCondition,
    LinkCondition,
    Not,
    OrganizationCondition,
    PersonCondition,
    RecordQuery,
    walk_conditions,
    walks_to_parent,
)
from app.utils import clock
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.record_query.attributes import AttributeBinding
    from app.modules.retrieval.record_query.model import (
        Condition,
        Group,
        RecordQueryResult,
    )
    from app.modules.retrieval.record_query.relative_time import TimeAnchor

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# Known words one reply lists, the most used first.
MAX_KNOWN = 20
# What the list of known words, or a line beside a count, may take of the question's time: it is advice.
ADVICE_SECONDS = 5.0
# A name that fits more people than this is asked about; up to it every one is counted, and each is told apart.
MAX_COUNTED_PEOPLE = 5
_CONTAINER_FIELDS = ["id", "groupName", "shortName", "connectorId", "connectorName", "isDeleted", "isDeletedAtSource"]
_CONTAINERS_PER_READ = 1000
# Fields whose values are words of the source, so any word can be asked: which ones exist only the records say.
_WORD_FIELDS = ("item_type", "labels", "component", "release", "iteration", "milestone", "source_status", "project_status", "health")
_SELF_LABEL = "you"


# ---- sources --------------------------------------------------------------------------------------------------------------


def _source_key(name: str | None) -> str:
    return canonical_keyword((name or "").replace(" ", "_"), Case.UPPER) or ""


def _kind(context: EntityAccessContext, app: str) -> str:
    """What a record of the connector carries as its source; the name where the kind is not known."""
    return context.app_types.get(app) or context.app_names.get(app) or ""


def resolve_sources(context: EntityAccessContext, query: RecordQuery) -> list[str]:
    """Each top-level source condition that names a connector as the asker's list of sources does ("Jira EU") is held to the
    connectors it means; returns the lines that say so. A record carries only the kind of its connector (JIRA), so asked by
    its own name a connector would hold nothing. A word that is a kind keeps meaning every connector of it."""
    lines = []
    for cond in _scope_conditions(query):
        kinds = {_source_key(_kind(context, a)) for a in context.app_ids}
        named = {v: [a for a in context.app_ids if _source_key(context.app_names.get(a)) == _source_key(v)]
                 for v in cond.in_ or () if cond.field == "source" and _source_key(v) not in kinds}
        if not any(named.values()):
            continue
        by_kind = {_source_key(v) for v in cond.in_ or ()}
        wanted = {a for found in named.values() for a in found}
        wanted |= {a for a in context.app_ids if _source_key(_kind(context, a)) in by_kind}
        cond.mean_connectors(wanted)
        cond.in_ = list(dict.fromkeys([*(v for v in cond.in_ or () if not named.get(v)),
                                       *(_kind(context, a) for v in named for a in named[v])]))
        lines += [policy.SOURCE_NAMED.format(name=_trunc(v)) for v, found in named.items() if found]
    return lines


# ---- containers -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Container:
    id: str
    name: str
    key: str
    app_id: str
    source: str

    def label(self, app_names: Mapping[str, str]) -> str:
        app = app_names.get(self.app_id) or self.source
        return f"{_trunc(self.name)} ({app})" if app else _trunc(self.name)


async def _in_time(read: Awaitable[_T], deadline: float) -> _T:
    """``read`` within the time of the question (``clock.monotonic``). Once that is over it is not even started, as it would be
    under ``asyncio.timeout``, which ends it at its first wait. Raises ``TimeoutError``."""
    return await asyncio.wait_for(read, deadline - clock.monotonic())


async def readable_containers(
    state: ChatState, context: EntityAccessContext, *, deadline: float, among: Iterable[str] | None = None,
) -> dict[str, Container]:
    """The containers the asker reaches by themselves, not only through a record in them, and that this run may name; under a
    selection below app level, those it covers. ``among``: only those of these ids. Raises ``EntityAccessError`` when they
    could not all be read by ``deadline`` (``clock.monotonic``)."""
    graph, group = state["graph_provider"], CollectionNames.RECORD_GROUPS.value
    ids, rows = sorted(context.record_group_ids if among is None else set(among)), []
    # Reaching such an app opens everything it holds; its containers are not among the ids of the grants.
    apps = sorted(context.app_level_app_ids) if among is None else []
    try:
        for name, values in (*(("id", ids[start:start + _CONTAINERS_PER_READ]) for start in range(0, len(ids), _CONTAINERS_PER_READ)),
                             *([("connectorId", apps)] if apps else [])):
            rows += await _in_time(graph.get_nodes_by_field_in(
                group, name, values, return_fields=_CONTAINER_FIELDS, raise_on_error=True), deadline)
    except Exception as exc:
        raise EntityAccessError("container lookup failed") from exc
    nameable, limited = nameable_source_ids(state), context.limited_group_ids
    out: dict[str, Container] = {}
    for row in rows:
        node, app = str(row.get("id") or ""), str(row.get("connectorId") or "")
        if not node or not row.get("groupName") or row.get("isDeleted") or row.get("isDeletedAtSource"):
            continue
        if app not in context.app_ids or (node not in context.record_group_ids and app not in context.app_level_app_ids):
            continue
        if limited and node not in limited:
            continue
        if nameable is not None and node not in nameable and app not in nameable:
            continue
        out[node] = Container(node, str(row["groupName"]), str(row.get("shortName") or ""), app, str(row.get("connectorName") or ""))
    return out


def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFC", text).casefold()
    return " ".join("".join(c if c.isalnum() else " " for c in folded).split())


def _containers_named(asked: str, containers: Iterable[Container]) -> tuple[list[Container], bool]:
    """The containers ``asked`` names, by name or by the source's own key, and whether by the whole of it: else those whose
    name holds every word asked, or a word that starts with it."""
    wanted = _plain(asked)
    known = sorted(containers, key=lambda c: (c.name.casefold(), c.id))
    same = [c for c in known if wanted and wanted in (_plain(c.name), _plain(c.key))]
    if same:
        return same, True
    words = wanted.split()
    return [c for c in known if words and all(any(n.startswith(w) for n in _plain(c.name).split()) for w in words)], False


async def resolve_containers(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, *, deadline: float,
) -> tuple[str | None, dict[str, Container]]:
    """Each container named in ``query`` by its name or key is asked by its id, as an id is. Returns the reply to give instead
    of running when a name is no container the asker can open, or fits several of different names, and the containers known
    (read only when a name was asked)."""
    conditions = [c for c in query.where if isinstance(c, FieldCondition) and c.field == "container" and c.in_]
    reached = context.record_group_ids | context.limited_group_ids
    if all(v in reached for c in conditions for v in c.in_ or ()):
        return None, {}
    known = await readable_containers(state, context, deadline=deadline)
    sources = {canonical_keyword(v, Case.UPPER) for c in query.where
               if isinstance(c, FieldCondition) and c.field == "source" for v in c.in_ or ()}
    named = [c.connectors for c in _scope_conditions(query) if c.connectors is not None]
    of_source = [c for c in known.values() if (not sources or canonical_keyword(c.source, Case.UPPER) in sources)
                 and all(c.app_id in connectors for connectors in named)]
    for cond in conditions:
        ids: list[str] = []
        for asked in cond.in_ or ():
            if asked in known or asked in reached:
                ids.append(asked)
                continue
            found, whole = _containers_named(asked, of_source)
            if not found:
                return _unknown_container(state, context, asked, of_source), known
            if not whole and len(found) > 1:
                note_named(state, nodes=[c.id for c in found[:MAX_KNOWN]])
                return policy.SEVERAL_CONTAINERS.format(
                    asked=_trunc(asked), names=_listed([c.label(context.app_names) for c in found])), known
            ids += [c.id for c in found]
        cond.in_ = list(dict.fromkeys(ids))
    return None, known


def _unknown_container(state: ChatState, context: EntityAccessContext, asked: str, known: list[Container]) -> str:
    # Those that share a word with the asked name first: the likeliest slip is one word of several.
    words = set(_plain(asked).split())
    known = sorted(known, key=lambda c: (-len(words & set(_plain(c.name).split())), c.name.casefold(), c.id))
    note_named(state, nodes=[c.id for c in known[:MAX_KNOWN]])
    return policy.UNKNOWN_CONTAINER.format(
        asked=_trunc(asked), names=_listed([c.label(context.app_names) for c in known]) or "none")


def _listed(names: list[str], *, of: int | None = None) -> str:
    more = (len(names) if of is None else of) - MAX_KNOWN
    return ", ".join(names[:MAX_KNOWN]) + (f", and {more} more" if more > 0 else "")


async def container_lines(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, known: Mapping[str, Container], *,
    deadline: float,
) -> list[str]:
    """How many matches lie in each container, for a question that names some (the asked ones and, apart, each one inside them
    that holds a match) or asks for a number per container."""
    if result.stopped_before_any:
        return []
    asked = [c for c in query.where if isinstance(c, FieldCondition) and c.field == "container" and c.in_]
    ids = list(dict.fromkeys(i for c in asked for i in c.in_ or ()))
    counts, at_least = result.by_container, "at least " if result.approximate else ""
    named = dict(known) if known else await readable_containers(state, context, deadline=deadline, among={*ids, *counts})
    if asked and not any(i in named for i in ids):
        return []
    others = sorted((i for i in counts if i not in ids and i in named), key=lambda i: (-counts[i], named[i].name.casefold(), i))
    shown = [*(i for i in ids if i in named), *others][:MAX_KNOWN]
    parts = [f"{named[i].label(context.app_names)} {at_least}{counts.get(i, 0)}" for i in shown]
    # A record can be open to someone its container is not: counted, and its container left unnamed.
    if apart := sum(n for i, n in counts.items() if i not in shown):
        parts.append(f"others {at_least}{apart}")
    if outside := result.total - sum(counts.values()):
        parts.append(f"in no container {at_least}{outside}")
    if not parts:
        return []
    note_named(state, nodes=shown)
    inside = asked and any(i not in ids for i in counts) and all(c.nested is not False for c in asked)
    return [policy.CONTAINERS_COUNTED.format(parts="; ".join(parts)) + (policy.CONTAINERS_INSIDE if inside else "")]


# ---- people ---------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    label: str
    ids: tuple[str, ...]


@dataclass
class People:
    """The people the names of a query are: ``labels`` by the name asked, ``counted`` for a name that fits several and counts
    them all, ``near`` for others the name comes close to and does not count."""

    labels: dict[str, str] = field(default_factory=dict)
    counted: dict[str, list[Account]] = field(default_factory=dict)
    near: dict[str, list[Account]] = field(default_factory=dict)


async def resolve_people(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, *, known: Callable[[RecordQuery], Any], deadline: float,
) -> tuple[str | None, People]:
    """Each person condition given by name gets the ids of the person it names, as ``people_named`` finds them. A name that
    fits several takes them all, up to ``MAX_COUNTED_PEOPLE``: the answer then counts each apart (``person_lines``). Returns a
    reply instead of running for more than those, to choose from, and for a name no one has: also inside any_of or not, where
    running it would count the records of the very person who was meant. ``known`` runs the query that lists who holds a
    role, for that reply. A name whose people share no readable record with the asker reads as one no one has."""
    graph, people, until = state["graph_provider"], People(), min(deadline, clock.monotonic() + named_op.NAMES_SECONDS)
    email = (state.get("user_email") or "").strip()
    # One name in several conditions is one person: resolved once over the edges of every role asked for it.
    by_name: dict[str, list[PersonCondition]] = {}
    for cond in walk_conditions(query.where):
        if isinstance(cond, PersonCondition) and not cond.person.ids and cond.person.name is not None:
            by_name.setdefault(cond.person.name.casefold(), []).append(cond)
    for conds in by_name.values():
        asked = conds[0].person.name or ""
        if asked.casefold() in people_op.SELF_NAMES or (email and asked.strip().casefold() == email.casefold()):
            for cond in conds:
                cond.person.ids = [SELF_ID]
            try:
                label = people_op._label(await _in_time(people_op._caller(state, graph, context), until))
            except Exception as exc:  # the name is only said beside the count: whom "me" means is known without it
                log_failure(logger, "record_query.caller_not_named", exc, level=logging.WARNING, include_error_text=False)
                label = _SELF_LABEL
            people.labels[asked] = label if label.startswith(_SELF_LABEL) else f"{_SELF_LABEL}: {label}"
            continue
        roles = [c.person.role for c in conds]
        edges = list(PERSON_EDGES) if None in roles else list(dict.fromkeys(e for r in roles for e in ROLE_EDGES[r]))
        try:
            found = await named_op.people_named(state, graph, context, asked, edge_types=edges, until=until)
        except named_op.PeopleUndecided:
            return policy.PERSON_UNDECIDED.format(asked=_trunc(asked)), People()
        except ValueError as exc:
            return str(exc), People()
        except EntityAccessError:
            raise
        except Exception as exc:
            raise EntityAccessError("person lookup failed") from exc
        accounts = _accounts([m.group for m in found if not m.near])
        near = _accounts([m.group for m in found if m.near])
        if len(accounts) > MAX_COUNTED_PEOPLE:
            groups = [m.group for m in found if not m.near]
            listed = people_op._ambiguous(asked, groups[:named_op.ENOUGH], again=_AGAIN, ids_hint=_IDS_HINT)
            return "\n".join([listed, *([policy.MORE_PEOPLE] if len(groups) > named_op.ENOUGH else [])]), People()
        if not accounts:
            return await _unknown_person(state, context, query, asked, roles, near, known), People()
        for cond in conds:
            cond.person.ids = [i for account in accounts for i in account.ids]
        people.labels[asked] = accounts[0].label if len(accounts) == 1 else policy.SEVERAL_PEOPLE.format(n=len(accounts))
        if len(accounts) > 1:
            people.counted[asked] = accounts
        if near:
            people.near[asked] = near
    return None, people


# What the people in a role are called where that is not the role in the plural.
_HOLDERS = {"shared_with": "people shared with", "mentioned": "people mentioned", "involved": "people involved"}
_AGAIN = 'Call knowledgegraph__find_records again with that person\'s email as person.name.'
_IDS_HINT = "To pick a person shown with an id, call knowledgegraph__find_records again with that id in person.ids."


def _accounts(groups: list[list[dict[str, Any]]]) -> list[Account]:
    people = [people_op._person(g) for g in groups]
    return [Account(label, tuple(u["id"] for u in g))
            for label, g in zip(labels_for(people, Viewer.of_install()), groups, strict=True)]


async def _unknown_person(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, asked: str, roles: list[str | None], near: list[Account],
    known: Callable[[RecordQuery], Any],
) -> str:
    role = roles[0] if len(set(roles)) == 1 else None
    holders = RecordQuery.model_validate({
        "where": _same_scope(query),
        "group_by": {"person_role": role} if role else {"by_person": True}, "top": MAX_KNOWN, "limit": 0,
    })
    try:
        found = await known(holders, all_dates=True, seconds=ADVICE_SECONDS)
        if not found.groups and role and (reply := (await _nobody_in_role(query, known))[0]):
            return reply
        listed = _known(found, found.groups, query, "{} {}", more=found.other_groups)
    except EntityAccessError as exc:  # the list is advice: the reply stands without it
        log_failure(logger, "record_query.known_people_not_read", exc, level=logging.WARNING, include_error_text=False)
        listed = ""
    lines = [policy.UNKNOWN_PERSON.format(asked=_trunc(asked), role=f" as {role}" if role else "")]
    if near:
        lines.append(policy.NEAR_NAMES.format(names=_listed([a.label for a in near])))
    if listed:
        lines.append(policy.KNOWN_PEOPLE.format(role=_HOLDERS.get(role, f"{role}s") if role else "people", names=listed))
    lines.append(people_op.search_instead(state, context))
    return "\n".join(lines)


def _scope_conditions(query: RecordQuery) -> list[FieldCondition]:
    """The top-level conditions that say where to look, not what for."""
    return [c for c in query.where if isinstance(c, FieldCondition) and c.field in ("source", "record_type") and c.in_]


def _same_scope(query: RecordQuery) -> list[Condition]:
    """The scope conditions for another query: copies, which keep the connectors they mean."""
    return [c.model_copy(deep=True) for c in _scope_conditions(query)]


def _known(found: RecordQueryResult, groups: Iterable[Group], query: RecordQuery, form: str, *, more: int = 0) -> str:
    """The list of what is known, "" when nothing is. It is looked up whatever the dates of the turn, and for a short time: a
    number from outside those dates, or from a part of the records, would be told on as one, so there it has none."""
    told = not query.turn_window and not found.approximate
    names = [form.format(g.label, g.count) if told else g.label for g in groups]
    return _listed(names, of=len(names) + more) + (policy.NOT_ALL_READ if names and found.approximate else "")


async def person_lines(query: RecordQuery, people: People, count: Callable[[RecordQuery], Any]) -> list[str]:
    """For a name that fits several people: the matches of each, and the matches of those it only comes close to. ``count``
    runs a query for its total. A name asked under any_of or not decides no match alone, so nothing is counted apart."""
    lines = []
    for asked in dict.fromkeys([*people.counted, *people.near]):
        counted = people.counted.get(asked, [])
        apart = [(a, True) for a in counted] + [(a, False) for a in people.near.get(asked, ())]
        if not any(c.person.name == asked for c in query.where if isinstance(c, PersonCondition)):
            if counted:
                lines.append(policy.PEOPLE_TAKEN.format(asked=_trunc(asked), names=_listed([a.label for a in counted])))
            if beside := people.near.get(asked):
                lines.append(policy.PEOPLE_BESIDE.format(asked=_trunc(asked), names=_listed([a.label for a in beside])))
            continue
        counts: list[tuple[bool, str]] = []      # whether there may be a match, and how many there are
        for account, _ in apart:
            one = query.model_copy(deep=True)
            for cond in one.where:
                if isinstance(cond, PersonCondition) and cond.person.name == asked:
                    cond.person.ids = list(account.ids)
            one.group_by, one.describe, one.text, one.cursor, one.limit, one.aggregate = None, [], None, None, 0, type(one.aggregate)()
            try:
                result = await count(one)
            except EntityAccessError as exc:  # whom the total counts is said all the same, without their numbers
                log_failure(logger, "record_query.person_not_counted", exc, level=logging.WARNING, include_error_text=False)
                counts = [(True, "")] * len(apart)
                break
            counts.append((bool(result.total) or not result.complete, f" {policy.count_text(result.total, complete=result.complete)}"))
        taken = [f"{a.label}{n}" for (a, is_taken), (_, n) in zip(apart, counts, strict=True) if is_taken]
        others = [f"{a.label}{n}" for (a, is_taken), (any_, n) in zip(apart, counts, strict=True) if not is_taken and any_]
        if len(taken) > 1:
            lines.append(policy.PEOPLE_COUNTED.format(asked=_trunc(asked), names="; ".join(taken)))
        if others:
            lines.append(policy.PEOPLE_NEAR.format(asked=_trunc(asked), names="; ".join(others)))
    return lines


# ---- words of a field ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Word:
    field: str
    word: str
    negated: bool
    stored: str | None = None  # what the word is also read as


def _leaves(conditions: Iterable[Condition], *, negated: bool = False) -> Iterator[tuple[Condition, bool]]:
    """Every single condition, with whether it stands under a not."""
    for cond in conditions:
        if isinstance(cond, AllOf | AnyOf):
            yield from _leaves(cond.all_of if isinstance(cond, AllOf) else cond.any_of, negated=negated)
        elif isinstance(cond, Not):
            yield from _leaves([cond.not_], negated=not negated)
        else:
            yield cond, negated


def _asked_words(query: RecordQuery) -> list[_Word]:
    """Every word a condition compares with what a source wrote. Every status is one, a declared value too: "OPEN" is what
    people call all unfinished work, and most sources have no status of that name."""
    out: list[_Word] = []
    for cond, negated in _leaves(query.where):
        if not isinstance(cond, FieldCondition) or cond.attribute or not cond.in_:
            continue
        words = cond.in_ if cond.field in (*_WORD_FIELDS, "status") else cond.own_words
        out += [_Word(cond.field, w, negated, cond.read_as.get(w)) for w in words if w not in cond.read_as.values()]
    return list(dict.fromkeys(out))


# The fields whose values say whether a word is known: a status is asked by the source's own name for it, and a source that
# names none stores its word as the status.
_HELD_IN = {"status": ("source_status", "status")}


def _key(name: str, word: str) -> str:
    return canonical_keyword(word, Case.LOWER if field_spec(name).kind is FieldKind.TEXT else Case.UPPER) or ""


async def unknown_words(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult, *,
    ask: Callable[..., Any],
) -> str | None:
    """The reply for a question that names a source, a type, a role, a value, or the id of a person, an organisation or an
    entity that no record the asker can open has; None when each is known, and then a 0 is one. Looked at when nothing
    matched, and for what stands under a not, which would otherwise leave records in without a word. ``ask`` runs a query;
    here it is asked whatever the dates of the turn, since a word is known whatever the dates. After a count that stopped only
    the ids are looked at: that it stopped may be told of one the asker knows, and would tell that there is such an id of another."""
    if reply := _unknown_scope(state, context, query, result):
        return reply
    if ids := await _unknown_ids(query, result, ask):
        return unknown_ids(ids)
    if not result.complete:
        return None
    asked: dict[str, list[_Word]] = {}
    for word in _asked_words(query):
        if word.negated or not result.total:
            asked.setdefault(word.field, []).append(word)
    unknown: dict[str, list[str]] = {}
    for name, words in asked.items():
        missing, checked = await _without_record(query, name, words, ask)
        if missing and checked:
            unknown[name] = missing
        elif missing:
            # Not every record was read, or one could not be judged, so the word may be on one of those.
            said = policy.EXCLUDED_WORD_NOT_CHECKED if result.total else policy.WORD_NOT_CHECKED
            result.not_exact.append(said.format(field=name, words=_quoted(missing)))
    if unknown and (reply := await _unknown_values(query, unknown, ask)):
        return reply
    if result.total:
        return None
    reply, doubt = await _nobody_in_role(query, ask)
    result.not_exact += [doubt] if doubt else []
    return reply


async def _without_record(query: RecordQuery, name: str, words: list[_Word], ask: Callable[..., Any]) -> tuple[list[str], bool]:
    """Those of ``words`` that no record the asker can open has in the field ``name``, and whether every record was looked at
    and holds the field: one whose value is not known yet may hold the word. The stores narrow the read to the words where
    they can, so this holds for more records than the list of all values."""
    held = await ask(_scope_query(query, [name], where=[{"field": name, "in": [w.word for w in words]}]),
                     every_value=True, all_dates=True)
    known = {_key(name, g.key) for h in _HELD_IN.get(name, (name,)) for g in held.described.get(h) or ()}
    missing = [w.word for w in words if not known & {_key(name, v) for v in (w.word, w.stored) if v is not None}]
    return missing, held.complete and not held.unjudged


async def _unknown_values(query: RecordQuery, unknown: Mapping[str, list[str]], ask: Callable[..., Any]) -> str | None:
    """The reply for ``unknown`` words of fields, with the values there are, the most used first. None where the sources and
    types asked hold no record at all: that tells nothing of the words, and the 0 is one."""
    try:
        held = await ask(_scope_query(query, unknown), every_value=True, all_dates=True, seconds=ADVICE_SECONDS)
    except EntityAccessError as exc:  # the list is advice: the reply stands without it
        log_failure(logger, "record_query.known_values_not_read", exc, level=logging.WARNING, include_error_text=False)
        held = None
    if held is not None and not held.total and held.complete:
        return None
    among = policy.OF_THE_ASKED if _scope_conditions(query) else ""
    lines = []
    for name, words in unknown.items():
        values = next((groups for h in _HELD_IN.get(name, (name,)) if held and (groups := held.described.get(h))), [])
        read = held is not None and (values or held.complete)
        listed = policy.KNOWN_VALUES.format(field=name, values=_known(held, values, query, "{} ({})") or "none") if read else policy.VALUES_NOT_READ.format(field=name)
        lines.append(policy.UNKNOWN_WORD.format(field=name, words=_quoted(words), among=among) + listed)
        if name == "status":
            lines.append(policy.STATUS_BY_CATEGORY)
    return "\n".join([*lines, policy.NOTHING_COUNTED])


def _scope_query(query: RecordQuery, fields: Iterable[str], *, where: Iterable[dict[str, Any]] = ()) -> RecordQuery:
    """The values of ``fields`` on the records of the sources and types a question looks at."""
    return RecordQuery.model_validate({
        "where": [*_same_scope(query), *where],
        "describe": [h for name in fields for h in _HELD_IN.get(name, (name,))], "limit": 0,
    })


def ids_by_themselves(query: RecordQuery, *, negated_only: bool = False) -> dict[str, dict[str, Any]]:
    """Each id ``query`` gives for a person, an organisation or an entity, with the condition that asks for it alone, a person
    in any role. The asker ("me") is none of them, and neither is who was asked for by name: they were found on a record."""
    out: dict[str, dict[str, Any]] = {}
    for cond, negated in _leaves(query.where):
        if negated_only and not negated:
            continue
        if isinstance(cond, PersonCondition) and cond.person.name is None:
            out |= {i: {"person": {"ids": [i]}} for i in cond.person.ids or () if i != SELF_ID}
        elif isinstance(cond, OrganizationCondition):
            out |= {i: {"organization": {"ids": [i]}} for i in cond.organization.ids}
        elif isinstance(cond, EntityCondition):
            out[cond.entity.id] = cond.model_dump(exclude_none=True)
    return out


def unknown_ids(ids: Iterable[str]) -> str:
    """The reply for ids no record the asker can open was found for, whatever kept one from being found."""
    return "\n".join([policy.UNKNOWN_IDS.format(words=_quoted(ids)), policy.NOTHING_COUNTED])


async def _unknown_ids(query: RecordQuery, result: RecordQueryResult, ask: Callable[..., Any]) -> list[str]:
    """The ids for which no record the asker can open was found, each asked alone. A look-up that stopped, or could not be
    made, found none either: to say why would tell that there is such an id, on records they cannot open."""
    asked, out = ids_by_themselves(query, negated_only=bool(result.total)), []
    for n, (i, alone) in enumerate(asked.items()):
        try:
            found = await ask(RecordQuery.model_validate({"where": [alone], "limit": 0}), all_dates=True, share=len(asked) - n)
        except EntityAccessError as exc:
            log_failure(logger, "record_query.id_not_looked_up", exc, level=logging.WARNING, include_error_text=False)
            out.append(i)
            continue
        if not found.total and not found.unjudged:
            out.append(i)
    return out


async def unknown_records(
    state: ChatState, context: EntityAccessContext, query: RecordQuery, *, apps: Iterable[str] | None, deadline: float,
) -> str | None:
    """The reply for a condition that names a record by an id no record the asker can open has (a ticket key passed as an
    id, for example); None when every one is known."""
    asked: list[str] = []
    for cond, _ in _leaves(query.where):
        if isinstance(cond, LinkCondition):
            asked += cond.linked_to.ids
        elif isinstance(cond, ExtensionCondition):
            asked += registry().conditions[cond.name].record_ids(cond.value)
        elif walks_to_parent(cond):
            asked += cond.in_ or ()
    if not asked:
        return None
    try:
        known = await _in_time(readable_records(
            state["graph_provider"], context, asked, apps=apps, timeout_seconds=max(0.0, deadline - clock.monotonic())), deadline)
    except TimeoutError as exc:
        raise EntityAccessError("the asked records were not looked up in time") from exc
    unknown = [i for i in dict.fromkeys(asked) if i not in known]
    return "\n".join([policy.UNKNOWN_RECORDS.format(words=_quoted(unknown)), policy.NOTHING_COUNTED]) if unknown else None


async def unheld_values(query: RecordQuery, binding: AttributeBinding, ask: Callable[..., Any]) -> list[str]:
    """For a query that matched nothing: what keeps its 0 from being one, for each custom field asked for a value that no
    record the asker can open holds. The values they hold are listed beside it."""
    out = []
    for cond in query.where:
        if isinstance(cond, FieldCondition) and cond.attribute and cond.in_:
            alone = query.model_copy(update={"where": [cond], "group_by": None, "describe": [], "text": None, "cursor": None,
                                             "limit": 0, "aggregate": type(query.aggregate)()})
            try:
                found = await ask(alone, all_dates=True, attributes=binding)
            except EntityAccessError as exc:  # the count is finished: it stands, and is not called exact
                log_failure(logger, "record_query.values_not_checked", exc, level=logging.WARNING, include_error_text=False)
                return [*out, policy.WORDS_NOT_CHECKED]
            if not found.total and not found.complete:
                return [*out, policy.WORDS_NOT_CHECKED]
            if not found.total and not found.unjudged:
                out.append(policy.UNHELD_VALUE.format(label=binding.label(cond.field)))
    return out


def _quoted(words: Iterable[str]) -> str:
    return ", ".join(f'"{_trunc(w)}"' for w in words)


def _source_label(context: EntityAccessContext, app: str) -> str:
    """A connector by its name, with its kind where the name does not tell it: under a not only the kind can be asked."""
    kind = _kind(context, app)
    name = context.app_names.get(app) or kind
    return name if _source_key(name) == _source_key(kind) else f"{name} ({kind})"


def _unknown_scope(state: ChatState, context: EntityAccessContext, query: RecordQuery, result: RecordQueryResult) -> str | None:
    """A source the asker has none of, or a record type there is none of."""
    for cond, negated in _leaves(query.where):
        if not isinstance(cond, FieldCondition) or cond.field not in ("source", "record_type") or (result.total and not negated):
            continue
        if cond.field == "record_type":
            if unknown := [v for v in cond.in_ or () if v not in _RECORD_TYPES]:
                return "\n".join([policy.UNKNOWN_RECORD_TYPE.format(words=_quoted(unknown)), policy.NOTHING_COUNTED])
            continue
        # What records carry: a connector's own name is known only where ``resolve_sources`` has read it.
        known = {_source_key(_kind(context, a)) for a in context.app_ids}
        unknown = [v for v in cond.in_ or () if _source_key(v) not in known]
        if unknown and (negated or len(unknown) == len(cond.in_ or ())):
            nameable = nameable_source_ids(state)
            names = sorted({_source_label(context, a) for a in context.app_ids if nameable is None or a in nameable})
            return "\n".join([policy.UNKNOWN_SOURCE.format(words=_quoted(unknown), names=_listed(names) or "none"),
                              policy.NOTHING_COUNTED])
    return None


_RECORD_TYPES = frozenset(t.value for kinds in (RecordTypes, RecordType) for t in kinds)


async def _nobody_in_role(query: RecordQuery, ask: Callable[..., Any]) -> tuple[str | None, str | None]:
    """The reply for a person asked in a role that nobody has on the records the asker can open: it says nothing about the
    person. Or, when not every record was looked at for the role, what keeps the 0 from being one. Which roles people have is
    read from those records alone. What a connector is noted to write (``role_carriers``) comes from all its records, so a
    reply that listed it, or was worded by it, would tell of one they cannot open."""
    scope, missing = _same_scope(query), []
    for cond in walk_conditions(query.where):
        if not isinstance(cond, PersonCondition) or not cond.person.role or cond.asks_missing or cond.person.role in missing:
            continue
        # Most often the person has the role on another record. The stores find that by the person, and need not read all.
        own = RecordQuery.model_validate({"where": [*scope, cond.model_copy(deep=True)], "limit": 0}) if cond.person.ids else None
        if own is None or not (await ask(own, all_dates=True, seconds=ADVICE_SECONDS)).total:
            missing.append(cond.person.role)
    if not missing:
        return None, None
    held = await ask(RecordQuery.model_validate({"where": scope, "group_by": {"by_person": True}, "top": 1, "limit": 0}),
                     all_dates=True, seconds=ADVICE_SECONDS)
    missing = [r for r in missing if r not in held.roles]
    roles = ", ".join(missing)
    if missing and not held.complete:
        return None, policy.ROLE_NOT_CHECKED.format(roles=roles)
    if not missing or not held.total:
        return None, None
    among = policy.OF_THE_ASKED if scope else ""
    return "\n".join([policy.NOBODY_IN_ROLE.format(roles=roles, among=among, held=", ".join(held.roles) or "none"),
                      policy.NOTHING_COUNTED]), None


async def open_line(query: RecordQuery, result: RecordQueryResult, ask: Callable[..., Any]) -> list[str]:
    """For a condition on the state category "open" alone: that is what a source calls open without saying whether work has
    started, not everything unfinished. The unfinished records it leaves out are counted, so the answer can say so, and it says
    so too when they could not be."""
    conds = [c for c in query.where if isinstance(c, FieldCondition) and c.field == "state_category" and c.in_ == ["open"]]
    if not conds or not result.complete:
        return []
    rest = query.model_copy(deep=True)
    for cond in rest.where:
        if isinstance(cond, FieldCondition) and cond.field == "state_category" and cond.in_ == ["open"]:
            cond.in_ = ["not_started", "in_progress"]
    rest = rest.model_copy(update={
        "group_by": RecordQuery.model_validate({"group_by": {"field": "state_category"}}).group_by,
        "describe": [], "text": None, "cursor": None, "limit": 0, "aggregate": type(rest.aggregate)()})
    try:
        found = await ask(rest, seconds=ADVICE_SECONDS)
    except EntityAccessError as exc:
        log_failure(logger, "record_query.unfinished_not_counted", exc, level=logging.WARNING, include_error_text=False)
        found = None
    if found is not None and found.complete and not found.total:
        return []
    if not result.total:
        result.not_exact.append(policy.ONLY_OPEN)
    counts = ", ".join(f"{policy.count_text(g.count, complete=found.complete)} {g.key}" for g in (found.groups if found else ()))
    return [policy.OPEN_IS_NOT_UNFINISHED.format(
        rest=policy.UNFINISHED_TOO.format(counts=counts) if counts else policy.UNFINISHED_NOT_READ)]


def asks(
    run: Callable[..., Any], state: ChatState, context: EntityAccessContext, *, apps: list[str] | None, anchor: TimeAnchor,
    correlation_id: str, user_id: str, people_and_companies: bool, deadline: float, turn_window: Mapping[str, int] | None,
) -> Callable[..., Any]:
    """One more query of the engine (``run``) for the same asker, sources, dates and ``now``, within the question's own
    deadline, or ``seconds`` of it, or as one of ``share`` queries that have what is left of it between them. ``all_dates``: not
    held to the dates of the turn; ``every_value``: ``describe`` tells every value. Raises ``EntityAccessError`` once the
    deadline is over: a query with no time left still reads the store."""
    async def ask(
        query: RecordQuery, *, every_value: bool = False, all_dates: bool = False, attributes: AttributeBinding | None = None,
        seconds: float | None = None, share: int = 1,
    ) -> RecordQueryResult:
        left = deadline - clock.monotonic()
        if left <= 0:
            raise EntityAccessError("the time of the question is over")
        query.hold_to_turn_window(None if all_dates else turn_window)
        return await run(
            state["graph_provider"], context, query, apps=apps, correlation_id=correlation_id, user_id=user_id, anchor=anchor,
            people_and_companies=people_and_companies, pointers=False, every_described_value=every_value, attributes=attributes,
            deadline_seconds=left / share if seconds is None else min(left, seconds))
    return ask


__all__ = [
    "Account", "Container", "People", "asks", "container_lines", "ids_by_themselves", "open_line", "person_lines", "readable_containers",
    "resolve_containers", "resolve_people", "resolve_sources", "unheld_values", "unknown_ids", "unknown_records", "unknown_words",
]
