"""Every write method is classified by how its record writes are proven to bump ``attrRev`` (``attr_rev_writers.py``), and
every Neo4j statement that writes a Record's properties bumps it, since Neo4j has no store-side hook as ArangoDB's computed
values and PostgreSQL's trigger are."""

from __future__ import annotations

import ast
import inspect
import re
from pathlib import Path

from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import (
    _RECORD_TYPE_COLLECTIONS,
    collection_to_label,
)
from tests.support.function_sources import segment, split_lines
from tests.unit.connectors.graph_provider_classes import (
    HARMLESS,
    PATCH,
    READS,
    STRUCTURAL,
)
from tests.unit.services.graph_db.attr_rev_writers import (
    BUCKETS,
    NODE_WRITERS,
    NOT_A_NODE_PROPERTY_WRITE,
)

WRITERS = HARMLESS | STRUCTURAL | PATCH
NEO4J = Path(__file__).resolve().parents[4] / "app" / "services" / "graph_db" / "neo4j" / "neo4j_provider.py"
BUMPS = frozenset({"_cypher_attr_bump", "_cypher_kh_node_state", "_cypher_type_row_bump", "_cypher_kh_state_for",
                   "_cypher_created_type_row_bump"})
# A record's type row (tickets, codeFiles, ...) holds its core fields too, so a write of one bumps the record as well.
_TYPE_ROW_LABELS = "|".join(sorted(collection_to_label(c) for c in _RECORD_TYPE_COLLECTIONS))
# A node matched as a Record or a type row, by a label in any variable built at run time, or through a helper handed the label.
_LABEL = rf"(Record\b|(?:{_TYPE_ROW_LABELS})\b|\{{\w+\}})"
_MATCHES_A_RECORD = re.compile(rf"\(\s*\w*\s*:\s*{_LABEL}|[\"']Record[\"']")
_WRITES_A_PROPERTY = re.compile(
    rf"\bSET\s+\w+\s*(\.|\[|\+?=)|\bREMOVE\s+\w+\s*(\.|\[)|\bMERGE\s*\(\s*\w*\s*:\s*{_LABEL}"
    rf"|\bCREATE\s*\(\s*\w*\s*:\s*{_LABEL}")

#: Neo4j functions the scan flags whose statements write no property of a Record, or one no reader of the feed sees.
NO_RECORD_PROPERTY: dict[str, str] = {
    "_carry_role_carriers_forward": "an App's role carriers; its Record match only reads, in the probe",
    "backfill_chat_authors": "author relationships and the App's backfill state; `SET r.orgId = r.orgId` takes the record's write lock and changes nothing",
    "_kh_stamp_unstamped_children_order": "children order stamps on NODE_RELATION relationships",
    "_copy_relationships_of_type_fenced": "`SET record.id = record.id` takes the record's write lock and changes nothing",
    "batch_upsert_node_relations": "relationship properties",
    "stash_external_memberships": "PERMISSION relationship properties",
    "restore_external_memberships": "PERMISSION relationship properties",
    "move_taxonomy_edges": "relationship properties",
    "replace_record_entity_relations": "relationship properties; `SET rec.orgId = rec.orgId` takes the record's write lock and changes nothing",
    "delete_record_entity_relations": "`SET rec.orgId = rec.orgId` takes the record's write lock and changes nothing; relationships go",
    "purge_trashed_records": "its purge lock, set and removed in the statement that deletes the record",
    "purge_trash_kept_record_groups": "RecordGroup lock properties; its Records are only read",
    "_app_lock_cypher": "an App's or Organization's lock, set and removed",
    "_cypher_code_file_scope": "Codefiles nodes beside the record the caller's statement writes (and bumps)",
    "_stash_connector_delete_handles": "the connector's delete handle nodes",
    "add_taxonomy_aliases": "taxonomy nodes",
    "batch_update_connector_status": "App nodes",
    "batch_upsert_people": "Person nodes",
    "create_organization_if_absent": "Organization nodes",
    "create_taxonomy_node_if_absent": "taxonomy nodes",
    "create_sync_point_if_absent": "SyncPoint nodes",
    "_delete_stage_states_by_connector_id": "StageState nodes; the Record is only read",
    "delete_node_if_match": "a lock set and removed in the statement that deletes the node",
    "ensure_app_membership": "membership relationships",
    "heal_taxonomy_alias_nodes": "taxonomy alias nodes",
    "lock_external_app_memberships": "relationship locks, set and removed",
    "reap_stale_external_app_relations": "membership relationships",
    "stage_state_compare_and_set": "StageState nodes",
    "stage_state_create": "StageState nodes",
    "stage_state_followers_cas": "StageState nodes",
    "stage_states_delete_unheld_revisions": "StageState nodes",
    "stamp_external_org_parents": "Organization nodes",
    "store_page_token": "PageToken nodes",
    "upsert_authenticated_as": "user relationships",
    "upsert_person_by_email": "Person nodes",
    "upsert_person_by_source_key": "Person nodes",
    "mark_people_merged": "Person nodes",
    "move_merged_person_relations": "entity relationships of Person nodes",
    "upsert_sync_point": "SyncPoint nodes",
    "_cypher_log_deletion": "deletion log nodes",
    "log_scope_deletion": "deletion log nodes",
    "_stamp_repo_keys_of": "RecordGroup repoKey",
    "_replace_edges_to_cypher": "relationship properties, and a lock on the member set and removed",
    "_record_group_link_cypher": "relationship properties",
    "link_record_to_group": "relationship properties",
    "batch_create_edges": "relationship properties",
    "create_edges_if_absent": "relationship properties",
    "batch_create_entity_relations": "relationship properties",
    "update_edge": "relationship properties",
    "migrate_person_to_user": "relationships moved from a Person to a User",
    "batch_update_team_member_roles": "team membership relationships",
    "hard_delete_agent": "locks on agent tool nodes, set and removed",
    "update_agent_permission": "agent permission relationships",
    "write_resolved_values": "the record's resolved values, an output of the record index: a bump would hand the record back to the feed",
}


def test_every_write_method_is_in_exactly_one_bucket() -> None:
    seen: dict[str, list[str]] = {}
    for bucket, names in BUCKETS.items():
        for name in names:
            seen.setdefault(name, []).append(bucket)
    assert sorted(n for n in WRITERS if n not in seen) == [], "classify these write methods in attr_rev_writers.py"
    assert {n: b for n, b in seen.items() if len(b) > 1} == {}
    assert sorted(n for n in seen if n not in WRITERS) == [], "not a write method (READS, or gone from the interface)"
    assert not READS & set(seen)


def test_a_writer_that_takes_a_node_collection_is_a_node_writer_or_says_why_not() -> None:
    takes = {n for n in WRITERS if "collection" in inspect.signature(getattr(IGraphDBProvider, n)).parameters}
    assert sorted(takes - NODE_WRITERS - NOT_A_NODE_PROPERTY_WRITE) == []


def _functions(source: str) -> list[tuple[str, str, set[str]]]:
    """``(name, source without its docstring and comments, names it uses)``: the source, so an f-string keeps ``{label}``."""
    tree = ast.parse(source)
    lines = split_lines(source)
    out = []
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            text = segment(lines, fn)
            doc = ast.get_docstring(fn, clean=False)
            if doc:
                text = text.replace(doc, "", 1)
            text = re.sub(r"(?m)^\s*#.*$", "", text)
            names = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            out.append((fn.name, text, names))
    return out


def unbumped(source: str) -> list[str]:
    return sorted(
        name for name, text, names in _functions(source)
        if _MATCHES_A_RECORD.search(text) and _WRITES_A_PROPERTY.search(text) and not names & BUMPS and name not in NO_RECORD_PROPERTY
    )


def test_every_neo4j_record_write_bumps_it() -> None:
    assert unbumped(NEO4J.read_text()) == []


def test_the_allowlist_names_functions_the_scan_still_flags() -> None:
    flagged = {name for name, text, _ in _functions(NEO4J.read_text())
               if _MATCHES_A_RECORD.search(text) and _WRITES_A_PROPERTY.search(text)}
    assert set(NO_RECORD_PROPERTY) - flagged == set()


def test_an_unbumped_record_write_is_found() -> None:
    planted = 'async def w(self):\n    await self.q("MATCH (r:Record {id: $id}) SET r.connectorId = $c")\n'
    assert unbumped(planted) == ["w"]
    dynamic = 'async def w(self, label):\n    await self.q(f"MATCH (n:{label} {{id: $id}}) SET n.{field} = 1")\n'
    assert unbumped(dynamic) == ["w"]
    # a label in any variable, and a record's type row, which holds its core fields too
    any_variable = 'async def w(self, record):\n    await self.q(f"MATCH (r:{record} {{id: $id}}) SET r.version = 2")\n'
    assert unbumped(any_variable) == ["w"]
    type_row = 'async def w(self):\n    await self.q("MATCH (c:Codefiles {id: $id}) SET c.connectorId = $c")\n'
    assert unbumped(type_row) == ["w"]
    bumped = 'async def w(self):\n    await self.q(f"MATCH (r:Record) SET r.x = 1 {_cypher_attr_bump(\'r\')}")\n'
    assert unbumped(bumped) == []
