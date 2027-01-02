"""CG05: the scoped scan's cap, repo groups and callers (the plan review's killers for mutants the first tests miss)."""
import pytest

from app.agents.actions.code_graph import ops, query, search
from app.agents.actions.code_graph.ops import RecordAccess
from app.agents.actions.code_graph.search import search_code_impl

from .conftest import CONN, ORG, USER, FakeBlobStore, QueryGraphProvider

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _small_caps(monkeypatch) -> None:
    monkeypatch.setattr(ops, "_SCOPED_ORGS", set())
    monkeypatch.setattr(search, "_TEXT_SCAN_LIMIT", 3)
    monkeypatch.setattr(query, "_SELECT_SCAN_LIMIT", 3)


class Scoped(QueryGraphProvider):
    """Scope filled; ``extra`` adds code files ``(record id, path, connector, group)`` that sort wherever their path says."""

    def __init__(self, extra=(), *, unscoped=()) -> None:
        super().__init__()
        self.unscoped = set(unscoped)
        for rid, path, conn, group in extra:
            self.code_files[rid] = path
            self.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": conn, "virtualRecordId": f"v-{rid}",
                                 "recordGroupId": group}

    def _code_file_docs(self) -> list[dict]:
        docs = super()._code_file_docs()
        for d in docs:
            if d["_key"] not in self.unscoped:
                d["connectorId"] = self.records[d["_key"]]["connectorId"]
                d["recordGroupId"] = self.records[d["_key"]]["recordGroupId"]
        return sorted(docs, key=lambda d: d["filePath"])

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict:
        return {"done": True}


def _blob() -> FakeBlobStore:
    def f(text: str) -> dict:
        return {"block_containers": {"blocks": [{"code_metadata": {"qualified_name": "function:x", "kind": "function",
                                                                   "start_line": 1, "end_line": 2},
                                                 "data": {"text": text}}], "block_groups": []}}
    return FakeBlobStore({"v-a": f("def caller():\n    return target()"), "v-b": f("def target():\n    return 1")})


async def _scan(graph, *, path="*.py", repo=None) -> dict:
    return await search_code_impl(
        graph_provider=graph, blob_store=_blob(), connector_id=CONN, org_id=ORG, user_id=USER,
        pattern=r"target\s*\(", mode="regex", path=path, repo=repo, limit=50, max_limit=50, include_tests=True,
    )


FOREIGN = [(f"rec-o{i}", f"aaa/o{i}.py", "conn-other", "repo-o") for i in range(5)]


async def test_the_connectors_own_cap_is_reported() -> None:
    """The connector itself holds more code files than one scan reads: truncated stays true."""
    graph = Scoped(FOREIGN)
    out = await _scan(graph)        # CONN holds 4 code files, the cap is 3
    assert out.get("truncated") is True, out


async def test_a_sibling_repo_sharing_the_prefix_does_not_fill_the_cap() -> None:
    """Two repos of one connector at the same `src/` prefix: a repo-scoped scan reads only the asked repo's group."""
    sibling = [(f"rec-s{i}", f"src/0{i}.py", CONN, "repo-2") for i in range(5)]
    graph = Scoped(sibling)
    out = await _scan(graph, path="src/*.py", repo="repo-1")
    assert [(m["file_path"], m["line"]) for m in out.get("matches", [])] == [("src/a.py", 2), ("src/b.py", 1)], out


async def test_every_group_of_the_repo_is_read(monkeypatch) -> None:
    async def groups(*_a, **_k) -> list[str]:
        return ["repo-0", "repo-1"]     # an empty group first: the scan must not stop at it
    monkeypatch.setattr(query, "_repo_groups", groups)
    graph = Scoped([(f"rec-s{i}", f"src/0{i}.py", CONN, "repo-2") for i in range(5)])
    out = await _scan(graph, path="src/*.py", repo="repo-1")
    assert ("src/a.py", 2) in [(m["file_path"], m["line"]) for m in out.get("matches", [])], out


async def test_an_unscoped_row_is_read_once() -> None:
    graph = Scoped(FOREIGN, unscoped=("rec-a",))
    paths, capped, _ = await query.files_by_pattern(graph, ORG, "src/a.py", scan_limit=3, connector_id=CONN)
    assert list(paths) == ["rec-a"] and capped is False


async def test_select_by_path_reads_the_connectors_files() -> None:
    """query_code_graph's glob select: another connector's files sorting first do not use up its cap (OQ-2)."""
    graph = Scoped(FOREIGN)
    rows, _ = await query._select_by_path(graph, ORG, "*.py", CONN, RecordAccess(graph, ORG, USER))
    assert {"rec-a", "rec-b"} <= {r["recordId"] for r in rows}


async def test_a_missing_path_names_this_repos_directories() -> None:
    graph = Scoped(FOREIGN)
    out = await _scan(graph, path="nope/*.py")
    assert "holds: src" in out.get("error", ""), out


async def test_one_budget_bounds_every_scan_of_a_call() -> None:
    """The scopes and the read for unscoped rows share the org-wide scan's one budget: a call never reads more rows than it did."""
    read: list[int] = []

    class Counting(Scoped):
        async def get_nodes_by_field_prefix(self, *a, **k) -> list[dict]:
            rows = await super().get_nodes_by_field_prefix(*a, **k)
            read.append(len(rows))
            return rows

    out = await query.files_by_pattern(Counting(FOREIGN), ORG, "", scan_limit=3, connector_id=CONN)
    assert sum(read) <= 3 and out[1] is True
    assert len(read) == 1           # the connector filled the budget: nothing is left to read the org's rows with
    read.clear()
    await query.files_by_pattern(Counting(FOREIGN), ORG, "", scan_limit=6, connector_id=CONN)
    assert sum(read) <= 6


async def test_the_groups_of_a_repo_share_the_budget(monkeypatch) -> None:
    """Each record group reads what the groups before it left of the budget, so a repo of many groups reads no more rows than one scan."""
    read: list[int] = []

    async def groups(*_a, **_k) -> list[str]:
        return ["g1", "g2"]
    monkeypatch.setattr(query, "_repo_groups", groups)

    class Counting(Scoped):
        async def get_nodes_by_field_prefix(self, *a, **k) -> list[dict]:
            rows = await super().get_nodes_by_field_prefix(*a, **k)
            read.append(len(rows))
            return rows

    two_each = [(f"rec-{g}{i}", f"src/{g}/{i}.py", CONN, g) for g in ("g1", "g2") for i in range(2)]
    _, capped, _ = await query.files_by_pattern(Counting(two_each), ORG, "src/", scan_limit=3, connector_id=CONN, repo="acme/shop")
    assert sum(read) <= 3 and capped is True
    read.clear()
    three_in_g1 = [(f"rec-g1{i}", f"src/g1/{i}.py", CONN, "g1") for i in range(3)] + two_each[2:]
    await query.files_by_pattern(Counting(three_in_g1), ORG, "src/", scan_limit=3, connector_id=CONN, repo="acme/shop")
    assert read == [3]              # the first group filled the budget: the second is not asked


async def test_a_repo_scoped_scan_still_reads_the_unscoped_rows(monkeypatch) -> None:
    """The window for rows without the scope runs after a repo's groups too, and keeps only those rows: a sibling repo's scoped file
    would only add ids to the access check."""
    async def groups(*_a, **_k) -> list[str]:
        return ["repo-1"]
    monkeypatch.setattr(query, "_repo_groups", groups)
    graph = Scoped([("rec-s", "src/s.py", CONN, "repo-2")], unscoped=("rec-a",))
    paths, capped, _ = await query.files_by_pattern(graph, ORG, "src/", scan_limit=50, connector_id=CONN, repo="acme/shop")
    assert set(paths) == {"rec-a", "rec-b"} and capped is False
