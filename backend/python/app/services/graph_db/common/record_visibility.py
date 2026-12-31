"""Which records a graph read returns: live ones, trashed ones, or both.

A record is in the trash while ``isDeleted`` is true. Records written before
soft delete existed may lack the field, and both predicates count a missing
value as live, so no data migration is needed.

Every provider query that filters on deletion builds its clause from here, so
"live" means the same thing on ArangoDB and Neo4j and in Python.
"""

from collections.abc import Mapping
from enum import Enum

from app.config.constants.arangodb import Connectors, DeleteSource, ProgressStatus


class RecordVisibility(str, Enum):
    LIVE = "LIVE"
    ALL = "ALL"
    DELETED = "DELETED"


def aql_live_record(var: str) -> str:
    return f"{var}.isDeleted != true"


def cypher_live_record(var: str) -> str:
    # `<> true` alone is null for a node without the property, and WHERE drops null. A stored value that is not a
    # boolean is live, as in AQL and SQL. Spelled as equalities: with `coalesce(...) <> true` the planner stops seeking
    # the (externalParentId, connectorId) index for a parent's children (tests/integration/test_parent_lookup_index_e2e.py).
    return cypher_live_value(f"{var}.isDeleted")


def cypher_live_value(deleted: str) -> str:
    """``cypher_live_record`` over a value of ``isDeleted`` a statement already read (a projected name)."""
    return f"({deleted} IS NULL OR {deleted} = false OR NOT {deleted} IN [true, false])"


def sql_live_record(alias: str) -> str:
    """For a ``graph.nodes`` row. A json compare, not a cast: a stored value that is not a boolean is live, as in AQL."""
    return f"coalesce({alias}.doc->'isDeleted', 'null'::jsonb) <> 'true'::jsonb"


# Set when indexing completes and cleared only when the record turns out empty, so
# a record queued again after an edit keeps serving its previous indexed copy.
HAS_INDEXED_COPY = "hasIndexedCopy"


#: The revision (``externalRevisionId``) the indexed copy was made from.
INDEXED_REVISION = "indexedRevisionId"
#: Where a run leaves a record it could not index, until somebody sends it again. EMPTY clears the flag itself.
ENDED_WITHOUT_AN_INDEX = frozenset({
    ProgressStatus.FAILED.value, ProgressStatus.FILE_TYPE_NOT_SUPPORTED.value, ProgressStatus.PASSWORD_PROTECTED.value,
    ProgressStatus.ENABLE_MULTIMODAL_MODELS.value, ProgressStatus.AUTO_INDEX_OFF.value,
})


def indexed_copy_fields(indexing_status: object) -> dict[str, bool]:
    """The ``hasIndexedCopy`` write that goes with an ``indexingStatus`` write."""
    status = getattr(indexing_status, "value", indexing_status)
    if status == ProgressStatus.COMPLETED.value:
        return {HAS_INDEXED_COPY: True}
    if status == ProgressStatus.EMPTY.value:
        return {HAS_INDEXED_COPY: False}
    return {}


def holds_replaced_text(record: Mapping[str, object]) -> bool:
    """Whether the indexed copy of ``record`` is of a text the client has replaced since. Custom source only: there the
    revision is the content's checksum."""
    revision, indexed = record.get("externalRevisionId"), record.get(INDEXED_REVISION)
    return record.get("connectorName") == Connectors.CUSTOM_SOURCE.value and bool(indexed) and bool(revision) and indexed != revision


def revision_fields_of_copy(copy: Mapping[str, object], new_status: object) -> dict[str, object]:
    """What a waiting ``copy`` stores of its content when its twin ends: the revision it is now indexed at, or that the
    replaced text it was indexed with is out of search. Nothing for a connector other than a custom source."""
    if copy.get("connectorName") != Connectors.CUSTOM_SOURCE.value:
        return {}
    if new_status == ProgressStatus.COMPLETED.value:
        return {INDEXED_REVISION: copy.get("externalRevisionId")}
    return {HAS_INDEXED_COPY: False} if new_status in ENDED_WITHOUT_AN_INDEX and holds_replaced_text(copy) else {}


def taken_index_fields(indexing_status: object, virtual_record_id: str | None) -> dict[str, str | None]:
    """The virtual record a file takes over with another file's status: only with COMPLETED, together with an index that exists.
    A failure has none to share, and an EMPTY file may still have the stored copy of its earlier text: the file keeps its own id."""
    status = getattr(indexing_status, "value", indexing_status)
    return {"virtualRecordId": virtual_record_id} if status == ProgressStatus.COMPLETED.value else {}


def reference_still_stands(
    reference: Mapping[str, object], new_status: object, virtual_record_id: str | None, run_md5: str | None,
) -> bool:
    """Whether the copies waiting on ``reference`` may take ``new_status`` and ``virtual_record_id`` from it.

    A caller read both before the store read the reference's checksum, which says who waits. A record sent for indexing
    again in between has the checksum of its new content while ``virtual_record_id`` still holds the old one. A field
    the reference does not hold says nothing against it. ``run_md5`` is the checksum of the content the status is about:
    a run of older content, or of content nobody can name (None), says nothing about the content the reference holds now."""
    if run_md5 is None or reference.get("md5Checksum") != run_md5:
        return False
    status = getattr(new_status, "value", new_status)
    if status not in (ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value):
        return True
    return reference.get("indexingStatus") in (None, status) and reference.get("virtualRecordId") in (None, virtual_record_id)


def is_searchable_record(record: Mapping[str, object]) -> bool:
    """The Python form of the search gate below, for a record already read."""
    return (
        record.get("indexingStatus") == ProgressStatus.COMPLETED.value
        or record.get(HAS_INDEXED_COPY) is True
    )


def is_readable_record(record: Mapping[str, object]) -> bool:
    """Whether a read by id can serve the record's stored content: searchable, or
    parsed on demand for its current revision. Search itself keeps the gate above."""
    # A record without a revision stores under None, so None matches None (as parse_now_marker does).
    if is_searchable_record(record):
        return True
    if record.get("parseNowStatus") != "STORED" or record.get("parseNowRev") != record.get("contentRev"):
        return False
    # A push names its text in ``externalRevisionId`` (its sha256) and leaves both of the fields above of the one before.
    return record.get("connectorName") != Connectors.CUSTOM_SOURCE.value or (
        bool(record.get("parseNowRev")) and str(record.get("externalRevisionId") or "").startswith(str(record["parseNowRev"]))
    )


def aql_searchable_record(var: str, completed_param: str = "completedStatus") -> str:
    """Indexed now, or still holding a previous indexed copy. Needs ``@<completed_param>``."""
    return f"({var}.indexingStatus == @{completed_param} OR {var}.{HAS_INDEXED_COPY} == true)"


def cypher_searchable_record(var: str, completed_param: str = "completedStatus") -> str:
    """Indexed now, or still holding a previous indexed copy. Needs ``$<completed_param>``."""
    return f"({var}.indexingStatus = ${completed_param} OR {var}.{HAS_INDEXED_COPY} = true)"


# A queryable record: one the record query filters and counts, indexed or not. Live, real (no placeholder, no internal
# record), in the org. Search keeps the searchable gate above; the record query never adds an indexing term, so a record
# synced with its fields and grants counts before, and whether or not, its text is indexed.
def cypher_queryable_record(var: str, org_param: str = "org_id") -> str:
    """Needs ``$<org_param>``. Only the boolean true marks a placeholder or an internal record."""
    # The flat live term: the OR form plans as a Union of one connector seek per branch, each reading the whole connector.
    return (f"{var}.orgId = ${org_param} AND {cypher_record_visibility_flat(var, RecordVisibility.LIVE)} "
            f"AND NOT coalesce({var}.isPlaceholder = true, false) AND NOT coalesce({var}.isInternal = true, false)")


def aql_queryable_record(var: str, org_param: str = "org_id") -> str:
    """Needs ``@<org_param>``."""
    return (f"{var}.orgId == @{org_param} AND {aql_live_record(var)} "
            f"AND {var}.isPlaceholder != true AND {var}.isInternal != true")


def sql_queryable_record(alias: str, org_param: str) -> str:
    """For a ``graph.nodes`` row; ``org_param`` is the caller's placeholder for the org id."""
    return (f"{alias}.doc->>'orgId' = {org_param} AND {sql_live_record(alias)} "
            f"AND coalesce({alias}.doc->'isPlaceholder', 'null'::jsonb) <> 'true'::jsonb "
            f"AND coalesce({alias}.doc->'isInternal', 'null'::jsonb) <> 'true'::jsonb")


def is_queryable_record(record: Mapping[str, object], org_id: str) -> bool:
    """The Python form of the queryable-record predicate, for a stored document."""
    return (record.get("orgId") == org_id and is_live_record(record)
            and record.get("isPlaceholder") is not True and record.get("isInternal") is not True)


def aql_record_visibility(var: str, visibility: RecordVisibility) -> str:
    """A boolean AQL expression selecting ``var`` by ``visibility``."""
    visibility = RecordVisibility(visibility)
    if visibility is RecordVisibility.LIVE:
        return aql_live_record(var)
    if visibility is RecordVisibility.DELETED:
        return f"{var}.isDeleted == true"
    return "true"


def cypher_record_visibility(var: str, visibility: RecordVisibility) -> str:
    """A boolean Cypher expression selecting ``var`` by ``visibility``."""
    visibility = RecordVisibility(visibility)
    if visibility is RecordVisibility.LIVE:
        return cypher_live_record(var)
    if visibility is RecordVisibility.DELETED:
        return f"{var}.isDeleted = true"
    return "true"


def cypher_record_visibility_flat(var: str, visibility: RecordVisibility) -> str:
    """``cypher_record_visibility`` without an OR: the same records, in a form that keeps a seek in index order.

    ``isDeleted IS NULL OR isDeleted = false`` is planned as two seeks and a ``Union``/``Distinct`` when the store holds
    no deleted record, and the result is then sorted whole before the limit; one comparison of a ``coalesce`` is one seek. It is ``<> true``,
    not ``= false``: a stored value that is not a boolean is live (as in ``cypher_live_record``), and ``= false`` would drop it.
    """
    visibility = RecordVisibility(visibility)
    if visibility is RecordVisibility.LIVE:
        return f"coalesce({var}.isDeleted, false) <> true"
    return cypher_record_visibility(var, visibility)


def aql_placeholder_filter(var: str, *, is_placeholder: bool | None) -> str:
    """``AND`` term selecting ``var`` by its placeholder flag: True keeps only stubs, False everything that is not one, None no term.

    Only the boolean true is a placeholder: a missing property, a null and any stored value that is not a boolean are not, on every backend."""
    if is_placeholder is None:
        return ""
    return f"AND {var}.isPlaceholder {'==' if is_placeholder else '!='} true"


def cypher_placeholder_filter(var: str, *, is_placeholder: bool | None) -> str:
    """Cypher form of :func:`aql_placeholder_filter`. ``<> true``, not ``= false``: a stored value that is not a boolean is no placeholder."""
    if is_placeholder is None:
        return ""
    return f"AND coalesce({var}.isPlaceholder, false) {'=' if is_placeholder else '<>'} true"


def is_live_record(record: object) -> bool:
    """The Python form of the predicate, for a stored document or a ``Record``."""
    if isinstance(record, Mapping):
        return record.get("isDeleted") is not True
    return getattr(record, "is_deleted", False) is not True


def in_connector_trash(record: object | None) -> bool:
    """Whether a stored document or ``Record`` is in the trash because its connector put it there: the source had
    deleted it, or a filter left it out. A sync that sees the item again writes it as new, which restores it: a metadata
    or permission update leaves it in the trash. One a user deleted stays there until the purge."""
    if record is None or is_live_record(record):
        return False
    source = record.get("deleteSource") if isinstance(record, Mapping) else getattr(record, "delete_source", None)
    return source == DeleteSource.CONNECTOR


def matches_visibility(record: object, visibility: RecordVisibility) -> bool:
    visibility = RecordVisibility(visibility)
    if visibility is RecordVisibility.ALL:
        return True
    live = is_live_record(record)
    return live if visibility is RecordVisibility.LIVE else not live


# The virtual record a record is indexing into while it replaces its indexed copy. The record keeps serving the copy under
# ``virtualRecordId`` until the new set commits; until then the pending vrid is held by the record so that no sweep or delete
# removes the set while it is written. Only a record that is running (IN_PROGRESS or QUEUED) holds it: any other status releases it.
PENDING_VIRTUAL_RECORD_ID = "pendingVirtualRecordId"
# NOT_STARTED too: a connector save mid-run stores it, and a record edited faster than it indexes must still commit.
PENDING_HOLDING_STATUSES = (ProgressStatus.IN_PROGRESS.value, ProgressStatus.QUEUED.value, ProgressStatus.NOT_STARTED.value)


def aql_holds_vrid(var: str, vrid_expr: str) -> str:
    """AQL: ``var`` holds the virtual record ``vrid_expr`` (a bind variable or a correlated variable): it names it, or is running into it.

    The ``!= null`` guard is what lets the optimizer use the sparse index on the pending field for a correlated or batch form."""
    statuses = ", ".join(f'"{s}"' for s in PENDING_HOLDING_STATUSES)
    return (
        f"({var}.virtualRecordId == {vrid_expr} OR ({var}.{PENDING_VIRTUAL_RECORD_ID} != null "
        f"AND {var}.{PENDING_VIRTUAL_RECORD_ID} == {vrid_expr} AND {var}.indexingStatus IN [{statuses}]))"
    )


def cypher_holds_vrid(var: str, vrid_expr: str) -> str:
    """Cypher form of :func:`aql_holds_vrid`."""
    statuses = ", ".join(f"'{s}'" for s in PENDING_HOLDING_STATUSES)
    return (
        f"({var}.virtualRecordId = {vrid_expr} OR ({var}.{PENDING_VIRTUAL_RECORD_ID} = {vrid_expr} "
        f"AND {var}.indexingStatus IN [{statuses}]))"
    )


def sql_holds_vrid(alias: str, vrid_expr: str) -> str:
    """SQL form (``graph.nodes`` rows). Repeats the partial-index predicate so the planner can use it."""
    statuses = ", ".join(f"'{s}'" for s in PENDING_HOLDING_STATUSES)
    return (
        f"({alias}.doc->>'virtualRecordId' = {vrid_expr} OR ({alias}.doc ? '{PENDING_VIRTUAL_RECORD_ID}' "
        f"AND {alias}.doc->>'{PENDING_VIRTUAL_RECORD_ID}' = {vrid_expr} AND {alias}.doc->>'indexingStatus' IN ({statuses})))"
    )


def holds_vrid(record: Mapping[str, object], vrid: str) -> bool:
    """The Python form, for a stored document."""
    if record.get("virtualRecordId") == vrid:
        return True
    return record.get(PENDING_VIRTUAL_RECORD_ID) == vrid and record.get("indexingStatus") in PENDING_HOLDING_STATUSES
