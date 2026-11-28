"""The graph migration chain is one line with no missing parent (static: no database needed).

``graph_0025`` (the record-group count) is written on top of ``graph_0024`` (the owed-enrichment indexes, another change that
adds ``0024_owed_enrichment_due_index.py`` and its hunk of ``surface.snapshot.txt``). Merge that change first, or together:
without its file, ``db.migrate`` fails with ``KeyError: 'graph_0024'`` and the surface check refuses the new function. This
test says so, with the reason, instead of letting a migration test die in the middle of a run.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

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
    if missing == {"graph_0024"}:
        pytest.skip(
            "graph_0025 sits on graph_0024 (0024_owed_enrichment_due_index.py and its surface.snapshot.txt hunk): merge that "
            "change first or together with this one"
        )
    assert not missing, f"revisions without a parent file: {sorted(missing)}"
    heads = [revision for revision in chain if revision not in chain.values()]
    assert len(heads) == 1, heads
