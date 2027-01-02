"""CG05: the text scan behind `unlinked_call_sites` (and every path-scoped text search) reads the asked
connector's files, not the first 20,000 of the org; matches lines off the event loop; and names the
sites' callers with bounded concurrent outlines."""
import asyncio
import threading

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import ops, search
from app.agents.actions.code_graph.search import search_code_impl

from .conftest import CODE_FILES, CONN, ORG, USER, FakeBlobStore, QueryGraphProvider

pytestmark = pytest.mark.asyncio

OTHER = "conn-other"
# More than the scan reads (search._TEXT_SCAN_LIMIT), all sorting before this connector's `src/`.
OTHER_FILES = search._TEXT_SCAN_LIMIT + 1
CALL = r"(?<![\w.])target\s*\("


@pytest.fixture(autouse=True)
def _no_scope_memo(monkeypatch) -> None:
    """Which orgs carry their scope is memoised per process; each test says so itself."""
    monkeypatch.setattr(ops, "_SCOPED_ORGS", set())


class BigOrg(QueryGraphProvider):
    """An org whose other connector holds more code files than one scan reads, at paths that sort first.
    Code files carry their scope (the backfill ran) unless listed in ``unscoped``."""

    def __init__(self, *, scope_ready: bool = True, unscoped: tuple[str, ...] = (), others: int = OTHER_FILES) -> None:
        super().__init__()
        self.scope_ready = scope_ready
        self.unscoped = set(unscoped)
        self.prefix_rows_read = 0
        self.prefix_scans: list[dict] = []
        self.acl_ids: list[int] = []
        for i in range(others):
            rid = f"rec-o{i}"
            self.code_files[rid] = f"aaa/f{i:05d}.py"
            self.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": OTHER, "virtualRecordId": f"v-o{i}",
                                 "recordGroupId": "repo-other"}
        self._docs = None

    def _code_file_docs(self) -> list[dict]:
        if self._docs is None:  # 20,001 rows: built once, not per call
            docs = super()._code_file_docs()
            for d in docs:
                if d["_key"] not in self.unscoped:
                    d["connectorId"] = self.records[d["_key"]]["connectorId"]
                    d["recordGroupId"] = self.records[d["_key"]]["recordGroupId"]
            self._docs = sorted(docs, key=lambda d: d["filePath"])  # the (orgId, filePath) index order
        return self._docs

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        return {"done": True} if self.scope_ready else None

    async def get_nodes_by_field_prefix(self, collection, field_name, prefix, filters=None, limit=400,
                                        transaction=None, raise_on_error=False, return_fields=None) -> list[dict]:
        rows = await super().get_nodes_by_field_prefix(collection, field_name, prefix, filters, limit,
                                                       transaction, raise_on_error, return_fields)
        if collection == CODE_FILES:
            self.prefix_rows_read += len(rows)
            self.prefix_scans.append(dict(filters or {}))
        return rows

    async def filter_accessible_record_ids(self, record_ids, user_id, org_id, *, transaction=None) -> set[str]:
        self.acl_ids.append(len(record_ids))
        return await super().filter_accessible_record_ids(record_ids, user_id, org_id, transaction=transaction)


def _file(qualified_name: str, text: str) -> dict:
    return {"block_containers": {"blocks": [{
        "code_metadata": {"qualified_name": qualified_name, "kind": "function", "start_line": 1, "end_line": 2},
        "data": {"text": text}}], "block_groups": []}}


def _blob() -> FakeBlobStore:
    return FakeBlobStore({"v-a": _file("function:caller", "def caller():\n    return target()"),
                          "v-b": _file("function:target", "def target():\n    return 1")})


async def _scan(graph: BigOrg) -> dict:
    return await search_code_impl(
        graph_provider=graph, blob_store=_blob(), connector_id=CONN, org_id=ORG, user_id=USER,
        pattern=CALL, mode="regex", path="*.py", limit=5000, max_limit=5000, include_tests=True,
    )


async def test_a_scan_reads_this_connectors_files_however_many_the_org_holds() -> None:
    """On main the 20,000-row scan is org-wide: it fills with the other connector's paths, keeps none of
    this connector's, and answers 'no file' + truncated -- having scanned the wrong files."""
    graph = BigOrg()
    out = await _scan(graph)
    assert "error" not in out, out
    # src/b.py's `def target(` matches too; _with_unlinked_sites drops definitions.
    assert [(m["file_path"], m["line"]) for m in out["matches"]] == [("src/a.py", 2), ("src/b.py", 1)]
    # The window for rows without the scope used the rest of the budget but found none: no sign that any lie past it.
    assert out["truncated"] is False
    # The connector's rows are read by its scope first; the org's rows only fill what is left of the one budget the
    # org-wide scan had (for rows without the scope), so no call reads more than main did. Only this connector's rows are ACL-checked.
    assert graph.prefix_scans[0] == {"orgId": ORG, "connectorId": CONN}
    assert graph.prefix_rows_read <= search._TEXT_SCAN_LIMIT
    assert sum(graph.acl_ids) <= 10


async def test_a_code_file_written_without_its_scope_is_still_scanned() -> None:
    """A row an older build wrote after the backfill settled has no connectorId: the rest of the scan's budget reads the
    org's rows under the prefix and keeps those, and the caller keeps them when their record is in the connector."""
    graph = BigOrg(unscoped=("rec-a",), others=50)
    out = await _scan(graph)
    assert ("src/a.py", 2) in [(m["file_path"], m["line"]) for m in out["matches"]]


async def test_past_the_budget_an_unscoped_row_is_not_read_but_the_scoped_ones_are() -> None:
    """The known limit (IMPL-NOTES OQ-1): no index on Neo4j can seek a row without connectorId, so the unscoped rows are
    read only within the budget the org-wide scan had. The connector's scoped files are all read regardless."""
    graph = BigOrg(unscoped=("rec-a",))
    out = await _scan(graph)
    found = [(m["file_path"], m["line"]) for m in out["matches"]]
    assert ("src/b.py", 1) in found and ("src/a.py", 2) not in found
    assert graph.prefix_rows_read <= search._TEXT_SCAN_LIMIT


async def test_before_the_backfill_the_scan_stays_org_wide_and_says_it_was_cut_short() -> None:
    """Until the org is marked, codeFiles rows may lack their scope: the old org-wide scan runs, and its cap is reported."""
    graph = BigOrg(scope_ready=False)
    out = await _scan(graph)
    assert out.get("truncated") is True


async def test_the_unlinked_sites_of_a_big_org_name_the_call() -> None:
    graph = BigOrg()
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": graph, "blob_store": _blob()})
    out = await tool._with_unlinked_sites({"neighbors": []}, CONN, None, "function:target", set(),
                                          include_tests=True, target_path="src/b.py")
    sites = out["unlinked_call_sites"]
    assert [(s["file_path"], s["line"]) for s in sites["sites"]] == [("src/a.py", 2)]
    assert "truncated" not in sites


async def test_a_full_window_is_cut_short_only_when_it_kept_an_unscoped_row() -> None:
    """The window reads the org's rows under the prefix with what the scopes left of the budget. Filled, and holding a row without the scope,
    it says such rows exist in this org and more may lie past it; filled with scoped rows only, the scan is not reported as cut short."""
    from app.agents.actions.code_graph import query
    # the connector's 4 rows, then 6 of the org's 10: the window is full
    paths, capped, _ = await query.files_by_pattern(BigOrg(others=6, unscoped=("rec-o0",)), ORG, "", scan_limit=10, connector_id=CONN)
    assert "rec-o0" in paths and capped is True
    _, capped, _ = await query.files_by_pattern(BigOrg(others=6), ORG, "", scan_limit=10, connector_id=CONN)
    assert capped is False
    # not full: the connector's 2 rows under src/, then the org's 2 there fit in the 8 left
    _, capped, _ = await query.files_by_pattern(BigOrg(others=6, unscoped=("rec-a",)), ORG, "src/", scan_limit=10, connector_id=CONN)
    assert capped is False


async def test_lines_are_matched_off_the_event_loop() -> None:
    """A CPU-bound match over up to 1,000 files must not block the worker's other requests."""
    loop_thread = threading.get_ident()
    seen: set[int] = set()
    names: set[str] = set()

    class Spy:
        pattern = "target"

        def search(self, _text: str) -> None:
            seen.add(threading.get_ident())
            names.add(threading.current_thread().name)

    graph = QueryGraphProvider()
    records = {"rec-a": {**graph.records["rec-a"], "virtualRecordId": "v-a"}}
    pool = search._MATCH_POOL
    await search._grep(graph, _blob(), ORG, Spy(), {"rec-a": "src/a.py"}, records, include_tests=True)
    assert seen and loop_thread not in seen
    # On the module's own two threads: not the loop's default pool, which the worker's DNS and storage calls share, and not a pool per call.
    assert search._MATCH_POOL is pool and pool._max_workers == 2
    assert all(name.startswith("codegraph-grep") for name in names)


async def test_site_callers_are_named_by_concurrent_bounded_outlines(monkeypatch) -> None:
    in_flight = peak = 0

    async def outline(**kwargs) -> dict:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        for _ in range(3):
            await asyncio.sleep(0)
        in_flight -= 1
        if kwargs["file_path"] == "f3.py":
            raise RuntimeError("store down")
        return {"symbols": [{"qualified_name": f"function:in_{kwargs['file_path'][:-3]}", "lines": "1-9"}]}

    monkeypatch.setattr(cg, "outline_impl", outline)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": QueryGraphProvider(), "blob_store": object()})
    sites = [{"file_path": f"f{i}.py", "line": 2, "text": "target()"} for i in range(cg._SITES_SHOWN)]
    await tool._name_site_callers(sites, CONN, None, include_tests=True)
    assert 1 < peak <= 4
    # One file's outline failing leaves the others named.
    assert "in" not in sites[3] and sites[4]["in"] == "function:in_f4"


async def test_a_scan_that_fails_leaves_the_answer_as_it_was(monkeypatch, caplog) -> None:
    """An outage of the scoped scan is not an empty scan: the graph's answer stands, the failure is logged, and
    `unlinked_call_sites` says it is a floor (`truncated`, count 0) rather than reading as 'no unlinked sites'."""
    graph = BigOrg(others=1)

    async def down(*_a, **_k) -> list[dict]:
        raise ConnectionError("graph store unavailable")

    monkeypatch.setattr(graph, "get_nodes_by_field_prefix", down)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": graph, "blob_store": _blob()})
    with caplog.at_level("WARNING"):
        out = await tool._with_unlinked_sites({"neighbors": []}, CONN, None, "function:target", set(),
                                              include_tests=True, target_path="src/b.py")
    assert out["neighbors"] == []
    sites = out["unlinked_call_sites"]
    assert (sites["count"], sites["sites"], sites["truncated"]) == (0, [], True)
    assert "failed" in sites["note"]
    assert "unlinked call sites unavailable" in caplog.text


async def test_a_directory_listing_reads_this_connectors_files_however_many_the_org_holds() -> None:
    """The listing's scan shares the scope: another connector's files that sort first do not fill its window."""
    from app.agents.actions.code_graph import query
    listing = await query._list_children(BigOrg(others=query._LIST_SCAN_LIMIT), ORG, USER, "", CONN, 50, include_tests=True)
    assert [d["path"] for d in listing["directories"]] == ["src", "web"] and listing["truncated"] is False, listing


async def test_an_empty_listing_cut_short_is_still_answered_as_a_directory() -> None:
    """Before the backfill the scan is org-wide: a window another connector filled lists nothing here, but it says it was cut short
    rather than calling a bare directory name 'not a path'."""
    from app.agents.actions.code_graph import query
    out = await query.query_code_graph_impl(
        graph_provider=BigOrg(scope_ready=False, others=query._LIST_SCAN_LIMIT), org_id=ORG, user_id=USER, connector_id=CONN, select="aaa",
    )
    assert out.get("resolved_as") == "directory" and out["truncated"] is True and not out["files"], out
