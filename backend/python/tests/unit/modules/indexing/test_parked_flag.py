"""The parkedWhileOff flag: the rule, and the places that write CONNECTOR_OFF as a record's reason.

The index that finds records parked by a connector turn-off is keyed on the flag, so a writer that parks a record without it makes the record
invisible to the turn-on re-queue and the stranded-record sweeps. The static test fails when a new writer of that reason appears.
"""
from __future__ import annotations

import ast
import functools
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
from tests.support import app_tree

APP = Path(__file__).resolve().parents[4] / "app"
OFF = ProgressStatus.AUTO_INDEX_OFF.value

# (file, enclosing function) of every place that writes CONNECTOR_OFF as a record's reason, and what it writes through.
# Every reference to the turn-off reason in app/, by (file, function) and how many, whatever its form: the name, an alias of it, the module's
# attribute, or its text. A reference that is not in this table fails the test, and so does one more in a function that is: the person adding it
# must say whether it writes the reason (and then it goes through the flag rule, see record_diagnostics.parked_flag) or reads it.
# W = writes the reason as a record field, R = reads or compares it, F = the flag rule or the statement that backfills it.
EXPECTED: dict[tuple[str, str], tuple[str, int]] = {
    ("indexing_main.py", "process_single_record"): ("W", 1),                              # update_recovery_status dict
    ("indexing_main.py", "_sweep_queued_records_for_inactive_connectors"): ("W", 1),      # update_node dict
    ("indexing_main.py", "_parked_while_off_filters"): ("R", 1),                          # the walk's filter (the review's sixth "writer")
    ("indexing_main.py", "_expire"): ("R", 1),                                            # compares the stored reason
    ("connectors/services/vector_store_rebuild.py", "_park_unsent"): ("W", 1),            # expected and written together with the status
    ("modules/indexing/connector_off_events.py", "connector_off_updates"): ("W", 1),
    ("modules/indexing/connector_off_events.py", "auto_indexing_turned_off"): ("R", 1),   # a record parked while off is still indexed
    ("modules/indexing/connector_off_events.py", "_parked_while_off"): ("R", 1),          # a delete that is put back queues it again
    ("services/messaging/kafka/handlers/entity.py", "<module>"): ("R", 1),                # _PARKED_WHILE_OFF: the re-queue filter and its expected value
    ("services/messaging/kafka/handlers/entity.py", "_handle_app_disabled"): ("W", 1),    # reset_indexing_status_for_connector statement
    ("services/messaging/kafka/handlers/record.py", "process_event"): ("W", 2),           # __update_document_status, and the parse-now marker (not a record reason)
    ("services/messaging/kafka/handlers/record.py", "_switch_off_again"): ("W", 2),       # one compares the stored reason, one writes it with the status
    ("services/messaging/kafka/handlers/record.py", "_parked_while_off_on_manual"): ("R", 1),  # held for a manual index until its release
    ("modules/pipeline/followers.py", "_parked_while_connector_off"): ("R", 1),            # compares the stored reason of a twin: whether it will be indexed again
    ("modules/indexing/replaced_content.py", "write_end"): ("R", 1),                      # compares it; the store sets the flag on what it writes
    ("modules/indexing/record_diagnostics.py", "parked_flag"): ("F", 3),
    ("modules/indexing/record_diagnostics.py", "cypher_parked_flag"): ("F", 1),
    ("services/graph_db/neo4j/neo4j_provider.py", "get_documents_paginated"): ("R", 1),
    ("services/graph_db/neo4j/neo4j_provider.py", "_backfill_parked_flag"): ("F", 2),
}
WRITER_SITES = sum(n for kind, n in EXPECTED.values() if kind == "W")
MESSAGE = CONNECTOR_OFF


def _references_in(text: str) -> dict[str, int]:
    """References to the reason in one file's text by enclosing function. Aliases (``import CONNECTOR_OFF as X``), attributes
    (``user_errors.CONNECTOR_OFF``), ``getattr(m, "CONNECTOR_OFF")``, the name as text, and the message itself all count, so a variable,
    a subscript assignment or a second write in a listed function changes a count."""
    tree = ast.parse(text)
    aliases = {"CONNECTOR_OFF"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            aliases |= {a.asname for a in node.names if a.name == "CONNECTOR_OFF" and a.asname}
    counts: dict[str, int] = {}

    def walk(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            hit = (
                (isinstance(child, ast.Name) and child.id in aliases and isinstance(child.ctx, ast.Load))
                or (isinstance(child, ast.Attribute) and child.attr == "CONNECTOR_OFF")
                or (isinstance(child, ast.Constant) and child.value in ("CONNECTOR_OFF", MESSAGE))
            )
            if hit:
                counts[fn] = counts.get(fn, 0) + 1
            walk(child, name)

    walk(tree, "<module>")
    return counts


def _references(path: Path) -> dict[str, int]:
    return _references_in(path.read_text(encoding="utf-8-sig"))


@functools.lru_cache(maxsize=1)
def _scan() -> tuple[dict[tuple[str, str], int], list[str]]:
    """One pass over the tree's cached sources (``tests/support/app_tree``): the references by (file, function), and the files that star-import
    the reason's module. A file is parsed only when its text can hold one (a substring test first), so the pass costs a few files, not 2,250."""
    found: dict[tuple[str, str], int] = {}
    stars: list[str] = []
    for path, text in app_tree.sources(APP):
        rel = str(path.relative_to(APP))
        if rel.startswith("telemetry") or rel == "utils/user_errors.py":
            continue
        holds_reason = "CONNECTOR_OFF" in text or MESSAGE in text
        holds_star = "import *" in text and "user_errors" in text
        if not (holds_reason or holds_star):
            continue
        if holds_reason:
            for fn, n in _references_in(text).items():
                found[(rel, fn)] = n
        if holds_star and any(
            isinstance(n, ast.ImportFrom) and n.module == "app.utils.user_errors" and any(a.name == "*" for a in n.names) for n in ast.walk(ast.parse(text))
        ):
            stars.append(rel)
    return found, stars


def test_every_reference_to_the_turn_off_reason_is_accounted_for_by_function_and_count() -> None:
    found, _ = _scan()
    expected = {key: n for key, (_kind, n) in EXPECTED.items()}
    assert found == expected, (
        "a reference to CONNECTOR_OFF that is not listed, or a changed count. A writer must set the flag "
        f"(record_diagnostics.parked_flag) and be listed with W: new {sorted(set(found) - set(expected))}, "
        f"changed {sorted(k for k in found if k in expected and found[k] != expected[k])}, gone {sorted(set(expected) - set(found))}")


def test_a_star_import_of_the_reason_module_is_not_used_to_hide_a_writer() -> None:
    assert _scan()[1] == []


def test_the_guard_sees_the_forms_that_slipped_past_the_first_one(tmp_path: Path) -> None:
    source = tmp_path / "w.py"
    source.write_text(
        "from app.utils.user_errors import CONNECTOR_OFF as X\nfrom app.utils import user_errors\n"
        "def a(f):\n    f['reason'] = X\n"
        "def b():\n    return {'reason': user_errors.CONNECTOR_OFF}\n"
        "def c():\n    why = X\n    return {'reason': why}\n"
        "def d():\n    return getattr(user_errors, 'CONNECTOR_OFF')\n"
    )
    assert _references(source) == {"a": 1, "b": 1, "c": 1, "d": 1}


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
])
def test_a_write_that_leaves_the_park_clears_the_flag_and_one_that_does_not_touch_it_leaves_it(fields: dict, expected: dict) -> None:
    assert parked_flag(fields) == expected


def test_the_turn_off_reason_written_without_a_status_is_refused() -> None:
    """A reason alone cannot say whether the record is parked: the flag would disagree with the reason walk."""
    with pytest.raises(ValueError, match="with its status"):
        parked_flag({"reason": CONNECTOR_OFF})
