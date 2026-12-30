"""Check that graph entities match integration-test expectations using YAML rules.

Loads field definitions from ``integration-tests/validation/schemas/`` (same engine as
``response_validation``). Steps: (1) merge models to JSON, (2) validate both against the schema,
(3) compare each field for equality except names listed in the default skip set (and any extras
you pass for that entity kind).

For entities with well-known structural edges (records, record groups), the async
``assert_graph_entity_with_edges`` convenience function validates both fields AND
edges in a single call — deriving edge expectations automatically from the actual
entity's properties.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal
from urllib.parse import unquote_plus, urlsplit

from pydantic import BaseModel

if TYPE_CHECKING:
    from helper.graph_provider import GraphProviderProtocol

# So ``response_validator`` imports work when this package is on PYTHONPATH.
_RV_HELPER = Path(__file__).resolve().parents[1] / "response-validation" / "helper"
if str(_RV_HELPER) not in sys.path:
    sys.path.insert(0, str(_RV_HELPER))

from response_validator import (  # noqa: E402
    ResponseSchema,
    assert_response_matches_schema,
    load_yaml_schema,
)
from validation.graph_edge_validator import (  # noqa: E402
    assert_graph_edges,
    build_record_edge_expectations,
    build_record_group_edge_expectations,
    build_user_edge_expectations,
    resolve_parent_record,
)

_SCHEMA_DIR: Final = Path(__file__).resolve().parent / "schemas"

# Each value is YAML file(s); later files add fields (e.g. ticket_record = base record + ticket fields).
_ENTITY_SCHEMA_LAYERS: Final[dict[str, tuple[str, ...]]] = {
    "ticket_record": ("record.yaml", "ticket_record.yaml"),
    "file_record": ("record.yaml", "file_record.yaml"),
    "pull_request_record": ("record.yaml", "pull_request_record.yaml"),
    "code_file_record": ("record.yaml", "code_file_record.yaml"),
    "link_record": ("record.yaml", "link_record.yaml"),
    "webpage_record": ("record.yaml", "webpage_record.yaml"),
    "mail_record": ("record.yaml", "mail_record.yaml"),
    "record_group": ("record_group.yaml",),
    "app_user_group": ("app_user_group.yaml",),
    "app_role": ("app_role.yaml",),
    "app_metadata": ("app_metadata.yaml",),
}

GraphEntityKind = Literal[  # ``entity`` values accepted by ``assert_graph_entity_matches``.
    "ticket_record",
    "file_record",
    "pull_request_record",
    "code_file_record",
    "link_record",
    "webpage_record",
    "mail_record",
    "record_group",
    "app_user_group",
    "app_role",
    "app_metadata",
]

# Things integration tests often cannot know ahead of time or that change after sync.
# indexing_status, extraction_status, parsing_status, queued_at and processing_started_at
# belong to the indexing pipeline, which keeps moving them after the connector hands the record over.
# parent_record_type and record_group_type are write-time hints (edge creation, record-group
# linkage); Record.to_arango_base_record never serializes them, so they always read back None.
_RECORD_DEFAULT_SKIP: Final[frozenset[str]] = frozenset({
    "id", "org_id", "indexing_status", "extraction_status", "parsing_status", "queued_at",
    "processing_started_at",
    "record_group_id", "virtual_record_id", "parent_record_type", "record_group_type",
    # Store-minted life id (RECORD_INCARNATION_WRITE); expected records do not set it.
    "incarnation_id",
    # Write-time permission hints (Record model), never persisted on the node.
    "inherit_permissions_from_group", "rewrite_permissions",
})

_DEFAULT_SKIP_COMPARE_BY_ENTITY: Final[dict[str, frozenset[str]]] = {
    "ticket_record": _RECORD_DEFAULT_SKIP,
    "file_record": _RECORD_DEFAULT_SKIP,
    "pull_request_record": _RECORD_DEFAULT_SKIP,
    "code_file_record": _RECORD_DEFAULT_SKIP,
    "link_record": _RECORD_DEFAULT_SKIP,
    "webpage_record": _RECORD_DEFAULT_SKIP,
    "mail_record": _RECORD_DEFAULT_SKIP,
    "record_group": frozenset({"id", "org_id"}),
    "app_user_group": frozenset({"id", "org_id"}),
    "app_role": frozenset({"id", "org_id"}),
    # Which user supplied the connector credentials is decided by whoever ran the
    # setup, so no test can know it up front.
    "app_metadata": frozenset({"authenticated_by"}),
}


_MD5_HEX: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")

_GOOGLE_FILE_HOSTS: Final[frozenset[str]] = frozenset({"docs.google.com", "drive.google.com"})


def _comparable_weburl(url: object) -> object:
    """``url`` without Google's ``ouid``, which Drive adds to an Office file's webViewLink
    on some reads of the same file and not on others.

    Only the raw ``ouid`` pairs are cut, so every other byte still has to match:
    decoding the query would make ``%20`` equal ``+``.
    """
    if not isinstance(url, str) or urlsplit(url).hostname not in _GOOGLE_FILE_HOSTS:
        return url
    head, mark, rest = url.partition("?")
    if not mark:
        return url
    query, hash_mark, fragment = rest.partition("#")
    pairs = query.split("&")
    kept = [pair for pair in pairs if unquote_plus(pair.partition("=")[0]) != "ouid"]
    if len(kept) == len(pairs):
        return url
    return f"{head}{'?' if kept else ''}{'&'.join(kept)}{hash_mark}{fragment}"


def _field_values_equal(key: str, expected: object, actual: object) -> bool:
    """Return True if expected and actual match for this field (special cases for empty
    semantic_metadata, cleared edition_fields keys, Google file links and a checksum only indexing set)."""
    if key == "semantic_metadata" and expected in (None, {}) and actual in (None, {}):
        return True
    if key == "weburl":
        return _comparable_weburl(expected) == _comparable_weburl(actual)
    if key == "edition_fields":
        return _held_edition_fields(expected) == _held_edition_fields(actual)
    if key == "md5_hash" and expected is None:
        # Indexing stores the checksum of the bytes it read on a record whose source gave none.
        return actual is None or (isinstance(actual, str) and _MD5_HEX.fullmatch(actual) is not None)
    return expected == actual


def _held_edition_fields(value: object) -> object:
    """``value`` as the stored record reads back: a key written as ``None`` clears it, and no keys reads as ``None``."""
    if not isinstance(value, dict):
        return value
    return {k: v for k, v in value.items() if v is not None} or None


def _merge_schemas(base: ResponseSchema, layer: ResponseSchema) -> ResponseSchema:
    """Join two YAML schemas: all fields from ``base``, overwritten by ``layer``."""
    fields = dict(base.fields)
    fields.update(layer.fields)
    return ResponseSchema(
        name=f"{base.name}+{layer.name}",
        description="",
        fields=fields,
    )


def merged_graph_entity_schema(entity: GraphEntityKind) -> ResponseSchema:
    """Return the merged YAML schema for this ``entity`` (one or more YAML files from ``schemas/``)."""
    try:
        layers = _ENTITY_SCHEMA_LAYERS[entity]
    except KeyError as e:
        raise ValueError(f"unknown entity: {entity!r}") from e
    merged = load_yaml_schema(_SCHEMA_DIR / layers[0])
    for layer_name in layers[1:]:
        merged = _merge_schemas(merged, load_yaml_schema(_SCHEMA_DIR / layer_name))
    return merged


def assert_graph_entity_matches(
    expected: BaseModel,
    actual: BaseModel,
    *,
    entity: GraphEntityKind,
    skip_compare: frozenset[str] | None = None,
) -> None:
    """Assert ``expected`` and ``actual`` match for one graph entity kind.

    Runs ``model_dump(mode="json")`` on both, checks each passes the YAML schema for ``entity``,
    then requires every schema field to match except those in the default skip list for that kind
    plus any names in ``skip_compare`` (the two skip lists are combined).
    """
    schema = merged_graph_entity_schema(entity)
    exp = expected.model_dump(mode="json")
    act = actual.model_dump(mode="json")
    assert_response_matches_schema(exp, schema)
    assert_response_matches_schema(act, schema)

    skip = _DEFAULT_SKIP_COMPARE_BY_ENTITY[entity] | (skip_compare or frozenset())
    mismatches: list[str] = []
    for key in schema.fields:
        if key in skip:
            continue
        if not _field_values_equal(key, exp.get(key), act.get(key)):
            mismatches.append(
                f"  - {key!r}: expected {exp.get(key)!r}, actual {act.get(key)!r}",
            )
    if mismatches:
        joined = "\n".join(mismatches)
        raise AssertionError(
            f"Entity field mismatch for entity={entity!r} (schema {schema.name!r}):\n{joined}",
        )


# ---------------------------------------------------------------------------
# Combined entity + edge validation
# ---------------------------------------------------------------------------

_ENTITY_KINDS_WITH_RECORD_EDGES: Final[frozenset[str]] = frozenset({
    "ticket_record", "file_record", "link_record", "webpage_record",
    "pull_request_record", "code_file_record", "mail_record",
})


async def assert_graph_entity_with_edges(
    expected: BaseModel,
    actual: BaseModel,
    *,
    entity: GraphEntityKind,
    connector_id: str,
    graph_provider: "GraphProviderProtocol",
    skip_compare: frozenset[str] | None = None,
    parent_relation_type: str | None = None,
) -> None:
    """Validate entity fields AND structural edges in one call.

    Performs ``assert_graph_entity_matches`` first (field comparison), then
    automatically builds and asserts the expected edges based on entity kind:

    - ``ticket_record`` / ``file_record`` → record edges (belongsTo, inheritPermissions,
      isOfType, parent nodeRelations)
    - ``record_group`` → record group edges (belongsTo app, parent group hierarchy)
    - Other kinds → fields-only (no automatic edges)
    """
    assert_graph_entity_matches(
        expected, actual, entity=entity, skip_compare=skip_compare,
    )

    if entity in _ENTITY_KINDS_WITH_RECORD_EDGES:
        edges = build_record_edge_expectations(
            actual, connector_id, parent_relation_type=parent_relation_type,
            parent=await resolve_parent_record(graph_provider, actual, connector_id),
        )
        await assert_graph_edges(graph_provider, edges)
    elif entity == "record_group":
        edges = build_record_group_edge_expectations(actual, connector_id)
        await assert_graph_edges(graph_provider, edges)


async def assert_user_app_edge(
    user_source_id: str,
    *,
    connector_id: str,
    graph_provider: "GraphProviderProtocol",
) -> None:
    """Assert the ``userAppRelation`` edge exists from a synced user to the app."""
    edges = build_user_edge_expectations(user_source_id, connector_id)
    await assert_graph_edges(graph_provider, edges)
