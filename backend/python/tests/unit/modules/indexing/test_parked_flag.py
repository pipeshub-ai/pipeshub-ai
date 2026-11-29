"""The parkedWhileOff flag: the rule, and the places that write CONNECTOR_OFF as a record's reason.

The index that finds records parked by a connector turn-off is keyed on the flag, so a writer that parks a record without it makes the record
invisible to the turn-on re-queue and the stranded-record sweeps. The static test fails when a new writer of that reason appears.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.indexing.connector_off_events import connector_off_updates
from app.modules.indexing.record_diagnostics import (
    PARKED_WHILE_OFF,
    cypher_parked_flag,
    parked_flag,
    with_parked_flag,
)
from app.utils.user_errors import CONNECTOR_OFF

APP = Path(__file__).resolve().parents[4] / "app"
OFF = ProgressStatus.AUTO_INDEX_OFF.value

# (file, enclosing function) of every place that writes CONNECTOR_OFF as a record's reason, and what it writes through.
WRITERS = {
    ("indexing_main.py", "process_single_record"): "update_recovery_status dict (line 470)",
    ("indexing_main.py", "_sweep_queued_records_for_inactive_connectors"): "update_node dict (line 1616)",
    ("modules/indexing/connector_off_events.py", "connector_off_updates"): "dict (line 231)",
    ("services/messaging/kafka/handlers/entity.py", "_handle_app_disabled"): "reset_indexing_status_for_connector statement (line 1034)",
    ("services/messaging/kafka/handlers/record.py", "process_event"): "__update_document_status dict (line 2928)",
}
# indexing_main.py:2372, which the review listed as a sixth writer, is the filter of ``_pages_parked_while_off`` (a read), so five places write
# it. Reads and a marker, named so they are not mistaken for writers: the filter of the parked walk, the backfill's parameters, and the parse-now marker.
NOT_WRITERS = {
    ("indexing_main.py", "_pages_parked_while_off"),
    ("services/messaging/kafka/handlers/entity.py", "<module>"),      # _PARKED_WHILE_OFF: the re-queue filter and its expected value
    ("services/graph_db/neo4j/neo4j_provider.py", "_parked_flag_in_use"),
}


def _writes(path: Path) -> list[tuple[str, int]]:
    """Where CONNECTOR_OFF is the value of a ``"reason"`` entry of a dict or of a ``reason=`` argument, with the enclosing function."""
    tree = ast.parse(path.read_text())
    found: list[tuple[str, int]] = []

    def is_off(node: ast.AST | None) -> bool:
        return isinstance(node, ast.Name) and node.id == "CONNECTOR_OFF"

    def walk(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.Dict):
                found.extend((fn, v.lineno) for k, v in zip(child.keys, child.values, strict=True)
                             if isinstance(k, ast.Constant) and k.value == "reason" and is_off(v))
            if isinstance(child, ast.Call):
                found.extend((fn, kw.value.lineno) for kw in child.keywords if kw.arg == "reason" and is_off(kw.value))
            walk(child, name)

    walk(tree, "<module>")
    return found


def test_every_writer_of_the_connector_off_reason_is_one_of_the_listed_six() -> None:
    found: dict[tuple[str, str], list[int]] = {}
    for path in APP.rglob("*.py"):
        rel = str(path.relative_to(APP))
        if rel.startswith("telemetry") or "CONNECTOR_OFF" not in path.read_text():
            continue
        for fn, line in _writes(path):
            found.setdefault((rel, fn), []).append(line)
    new = set(found) - set(WRITERS) - NOT_WRITERS
    assert not new, f"a new writer of CONNECTOR_OFF: it must set the flag (record_diagnostics.parked_flag) and be listed in WRITERS: {sorted(new)}"
    assert set(WRITERS) <= set(found), f"listed writers that no longer write it: {set(WRITERS) - set(found)}"
    assert len(WRITERS) == 5


@pytest.mark.parametrize("fields", [
    {"parsingStatus": OFF, "indexingStatus": OFF, "extractionStatus": OFF, "processingStartedAt": None, "reason": CONNECTOR_OFF},   # indexing_main.py:470
    {"indexingStatus": OFF, "processingStartedAt": None, "reason": CONNECTOR_OFF},                                                    # :1616, :2372
    connector_off_updates({"extractionStatus": "NOT_STARTED"}),                                                                       # connector_off_events.py:231
    {"indexingStatus": OFF, "extractionStatus": "NOT_STARTED", "reason": CONNECTOR_OFF},                                              # record.py:2928 via __update_document_status
])
def test_each_field_writer_of_the_park_sets_the_flag(fields: dict) -> None:
    assert with_parked_flag(fields)[PARKED_WHILE_OFF] is True


def test_the_reset_statement_sets_the_flag_for_the_park_and_clears_it_for_anything_else() -> None:
    clause = cypher_parked_flag("n", "$status", "$reason")
    assert "THEN true" in clause and f"'{OFF}'" in clause and CONNECTOR_OFF.replace("'", "\\'") in clause
    assert "ELSE null" in clause


@pytest.mark.parametrize(("fields", "expected"), [
    ({"indexingStatus": "QUEUED"}, {PARKED_WHILE_OFF: None}),
    ({"indexingStatus": "COMPLETED", "reason": None}, {PARKED_WHILE_OFF: None}),
    ({"indexingStatus": OFF, "reason": "filtered out"}, {PARKED_WHILE_OFF: None}),
    ({"reason": None}, {PARKED_WHILE_OFF: None}),
    ({"indexingStatus": OFF}, {}),
    ({"extractionStatus": "FAILED"}, {}),
    ({"reason": CONNECTOR_OFF}, {}),
])
def test_a_write_that_leaves_the_park_clears_the_flag_and_one_that_does_not_touch_it_leaves_it(fields: dict, expected: dict) -> None:
    assert parked_flag(fields) == expected
