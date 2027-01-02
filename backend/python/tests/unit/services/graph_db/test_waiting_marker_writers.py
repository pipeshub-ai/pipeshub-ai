"""The waiting marker the sweep's due index is keyed on is kept by the providers, on every write that can change a record's status.

Neo4j keeps the label ``RecordWaiting`` in the statement of the write, from the node's own status (`_cypher_waiting_state`); ArangoDB keeps the field
``waitingMarker`` (`waiting_marked`, and the run rule's AQL for the status statements). A record that waits without the marker is never found by the due
seek, and one that has left keeps costing the index, so this lists the write paths that carry it and fails when one is added, moved or loses it. The
real-store behaviour of each is in ``tests/integration/graph_db/test_waiting_record_pages_real_backends.py``.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.modules.indexing.record_diagnostics import WriteKind, aql_parts, cypher_parts
from app.services.graph_db.common.utils import WAITING_MARKER_FIELD, waiting_marked
from tests.support.function_sources import functions_of_file

pytestmark = pytest.mark.timeout(300)         # the first import of a provider module is slow on a loaded host

PROVIDERS = Path(__file__).resolve().parents[4] / "app/services/graph_db"
NEO4J = PROVIDERS / "neo4j/neo4j_provider.py"
ARANGO = PROVIDERS / "arango/arango_http_provider.py"


def _functions(path: Path) -> dict[str, str]:
    return functions_of_file(path)       # parsed once per process (tests/support/function_sources.py)


def test_every_neo4j_statement_that_sets_a_records_status_keeps_the_waiting_label() -> None:
    setters = {name for name, body in _functions(NEO4J).items() if re.search(r"SET n\.indexingStatus = \$", body)}
    assert setters == {
        "update_indexing_status_for_record_ids", "reset_indexing_status_for_connector", "compare_and_set_indexing_status", "transition_unsupported",
    }, setters
    missing = sorted(name for name in setters if "_cypher_waiting_state(" not in _functions(NEO4J)[name])
    assert not missing, f"these set a record's status without keeping its waiting label: {missing}"


def _bumped(fragment: str) -> str:
    """``fragment`` of a Record write followed by the store-clock bump every Record write carries while that switch is on."""
    from app.services.graph_db.neo4j.neo4j_provider import _cypher_attr_bump

    return "\n            ".join(p for p in (fragment, _cypher_attr_bump("n")) if p)


@pytest.mark.parametrize("clock", [False, True], ids=["clock_off", "clock_on"])
def test_the_kh_state_fragment_every_other_neo4j_record_write_carries_keeps_the_label_too(
    monkeypatch: pytest.MonkeyPatch, clock: bool,
) -> None:
    from app.services.graph_db import attr_rev
    from app.services.graph_db.neo4j.neo4j_provider import (
        _cypher_kh_node_state,
        _cypher_kh_state_for,
        _cypher_waiting_state,
    )

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)
    assert "RecordWaiting" in _cypher_waiting_state("n") and _cypher_waiting_state("n") in _cypher_kh_node_state("n")
    assert _cypher_kh_state_for("n", "Record", {"indexingStatus"}) == _bumped(_cypher_waiting_state("n"))      # a status write alone: the label, not the whole state
    assert _cypher_kh_state_for("n", "Record", {"recordName"}) == _cypher_kh_node_state("n")
    assert _cypher_kh_state_for("n", "Record", {"mimeType2"}) == _bumped("")
    assert _cypher_kh_state_for("n", "File", {"indexingStatus"}) == ""


ARANGO_MARKING = {
    "update_node", "update_node_if_unchanged", "update_node_if_match", "batch_update_nodes", "_upsert_nodes", "update_node_fields_if_match",
    "update_node_fields_if", "update_nodes_fields_if_match", "update_nodes_if", "update_record_fields_for_ids", "restore_records", "_upsert_record_nodes",
    "_upsert_record_nodes_releasing_trash", "_upsert_record_base_docs", "_promote_queued_copies", "ensure_nodes", "create_node_if_absent",
    "settle_owed_copy", "compare_and_set_nodes",
}


def test_the_arango_write_paths_that_take_a_status_mark_it_and_none_is_added_unmarked() -> None:
    marking = {name for name, body in _functions(ARANGO).items() if "waiting_marked(" in body}
    assert marking == ARANGO_MARKING, f"new {sorted(marking - ARANGO_MARKING)}, gone {sorted(ARANGO_MARKING - marking)}"
    rule_users = {name for name, body in _functions(ARANGO).items() if "aql_parts(" in body}
    assert rule_users == {
        "update_indexing_status_for_record_ids", "reset_indexing_status_for_connector", "compare_and_set_indexing_status", "transition_unsupported",
        "compare_and_set_record_fields", "write_attempt_start",
    }, rule_users


def test_the_aql_rule_sets_the_marker_for_a_waiting_status_clears_it_for_any_other_and_the_attempt_start_clears_it() -> None:
    patch = aql_parts("doc", WriteKind.STATUS_VAR)[1]
    assert "waitingMarker: true" in patch and "waitingMarker: null" in patch
    assert "waitingMarker: null" in aql_parts("doc", WriteKind.ATTEMPT_START)[1]
    assert "waitingMarker" not in cypher_parts("n", WriteKind.STATUS_VAR)[1]          # Neo4j has no such property: its marker is the label


def test_the_marker_of_a_write_is_true_while_waiting_and_null_otherwise_whatever_the_write_says_of_the_queue_time() -> None:
    # a flag, not a copy of the queue time: a save with no time, with a time, or with a bad one, marks the same
    for extra in ({}, {"queuedAtTimestamp": 5}, {"queuedAtTimestamp": "x"}):
        assert waiting_marked("records", {"indexingStatus": "QUEUED", **extra})[WAITING_MARKER_FIELD] is True
        assert waiting_marked("records", {"indexingStatus": "NOT_STARTED", **extra})[WAITING_MARKER_FIELD] is True
    assert waiting_marked("records", {"indexingStatus": "COMPLETED"})[WAITING_MARKER_FIELD] is None
    assert waiting_marked("records", {"recordName": "n"}) == {"recordName": "n"}              # no status in the write: nothing to derive
    assert waiting_marked("files", {"indexingStatus": "QUEUED"}) == {"indexingStatus": "QUEUED"}


# The functions of the ArangoDB provider whose text writes ``indexingStatus`` (a statement that updates, inserts, replaces or upserts and names it) and that
# do not mark by themselves, with why none needs to. Every other such function must mark (call ``waiting_marked``) or take its patch from the run rule.
STATUS_TEXT_WITHOUT_MARKING = {
    "_ensure_indexes": "the index definitions name the field; nothing is written",
    "backfill_indexed_copy_flags": "writes hasIndexedCopy from the status; the status itself is not written",
    "mark_waiting_records": "the backfill: it writes waitingMarker itself, with the queue time, for records still waiting",
    "update_queued_duplicates_status": "builds the rows and hands them to _promote_queued_copies, which marks",
    "remove_orphan_owed_markers": "removes the owed markers of a copy that is not COMPLETED; the status is read as a fence and not written",
}


def test_every_arango_function_whose_statement_writes_the_status_marks_or_is_listed_with_its_reason() -> None:
    writers = {
        name for name, body in _functions(ARANGO).items()
        if "indexingStatus" in body and re.search(r"\b(UPDATE|INSERT|REPLACE|UPSERT)\b|update_document|batch_insert|patch_document|batch_update", body)
    }
    marks = {name for name in writers if "waiting_marked(" in _functions(ARANGO)[name] or "aql_parts(" in _functions(ARANGO)[name]}
    assert writers - marks == set(STATUS_TEXT_WITHOUT_MARKING), f"unmarked writers of the status: {sorted(writers - marks - set(STATUS_TEXT_WITHOUT_MARKING))}; stale entries: {sorted(set(STATUS_TEXT_WITHOUT_MARKING) - (writers - marks))}"


@pytest.mark.parametrize("clock", [False, True], ids=["clock_off", "clock_on"])
def test_a_statement_that_knows_the_status_it_writes_sets_or_removes_the_label_directly(
    monkeypatch: pytest.MonkeyPatch, clock: bool,
) -> None:
    """One operation, no test of the node and no loop: a label set on a node that has it, or removed from one that has not, writes nothing."""
    from app.services.graph_db import attr_rev
    from app.services.graph_db.neo4j.neo4j_provider import (
        _cypher_kh_state_for,
        _cypher_waiting_state,
    )

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", clock)

    assert _cypher_waiting_state("n", "QUEUED") == "SET n:RecordWaiting"
    assert _cypher_waiting_state("n", "NOT_STARTED") == "SET n:RecordWaiting"
    assert _cypher_waiting_state("n", "COMPLETED") == "REMOVE n:RecordWaiting"
    assert "FOREACH" in _cypher_waiting_state("n") and "FOREACH" in _cypher_waiting_state("n", None)             # rows of several statuses: derived from the node
    assert _cypher_kh_state_for("n", "Record", {"indexingStatus": "IN_PROGRESS"}) == _bumped("REMOVE n:RecordWaiting")       # fields given: the status they carry
    assert "FOREACH" in _cypher_kh_state_for("n", "Record", {"indexingStatus"})                                        # only the names of the keys: derived


#: Generic writers (a ``collection`` parameter) that need no marking, and why.
GENERIC_WRITERS_WITHOUT_MARKING = {
    "batch_create_edges": "edges, not records",
    "create_edge": "edges",
    "batch_insert_documents": "the client call itself; its callers mark",
    "delete_nodes": "removal",
    # Fixed non-record collections or edges: a record never reaches them (checked by reading each).
    "_created_ends": "edges", "add_taxonomy_aliases": "taxonomy nodes", "batch_update_connector_status": "apps",
    "create_edges_if_absent": "edges", "create_taxonomy_node_if_absent": "taxonomy nodes", "ensure_app_membership": "edges",
    "ensure_taxonomy_hierarchy_edge": "edges", "increment_node_field": "counters on named non-status fields",
    "migrate_legacy_relation_edge": "edges", "move_taxonomy_edges": "edges", "update_edge": "edges",
    "update_sync_point_if": "sync points", "upsert_sync_point": "sync points", "_upsert_sync_point_once": "sync points",
    "create_sync_point_if_absent": "sync points",
    "upsert_authenticated_as": "authenticatedAs edges; the collection names the account's node, which it updates with nothing",
    "_aql_log_removed": "the deletion log row of a removed document (deletionLog, never a record)",
    "_aql_remove_record_values": "the tombstone of a removed record's resolved values (recordValues, never a record); "
                                 "the collection only says whether the removed document was a record",
    "_aql_bump_typed_record": "rewrites a record with nothing (an empty UPDATE), so its status and marker stay as stored",
    "lock_nodes": "replaces each document by itself, so its status and marker stay as stored",
    "_aql_replacement": "the value of a REPLACE: update_node_if_match marks the node it is given before using it",
}
_GENERIC_WRITE = re.compile(r"\b(INSERT|UPDATE|REPLACE|UPSERT)\b|batch_insert_documents|update_document|patch_document|batch_update|insert_document")
_MARKING_DELEGATES = ("self.batch_upsert_nodes(", "self._upsert_nodes(", "self.update_node(", "self.batch_update_nodes(", "aql_parts(",
                      "self.create_node_if_absent(", "self.update_node_fields_if_match(")


def unmarked_generic_writers(functions: dict[str, str]) -> list[str]:
    """The functions with a ``collection`` parameter that write the documents they are given, neither mark them nor hand them to
    one that does, and are not listed with their reason."""
    found = []
    for name, body in functions.items():
        head = body.split(")", 1)[0]
        if "collection" not in head or not _GENERIC_WRITE.search(body) or "waiting_marked(" in body:
            continue
        if name not in GENERIC_WRITERS_WITHOUT_MARKING and not any(k in body for k in _MARKING_DELEGATES):
            found.append(name)
    return sorted(found)


def test_every_arango_writer_that_takes_a_collection_and_a_document_marks_or_delegates() -> None:
    """A generic writer can be handed a record: any function with a ``collection`` parameter that inserts, updates, replaces or upserts the documents it is given
    must mark them (``waiting_marked``), or hand them to one that does, or be listed with its reason. Writers of fixed non-record collections do not take one."""
    unexplained = unmarked_generic_writers(_functions(ARANGO))
    assert not unexplained, f"generic writers that can receive a record and neither mark nor delegate: {unexplained}"


@pytest.mark.parametrize("statement", [
    'f"UPSERT {{_key: @k}} INSERT @d REPLACE @d IN {collection}"',
    'f"FOR d IN @@c FILTER d._key == @k REPLACE d WITH @doc IN @@c"',
    'f"INSERT @doc INTO {collection}"',
])
def test_a_planted_generic_writer_that_does_not_mark_is_caught(statement: str) -> None:
    planted = f"async def put_document(self, collection: str, doc: dict) -> None:\n    await self.q({statement})\n"
    assert unmarked_generic_writers({"put_document": planted}) == ["put_document"]
    marked = planted.replace("await", "doc = waiting_marked(collection, doc)\n    await")
    assert unmarked_generic_writers({"put_document": marked}) == []
