"""The graph migration chain is one line with no missing parent (static: no database needed).

A parent that is missing is reported with its name, so a chain broken by a merge shows up here and not in the middle of a
migration run.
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


VERSIONS = GRAPH.parent


def _branch_chain(branch: Path) -> dict[str, list[str]]:
    """revision -> the files that declare it, for a branch's own steps (an ``0*.py`` file in the branch directory)."""
    found: dict[str, list[str]] = {}
    for path in sorted(branch.glob("0*.py")):
        revision = re.search(r'^revision = "(\w+)"', path.read_text(encoding="utf-8"), re.MULTILINE)
        assert revision, path.name
        found.setdefault(revision[1], []).append(path.name)
    return found


def test_no_two_steps_of_any_branch_share_a_revision_id() -> None:
    """Two pull requests that each add the next number merge cleanly and break every migrate job (Alembic refuses the graph)."""
    dupes = {
        f"{branch.name}:{rev}": files
        for branch in sorted(p for p in VERSIONS.iterdir() if p.is_dir())
        for rev, files in _branch_chain(branch).items()
        if len(files) > 1
    }
    assert not dupes, f"revision ids declared by more than one file: {dupes}"


def test_every_branch_is_one_line_with_one_head() -> None:
    for branch in sorted(p for p in VERSIONS.iterdir() if p.is_dir() and any(p.glob("0*.py"))):
        parents: dict[str, str] = {}
        for path in sorted(branch.glob("0*.py")):
            text = path.read_text(encoding="utf-8")
            revision = re.search(r'^revision = "(\w+)"', text, re.MULTILINE)
            parent = re.search(r'^down_revision = "?(\w+)"?', text, re.MULTILINE)
            assert revision and parent, path.name
            parents[revision[1]] = parent[1]
        heads = [r for r in parents if r not in parents.values()]
        assert len(heads) == 1, f"{branch.name}: heads {heads}"
