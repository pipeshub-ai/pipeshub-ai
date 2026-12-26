"""Every column of graph.nodes is classified as read or not read by the kg and stats capture triggers.

The kg capture returns at once from an update that changes no key and no document (kg_0039): that is right only while the triggers read
nothing of a row but its key columns and ``doc``. A new column of graph.nodes fails here until it is classified, and a column classified as
not read fails here once a trigger names it.
"""
from __future__ import annotations

import re
from pathlib import Path

DB = Path(__file__).resolve().parents[5] / "db"
SNAPSHOT = DB / "surface.snapshot.txt"

#: What the capture triggers on graph.nodes read of a row.
READ = {"org_id": "key column", "coll": "key column", "id": "key column", "doc": "the document: kg.proj_doc and the stats fields"}
NOT_READ = {"rv": "a record's resolved values, written by write_resolved_values; an output of the record index, never projected"}


def _columns() -> set[str]:
    return set(re.findall(r"^column graph\.nodes\.(\w+) ", SNAPSHOT.read_text(), re.M))


def _capture() -> str:
    """kg.log_graph_change as kg_0039 leaves it."""
    source = (DB / "versions" / "kg" / "0039_capture_skips_unchanged_documents.sql").read_text()
    return re.search(r"CREATE OR REPLACE FUNCTION kg\.log_graph_change\(\).*?END \$fn\$;", source, re.S).group(0)


def _early_exit() -> str:
    return re.search(r"BEGIN\n(.*?)PERFORM set_config\('kg\.wrote'", _capture(), re.S).group(1)


def _capture_bodies() -> dict[str, str]:
    stats = re.search(r"CREATE FUNCTION graph\.stats_log_change\(\).*?END \$fn\$;", (DB / "versions" / "graph" / "0021_connector_stats_counts.sql").read_text(),
                      re.S).group(0)
    return {"kg.log_graph_change": re.sub(r"--[^\n]*", "", _capture()), "graph.stats_log_change": stats}


def test_every_column_of_graph_nodes_is_classified_for_the_capture_triggers() -> None:
    assert not set(READ) & set(NOT_READ)
    assert _columns() == set(READ) | set(NOT_READ), "classify the new column of graph.nodes here, and check the early exit of kg.log_graph_change"


def test_the_capture_triggers_on_graph_nodes_are_the_ones_classified() -> None:
    functions = set(re.findall(r"^trigger graph\.nodes \w+ enabled=\w+ function=([\w.]+)\(\)", SNAPSHOT.read_text(), re.M))
    assert {"kg.log_graph_change", "graph.stats_log_change"} <= functions


def test_no_capture_trigger_reads_a_column_classified_as_not_read() -> None:
    for name, body in _capture_bodies().items():
        for column in NOT_READ:
            assert not re.search(rf"\b{column}\b", body), f"{name} reads {column}: classify it as read and change kg_0039's early exit"


def test_the_early_exit_compares_every_column_the_capture_reads() -> None:
    exit_ = _early_exit()
    for column in READ:
        assert re.search(rf"\bo\.{column}\b", exit_) and re.search(rf"\bn\.{column}\b", exit_), column
