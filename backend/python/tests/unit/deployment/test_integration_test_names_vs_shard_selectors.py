"""A real-store test whose name holds a store name runs in that store's CI shard whatever its parameter.

``backend-matrix.yml`` picks the tests of a shard with ``pytest -k <store>``; ``-k`` matches the whole test id, so a test named
``test_the_arango_copy_...`` that is parametrised over Neo4j and ArangoDB also runs its ``[neo4j]`` case in the ArangoDB shard, where Neo4j is
not up, and errors at setup. The duplicate-copy and named-entity real-store tests keep store names out of their function names.
"""

import ast
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[5]
TESTS = ROOT / "backend/python/tests"
FILES = (
    "integration/graph_db/test_duplicate_promotion_before_enrichment_real_backends.py",
    "integration/graph_db/test_named_entity_graph_contract.py",
    "integration/test_duplicate_searchable_while_classifying_e2e.py",
    "integration/test_duplicate_legacy_twin_copies_settle_e2e.py",
    "integration/test_duplicate_copies_found_by_real_search_e2e.py",
    "integration/test_duplicate_handoff_window_e2e.py",
    "integration/test_duplicate_handoff_window_fuzz_e2e.py",
)


def _selector_words() -> set[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/backend-matrix.yml").read_text(encoding="utf-8"))
    words: set[str] = set()
    for job in workflow["jobs"].values():
        for entry in (job.get("strategy") or {}).get("matrix", {}).get("include", []) or []:
            if isinstance(entry, dict) and entry.get("select"):
                words |= set(re.findall(r"[A-Za-z0-9_]+", str(entry["select"]))) - {"or", "and", "not"}
    return words


def test_the_shard_selectors_are_store_names() -> None:
    assert {"neo4j", "arango"} <= _selector_words()


def test_no_duplicate_copy_real_store_test_has_a_shard_selector_in_its_name() -> None:
    words = _selector_words()
    hits = []
    for name in FILES:
        for node in ast.walk(ast.parse((TESTS / name).read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
                hits += [f"{name}::{node.name} ({word})" for word in sorted(words) if word in node.name.lower()]
    assert hits == []
