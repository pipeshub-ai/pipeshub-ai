"""The graph migration chain is one line with no missing parent (static: no database needed).

``graph_0025`` (the record-group count) sits on main's ``graph_0024``. A parent that is missing is reported with its name, so a
chain broken by a merge shows up here and not in the middle of a migration run.
"""

from __future__ import annotations

import re
from pathlib import Path

GRAPH = Path(__file__).resolve().parents[1] / "versions" / "graph"


def _chain() -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(GRAPH.glob("0*.py")):
        text = path.read_text(encoding="utf-8")
        revision = re.search(r'^revision = "(\w+)"', text, re.MULTILINE)
        parent = re.search(r'^down_revision = "?(\w+)"?', text, re.MULTILINE)
        assert revision and parent, path.name
        found[revision[1]] = parent[1]
    return found


def test_every_graph_revision_has_its_parent_and_there_is_one_head() -> None:
    chain = _chain()
    missing = {parent for parent in chain.values() if parent not in chain and parent != "None"}
    assert not missing, f"revisions without a parent file: {sorted(missing)}"
    heads = [revision for revision in chain if revision not in chain.values()]
    assert len(heads) == 1, heads
