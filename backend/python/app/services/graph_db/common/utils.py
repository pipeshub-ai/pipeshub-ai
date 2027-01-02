import contextlib
import hashlib
import json
import os
import re
import uuid
from collections.abc import Collection, Iterable, Sequence
from logging import Logger
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    CollectionNames,
    Connectors,
    EntityRelations,
    OriginTypes,
    RecordRelations,
)
from app.core.org_context import org_of
from app.models.source_dates import (
    DATE_ONLY_FIELDS,
    SOURCE_VERSION_TIME_FIELD,
    date_only_api_name,
    iso_day,
    served_version_time,
    stated_day_ms,
)
from app.modules.retrieval.record_fields import (
    PERSON_EDGES_FROM_PERSON,
    PERSON_EDGES_TO_PERSON,
)
from app.services.graph_db.attr_rev import without_store_set
from app.services.graph_db.taxonomy import TAXONOMY_ENTITY_TYPE_BY_COLLECTION
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Connectors whose record groups are scoped by their root instead of by the full
# descendant closure. Slack qualifies because grants sit on the channel and every
# thread under it inherits, so carrying one group id per thread buys nothing —
# a busy workspace has ~50x more threads than channels. Records from these
# connectors must set `rootRecordGroupId`; see ROOT_RECORD_GROUP_IDS_FIELD.
ROOT_SCOPED_CONNECTOR_TYPES = frozenset(
    value.upper()
    for value in (Connectors.SLACK.value, Connectors.SLACK_WORKSPACE.value)
)

# Records granted directly to a user with no container covering them. Expected
# near-empty: app-level connectors write a blanket ORG grant and land in
# app_ids, Drive shared-with-me files get a synthetic group, KB uploads land in
# app_ids. What is left is a record-level connector granting per record while
# creating no record group.
#
# On overflow the whole request falls back to the record-id path. Truncating
# instead would be a permanent, silent, error-free hole — exactly the failure
# mode container filtering is supposed to avoid.
MAX_DIRECT_GRANT_RECORDS = 2_000

# Ceiling on |app_ids| + |record_group_ids| + |direct_records| in one filter.
# Filter size is what actually breaks: OpenSearch rejects a terms clause above
# index.max_terms_count (65,536 by default) and degrades well before it, Redis
# parses the query string on its main thread outside search-timeout, and Qdrant
# probes the payload index once per value per segment. Far below all three, so
# that hitting it means something is wrong upstream rather than that the tenant
# is merely large.
CONTAINER_FILTER_MAX_TERMS = 25_000

# Depth for the INHERIT_PERMISSIONS closure when expanding accessible record
# groups. Not a taste call — an invariant: the closure must be at least as deep
# as the per-record verifier, which walks `1..20`. A shallower closure omits
# containers whose records the verifier would have admitted, and a container
# omitted is unrecoverable recall loss with nothing to notice.
CONTAINER_INHERIT_MAX_DEPTH = 20

# A user reaching one KB through several grants (direct, or more than one team)
# acts with the strongest of them: the ranking both providers already use to pick
# the highest permission on a record. Roles not listed rank below all of these.
KB_ROLE_PRIORITY: dict[str, int] = {
    "OWNER": 6,
    "ORGANIZER": 5,
    "FILEORGANIZER": 4,
    "WRITER": 3,
    "COMMENTER": 2,
    "READER": 1,
}

# How deep a delete follows containment (PARENT_CHILD / ATTACHMENT) from a
# folder or record. Folder nesting has no enforced limit, so this is a guard
# against a cycle, not a product limit: a cascade that stopped at 20 left
# anything deeper behind.
CONTAINMENT_MAX_DEPTH = 1000
# A Knowledge listing's date window (``created_at``/``updated_at``, ``{"gte", "lte"}``) holding this key true bounds records only:
# apps, record groups and folders are listed whatever their own dates, so an old folder with new files in it can still be opened.
KH_DATES_RECORDS_ONLY = "recordsOnly"

# Folders ``list_user_knowledge_bases`` returns per collection, the first by id;
# ``foldersTruncated`` says more exist; browsing the collection pages through
# them all.
KB_LIST_FOLDERS_CAP = 100

# Records considered per entity when listing an entity's records, taken
# before the newest-first sort. Without a bound, a language or broad category
# linked to most of an org's records is sorted in full on every page. Past the
# cap the order is newest among the first records found, and paging ends; the
# provider reports that through ``EntityCandidateRows.capped``.
ENTITY_CANDIDATE_SCAN_CAP = 10_000

# Rows ``find_nodes_by_emails`` reads at most; a caller that gets this many cannot take them as all.
EMAIL_NODES_MAX = 5_000

# Edge types that make one record the storage/display parent of another.
CANONICAL_PARENT_RELATION_TYPES = (
    RecordRelations.PARENT_CHILD.value,
    RecordRelations.ATTACHMENT.value,
)

# Chains only branch on graph anomalies (duplicate parent edges, two nodes with
# the same externalRecordId, several BELONGS_TO parents), so this caps result
# size; it is not a tuning knob.
PATH_MAX_CANDIDATES = 64

# Deepest a knowledge-base folder may sit; a folder directly in the collection is
# depth 1. Enforced on folder create, upload and move.
KB_MAX_FOLDER_DEPTH = 20


# Bound on the chains enumerated by ancestor_chain_rows; chains only branch on
# graph anomalies, so this is a safety net, not a tuning knob.
ANCESTOR_CHAIN_ENUMERATION_CAP = 10_000


class AncestorChainLimitError(ValueError):
    """More ancestor chains than ANCESTOR_CHAIN_ENUMERATION_CAP: a cut list could
    leave out the canonical chain, so no chain is picked."""


def ancestor_chain_rows(
    start: str,
    links: list[dict[str, str]] | None,
    *,
    max_depth: int,
) -> list[list[str]]:
    """Every maximal ancestor chain from *start*, as id lists ``[start, parent, ...]``.

    *links* are distinct ``{"child", "parent"}`` pairs, so parallel edges between
    the same two nodes count once (the path count no longer doubles per level).
    A chain never repeats a node and has at most *max_depth* steps, matching the
    path traversals this replaces; ``select_canonical_chain_names`` picks one.
    Raises AncestorChainLimitError past ANCESTOR_CHAIN_ENUMERATION_CAP chains.
    """
    parents: dict[str, list[str]] = {}
    for link in links or []:
        child, parent = link.get("child"), link.get("parent")
        if child and parent and parent not in parents.setdefault(child, []):
            parents[child].append(parent)
    for ids in parents.values():
        ids.sort()
    rows: list[list[str]] = []
    path = [start]
    on_path = {start}

    def walk() -> None:
        nexts = [p for p in parents.get(path[-1], []) if p not in on_path] if len(path) <= max_depth else []
        if not nexts:
            if len(rows) >= ANCESTOR_CHAIN_ENUMERATION_CAP:
                raise AncestorChainLimitError(
                    f"{start} has more than {ANCESTOR_CHAIN_ENUMERATION_CAP} ancestor chains"
                )
            rows.append(list(path))
            return
        for parent in nexts:
            path.append(parent)
            on_path.add(parent)
            walk()
            on_path.discard(parent)
            path.pop()

    walk()
    return rows


def select_canonical_chain_names(
    rows: list[Any] | None,
    name_fields: tuple[str, ...],
) -> list[str]:
    """Pick one ancestor chain from path-query candidates; return names root-first.

    Each row is ``{"ids": [start, parent, ..., ancestor], <name_field>: [...]}``
    with lists aligned by position. Arango and Neo4j both return every
    canonical chain and this picks the same one for both: the longest, ties
    broken by the lexicographically smallest id sequence. A node's name is the
    first non-empty string among *name_fields*; nodes without one are dropped.
    """
    best_key: tuple[int, list[str]] | None = None
    best_row: dict[str, Any] | None = None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        ids = row.get("ids")
        if not isinstance(ids, list) or not ids:
            continue
        key = (-len(ids), [str(i) for i in ids])
        if best_key is None or key < best_key:
            best_key, best_row = key, row
    if best_row is None:
        return []
    names: list[str] = []
    for index in range(len(best_row["ids"])):
        for name_field in name_fields:
            values = best_row.get(name_field)
            value = values[index] if isinstance(values, list) and index < len(values) else None
            if isinstance(value, str) and value:
                names.append(value)
                break
    names.reverse()
    return names


class EntityCandidateRows(list):
    """One entity's candidate record rows, plus whether the provider's scan
    stopped at ``ENTITY_CANDIDATE_SCAN_CAP``.

    When ``capped`` the rows are the newest within an arbitrary bounded subset
    of the entity's records, so neither "newest first" nor "no more records"
    holds for the entity as a whole. A list subclass so existing callers that
    treat the value as a plain list keep working.
    """

    def __init__(self, rows: Iterable[dict[str, Any]] = (), *, capped: bool = False) -> None:
        super().__init__(rows)
        self.capped = capped


class PermittedEntityRows(EntityCandidateRows):
    """The permitted rows found in one window of an entity's candidates.

    ``window_size`` is how many candidates the window held (fewer than asked
    means the candidates ran out). ``examined`` is how many of them were
    walked: all of them, or up to the last row returned when the limit was
    reached. The next window starts at ``offset + examined``.
    """

    def __init__(
        self,
        rows: Iterable[dict[str, Any]] = (),
        *,
        capped: bool = False,
        window_size: int = 0,
        examined: int = 0,
    ) -> None:
        super().__init__(rows, capped=capped)
        self.window_size = window_size
        self.examined = examined

    @classmethod
    def from_window(
        cls,
        hits: Iterable[dict[str, Any]],
        *,
        limit: int,
        window_size: int,
        capped: bool,
    ) -> "PermittedEntityRows":
        """Build from query hits shaped ``{"pos": int, "row": dict}``, where
        ``pos`` is the hit's index in the window."""
        if limit <= 0:
            return cls(capped=capped, window_size=window_size, examined=0)
        ordered = sorted(
            (h for h in hits if h and isinstance(h.get("row"), dict)),
            key=lambda h: int(h.get("pos") or 0),
        )[:limit]
        examined = int(ordered[-1]["pos"]) + 1 if len(ordered) >= limit else window_size
        return cls(
            (h["row"] for h in ordered),
            capped=capped,
            window_size=window_size,
            examined=min(examined, window_size),
        )


# An engine agent's settings on the agent document (AG1). The narrowing is stored as JSON text on
# both backends: a Neo4j property cannot hold a map, and Arango's PATCH would merge a stored object
# with the new one, so a narrowing that drops a dimension could never be written.
AGENT_ENGINE_PROFILE_FIELD = "engineProfile"
AGENT_MODEL_ACCOUNT_FIELD = "modelAccountId"
AGENT_ENGINE_FIELDS = (AGENT_ENGINE_PROFILE_FIELD, AGENT_MODEL_ACCOUNT_FIELD)
# The team whose layer narrows the agent's runs and whose admins manage it (CPD-9); a team id or null.
AGENT_OWNER_TEAM_FIELD = "ownerTeam"
# The model each sub-agent role runs on (MA1), stored as JSON text for the reasons the narrowing is: replacing
# the map must be able to drop a role.
AGENT_ROLE_MODELS_FIELD = "roleModels"
# The agent's own run gates (WP-31 D: plan approval, checks), JSON text for the same reason: a save that drops a
# gate must be able to drop it.
AGENT_GATES_FIELD = "gates"
# The agent's environment for its engine runs (C20.18, WP-100), JSON text for the same reason: a save that drops a
# variable or a cache folder must be able to drop it.
AGENT_ENVIRONMENT_FIELD = "environment"
AGENT_JSON_TEXT_FIELDS = (AGENT_ENGINE_PROFILE_FIELD, AGENT_ROLE_MODELS_FIELD, AGENT_GATES_FIELD, AGENT_ENVIRONMENT_FIELD)


def encode_agent_engine_profile(value: object) -> object:
    """The stored form of an agent's ``engineProfile``: canonical JSON text for an object."""
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return value


def decode_agent_engine_profile(agent: dict[str, Any] | None) -> dict[str, Any] | None:
    """``agent`` with its stored ``engineProfile`` text read back as JSON, in place. Text that does
    not parse is kept as is, so the run definition refuses it as invalid rather than run the loop."""
    if not agent:
        return agent
    stored = agent.get(AGENT_ENGINE_PROFILE_FIELD)
    if isinstance(stored, str):
        with contextlib.suppress(ValueError):
            agent[AGENT_ENGINE_PROFILE_FIELD] = json.loads(stored)
    return agent


def encode_agent_json_fields(document: dict[str, Any]) -> None:
    """``document`` with each setting it names that is stored as JSON text in its stored form, in place."""
    for field in AGENT_JSON_TEXT_FIELDS:
        if field in document:
            document[field] = encode_agent_engine_profile(document[field])


def decode_agent_json_fields(agent: dict[str, Any] | None) -> dict[str, Any] | None:
    """``agent`` with every setting stored as JSON text read back as JSON, in place. Text that does not parse is
    kept as is, so its reader refuses it rather than take it for unset."""
    if not agent:
        return agent
    for field in AGENT_JSON_TEXT_FIELDS:
        stored = agent.get(field)
        if isinstance(stored, str):
            with contextlib.suppress(ValueError):
                agent[field] = json.loads(stored)
    return agent


# The agent document fields a save may change; tools, knowledge, toolsets and MCP servers are edges, not fields.
AGENT_UPDATABLE_FIELDS = (
    "name", "description", "startMessage", "systemPrompt", "instructions", "tags", "isActive", "isServiceAccount",
    "serviceAccountUserId", "sendUserContext", "webSearch", "defaultReasoningEffort", "apiToolsetTools",
    *AGENT_ENGINE_FIELDS, AGENT_OWNER_TEAM_FIELD, AGENT_ROLE_MODELS_FIELD, AGENT_GATES_FIELD, AGENT_ENVIRONMENT_FIELD,
)


def agent_model_entries(raw_models: object) -> list[str] | None:
    """The stored ``models`` of an agent save: ``<modelKey>[_<modelName>]`` strings, first occurrence kept; None when the save
    names no list (the stored value stays), ``[]`` for an explicit null."""
    if raw_models is None:
        return []
    if not isinstance(raw_models, list):
        return None
    entries: list[str] = []
    for model in raw_models:
        if isinstance(model, dict):
            key, name = model.get("modelKey"), model.get("modelName", "")
        elif isinstance(model, str):
            key, _, name = model.partition("_")
        else:
            continue
        if key:
            entry = f"{key}_{name}" if name else key
            if entry not in entries:
                entries.append(entry)
    return entries


def agent_update_document(agent_updates: dict[str, Any], user_id: str, now_ms: int) -> dict[str, Any]:
    """What an agent save writes to the stored agent: the updatable fields it names (JSON-text settings in their stored form),
    the normalised model list, and who saved it when."""
    document: dict[str, Any] = {"updatedAtTimestamp": now_ms, "updatedBy": user_id}
    for field in AGENT_UPDATABLE_FIELDS:
        if field in agent_updates:
            document[field] = agent_updates[field]
    encode_agent_json_fields(document)
    if "models" in agent_updates:
        models = agent_model_entries(agent_updates["models"])
        if models is not None:
            document["models"] = models
    return document


# A person as a listable entity: the connector-written relations linking a
# person to a record (record_fields), by the direction most connectors store
# them in. Listings match either direction (``person_query_ref``).
PERSON_ENTITY_TYPE = "person"
PERSON_EDGES_TO_USER: tuple[str, ...] = PERSON_EDGES_TO_PERSON
PERSON_EDGES_FROM_USER: tuple[str, ...] = PERSON_EDGES_FROM_PERSON
_PERSON_EDGES: tuple[str, ...] = (*PERSON_EDGES_TO_USER, *PERSON_EDGES_FROM_USER)
PERSON_ROLE_EDGE_TYPES: frozenset[str] = frozenset(_PERSON_EDGES)


def role_carrier_probes(edges: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """``{rid, edge}`` for each person-role edge in ``edges`` (a record and a
    user or person, either shape, either direction): what
    ``batch_create_entity_relations`` notes in the record's connector as a
    role its record type carries."""
    records = CollectionNames.RECORDS.value
    people = (CollectionNames.USERS.value, CollectionNames.PEOPLE.value)
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for edge in edges:
        edge_type = edge.get("edgeType")
        if edge_type not in PERSON_ROLE_EDGE_TYPES:
            continue
        if "_from" in edge and "_to" in edge:
            from_coll, _, from_id = str(edge["_from"]).partition("/")
            to_coll, _, to_id = str(edge["_to"]).partition("/")
        else:
            from_coll, from_id = edge.get("from_collection"), edge.get("from_id")
            to_coll, to_id = edge.get("to_collection"), edge.get("to_id")
        record_id = (from_id if from_coll == records and to_coll in people
                     else to_id if to_coll == records and from_coll in people else None)
        if record_id:
            seen.setdefault((record_id, edge_type), {"rid": record_id, "edge": edge_type})
    return list(seen.values())


# What a connector's ``RECORD_TYPE:EDGE_TYPE`` set was computed under (``docs/record-query.md``, "Role carriers"). The set
# is exact for the person-role edge types and the writer protocol it was backfilled under, and for nothing else: a
# connector whose stored version differs reads as pending and is backfilled again. Raise the protocol number when a
# writer starts noting something it did not before, or stops.
ROLE_CARRIERS_WRITER_PROTOCOL = 1
# How long a backfill claim on a connector holds without being renewed; a page is far shorter, so only a stopped
# process leaves one to expire.
ROLE_CARRIERS_CLAIM_TTL_MS = 120_000


def role_carrier_edge_types() -> list[str]:
    """The edge types the backfill and the writers note, in a fixed order."""
    return sorted(PERSON_ROLE_EDGE_TYPES)


def role_carriers_version() -> str:
    """A stable hash of the person-role edge-type set and the writer protocol."""
    return _role_carriers_version_of(role_carrier_edge_types())


def _role_carriers_version_of(edge_types: Sequence[str]) -> str:
    basis = f"{ROLE_CARRIERS_WRITER_PROTOCOL}|{','.join(sorted(edge_types))}"
    return hashlib.sha256(basis.encode()).hexdigest()[:16]


# Person-role edge types added to the set without a change of writer protocol. A connector whose pairs are exact under
# the set without them is exact under the current one once the store is probed for the record types an edge of an added
# type reaches: the probe, not the assumption that no such edge exists yet, since a writer of this build may have written
# one while an older build's backfill finished. One way only: a build without them pages every connector again.
ROLE_CARRIERS_ADDED_EDGE_TYPES: tuple[str, ...] = (EntityRelations.COMMENTED_BY.value,)
# The probe reads every edge of the added types on the connector's records in one statement, bounded by this. A
# connector too large for it is paged in full, as for any other change of the set.
ROLE_CARRIERS_PROBE_TIMEOUT_SECONDS = 10.0
# How long the client waits for the probe: the server's limit stops only a statement the server is still running, so a
# server that stops answering would otherwise hold the one backfill worker. A little longer, so the server's own error
# wins when it does answer.
ROLE_CARRIERS_PROBE_CLIENT_TIMEOUT_SECONDS = ROLE_CARRIERS_PROBE_TIMEOUT_SECONDS + 1.0


def superseded_role_carriers_version() -> str:
    """The version a connector's pairs were exact for before ``ROLE_CARRIERS_ADDED_EDGE_TYPES`` joined the set."""
    added = set(ROLE_CARRIERS_ADDED_EDGE_TYPES)
    return _role_carriers_version_of([t for t in role_carrier_edge_types() if t not in added])


def role_carriers_known(app: "Mapping[str, Any]") -> bool:
    """Whether a connector's own document says ``get_role_carriers`` answers for it: a listing of connectors tells it without a
    read of its own."""
    return app.get("roleCarriersVersion") == role_carriers_version()


def person_edge_directions(edge_types: "Sequence[str]") -> tuple[list[str], list[str]]:
    """``edge_types`` split by the direction each is stored in: (Record->node, node->Record). Unknown types drop out."""
    wanted = set(edge_types or ())
    return [t for t in PERSON_EDGES_TO_USER if t in wanted], [t for t in PERSON_EDGES_FROM_USER if t in wanted]


def linked_people_args(
    org_id: str, fragment: str, record_ids: "Sequence[str]", edge_types: "Sequence[str]",
) -> tuple[list[str], list[str], list[str], str] | None:
    """The checked arguments of ``find_people_linked_to_records``: (record ids, Record->node types, node->Record types,
    the lower-cased fragment), or None when nothing can match (no org, no records, no known edge type)."""
    ids = list(dict.fromkeys(str(i) for i in record_ids or () if i))
    out_types, in_types = person_edge_directions(edge_types)
    if not org_id or not ids or not (out_types or in_types):
        return None
    return ids, out_types, in_types, (fragment or "").lower()


_FULL_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s.]+")


def is_full_address(text: str) -> bool:
    """Whether ``text`` is one whole email address, not a fragment such as "@acme" or "acme.com"."""
    return _FULL_ADDRESS.fullmatch(text) is not None


def check_window_mode(
    refs: list[dict[str, Any]], *, offset: int, any_order: bool, by_key: bool = False, listed: bool = False,
) -> None:
    """The window modes of ``get_permitted_entity_records`` the stores serve alike: ``any_order`` and ``by_key`` start
    at offset 0 and exclude each other, ``by_key`` pages person refs only, and ``listed`` takes person refs in one of
    those two windows only.

    Raises:
        ValueError: any other combination.
    """
    if (any_order or by_key) and offset:
        raise ValueError("an any-order or by-key window starts at offset 0")
    if any_order and by_key:
        raise ValueError("any_order and by_key exclude each other")
    if by_key and any(ref.get("type") != PERSON_ENTITY_TYPE for ref in refs):
        raise ValueError("a by-key window pages person refs only")
    if listed and (not (any_order or by_key) or any(ref.get("type") != PERSON_ENTITY_TYPE for ref in refs)):
        raise ValueError("listed records are read for person refs in an any-order or by-key window only")


def person_query_ref(ref: dict[str, Any]) -> dict[str, Any]:
    """The person fields of a ``person`` ref as a candidate query reads them:
    its user and person node ids, and its edge types kept to the person
    allow-list. A role is one edge type whichever way a connector stored it,
    so each named type is matched in both directions: Record->person
    ``outTypes`` and person->Record ``inTypes`` carry the same list. The far
    end must be a users or people node, which keeps a record group's
    MENTIONED_IN out. A ref naming neither key (a person entity from search)
    links by every person relation."""
    if "userIds" not in ref and "personIds" not in ref:
        # A person entity from search: its id is a member's or an outsider's node, whichever holds it. A
        # listing that knows which passes the lists, so a member and an outsider sharing an id stay apart.
        user_ids = person_ids = [str(ref["id"])] if ref.get("id") else []
    else:
        person_ids = list(dict.fromkeys(str(i) for i in ref.get("personIds") or () if i))
        user_ids = list(dict.fromkeys(str(i) for i in ref.get("userIds") or ([] if person_ids else [ref.get("id")]) if i))
    if "outTypes" not in ref and "inTypes" not in ref:
        edge_types = list(_PERSON_EDGES)
    else:
        named = {*(ref.get("outTypes") or ()), *(ref.get("inTypes") or ())}
        edge_types = [t for t in _PERSON_EDGES if t in named]
    return {
        "userIds": user_ids,
        "personIds": person_ids,
        "outTypes": edge_types,
        "inTypes": list(edge_types),
        # The ``by_key`` cursor of ``get_permitted_entity_records``, only when given.
        **({"after": str(ref["after"])} if ref.get("after") else {}),
    }


# The ids one ``get_record_ids_matching`` call may test.
RECORDS_MATCHING_MAX_IDS = 100


def check_records_matching_ids(record_ids: Sequence[str]) -> list[str]:
    """The distinct non-empty ids of a ``get_record_ids_matching`` call; more than the cap is the caller's error."""
    ids = list(dict.fromkeys(str(i) for i in record_ids if i))
    if len(ids) > RECORDS_MATCHING_MAX_IDS:
        raise ValueError(f"at most {RECORDS_MATCHING_MAX_IDS} record ids per call")
    return ids


def kh_author_edges() -> list[str]:
    """The edge types behind the Knowledge listing's Author facet, from the role registry."""
    from app.modules.retrieval.person_roles import AUTHOR_FACET_ROLES, edge_types_for
    return edge_types_for(AUTHOR_FACET_ROLES)


def kh_modifier_edges() -> list[str]:
    """The edge types behind the Knowledge listing's Last modified by facet, from the role registry."""
    from app.modules.retrieval.person_roles import (
        LAST_MODIFIED_FACET_ROLES,
        edge_types_for,
    )
    return edge_types_for(LAST_MODIFIED_FACET_ROLES)


def _kh_distinct_ids(filters: dict[str, Any] | None, key: str) -> list[str]:
    return list(dict.fromkeys(str(i) for i in (filters or {}).get(key) or () if i))


def kh_author_ids(filters: dict[str, Any] | None) -> list[str]:
    """The listing's ``author_ids`` filter as distinct non-empty strings, in the order given."""
    return _kh_distinct_ids(filters, "author_ids")


def kh_modifier_ids(filters: dict[str, Any] | None) -> list[str]:
    """The listing's ``modifier_ids`` filter as distinct non-empty strings, in the order given."""
    return _kh_distinct_ids(filters, "modifier_ids")


def _facet_people(ids: Sequence[str], edges: list[str]) -> list[dict[str, Any]]:
    ids = [str(i) for i in ids if i]
    return [{"userIds": ids, "personIds": ids, "outTypes": edges, "inTypes": []}]


def author_people(author_ids: Sequence[str]) -> list[dict[str, Any]]:
    """``author_ids`` as one people clause (``get_record_ids_matching``): an Author-facet edge to any of them, as a
    user or as a person node."""
    return _facet_people(author_ids, kh_author_edges())


def modifier_people(modifier_ids: Sequence[str]) -> list[dict[str, Any]]:
    """``modifier_ids`` as one people clause: a Last modified by edge to any of them, as a user or a person node."""
    return _facet_people(modifier_ids, kh_modifier_edges())


def people_param(people: Sequence[dict[str, Any]] | None) -> list[dict[str, list[str]]]:
    """Person refs (one per clause) as the stores' people predicates read them: user and person ids, edge types."""
    return [person_query_ref(ref) for ref in people or ()]


def within_param(within: list[dict[str, list[str]]] | None) -> list[dict[str, list[str]]] | None:
    """Scopes for a candidate query's ``within`` bind variable: each
    ``{"apps", "groups", "records"}`` with every key present and only string
    ids, or None when there is no limit. An empty list is a limit too; it is
    kept as one empty scope, so it admits nothing instead of everything."""
    if within is None:
        return None
    scopes = [
        {key: [str(i) for i in (scope.get(key) or []) if i] for key in ("apps", "groups", "records")}
        for scope in within
    ]
    return scopes or [{"apps": [], "groups": [], "records": []}]


def dedupe_agents_by_id(rows: Optional[List[Dict[str, Any]]]) -> List[str]:
    """
    Collapse a list of ``{agentId, agentName}`` rows into a list of agent names,
    deduped by ``agentId``.

    Used by ``check_toolset_instance_in_use`` on both Arango and Neo4j providers. Dedupe must happen by id, not by name —
    two distinct agents can legitimately share a display name, and collapsing
    them would under-report the true blocker count in 409 messages.

    Order is preserved: the first occurrence of each ``agentId`` keeps its
    position in the output.

    Args:
        rows: Result rows, each expected to have ``agentId`` and ``agentName``.
              ``None``, empty list, and non-dict entries are tolerated.

    Returns:
        List of agent names (with duplicates allowed for distinct ids).
    """
    if not rows:
        return []

    seen_ids: set = set()
    names: List[str] = []
    for r in rows:
        if not r or not isinstance(r, dict):
            continue
        aid = r.get("agentId")
        if aid and aid not in seen_ids:
            seen_ids.add(aid)
            names.append(r.get("agentName", "Unknown"))
    return names


def agents_using_by_id(rows: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The agents ``check_connector_in_use`` answers, from its rows: one per agent id, first occurrence first."""
    agents: dict[str, dict[str, Any]] = {}
    for r in rows or []:
        aid = r.get("agentId") if isinstance(r, dict) else None
        if aid:
            agents.setdefault(str(aid), {
                "id": str(aid),
                "name": str(r.get("agentName") or "Unknown"),
                "createdBy": r.get("createdBy"),
                "isServiceAccount": r.get("isServiceAccount") is True,
                "serviceAccountUserId": r.get("serviceAccountUserId"),
            })
    return list(agents.values())


def agent_refs_by_id(rows: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """``{agentId, agentName}`` rows as ``{"id", "name"}`` references, one per agent id, first occurrence first."""
    seen: set[str] = set()
    refs: list[dict[str, str]] = []
    for r in rows or []:
        aid = r.get("agentId") if isinstance(r, dict) else None
        if aid and aid not in seen:
            seen.add(aid)
            refs.append({"id": str(aid), "name": str(r.get("agentName") or "")})
    return refs


# Record-node status fields a query may select on (interpolated, so only these names).
RECORD_STATUS_FIELDS = frozenset({"indexingStatus", "parsingStatus", "extractionStatus"})


def record_status_field(name: str) -> str:
    if name not in RECORD_STATUS_FIELDS:
        raise ValueError(f"not a record status field: {name!r}")
    return name


# Statuses whose stored ``reason`` the stats group by, so people see why
# records are not searchable. Reasons are the fixed sentences of
# app.utils.user_errors, so the groups stay few.
STATS_REASONED_STATUSES = (
    "FAILED",
    "AUTO_INDEX_OFF",
    "FILE_TYPE_NOT_SUPPORTED",
    "EMPTY",
    "ENABLE_MULTIMODAL_MODELS",
    "SKIPPED",
    "PAUSED",
    "PASSWORD_PROTECTED",
)
STATS_REASON_GROUPS = 20


def file_extension_key(extension: object) -> str:
    """A stored file extension as the knowledge-base duplicate-name check compares it: no leading dot, lower case,
    "" for none. A file's name is stored without its extension, and some extensions share a MIME type (.ts and .tsx,
    .c and .h), so name and MIME type alone would call two different files one."""
    return str(extension or "").lstrip(".").lower()


def build_connector_stats_response(
    rows: List[Dict[str, Any]],
    statuses: List[str],
    org_id: str,
    connector_id: str,
    origin: str = "CONNECTOR",
    reasons: list[dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """
    Build connector stats response from aggregated query rows.

    Used by both ArangoDB and Neo4j providers to process
    get_connector_stats query results.

    Args:
        rows: Query results with recordType, indexingStatus, extractionStatus,
            entitiesStatus (the record's ``entities`` stage state on its current
            revision; absent or None when it has none), cnt
        statuses: List of valid indexing status values
        org_id: Organization ID
        connector_id: Connector ID
        origin: Origin type ("CONNECTOR" or "COLLECTION"), defaults to "CONNECTOR"
        reasons: indexingStatus, reason, cnt rows to group ``byReason`` by, for
            counts that keep no reason (PostgreSQL's stored counts); None: each row's own.

    Returns:
        Formatted stats response dictionary
    """
    indexing_status_counts = {s: 0 for s in statuses}
    extraction_status_counts = dict.fromkeys(statuses, 0)
    entities_status_counts = dict.fromkeys(statuses, 0)
    record_type_counts: Dict[str, Dict[str, Any]] = {}
    by_reason: dict[tuple, int] = {}
    total = 0

    for row in rows:
        cnt = row.get("cnt", 0)
        total += cnt
        st = row.get("indexingStatus")
        if st in STATS_REASONED_STATUSES and reasons is None:
            by_reason[(st, row.get("reason"))] = by_reason.get((st, row.get("reason")), 0) + cnt
        if st in indexing_status_counts:
            indexing_status_counts[st] += cnt
        ex = row.get("extractionStatus")
        if ex in extraction_status_counts:
            extraction_status_counts[ex] += cnt
        en = row.get("entitiesStatus")
        if en in entities_status_counts:
            entities_status_counts[en] += cnt
        rt = row.get("recordType")
        if rt:
            if rt not in record_type_counts:
                record_type_counts[rt] = {
                    "recordType": rt,
                    "total": 0,
                    "indexingStatus": {s: 0 for s in statuses},
                    "extractionStatus": dict.fromkeys(statuses, 0),
                    "entitiesStatus": dict.fromkeys(statuses, 0),
                }
            record_type_counts[rt]["total"] += cnt
            if st in statuses:
                record_type_counts[rt]["indexingStatus"][st] += cnt
            if ex in statuses:
                record_type_counts[rt]["extractionStatus"][ex] += cnt
            if en in statuses:
                record_type_counts[rt]["entitiesStatus"][en] += cnt

    for row in reasons or []:
        st = row.get("indexingStatus")
        if st in STATS_REASONED_STATUSES:
            by_reason[(st, row.get("reason"))] = by_reason.get((st, row.get("reason")), 0) + row.get("cnt", 0)

    return {
        "orgId": org_id,
        "connectorId": connector_id,
        "origin": origin,
        "stats": {
            "total": total,
            "indexingStatus": indexing_status_counts,
            "extractionStatus": extraction_status_counts,
            "entitiesStatus": entities_status_counts,
        },
        "byRecordType": list(record_type_counts.values()),
        # Why records are not searchable, largest groups first.
        "byReason": [
            {"indexingStatus": st, "reason": reason, "count": count}
            for (st, reason), count in sorted(by_reason.items(), key=lambda item: -item[1])[:STATS_REASON_GROUPS]
        ],
    }


# Trash writes go in pages of this many keys, one statement each: the ArangoDB
# mark (inside one stream transaction) and restores.
SOFT_DELETE_CHUNK = 1000

# Cleared when a record leaves the trash; ``isDeleted`` is set to false instead.
TRASH_STATE_FIELDS = (
    "deletedAtTimestamp",
    "deleteSource",
    "deleteBatchId",
    "deletedByUserId",
    "purgeAttempts",
    "purgeLastError",
    "purgeLastFailedAt",
    "trashedExternalRecordId",
)

# Record fields a write to an existing record never changes. ``createdAtTimestamp`` is when PipesHub first stored the
# record; ``incarnationId`` names the life of the record's vertex and changes only in ``restore_records``. Both are written when
# the vertex is inserted. Insert-only applies to the ``records`` collection, not to its type documents or any other collection.
INSERT_ONLY_RECORD_FIELDS = ("createdAtTimestamp", "incarnationId")

# Trash state is written only by the trash API and ``restore_records``: an upsert onto an existing record leaves it alone
# (it would otherwise untrash a record without the incarnation reset a restore gives).
RECORD_UPDATE_DROPPED_FIELDS = (*INSERT_ONLY_RECORD_FIELDS, "isDeleted", *TRASH_STATE_FIELDS)


def _env_on(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def record_created_at_insert_only() -> bool:
    """``RECORD_CREATED_AT_INSERT_ONLY`` (default on): the stores keep a record's stored ``createdAtTimestamp``. It adds no
    field, so an older process cannot refuse it; off restores the merge-everything write."""
    return _env_on("RECORD_CREATED_AT_INSERT_ONLY", "true")


def record_incarnation_write() -> bool:
    """``RECORD_INCARNATION_WRITE`` (default off in the release that adds ``incarnationId``): the store mints the id at
    insert, ``restore_records`` resets it, and the orphan guard compares it. A process on an older closed ArangoDB record schema
    refuses a record carrying a field it does not know, so the field is accepted by the schema first and written one release later."""
    return _env_on("RECORD_INCARNATION_WRITE", "false")


def new_incarnation_id() -> str:
    return uuid.uuid4().hex


def positive_min(stored: Any, incoming: Any) -> Any:  # noqa: ANN401
    """The earlier of two timestamps, ignoring any that is not a positive number (a parser that returns 0 must not freeze 1970)."""
    ok = [v for v in (stored, incoming) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0]
    return min(ok) if ok else stored


def record_update_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """The part of a record document an upsert may write onto an existing record."""
    if not record_created_at_insert_only():
        # the older merge-everything write, except that an update never writes the incarnation id: only an insert and a restore do
        return {k: v for k, v in doc.items() if k != "incarnationId"}
    return {k: v for k, v in doc.items() if k not in RECORD_UPDATE_DROPPED_FIELDS}


def merge_same_id_record_docs(earlier: dict[str, Any], later: dict[str, Any]) -> dict[str, Any]:
    """Two documents written for one new record in one batch, as one: the later row wins for every key, except
    ``createdAtTimestamp``, which is the earliest positive value given (the rule a placeholder's promotion uses). The same on every store."""
    merged = {**earlier, **later}
    if "createdAtTimestamp" in earlier and "createdAtTimestamp" in later:
        merged["createdAtTimestamp"] = positive_min(earlier["createdAtTimestamp"], later["createdAtTimestamp"])
    return merged


def collapse_repeated_records(records: list[Any]) -> list[Any]:
    """The records of one ``batch_upsert_records`` call with each id once, by the rule every store applies to repeated ids: the last row
    is the record written (its type, so its type document and edge are written once, and its fields), with ``createdAtTimestamp`` the
    earliest positive value any row gave and a promotion mark if any row had one. Order follows each id's first appearance."""
    if not record_created_at_insert_only():
        return records                  # the switch restores the older write: rows are written as given, in order
    ids = [getattr(record, "id", None) for record in records]
    if None in ids or len(set(ids)) == len(ids):
        return records
    groups: dict[Any, list[Any]] = {}
    for record in records:
        groups.setdefault(record.id, []).append(record)          # one pass; a dict keeps each id's first appearance first
    out: list[Any] = []
    for rows in groups.values():
        merged = rows[-1].model_copy()
        dates = [r.created_at for r in rows if isinstance(r.created_at, int) and r.created_at > 0]
        merged.created_at = min(dates) if dates else rows[-1].created_at
        merged._promotes_stub = any(r._promotes_stub for r in rows)
        merged._known_new = all(r._known_new for r in rows)
        out.append(merged)
    return out


def record_insert_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """The document written when the vertex does not exist: the caller's, without any incarnation id it carries, and with a freshly
    minted one when ``RECORD_INCARNATION_WRITE`` is on. A carried id (a copy from a stored or deleted record) never starts a vertex.

    With ``RECORD_CREATED_AT_INSERT_ONLY`` off nothing is minted on any store: that switch restores the older write, which knew no
    incarnation id, so the older and the newer behaviour never both stand for a record."""
    out = {k: v for k, v in doc.items() if k != "incarnationId"} if "incarnationId" in doc else doc
    if record_incarnation_write() and record_created_at_insert_only():
        return {**out, "incarnationId": new_incarnation_id()}
    return out


# Bookkeeping the services keep on a stored record for their own use: the trash
# state (the record endpoint refuses a trashed record, and a restore clears it),
# when a rate-limit wait began, the stranded sweep's re-sends, the record processing diagnostics
# (`firstQueuedAt`, `failedAt`, `indexingAttempts`, `pageCount`) and the duplicate
# taxonomy copy, the mark a push leaves for indexing, and the projected property values with their controls
# (`recordProps`, `propsSet`, `propsGen`, `propsSrc`, `propsVer`; on Neo4j the values are flat `p_<name>` keys,
# dropped by `api_record` too). No client reads them, and the record endpoint's response
# schema rejects fields it does not list, so the endpoint leaves these out.
# `deletedByUserId` predates the trash and is documented, so it stays in.
INTERNAL_RECORD_FIELDS = frozenset({
    "authorsPartial",       # whether the record query reads a chat record's authors as a lower bound; no client reads it
    "commenterCount",       # the record query compares it with the commenter edges; no client reads it
    "commentersPartial",    # whether the record query reads the record's commenters as a lower bound; no client reads it
    "linkKeysDigest",       # link keys: what the record lives at and refers to, and a probe still joining its referrers
    "linkRefsDigest",
    "linksJoinPending",
    "waitingMarker",         # the waiting marker the ArangoDB provider keeps on a record (WAITING_MARKER_FIELD)
    "deferralPending",      # the stranded sweep's seeks are keyed on these two: a wait that is pending, an upload it may re-send
    "strandRepublish",
    "incarnationId",
    "deletedAtTimestamp",
    "deleteSource",
    "deleteBatchId",
    "purgeAttempts",
    "purgeLastError",
    "purgeLastFailedAt",
    "trashedExternalRecordId",
    "rateLimitedSince",
    "deferredUntilMs",
    "rateLimitedSinceMs",
    "refreshIntentId",
    "refreshIntentAtMs",
    "refreshDoneId",
    "lastRepublishedAt",
    "republishCount",
    "firstQueuedAt",
    "rebuildClaimToken",
    "failedAt",
    "indexingAttempts",
    "pageCount",
    "indexedMd5",
    "ocrLayerDocumentId",
    "ocrLayerRev",
    "pendingTaxonomyRefs",
    "duplicateReconcilePending",
    "duplicateReconcileAttempts",
    "extractionDeferred",
    "duplicateReconcileDueAt",
    "duplicateReconcileToken",
    "classifyOwed",
    "entitiesOwed",
    "classifyOwedDueAt",
    "entitiesOwedDueAt",
    "owedSince",
    "pushOrigin",
    "recordProps",
    "propsSet",
    "propsGen",
    "propsSrc",
    "propsVer",
    "pendingVirtualRecordId",
    "indexedRevisionId",
    "indexedParser",
    "indexedParserAt",
    "indexedParserVrid",
    "indexedParserSource",
    "embedVrid",
    "embedRev",
    "embedKey",
    "embedDigest",
    "embedTotal",
    "embedDeliveryId",
    "embedStartedMs",
    "embedSeconds",
    "embedUncounted",
    "embedDone",
    "pendingVersionRunId",
    "sourceVersionRevisionId",   # the revision a version time was read for, and the marker of a read still owed
    "sourceVersionPendingAt",
    "statedDocumentDateBy",      # who stated a knowledge-base document date: kept for the record, never answered to readers
    "statedDocumentTimestamp",   # a stored date-only value: answered as its YYYY-MM-DD day instead (DATE_ONLY_FIELDS)
    # claim maps hold every field the source sent, some under field grants the reader may lack: values reach a
    # reader only through the record query planner, per visible key
    "sourceAttributes",
    "extractedAttributes",
    "valuesAsOf",
    "sourceVersion",
    "attrRev",
    "changedAt",
    # resolved values on a Neo4j record node (attr_rev.RESOLVED_VALUE_PROPERTIES): restricted values, by attribute key
    "rv_kw",
    "rv_nk",
    "rv_nv",
    "rv_dk",
    "rv_dv",
    "rv_unknown",
    "rv_draft",
    "rv_extracted",
    "rv_corrected",
    "rvFence",
    "rvHash",
})

#: A projected property value on a Neo4j record node (``p_<name>``); never part of a record the API returns.
_PROJECTED_PROPERTY_KEY = re.compile(r"^p_[a-zA-Z0-9_]{1,64}$")


def api_record(record: dict[str, Any], *, keep: Collection[str] = ()) -> dict[str, Any]:
    """The stored record as the record endpoint returns it, without ``INTERNAL_RECORD_FIELDS``.

    ``keep`` names fields a response documents although they are internal elsewhere (the trash
    fields on the record update response); only those are left in. Its source metadata fields are those
    a reader is shown (``SourceMetadataReader.shown_fields``, for the record's own org).
    """
    out = {
        key: value for key, value in record.items()
        if (key not in INTERNAL_RECORD_FIELDS or key in keep) and not _PROJECTED_PROPERTY_KEY.match(key)
    }
    if out.get("editionFields"):
        # Imported here: every store imports this module early, before the record models and the readers they load.
        from app.connectors.core.base.source_metadata import shown_edition_fields
        from app.core.org_context import org_of
        from app.models.entities import EDITION_FIELDS_KEY, clean_edition_fields

        fields = clean_edition_fields(out[EDITION_FIELDS_KEY])
        if (shown := shown_edition_fields(fields, org_of(record))) != fields:
            out[EDITION_FIELDS_KEY] = shown
    # A date-only value is answered as its day, formatted in UTC here at the edge, never as the stored epoch ms.
    for field in DATE_ONLY_FIELDS:
        if (ms := stated_day_ms(record.get(field))) is not None:
            out[date_only_api_name(field)] = iso_day(ms)
    # A version time is answered only while it is valid for the content held: never one read for another revision.
    if SOURCE_VERSION_TIME_FIELD in out:
        served = served_version_time(record)
        if served is None:
            del out[SOURCE_VERSION_TIME_FIELD]
        else:
            out[SOURCE_VERSION_TIME_FIELD] = served
    return out


def api_records(records: list[object] | dict[str, object]) -> list[object] | dict[str, object]:
    """``api_record`` over a list of stored records, or over the values of a map of them."""
    if isinstance(records, dict):
        return {key: api_record(value) if isinstance(value, dict) else value for key, value in records.items()}
    return [api_record(value) if isinstance(value, dict) else value for value in records]


async def _source_metadata_ready(records: Iterable[object]) -> None:
    """``prepare_shown_fields``, imported late as in ``api_record``."""
    from app.connectors.core.base.source_metadata import prepare_shown_fields

    await prepare_shown_fields(records)


async def shown_api_record(record: dict[str, Any], *, keep: Collection[str] = ()) -> dict[str, Any]:
    """``api_record`` for a response: the reader is ready for the record's org before it is asked what to show."""
    await _source_metadata_ready((record,))
    return api_record(record, keep=keep)


async def shown_api_records(records: list[object] | dict[str, object]) -> list[object] | dict[str, object]:
    """``api_records`` for a response, the reader ready for every org the records name."""
    await _source_metadata_ready(records.values() if isinstance(records, dict) else records)
    return api_records(records)


# A Recently deleted row for a multi-select delete names this many of its other items.
TRASH_LIST_OTHER_ROOT_NAMES = 3

# Unique per record and never a source id, so no sync or move can land on it.
TRASHED_EXTERNAL_ID_PREFIX = "trashed:"

# Stamped on a file in the same write that restores it from the trash. With the
# file still NOT_STARTED it means the re-index its lost vectors need was never
# taken up, which a retried restore and the stranded sweep both act on.
RESTORED_AT_FIELD = "restoredAtTimestamp"

# ArangoDB has no partial index, so the sweep's due seek there is an index whose leading fields are equalities on org, connector, status and this flag: true while a record waits
# (QUEUED or NOT_STARTED), null otherwise. The seek then orders on the record's own queue time (queuedAtTimestamp). It is derived from the status by the provider on every write that
# carries one, never by a caller. A flag and not a copy of the queue time: a copy would have to follow every write of the time.
WAITING_MARKER_FIELD = "waitingMarker"


def waiting_marked(collection: str, fields: dict[str, Any]) -> dict[str, Any]:
    """``fields`` with the waiting marker of a record write that carries ``indexingStatus``: true for a status the stranded sweep reads, ``None`` for any other,
    and without the store-set ``attrRev``/``changedAt`` of a record. Other collections and writes without a status are returned as given."""
    if collection == "records":
        # Every ArangoDB record write passes here; a document read and written back would carry the attrRev it was read
        # at, which the store's computed value would count on from (attr_rev.py).
        fields = without_store_set(fields)
    status = fields.get("indexingStatus")
    if collection != "records" or not isinstance(status, str):
        return fields
    if status not in ("QUEUED", "NOT_STARTED"):         # the statuses of WAITING_RECORD_STATUSES (the interface module imports this one)
        return {**fields, WAITING_MARKER_FIELD: None}
    return {**fields, WAITING_MARKER_FIELD: True}


# True on an upload the stranded sweep may re-send (a restored file, a pushed record, a replaced file): the sweep's seek of such uploads is keyed on it, so an upload
# that cannot be re-sent is never read. Written by the writers that make an upload eligible (a restore, a push, a replaced file) and by the backfill.
STRAND_REPUBLISH_FIELD = "strandRepublish"


def restore_items(
    restores: list[dict[str, Any]], connector_id: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """``restore_records`` items as ``{id, set}``, and the ``{id, ext}`` external ids they take back."""
    items: list[dict[str, Any]] = []
    reclaims: list[dict[str, str]] = []
    for item in restores:
        # the trash state is cleared by the restore: a caller's value for it is not written back over the clearing
        fields = {k: v for k, v in dict(item.get("set") or {}).items() if k != "isDeleted" and k not in TRASH_STATE_FIELDS}
        if external_id := item.get("reclaimExternalRecordId"):
            fields["externalRecordId"] = external_id
            reclaims.append({"id": item["id"], "ext": external_id})
        if record_incarnation_write():
            # every restore from the trash starts a new incarnation: a run that
            # began before it serves a deleted incarnation. Written in the restore's own statement, never through an upsert.
            fields["incarnationId"] = new_incarnation_id()
        items.append({"id": item["id"], "set": fields})
    if reclaims and not connector_id:
        raise ValueError("restore_records needs connector_id to take an external id back")
    return items, reclaims


def counted_in_stats(record: dict[str, Any]) -> bool:
    """Whether the connector's record counts take in this stored record: the filter of ``get_connector_stats``.

    The delete methods say it of every record they remove, so a sync can count what left those counts. A removal
    also reaches folders, internal records (a table's columns) and records already in the trash, which the counts
    never held."""
    return not (
        record.get("isInternal") or record.get("isPlaceholder") or record.get("isDeleted")
        or (record.get("mimeType") or "") in FOLDER_MIME_TYPES
    )


def empty_soft_delete_result(batch_id: str) -> dict[str, Any]:
    return soft_delete_result([], [], [], batch_id)


def soft_delete_result(
    requested: list[str],
    root_keys: list[str],
    marked: list[dict[str, Any]],
    batch_id: str,
) -> dict[str, Any]:
    """The ``soft_delete_records`` result, the same on both providers."""
    roots = set(root_keys)
    failed = [
        {"record_id": rid, "reason": "Not found, already deleted, or outside this connector"}
        for rid in requested
        if rid not in roots
    ]
    vrids = list(dict.fromkeys(m["vrid"] for m in marked if m.get("vrid")))
    org_ids = {m.get("orgId") for m in marked if m.get("orgId")}
    return {
        "success": True,
        "soft_deleted_records": [
            {"record_id": m["id"], "name": m.get("name") or "Unknown", "virtual_record_id": m.get("vrid"),
             "counted": counted_in_stats(m)}
            for m in marked
        ],
        "failed_records": failed,
        "total_requested": len(requested),
        "successfully_deleted": len(roots),
        "failed_count": len(failed),
        "virtual_record_ids": vrids,
        "org_id": next(iter(org_ids)) if len(org_ids) == 1 else None,
        "batch_id": batch_id,
    }


def soft_delete_request_result(record_id: str, record: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Shape a ``soft_delete_records`` result like the hard ``delete_record`` result."""
    if not result.get("successfully_deleted"):
        return {"success": False, "code": 404, "reason": f"Record not found: {record_id}"}
    connector_name = record.get("connectorName")
    is_kb = record.get("origin") == "UPLOAD" or connector_name == Connectors.KNOWLEDGE_BASE.value
    return {
        "success": True,
        "record_id": record_id,
        "connector": connector_name,
        "isKb": is_kb,
        "connectorId": record.get("connectorId"),
        "orgId": record.get("orgId"),
        "softDeleted": True,
        "batchId": result.get("batch_id"),
        "softDeletedRecords": result.get("soft_deleted_records", []),
        "virtualRecordIds": result.get("virtual_record_ids", []),
        "eventData": None,
    }


_STORAGE_DOCUMENT_ID = re.compile(r"^[0-9a-f]{24}$", re.IGNORECASE)


def uploaded_document_id(record: Dict[str, Any], type_doc: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The storage document holding an uploaded file's original bytes, or None.

    A knowledge-base upload keeps its file in a storage document of its own,
    named by the record's externalRecordId. Folders are uploads too but hold no
    file, and other origins use externalRecordId for the source system's id.
    """
    if record.get("origin") != OriginTypes.UPLOAD.value:
        return None
    if (type_doc or {}).get("isFile") is False:
        return None
    document_id = record.get("externalRecordId")
    if isinstance(document_id, str) and _STORAGE_DOCUMENT_ID.match(document_id):
        return document_id
    return None


def is_storage_document_id(value: object) -> bool:
    return isinstance(value, str) and _STORAGE_DOCUMENT_ID.match(value) is not None


def trash_purge_row(
    key: str, record: dict[str, Any], type_doc: dict[str, Any] | None, delete_payload: dict[str, Any]
) -> dict[str, Any]:
    """What the purge needs about one record in the trash, the same on both stores.

    ``deleteRecordPayload`` is the hard delete's own ``deleteRecord`` payload, so
    indexing cleans a purged record exactly as it cleans a deleted one.
    """
    type_doc = type_doc or {}
    return {
        "id": key,
        "orgId": record.get("orgId"),
        "connectorId": record.get("connectorId"),
        "connectorName": record.get("connectorName"),
        "origin": record.get("origin"),
        "deletedAtTimestamp": record.get("deletedAtTimestamp"),
        "virtualRecordId": record.get("virtualRecordId"),
        "storageDocumentId": record.get("storageDocumentId"),
        "filePath": type_doc.get("path"),
        "uploadDocumentId": uploaded_document_id(record, type_doc),
        "deleteRecordPayload": {
            **delete_payload,
            "connectorName": record.get("connectorName"),
            "origin": record.get("origin"),
        },
    }


def cleans_taxonomy_points(record: dict[str, Any]) -> bool:
    """Whether a deleted record's ``deleteRecord`` names its taxonomy entities
    (``taxonomyRefs``): a knowledge-base record with vectors. Connector records
    are left out: their deletes do not clean taxonomy points yet."""
    return bool(record.get("virtualRecordId")) and (
        record.get("origin") == OriginTypes.UPLOAD.value
        or record.get("connectorName") == Connectors.KNOWLEDGE_BASE.value
    )


def taxonomy_refs_from_links(links: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, str]]]:
    """``{record key: [{"id", "type"}]}`` from the rows of ``get_record_taxonomy_links``, deduplicated per record."""
    refs: dict[str, list[dict[str, str]]] = {}
    for link in links:
        entity_type = TAXONOMY_ENTITY_TYPE_BY_COLLECTION.get(link.get("collection"))
        record_key, entity_id = link.get("recordId"), link.get("entityId")
        if not entity_type or not record_key or not entity_id:
            continue
        ref = {"id": str(entity_id), "type": entity_type}
        bucket = refs.setdefault(str(record_key), [])
        if ref not in bucket:
            bucket.append(ref)
    return refs


async def record_taxonomy_refs(
    graph: "IGraphDBProvider", record_keys: Iterable[str], logger: Logger, *, transaction: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """The taxonomy entities each record links to, as ``{record key: [{"id",
    "type"}]}``, read before a delete removes the edges so the indexing service
    can then delete the entity points no other record reaches
    (``EntityVectorStore.delete_unreached_entities``).

    A failed read returns ``{}``: the delete must not fail over a cleanup, and
    without refs the points stay as they always did. ``transaction``: the
    caller's open one, read in it instead of on a second connection.
    """
    keys = list(dict.fromkeys(str(key) for key in record_keys if key))
    if not keys:
        return {}
    try:
        scope = {"transaction": transaction} if transaction else {}
        links = await graph.get_record_taxonomy_links(keys, include_departments=True, **scope)
    except Exception as exc:
        logger.warning(
            "Could not read the taxonomy links of %d deleted record(s); their entity points stay: %s",
            len(keys), error_text(exc),
        )
        return {}
    return taxonomy_refs_from_links(links)


async def deleted_record_taxonomy_refs(
    graph: "IGraphDBProvider", records: Iterable[dict[str, Any]], logger: Logger, *, transaction: str | None = None,
) -> dict[str, list[dict[str, str]]]:
    """``record_taxonomy_refs`` for the records in ``records`` that
    ``cleans_taxonomy_points``, keyed by ``_key`` (ArangoDB) or ``id`` (Neo4j)."""
    return await record_taxonomy_refs(
        graph,
        [record.get("_key") or record.get("id") for record in records if cleans_taxonomy_points(record)],
        logger,
        transaction=transaction,
    )


def jira_issue_browse_url_regex(issue_key: str) -> str:
    """A regex matching the webUrl of exactly the ticket ``issue_key``: Jira's ``/browse/<key>`` or Linear's
    ``/issue/<key>``, which its title may follow.

    The key must end the URL or be followed by ``/``, ``?`` or ``#``, so ENG-1
    does not match ENG-12. The leading ``.*`` and trailing ``$`` make it mean
    the same under Neo4j's whole-string ``=~`` and Arango's substring REGEX_TEST.
    """
    return f".*/(?:browse|issue)/{re.escape(issue_key)}(?:[/?#].*)?$"


async def app_linking_orgs(
    graph_provider: "IGraphDBProvider", app_id: str, *, raise_on_error: bool = True
) -> list[str]:
    """The orgs whose org-app edge leads to the app, each once, in the store's order.

    Neo4j returns a bare id in ``from_id``; Arango a document handle in ``_from`` ("organizations/<key>"). A store that
    scopes reads by org tells only the bound org's edge. ``raise_on_error=False`` answers a failed read with no org.
    """
    node_id = f"{CollectionNames.APPS.value}/{app_id}"
    # Only passed when set, so the default call is unchanged for every caller and test double.
    if raise_on_error:
        edges = await graph_provider.get_edges_to_node(node_id, CollectionNames.ORG_APP_RELATION.value, raise_on_error=True)
    else:
        edges = await graph_provider.get_edges_to_node(node_id, CollectionNames.ORG_APP_RELATION.value)
    sources = [e.get("from_id") or e.get("_from") for e in edges or [] if isinstance(e, dict)]
    return list(dict.fromkeys(str(source).rsplit("/", 1)[-1] for source in sources if source))


async def org_id_from_app_edge(
    graph_provider: "IGraphDBProvider", app_id: str, *, raise_on_error: bool = False
) -> str | None:
    """The org an app that stores no ``orgId`` belongs to: the one org that links it, None when none or several do.

    ``raise_on_error=True`` raises a failed edge read instead of answering None.
    """
    orgs = await app_linking_orgs(graph_provider, app_id, raise_on_error=raise_on_error)
    return orgs[0] if len(orgs) == 1 else None


#: The ``orgId`` of an app whose organisation is not certain: no organisation has it, so the app is in nobody's list and
#: nobody runs or deletes it. An operator who knows the owner writes the owner's id instead.
NOBODYS_ORG = "nobody"


async def run_org_from_app_edge(graph_provider: "IGraphDBProvider", app_id: str) -> str | None:
    """The org a schedule, a sync or a settings upgrade of an app that stores no ``orgId`` runs under: the one that links
    it. None when none does and ``NOBODYS_ORG`` when several do: it runs for no org then. Raises a failed read."""
    orgs = await app_linking_orgs(graph_provider, app_id)
    return NOBODYS_ORG if len(orgs) > 1 else next(iter(orgs), None)


async def runs_for_org(graph_provider: "IGraphDBProvider", app_id: str, app: dict[str, Any], org_id: str) -> bool:
    """Whether the app is ``org_id``'s to sync: it names that org, or names none and that org alone links it. An app that no
    org links is nobody's to sync, though its delete may still be finished (``held_by_another_org``). Raises a failed read."""
    return (org_of(app) or await run_org_from_app_edge(graph_provider, app_id)) == org_id


async def held_by_another_org(graph_provider: "IGraphDBProvider", app_id: str, app: dict[str, Any], org_id: str) -> bool:
    """Whether the app is not ``org_id``'s to switch off or delete: it names another org, or it names none and another
    org links it. Asked by whatever does either for an org: a store that does not scope reads by org answers an app for
    any caller.

    An app that names no org and that no org links is not another's: a delete that stopped part way may have removed the
    link already. Raises when the links cannot be read, so nothing is deleted on a guess.
    """
    if owner := org_of(app):
        return owner != org_id
    return any(org != org_id for org in await app_linking_orgs(graph_provider, app_id))


def one_row_each(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Artifact rows, each with the user's edge it was found by, as one for each artifact. A user can have two edges onto
    one, and stores give them in no promised order: the row of an OWNER's edge counts before any other."""
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = str(row.get("id"))
        if key not in found or (row.get("permission") or {}).get("role") == "OWNER":
            found[key] = row
    return list(found.values())
