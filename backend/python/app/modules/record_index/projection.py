"""One record's document v2 and its resolved values, from one resolution of each of its keys.

The index document lets the index stores filter and count; the resolved values (``rv``) let the graph store do the
same exact aggregates over records it admits. Both are built here from the same ``resolve`` call per key, so the two
can never disagree on a value.

What goes in:

- core fields (status, priority, dates, ...), as the v1 document holds them; they are already on the graph node, so
  ``rv`` does not repeat them;
- every catalog key the record has a claim on, resolved: a value is written with the key in ``attr_present``; a key
  that cannot be trusted now (its values chunk is older than the record, a draft) is in ``attr_unknown``, never as a
  value or as a miss;
- a stale values chunk as one token (``values_pass.chunk_token``) in ``attr_unknown``: a key of that chunk the record
  has no claim on was absent when the chunk was read, which says nothing now. ``values_pass.key_is_unknown`` reads both;
- restricted values are written (every read gates them per field); a row-only key's value never is, anywhere; free
  text is searched, never filtered, so it is left out.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.modules.attributes.claims import (
    EXTRACTED_ATTRIBUTES,
    SOURCE_ATTRIBUTES,
    SOURCE_VERSION,
    decode_map,
)
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    ClaimMethod,
)
from app.modules.attributes.resolver import (
    ResolvedState,
    parse_extracted_claims,
    resolve,
)
from app.modules.attributes.values_pass import (
    MAX_VALUE_PASSES,
    chunk_is_current,
    chunk_token,
    connector_stale,
)
from app.modules.record_index.document import (
    _KIND_TYPE,
    CORE_FIELDS,
    MAX_VALUES_PER_ATTRIBUTE,
    BuildNotes,
    _Builder,
)
from app.modules.retrieval.record_query.evaluate import field_value
from app.services.graph_db.attr_rev import ATTR_REV, ResolvedValuesRow
from app.services.vector_db.record_index import (
    ATTR_DATE_FIELD,
    ATTR_KW_FIELD,
    ATTR_NUM_FIELD,
    DOC_HASH_FIELD,
    FENCE_FIELD,
    RECORD_INDEX_V2_SCHEMA_VERSION,
    TOMBSTONE_FIELD,
    IndexDocumentV2,
    empty_attribute_part,
    fence_of,
)
from harness_core.contracts.canonical_json import canonical_sha256

if TYPE_CHECKING:
    from app.modules.attributes.governance import Verdict

#: Fields left out of ``doc_hash``: they say which projection wrote the part, not what it holds, so an unchanged record
#: projected again at a new fence hashes alike.
_UNHASHED = frozenset({FENCE_FIELD, "attrRev", "projEpoch", DOC_HASH_FIELD})
#: The slot table is empty until the planner promotes keys to slots.
SLOT_GEN = 0
_COMPLETED = "COMPLETED"


#: The type node a record's core fields come from, by record type, and the row key ``field_value`` reads it under.
TYPE_ROWS: dict[str, tuple[str, str]] = {
    **dict.fromkeys(("TICKET", "CASE", "TASK"), (CollectionNames.TICKETS.value, "ticket")),
    **dict.fromkeys(("PROJECT", "RELEASE", "ITERATION"), (CollectionNames.PROJECTS.value, "project")),
    "PULL_REQUEST": (CollectionNames.PULLREQUESTS.value, "pullRequest"),
    "DEAL": (CollectionNames.DEALS.value, "deal"),
    **dict.fromkeys(("MAIL", "GROUP_MAIL"), (CollectionNames.MAILS.value, "mail")),
    "FILE": (CollectionNames.FILES.value, "file"),
}
# Stored name -> row name, where they differ; the row names are those ``get_record_query_rows`` returns.
_TYPE_FIELDS: dict[str, dict[str, str]] = {
    "ticket": {"status": "status", "sourceStatus": "sourceStatus", "priority": "priority",
               "resolvedAtTimestamp": "resolvedAt", "dueDateTimestamp": "dueAt", "stateCategory": "stateCategory",
               "type": "type", "labels": "labels", "milestone": "milestone", "fixVersions": "fixVersions",
               "components": "components", "iterations": "iterations", "iterationIds": "iterationIds",
               "storyPoints": "storyPoints"},
    "project": {"status": "status", "priority": "priority", "leadName": "leadName", "health": "health",
                "progress": "progress", "startDateTimestamp": "startAt", "targetDateTimestamp": "targetAt",
                "completedAtTimestamp": "completedAt", "stateCategory": "stateCategory"},
    # Not its labels, milestone or dates, which ``build_document`` leaves out of a pull request's document.
    "pullRequest": {"status": "status", "stateCategory": "stateCategory"},
    "deal": {"amount": "amount", "closeDate": "closeDate", "isWon": "isWon", "isClosed": "isClosed"},
    "mail": {name: name for name in ("subject", "fromAddress", "fromDomain", "toAddresses", "ccAddresses",
                                     "recipientDomains", "hasAttachments", "isDraft", "mailboxId", "threadId",
                                     "recipientsPartial", "isRead", "flagStatus", "importance")},
    "file": {"extension": "extension", "isFile": "isFile", "sizeInBytes": "sizeInBytes"},
}


def type_row_of(record_type: object) -> tuple[str, str] | None:
    """The collection of the record's type node and its row key; None for a type with no core fields of its own."""
    return TYPE_ROWS.get(str(record_type or ""))


def core_row(node: Mapping[str, Any], type_node: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The core fields of a record as ``field_value`` reads them, from its graph node and its type node: the part of a
    record query row the projection reads, without the people, organisations and links it never reads. None when the
    record is soft-deleted. The node's key came from a read of its org's records, so its org is not checked again."""
    if node.get("isDeleted") is True:
        return None
    row: dict[str, Any] = {
        "_key": node.get("_key") or node.get("id"), "connectorName": node.get("connectorName"),
        "connectorId": node.get("connectorId"), "recordType": node.get("recordType"),
        "recordGroupId": node.get("recordGroupId"), "createdAt": node.get("sourceCreatedAtTimestamp"),
        "updatedAt": node.get("sourceLastModifiedTimestamp"), "virtualRecordId": node.get("virtualRecordId"),
        "contentRev": node.get("contentRev"), "indexingStatus": node.get("indexingStatus"),
        "mimeType": node.get("mimeType"), "sizeInBytes": node.get("sizeInBytes"),
        "ticket": None, "project": None, "pullRequest": None, "deal": None, "file": None, "mail": None,
    }
    kind = type_row_of(node.get("recordType"))
    if kind is not None and type_node is not None:
        row[kind[1]] = {name: type_node.get(stored) for stored, name in _TYPE_FIELDS[kind[1]].items()}
    return row


@dataclass(frozen=True)
class RecordProjection:
    document: IndexDocumentV2
    #: None for a record that is not live: it keeps whatever it held, and no reader of the graph counts it.
    rv: ResolvedValuesRow | None
    notes: BuildNotes = field(default_factory=BuildNotes)


def _digest(value: Mapping[str, Any]) -> str:
    return canonical_sha256(value)[:32]


def _attr_rev(node: Mapping[str, Any]) -> int:
    raw = node.get(ATTR_REV)
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _stale_chunk_tokens(node: Mapping[str, Any], definitions: Iterable[AttributeDefinition], connector_id: str) -> list[str]:
    """The tokens of the record's stale chunks that hold a key it could be filtered on: one of the connector's own that
    the source claims (a chunk is a read of the source), not row-only or stored only (never written) and not free text (never filtered)."""
    if node.get(SOURCE_VERSION) is None:
        return []
    chunks = {d.values_chunk for d in definitions if d.connector_id == connector_id and not d.row_only and not d.stored_only
              and ClaimMethod.CONNECTOR in d.claim_methods
              and d.type is not AttributeType.TEXT and 1 <= d.values_chunk <= MAX_VALUE_PASSES}
    return [chunk_token(c) for c in sorted(chunks) if not chunk_is_current(node, c)]


def _retyped_unknown(node: Mapping[str, Any], definitions: Iterable[AttributeDefinition], connector_id: str,
                     decided: set[str]) -> list[str]:
    """The keys retyped since the record's values were read that it holds no claim on: unknown, not absent, as the
    record's value of the key may now be anything. Listed by key, since their chunk may be current."""
    return sorted(d.key for d in definitions
                  if d.type_gen > 0 and d.key not in decided and d.connector_id == connector_id and not d.row_only
                  and not d.stored_only and ClaimMethod.CONNECTOR in d.claim_methods
                  and d.type is not AttributeType.TEXT and connector_stale(node, d))


def project_record(
    node: Mapping[str, Any],
    row: Mapping[str, Any] | None,
    *,
    org_id: str,
    connector_id: str,
    proj_epoch: int,
    definitions: Mapping[str, AttributeDefinition],
    verdicts: Iterable[Verdict] = (),
    notes: BuildNotes | None = None,
) -> RecordProjection:
    """``node`` is the record's whole graph node (claims included), ``row`` its record query row (core fields), or None
    when the record is not live (soft-deleted, or no longer a record of the org): it is projected as hidden."""
    notes = notes if notes is not None else BuildNotes()
    record_id = str(node.get("_key") or node.get("id"))
    attr_rev = _attr_rev(node)
    part = empty_attribute_part() | {
        FENCE_FIELD: fence_of(proj_epoch, attr_rev), "attrRev": attr_rev, "projEpoch": proj_epoch,
        "schemaVersion": RECORD_INDEX_V2_SCHEMA_VERSION, "slotGen": SLOT_GEN, ATTR_KW_FIELD: [], ATTR_NUM_FIELD: [],
        ATTR_DATE_FIELD: [], "attr_present": [], "attr_unknown": [], "attr_draft": [], "attr_extracted": [],
        "attr_corrected": [], "ctx_kw": [], "conv_kw": [], TOMBSTONE_FIELD: row is None,
    }
    if row is None:
        part[DOC_HASH_FIELD] = _digest({k: v for k, v in part.items() if k not in _UNHASHED})
        return RecordProjection(IndexDocumentV2(org_id, record_id, connector_id, part), None, notes)

    core = _Builder(notes)
    for f in CORE_FIELDS:
        core.add(f.name, _KIND_TYPE[f.kind], field_value(dict(row), f.name), f.kind)

    attrs = _Builder(notes)
    present, unknown, draft, extracted_keys, corrected = [], [], [], [], []
    source = decode_map(node, SOURCE_ATTRIBUTES)
    extracted = decode_map(node, EXTRACTED_ATTRIBUTES)
    verdict_list = [v for v in verdicts if v.subject_id == record_id]
    keys = set(source) | {k for by_key in extracted.values() if isinstance(by_key, Mapping) for k in by_key
                          if not k.startswith("_")} | {v.key for v in verdict_list}
    content_rev = str(row.get("contentRev") or node.get("contentRev") or "")
    for key in sorted(keys):
        definition = definitions.get(key)
        if definition is None:
            notes.unknown_attributes += 1
            continue
        if definition.row_only or definition.stored_only:
            notes.restricted_skipped += 1
            continue
        if definition.type is AttributeType.TEXT:
            continue
        res = resolve(definition, connector_value=source.get(key), connector_stale=connector_stale(node, definition),
                      extracted=parse_extracted_claims(extracted, key), verdicts=verdict_list, content_rev=content_rev)
        if res.draft:
            draft.append(key)
        if res.state is ResolvedState.UNKNOWN:
            unknown.append(key)
        elif res.state is ResolvedState.VALUE:
            value = sorted(res.value, key=str) if isinstance(res.value, frozenset) else res.value
            attrs.add(key, definition.type, value)
            present.append(key)
            if res.method is ClaimMethod.EXTRACTED:
                extracted_keys.append(key)
            elif res.method is ClaimMethod.CORRECTION:
                corrected.append(key)

    unknown.extend(_retyped_unknown(node, definitions.values(), connector_id, keys))
    unknown.extend(_stale_chunk_tokens(node, definitions.values(), connector_id))
    kw = sorted(set(attrs.kw))
    num = sorted(attrs.num, key=lambda e: (e["k"], e["v"]))
    date = sorted(attrs.date, key=lambda e: (e["k"], e["v"]))
    part |= {
        "recordType": row.get("recordType"), "recordGroupId": row.get("recordGroupId"),
        ATTR_KW_FIELD: sorted(set(core.kw) | set(kw)),
        ATTR_NUM_FIELD: sorted(core.num + num, key=lambda e: (e["k"], e["v"])),
        ATTR_DATE_FIELD: sorted(core.date + date, key=lambda e: (e["k"], e["v"])),
        "attr_present": present, "attr_unknown": unknown, "attr_draft": draft, "attr_extracted": extracted_keys,
        "attr_corrected": corrected, "virtualRecordId": row.get("virtualRecordId"),
        "textIndexed": row.get("indexingStatus") == _COMPLETED,
    }
    part[DOC_HASH_FIELD] = _digest({k: v for k, v in part.items() if k not in _UNHASHED})
    values = {"rv_kw": kw, "rv_nk": [e["k"] for e in num], "rv_nv": [e["v"] for e in num],
              "rv_dk": [e["k"] for e in date], "rv_dv": [e["v"] for e in date], "rv_unknown": unknown,
              "rv_draft": draft, "rv_extracted": extracted_keys, "rv_corrected": corrected}
    rv = ResolvedValuesRow(key=record_id, connector_id=connector_id, attr_rev=attr_rev, fence=part[FENCE_FIELD],
                           rv_hash=_digest(values), values=values)
    return RecordProjection(IndexDocumentV2(org_id, record_id, connector_id, part), rv, notes)


__all__ = ["MAX_VALUES_PER_ATTRIBUTE", "SLOT_GEN", "RecordProjection", "project_record"]
