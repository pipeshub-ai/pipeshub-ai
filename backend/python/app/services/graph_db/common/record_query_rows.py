"""What ``get_record_query_candidates`` and ``get_record_query_rows`` return,
and what the providers share to build them; see ``docs/record-query.md``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.data_processor.record_people import role_told
from app.models.page_labels import labels_fresh_after
from app.modules.retrieval import carried_fields
from app.modules.retrieval.record_fields import (
    MAIL_RECIPIENT_LISTS,
    ORGANIZATION_EDGES,
    PERSON_EDGES,
)
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.services.graph_db.taxonomy import TAXONOMY_ENTITY_TYPES
from app.utils.not_indexed import is_index_pending

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.pushdown import Pushdown

def drop_untold_people(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``rows`` without the person edges of a role their connector never tells for their record type
    (``record_people.UNTOLD_ROLES``): an older build wrote them, and a record not synced since still has them. Every store
    passes its rows through this, so no reader of a row takes such an edge for the role."""
    for row in rows:
        people = row.get("people")
        if people:
            connector, kind = row.get("connectorName"), row.get("recordType")
            row["people"] = [p for p in people if role_told(connector, kind, p.get("role"))]
    return rows


# The Ticket list properties a pushed ``lists`` entry may name; any other is
# refused, since the name is written into the query text. Spelled out, not
# derived from the field registry, so the query-text guard can prove the name
# closed; a unit test keeps it equal to the registry's multi-valued fields.
PUSHED_LIST_PROPERTIES: frozenset[str] = frozenset({"labels", "components", "fixVersions", "iterations", "iterationIds"})



def page_label_prune() -> tuple[list[str], list[str], int] | None:
    """The connectors and record types whose pages a pushed ``labels`` entry may drop by their Webpage node's labels, and
    the oldest ``labelsReadAt`` a list must have to be read (``page_labels.labels_fresh_after``): a stale list is not
    known, so it never prunes. Read at call time; None while no connector stores them, so the query is the one it was
    before pages had labels."""
    connectors = carried_fields.PAGE_LABEL_CONNECTORS
    if not connectors:
        return None
    return sorted(connectors), sorted(carried_fields.PAGE_LABEL_TYPES), labels_fresh_after()


def page_label_prune_for(pushed: Pushdown) -> tuple[list[str], list[str], int] | None:
    """``page_label_prune`` when ``pushed`` can drop a page by its labels, else None: it pushes a ``labels`` list entry
    (only ``labels in [...]`` is pushed; ``missing`` and the ones under a ``not`` or an ``any_of`` stay in the evaluator),
    and its pushed sources and record types, where it names any, let a page of a connector that stores labels through.
    Every store decides its page prune with this, and the answer dates its labels by it."""
    if not any(entry.get("property") == "labels" for entry in pushed.get("lists", [])):
        return None
    pages = page_label_prune()
    if pages is None:
        return None
    sources, kinds = pushed.get("sources"), pushed.get("record_types")
    if sources is not None and not {str(s).upper() for s in sources} & {c.upper() for c in pages[0]}:
        return None
    if kinds is not None and not {str(k).upper() for k in kinds} & {t.upper() for t in pages[1]}:
        return None
    return pages


# The Mail node properties a pushed ``mail`` entry may name, each with whether it holds a list. Spelled out, as the
# list properties are, so the query-text guard can prove the name closed; a unit test keeps it equal to the pushdown's.
PUSHED_MAIL_PROPERTIES: dict[str, bool] = {
    "fromAddress": False, "fromDomain": False, "toAddresses": True, "ccAddresses": True, "recipientDomains": True,
    "hasAttachments": False, "mailboxId": False, "threadId": False,
}
# The text ones among them: a writer stores an empty string for a value the source did not give (a thread id), which
# reads as not stored, so a prune never drops a mail the evaluator would call unknown.
PUSHED_MAIL_TEXT: frozenset[str] = frozenset({"fromAddress", "fromDomain", "mailboxId", "threadId"})

# People, organisations and links read per row beyond the ones the query
# decides on (``Pushdown["facts"]``), which are read whole: hydration runs once
# per window row, so a record linked to thousands of others stays one bounded
# read, and the cap never hides the edge that makes a record match.
LINKED_PER_ROW = 100

# Records reach these only over edges classification writes (and organisations
# also over the MENTIONS edges it writes), so a record not classified yet lacks
# them whatever it is about. See "Classify on first use" in docs/indexing-service.md.
CLASSIFIED_ENTITY_TYPES: frozenset[str] = TAXONOMY_ENTITY_TYPES | {"organization"}
# extractionStatus of a record whose classification has not run yet; a record
# with none stored reads the same.
CLASSIFICATION_PENDING: tuple[str, ...] = (
    ProgressStatus.NOT_STARTED.value, ProgressStatus.QUEUED.value,
    ProgressStatus.IN_PROGRESS.value, ProgressStatus.PAUSED.value,
)
# Classification ran and failed: the taxonomy is not known either, but asking
# again on first use would retry it forever; a reindex retries it.
CLASSIFICATION_FAILED: tuple[str, ...] = (ProgressStatus.FAILED.value,)
# Every status whose record may lack the edges classification writes. SKIPPED
# is not here: classification does not apply to that record, so it has none.
CLASSIFICATION_UNDECIDED: tuple[str, ...] = CLASSIFICATION_PENDING + CLASSIFICATION_FAILED

__all__ = [
    "CLASSIFICATION_FAILED", "CLASSIFICATION_PENDING", "CLASSIFICATION_UNDECIDED", "CLASSIFIED_ENTITY_TYPES", "LINKED_PER_ROW", "PUSHED_LIST_PROPERTIES", "PUSHED_MAIL_PROPERTIES", "PUSHED_MAIL_TEXT", "page_label_prune", "page_label_prune_for", "pushed_list_property", "pushed_mail_properties", "pushed_mail_held", "mail_lists_guarded", "ORGANIZATION_EDGES", "PERSON_EDGES",
    "WALK_EDGES_PER_NODE", "WALK_PARENTS_PER_RECORD", "CandidateKey", "RecordCandidates", "Seed", "WalkEdge",
    "bounded_walk", "walk_levels", "with_walked_records", "classification_failed", "classification_pending", "classified_entities", "has_searchable_text", "matches_nothing", "never_has_text",
    "record_query_seed",
]


def pushed_list_property(entry: dict[str, Any]) -> str:
    """The property of a pushed ``lists`` entry; a ValueError for any other name."""
    prop = str(entry.get("property") or "")
    # The registry's own string is returned, never the entry's: only a member reaches the query text.
    for known in PUSHED_LIST_PROPERTIES:
        if known == prop:
            return known
    raise ValueError(f"not a list property: {prop!r}")


def pushed_mail_properties(entry: dict[str, Any]) -> list[tuple[str, bool]]:
    """The properties of a pushed ``mail`` entry, each with whether it holds a list; a ValueError for any other name."""
    out: list[tuple[str, bool]] = []
    for prop in entry.get("properties") or ():
        known = next((k for k in PUSHED_MAIL_PROPERTIES if k == prop), None)
        if known is None:
            raise ValueError(f"not a mail property: {prop!r}")
        # The registry's own string, never the entry's: only a member reaches the query text.
        out.append((known, PUSHED_MAIL_PROPERTIES[known]))
    if not out:
        raise ValueError("a mail entry names no property")
    pushed_mail_held(entry)
    return out


def pushed_mail_held(entry: dict[str, Any]) -> list[str]:
    """The text properties a pushed ``mail`` entry needs stored beside its own (``PushedMail.held``); a ValueError for
    any name not among ``PUSHED_MAIL_TEXT``."""
    out: list[str] = []
    for prop in entry.get("held") or ():
        known = next((k for k in PUSHED_MAIL_TEXT if k == prop), None)
        if known is None:
            raise ValueError(f"not a mail text property: {prop!r}")
        out.append(known)
    return out


def mail_lists_guarded(props: list[tuple[str, bool]]) -> tuple[str, ...]:
    """The recipient lists a prune must find stored and short of the cut before it drops a mail as a known miss: all of
    them when the entry reads a list, as ``record_fields.recipients_may_be_missing`` reads them, none otherwise."""
    return MAIL_RECIPIENT_LISTS if any(is_list for _, is_list in props) else ()


def classification_pending(row: dict[str, Any]) -> bool:
    """Whether the row's record has not been classified yet."""
    status = row.get("extractionStatus")
    return status is None or status in CLASSIFICATION_PENDING


def has_searchable_text(row: dict[str, Any]) -> bool:
    """Whether search can read the row's record now: indexed, or still holding an indexed copy."""
    return is_searchable_record(row)


def never_has_text(row: dict[str, Any]) -> bool:
    """A record indexing will not make searchable without someone acting on it: failed, unsupported, empty, off, paused, skipped. A row
    with no indexing status says nothing either way."""
    status = row.get("indexingStatus")
    return status is not None and not is_searchable_record(row) and not is_index_pending(status)


def classification_failed(row: dict[str, Any]) -> bool:
    return row.get("extractionStatus") in CLASSIFICATION_FAILED


def classified_entities(pushed: Pushdown) -> list[dict[str, str]]:
    """The pushed entity conditions only classification links a record to."""
    return [e for e in pushed.get("entities", []) if e.get("type") in CLASSIFIED_ENTITY_TYPES]


class CandidateKey(NamedTuple):
    """A candidate record and its place in the candidate order."""

    id: str
    sort_ts: int


class WalkEdge(NamedTuple):
    """A record a ``walk`` reached and one record directly above it in
    the walk: the record that contains it (its parent, or the record an
    attachment hangs off), or the root it is a member of over a link. A record with several parents in the walk has an
    edge for each, and so has a root that another root may reach."""

    id: str
    parent_id: str
    connector_id: str


@dataclass(frozen=True)
class RecordCandidates:
    """Every candidate the scan read, newest first then id; ``capped`` means
    the scan stopped at its cap, so these are not all the matches. With an
    ``walk`` pushdown, ``walk`` is the walk the candidates were drawn from
    (not an access decision: the engine prunes it) and ``walk_capped`` says
    the walk stopped at its node cap."""

    keys: list[CandidateKey] = field(default_factory=list)
    capped: bool = False
    walk: tuple[WalkEdge, ...] = ()
    walk_capped: bool = False


# Edges or visits a walk reads per node it may keep: a diamond reaches one
# record from several parents, and each counts against the bound.
WALK_EDGES_PER_NODE = 2
# Parents a backend that reads a walked record's parents reads for each one.
WALK_PARENTS_PER_RECORD = 20


def walk_levels(pushed: Pushdown) -> int:
    """Levels a provider walks: one past the depth, so the engine can say
    readable work lies deeper without the provider deciding what is readable."""
    return int(pushed["walk"]["depth"]) + 1


def with_walked_records(pushed: Pushdown, edges: tuple[WalkEdge, ...]) -> Pushdown:
    """``pushed`` with the walked records as the id set the scan starts from."""
    walked = sorted({e.id for e in edges})
    rest = {k: v for k, v in pushed.items() if k != "walk"}
    return cast("Pushdown", {**rest, "records": [walked, *pushed.get("records", [])]})


def bounded_walk(roots: list[str], edges: list[WalkEdge], cap: int) -> tuple[tuple[WalkEdge, ...], bool]:
    """``edges`` kept to the first ``cap`` records they reach, in walk order,
    each once, and whether a record was dropped. An edge from a record that is
    neither a root nor kept is dropped too. A root does not count against
    ``cap``, and an edge to one is kept only when there is another root it may
    be reached from: the only root is never within itself."""
    root_set = set(roots)
    kept: dict[str, None] = {}
    capped = False
    for edge in edges:
        if edge.id in root_set or edge.id in kept:
            continue
        if len(kept) >= cap:
            capped = True
            continue
        kept[edge.id] = None
    known = root_set | kept.keys()
    reached = known if len(root_set) > 1 else kept.keys()
    return tuple(dict.fromkeys(e for e in edges if e.id in reached and e.parent_id in known)), capped


@dataclass(frozen=True)
class Seed:
    """Where the scan starts: ``key`` names the condition, ``entry`` is the
    pushed entry seeded from, and ``with_pending`` adds every record not
    classified yet, which the entry's edges cannot reach."""

    key: str
    entry: Any = None
    with_pending: bool = False


def record_query_seed(pushed: Pushdown) -> Seed:
    """Which condition the scan starts from. Starting from an entity's, a
    link's or a person's edges reads only their records instead of the
    organisation's; every condition is still checked on each candidate. A condition
    classification satisfies must also read every record not classified yet,
    so a container, which needs no such addition, is preferred to it."""
    if pushed.get("records"):
        # Ids a text mention resolved to: an id seek, the narrowest start there is.
        return Seed("records", pushed["records"][0])
    exact = [e for e in pushed.get("entities", []) if e.get("type") not in CLASSIFIED_ENTITY_TYPES]
    if exact:
        return Seed("entities", exact[0])
    for key in ("links", "people"):
        if pushed.get(key):
            return Seed(key, pushed[key][0])
    if pushed.get("containers"):
        return Seed("containers")
    if pushed.get("entities"):
        return Seed("entities", pushed["entities"][0], with_pending=True)
    if pushed.get("organizations"):
        return Seed("organizations", pushed["organizations"][0], with_pending=True)
    return Seed("org")


def matches_nothing(pushed: Pushdown) -> bool:
    """Whether a key holds an empty choice, which no record meets: two
    conditions on one field that share no value, or a condition naming no one."""
    if any(k in pushed and not pushed[k] for k in ("sources", "record_types", "containers")):
        return True
    if any(not ids for key in ("records", "containers") for ids in pushed.get(key, [])):
        return True
    if "walk" in pushed and not pushed["walk"]["ids"]:
        return True
    return (
        any(not p["ids"] or not p["edges"] for p in pushed.get("people", []))
        or any(not ids for ids in pushed.get("organizations", []))
        or any(not link["ids"] for link in pushed.get("links", []))
    )
