"""Every raw Cypher statement of the Neo4j provider that can write a record's ``indexingStatus`` or ``reason`` keeps the ``parkedWhileOff`` flag true.

The flag is what the parked-records index is keyed on: a statement that moves a record out of (or into) the turn-off park without it leaves the
record in the index, or out of the walk. The scan reads the statement strings of the provider's functions (an AST scan of the text a function
builds, not the references to one constant), so a new writer, or a listed one that stops using its rule, fails here.
"""
from __future__ import annotations

import ast
import re
from functools import lru_cache

from tests.support import app_tree

APP = app_tree.APP
GRAPH_DB = "services/graph_db/neo4j/"
WRITES_STATUS = re.compile(r"\bSET\b[^;]*?(\.\s*(indexingStatus|reason)\b|\b\w+\s*\+=\s*[$\w])", re.S)

# How each writer keeps the flag: the marker the function's source must contain.
IN_STATEMENT = {      # the statement carries the flag clause (record_diagnostics.cypher_parked_flag)
    "update_indexing_status_for_record_ids", "compare_and_set_indexing_status", "reset_indexing_status_for_connector", "transition_unsupported",
}
VIA_CONVERSION = {    # the fields pass _arango_to_neo4j_node, which applies with_parked_flag to a record write
    "update_node", "batch_update_nodes", "batch_upsert_nodes", "update_node_fields_if", "update_node_fields_if_match",
    "update_nodes_fields_if_match", "update_nodes_if", "write_attempt_start", "_promote_queued_copies", "create_node_if_absent",
    "compare_and_set_nodes",
}
WITH_RULE = {"compare_and_set_record_fields", "restore_records", "update_record_fields_for_ids", "settle_owed_copy"}      # the function applies with_parked_flag itself
EXEMPT = {            # cannot write a record's status or reason, and why
    "_move_stub_edges_query": "edges of a user stub",
    "_upsert_record_with_type_cypher": "the record's type node and its edge; the record itself goes through batch_upsert_nodes",
    "batch_upsert_node_relations": "edges",
    "split_link_edges": "edges",
    "stage_state_compare_and_set": "stage states, not records",
    "stage_states_delete_unheld_revisions": "stage states",
    "update_edge": "edges",
    "touch_source": "the counters of a custom source's app document",
    "move_upload": "a custom source's upload row, not a record",
    "backfill_role_carriers": "the connector app's role-carrier state, not a record",
    "backfill_chat_authors": "a chat record's author edges and the connector app's backfill state, not a record's status",
    "_carry_role_carriers_forward": "the connector app's role-carrier state, not a record",
    "update_knowledge_base": "a record group",
    "update_sync_point_if": "sync points",
    "remove_orphan_owed_markers": "removes the owed markers of a copy that is not COMPLETED; neither the status nor the reason is written",
    "mark_waiting_records": "the waiting marker, the queue time and the deferral flag of a record that already waits; its status and reason are not written",
    "_stamp": "kh_scope: the browse's sort stamps",
    "ineligible": "kh_scope: the browse's eligibility",
}
# (an upsert converts its documents in ``_nodes_for_upsert``, which calls ``_arango_to_neo4j_node``)
MARKERS = {"IN_STATEMENT": ("cypher_parked_flag(",), "VIA_CONVERSION": ("_arango_to_neo4j_node(", "_nodes_for_upsert("), "WITH_RULE": ("with_parked_flag(",)}


@lru_cache(maxsize=1)
def _writers() -> dict[str, str]:
    """name -> source of every function under services/graph_db/neo4j whose string pieces hold a MATCH and a SET of a status, a reason or a map."""
    found: dict[str, str] = {}
    for path, text in app_tree.sources(APP):
        if GRAPH_DB not in str(path) or "MATCH (" not in text:
            continue
        for fn in (n for n in ast.walk(ast.parse(text)) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)):
            joined = " ".join(n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str))
            if "MATCH" in joined and WRITES_STATUS.search(joined):
                found[fn.name] = ast.unparse(fn)
    return found


def test_every_cypher_statement_that_can_write_a_status_or_reason_is_accounted_for() -> None:
    known = IN_STATEMENT | VIA_CONVERSION | WITH_RULE | set(EXEMPT)
    writers = _writers()
    assert sorted(set(writers) - known) == [], "a new raw statement writes indexingStatus or reason: it must keep parkedWhileOff (record_diagnostics) and be listed"
    assert sorted(known - set(writers)) == [], "a listed writer no longer matches the scan"


def test_each_writer_uses_the_rule_it_is_listed_under() -> None:
    writers = _writers()
    for group, names in (("IN_STATEMENT", IN_STATEMENT), ("VIA_CONVERSION", VIA_CONVERSION), ("WITH_RULE", WITH_RULE)):
        missing = sorted(n for n in names if not any(m in writers[n] for m in MARKERS[group]))
        assert missing == [], f"{group}: {missing} no longer use {MARKERS[group]}"


def test_no_raw_cypher_record_writer_sits_outside_the_neo4j_provider_files() -> None:
    outside = [
        str(path.relative_to(APP)) for path, text in app_tree.sources(APP)
        if GRAPH_DB not in str(path) and "MATCH (" in text and re.search(r"MATCH \(\w*:Record\b[^)]*\)[^\"']*\bSET\b[^\"']*(indexingStatus|reason)", text)
    ]
    assert outside == []
