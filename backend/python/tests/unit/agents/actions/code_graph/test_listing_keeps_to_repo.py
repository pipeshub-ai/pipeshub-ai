"""A connected app limited to one repository of a connector that holds two gets, from every code-graph route, what it would
get if the other repository did not exist: the directory listing and the path scan keep to the route's ``repo`` pin like
every other read, and the other repository's files do not use up a scan or fan-out cap. The same person without the limit
but unable to read the other repository gets the same answers (unreadable == missing).
"""
import json
import re

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import ops, query
from app.api.routes import code_graph as routes
from app.models.entities import RecordType
from tests.unit.agents.actions.code_graph.conftest import (
    BLOCKS,
    CONN,
    ORG,
    USER,
    FakeBlobStore,
    QueryGraphProvider,
    _block,
)
from tests.unit.agents.actions.code_graph.test_external_access import (
    LIMITED,
    Repos,
    _client,
    _limit_admits,
)
from tests.unit.agents.actions.code_graph.test_repo_identity import BLOBS as BASE_BLOBS
from tests.unit.agents.actions.code_graph.test_repo_identity import _blob

OTHER_COMMIT = "feedfacefeedfacefeedfacefeedfacefeedface"
ROOT = "lf-root"
# (record, path, group, symbol). The other repo's files come first, so they reach a scan cap first; billing/ is in both repos.
FILES = [
    ("rec-b1", "billing/ledger.py", "g-admin-code", "post_entry"),
    ("rec-b2", "billing/report.py", "g-admin-code", "make_report"),
    ("rec-b3", "ops/run.py", "g-admin-code", "run_job"),
    ("rec-b4", "billing/internal/rates.py", "g-admin-code", "rate_table"),
    ("rec-cart", "billing/cart.py", "g-shop-code", "add_item"),
]
# Anything of the other repository an answer could carry: paths, directories, symbols, ids, its name and its commit.
OTHER = ("ledger", "post_entry", "report.py", "make_report", "ops/run", "run.py", "run_job", "internal", "rates", "rate_table",
         "rec-b", "rec-admin", "g-admin", "only_admin", "acme/admin", "'admin'", OTHER_COMMIT)


class World(Repos, QueryGraphProvider):
    """Repos A (shop) and B (admin) of one connector. ``local_folder`` files them as that connector does: flat groups named by
    their relative path, beside the root folder's own group. ``scoped``: the scope backfill has settled."""

    def __init__(self, with_other=True, scoped=False, local_folder=False, edges=False, deny=()) -> None:
        super().__init__()
        self.scoped = scoped
        self.deny_records = set(deny)
        for rid in ("rec-a", "rec-b", "rec-c", "rec-d"):
            self.records.pop(rid, None)
            self.code_files.pop(rid, None)
        self.blocks = {k: b for k, b in self.blocks.items() if b["recordId"] in ("rec-shop", "rec-admin")}
        self.edges = []
        for rid, path, group, name in FILES:
            key = f"k_{name}"
            self.blocks[key] = {**_block(key, rid, path, f"{rid}_{name}", name), "recordGroupId": group}
            self.blocks[key].pop("filePath")
            self.code_files[rid] = path
            self.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "recordGroupId": group,
                                 "virtualRecordId": f"v-{rid}", "recordType": RecordType.CODE_FILE.value}
            if group == "g-admin-code":
                self.commits[rid] = OTHER_COMMIT
        self.commits["rec-admin"] = OTHER_COMMIT
        if local_folder:
            self.groups = [
                {"_key": "g-shop-code", "orgId": ORG, "connectorId": CONN, "externalGroupId": f"{ROOT}:shop-code-repository",
                 "groupName": "shop"},
                {"_key": "g-root", "orgId": ORG, "connectorId": CONN, "externalGroupId": ROOT, "groupName": "work"},
                {"_key": "g-admin-code", "orgId": ORG, "connectorId": CONN, "externalGroupId": f"{ROOT}:admin-code-repository",
                 "groupName": "admin"},
            ]
        if edges:  # within each repo, as the per-repo edge build writes them
            self.edges += [
                {"_from": f"{BLOCKS}/k_shop", "_to": f"{BLOCKS}/k_add_item", "relationshipType": "CALLS"},
                {"_from": f"{BLOCKS}/k_post_entry", "_to": f"{BLOCKS}/k_make_report", "relationshipType": "CALLS"},
                {"_from": f"{BLOCKS}/k_make_report", "_to": f"{BLOCKS}/k_run_job", "relationshipType": "CALLS"},
            ]
        if not with_other:
            gone = {rid for rid, r in self.records.items() if r.get("recordGroupId") == "g-admin-code"}
            for rid in gone:
                self.records.pop(rid)
                self.code_files.pop(rid, None)
            self.blocks = {k: b for k, b in self.blocks.items() if b["recordId"] not in gone}
            self.edges = [e for e in self.edges if all(not e[end].endswith(k) for end in ("_from", "_to")
                                                       for k in ("k_post_entry", "k_make_report", "k_run_job"))]
            self.groups = [g for g in self.groups if g["_key"] not in ("g-admin-code", "g-admin")]
        self.record_groups = {g["_key"]: g for g in self.groups}

    async def get_sync_point(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        from app.migrations.code_path_scope_migration import marker_key
        return {"done": True} if self.scoped and key == marker_key(ORG) else None

    def _code_file_docs(self) -> list[dict]:
        docs = super()._code_file_docs()
        for doc in docs:
            doc.update(language="python", fileRole="source")
        if self.scoped:  # the scope on every row, as the stores hold it once the backfill settled
            for doc in docs:
                doc.update(connectorId=CONN, recordGroupId=self.records[doc["_key"]]["recordGroupId"])
        return docs


BLOBS = FakeBlobStore({**BASE_BLOBS.records, **{
    f"v-{rid}": _blob(f"def {name}():\n    return '{path}'\n", f"function:{name}") for rid, path, _, name in FILES}})

PATCH = ("diff --git a/billing/report.py b/billing/report.py\n--- a/billing/report.py\n+++ b/billing/report.py\n"
         "@@ -1,2 +1,2 @@\n-def make_report():\n+def make_report():  # x\n     return 1\n")


def _calls(repo: str) -> list[tuple[str, str, dict | None]]:
    """Every route, on A's paths, B's paths and paths both hold."""
    r = {"repo": repo}
    a = {**r, "file_path": "billing/cart.py", "qualified_name": "function:add_item"}
    return [
        ("get", "/repos", None),
        ("post", "/query", {**r, "select": "billing/"}),
        ("post", "/query", {**r, "select": "billing/", "include_tests": True}),
        ("post", "/query", {**r, "select": "billing/internal/"}),
        ("post", "/query", {**r, "select": "ops/"}),
        ("post", "/query", {**r, "select": "ops"}),
        ("post", "/query", {**r, "select": "billing/*"}),
        ("post", "/query", {**r, "select": "**"}),
        ("post", "/query", {**r, "select": "billing/cart.py"}),
        ("post", "/query", {**r, "select": "billing/report.py"}),
        ("post", "/query", {**r, "select": "ops/run.py"}),
        ("post", "/search", {**r, "pattern": "make_report"}),
        ("post", "/search", {**r, "pattern": "rate_table"}),
        ("post", "/search", {**r, "pattern": "make", "path": "billing/"}),
        ("post", "/search", {**r, "pattern": "return", "mode": "text"}),
        ("post", "/search", {**r, "pattern": "return", "mode": "text", "path": "billing/"}),
        ("post", "/search", {**r, "pattern": "ret.rn", "mode": "regex", "path": "ops/"}),
        ("post", "/search", {**r, "pattern": "x", "path": "billing/internal/"}),
        ("post", "/outline", {**r, "file_path": "billing/cart.py"}),
        ("post", "/outline", {**r, "file_path": "billing/report.py"}),
        ("post", "/read", {**r, "file_path": "billing/report.py"}),
        ("post", "/read", {**r, "file_path": "billing/internal/rates.py"}),
        ("post", "/read", {**r, "file_path": "app/main.py"}),
        ("post", "/neighbours", a),
        ("post", "/neighbours", {**a, "direction": "outbound"}),
        ("post", "/neighbours", {**r, "file_path": "billing/report.py"}),
        ("post", "/neighbours", {**r, "qualified_name": "function:make_report"}),
        ("post", "/neighbours", {**r, "file_path": "billing/ledger.py", "qualified_name": "function:post_entry",
                                 "direction": "outbound"}),
        ("post", "/impact", a),
        ("post", "/impact", {**r, "file_path": "billing/report.py", "qualified_name": "function:make_report"}),
        ("post", "/impact", {**r, "file_path": "ops/run.py", "qualified_name": "function:run_job"}),
        ("post", "/history", {**r, "file_path": "billing/report.py"}),
        ("post", "/history", {**r, "file_path": "ops/run.py"}),
        ("post", "/entry-points", r),
        ("post", "/path", {**r, "file_path_a": "app/main.py", "qualified_name_a": "function:create_app",
                           "file_path_b": "billing/report.py", "qualified_name_b": "function:make_report"}),
        ("post", "/path", {**r, "file_path_a": "billing/ledger.py", "qualified_name_a": "function:post_entry",
                           "file_path_b": "ops/run.py", "qualified_name_b": "function:run_job"}),
        ("post", "/impact-of-diff", {**r, "patch": PATCH}),
        ("post", "/read", {"record_id": "rec-b2"}),
        ("post", "/outline", {**r, "record_id": "rec-b3"}),
    ]


def _answers(client, calls) -> list[tuple[int, str]]:
    out = []
    for method, path, body in calls:
        res = getattr(client, method)(f"/api/v1/code-graph{path}", **({"json": body} if body else {}))
        out.append((res.status_code, re.sub(r"error id [0-9a-f]+", "error id X", json.dumps(res.json(), sort_keys=True))))
    return out


def _of_other(answer: object, asked: object = None) -> list[str]:
    """What of repo B an answer names (beyond what the call itself named)."""
    text, inputs = json.dumps(answer), json.dumps(asked or {})
    return [t for t in OTHER if t in text and t not in inputs]


def _query(world: World, body: dict, user=LIMITED) -> dict:
    res = _client(world, user=user).post("/api/v1/code-graph/query", json=body)
    assert res.status_code == 200, res.text
    return res.json()


@pytest.fixture
def limited(monkeypatch) -> None:
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)
    monkeypatch.setattr(ops, "_SCOPED_ORGS", set())
    _limit_admits(monkeypatch, "g-shop-code")


@pytest.mark.parametrize("scoped", [False, True], ids=["before-backfill", "scoped"])
@pytest.mark.parametrize("local_folder", [False, True], ids=["github-shape", "local-folder-shape"])
def test_a_limited_app_gets_what_it_would_if_the_other_repo_did_not_exist(limited, scoped, local_folder) -> None:
    calls = _calls("shop" if local_folder else "acme/shop")
    got = _answers(_client(World(scoped=scoped, local_folder=local_folder, edges=True), user=LIMITED), calls)
    want = _answers(_client(World(with_other=False, scoped=scoped, local_folder=local_folder, edges=True), user=LIMITED), calls)
    diffs = [(calls[i][1:], _of_other(a[1], calls[i][2])) for i, (a, b) in enumerate(zip(got, want, strict=True)) if a != b]
    assert not diffs, diffs


def test_unreadable_equals_missing_without_a_limit(monkeypatch) -> None:
    """The same person cannot read repo B (no connected-app limit): B's paths answer as if B did not exist."""
    monkeypatch.setattr(routes, "BlobStorage", lambda **_: BLOBS)
    calls = _calls("shop")
    unreadable = _answers(_client(World(local_folder=True, edges=True, deny=("rec-b1", "rec-b2", "rec-b3", "rec-b4", "rec-admin"))), calls)
    missing = _answers(_client(World(with_other=False, local_folder=True, edges=True)), calls)
    diffs = [calls[i][1:] for i, (a, b) in enumerate(zip(unreadable, missing, strict=True)) if a != b]
    assert not diffs, diffs


@pytest.mark.parametrize("scoped", [False, True], ids=["before-backfill", "scoped"])
def test_a_listing_through_the_route_names_only_the_pinned_repos_files(limited, scoped) -> None:
    out = _query(World(scoped=scoped), {"repo": "acme/shop", "select": "billing/"})
    assert out["files"] == [{"path": "billing/cart.py", "language": "python", "role": "source", "select": "billing/cart.py"}], out
    assert out["directories"] == [] and out["truncated"] is False, out
    assert not _of_other(out), out


def test_a_path_scan_answers_the_pinned_repos_symbols(limited) -> None:
    out = json.dumps(_query(World(scoped=True), {"repo": "acme/shop", "select": "billing/*"}))
    assert "add_item" in out and not _of_other(out), out


def test_impact_walks_and_names_only_the_pinned_repo(limited) -> None:
    body = {"repo": "shop", "file_path": "billing/cart.py", "qualified_name": "function:add_item"}
    res = _client(World(local_folder=True, edges=True), user=LIMITED).post("/api/v1/code-graph/impact", json=body)
    assert res.status_code == 200 and "error" not in res.json(), res.text
    assert "app/main.py" in res.text and not _of_other(res.json(), body), res.text


# Each cap set to 1 with B's files first. The fan-out cut comes after the repo gate; once the scope backfill settled the scans
# read only the pinned repo's rows.
CAPS = [("_PATH_FANOUT_FILES", "billing/*"), ("_LIST_SCAN_LIMIT", "billing/"), ("_SELECT_SCAN_LIMIT", "billing/*")]


@pytest.mark.parametrize(("cap", "select", "scoped"), [(*CAPS[0], False), *((*c, True) for c in CAPS)])
def test_the_other_repos_files_do_not_use_up_a_cap(limited, monkeypatch, cap, select, scoped) -> None:
    monkeypatch.setattr(query, cap, 1)
    body = {"repo": "acme/shop", "select": select}
    got, want = _query(World(scoped=scoped), body), _query(World(with_other=False, scoped=scoped), body)
    assert got == want, (got, want)
    assert not _of_other(got), got
    if cap == "_LIST_SCAN_LIMIT":       # the repo's one file fills the scan: cut short, and said so
        assert got["truncated"] is True and [f["path"] for f in got["files"]] == ["billing/cart.py"], got
    else:
        assert "add_item" in json.dumps(got), got


# Before the backfill no index narrows the scan, so its cap still counts B's rows: the answer's shape can differ (documented
# shortcut in query._code_file_rows, existing before this fix), but it names nothing of B.
@pytest.mark.xfail(strict=True, reason="before the scope backfill the scan cap counts every repo's files (shortcut)")
@pytest.mark.parametrize(("cap", "select"), CAPS[1:])
def test_before_the_backfill_a_scan_cap_still_counts_the_other_repo(limited, monkeypatch, cap, select) -> None:
    monkeypatch.setattr(query, cap, 1)
    body = {"repo": "acme/shop", "select": select}
    assert _query(World(), body) == _query(World(with_other=False), body)


@pytest.mark.parametrize(("cap", "select"), [("_LIST_SCAN_LIMIT", "billing/"), ("_SELECT_SCAN_LIMIT", "billing/*"),
                                             ("_LIST_SCAN_LIMIT", "ops"), ("_LIST_SCAN_LIMIT", "billing/internal/")])
def test_before_the_backfill_a_capped_answer_names_nothing_of_the_other_repo(limited, monkeypatch, cap, select) -> None:
    monkeypatch.setattr(query, cap, 1)
    body = {"repo": "shop", "select": select}
    res = _client(World(local_folder=True), user=LIMITED).post("/api/v1/code-graph/query", json=body)
    assert not _of_other(res.json(), body), res.text


async def test_in_product_a_listing_by_repo_name_keeps_to_that_repo() -> None:
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": World(local_folder=True), "blob_store": BLOBS,
                         "apps": [CONN], "kb": []})
    _ok, raw = await tool.query_code_graph(connector_id=CONN, select="billing/", repo="shop")
    out = json.loads(raw)
    assert [f["path"] for f in out.get("files") or []] == ["billing/cart.py"], out
    assert not _of_other(out), out


@pytest.mark.parametrize("keys", [
    {"allowedApps": [], "allowedRecordGroups": ["g-shop-code"], "allowedRecords": []},
    {"projectApps": [], "projectRecordGroups": ["g-shop-code"], "projectRecords": []},
    {"connectionApps": [], "connectionRecordGroups": ["g-shop-code"], "connectionRecords": []},
], ids=["agent", "project", "connection"])
@pytest.mark.parametrize("tool", ["query", "search", "neighbours", "entry"])
async def test_in_product_a_bound_naming_one_repo_reaches_nothing_of_the_connector(keys, tool) -> None:
    """A bound naming some repositories of a connector admits none of that connector, for every tool and its follow-ups."""
    t = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": World(local_folder=True, edges=True), "blob_store": BLOBS,
                      "apps": [CONN], "kb": [], "filters": dict(keys)})
    if tool == "query":
        _ok, raw = await t.query_code_graph(connector_id=CONN, select="billing/", repo="shop")
    elif tool == "search":
        _ok, raw = await t.search_code(connector_id=CONN, pattern="make_report", repo="shop")
    elif tool == "neighbours":
        _ok, raw = await t.get_neighbour(connector_id=CONN, file_path="billing/cart.py", qualified_name="function:add_item")
    else:
        _ok, raw = await t.entry_points(connector_id=CONN)
    out = json.loads(raw)
    assert "error" in out and not _of_other(out, "make_report"), out


async def test_a_listing_by_the_repos_parent_group_id_lists_its_code_group(monkeypatch) -> None:
    """A group id stands for its repo: the parent group's id admits the files of its code child group (the gate; which groups
    the scoped scan reads is ``ops._repo_groups``, covered in test_repo_groups_by_group_id)."""
    monkeypatch.setattr(ops, "_SCOPED_ORGS", set())
    out = await query._list_children(World(), ORG, USER, "billing/", CONN, 50, include_tests=True, repo="g-shop")
    assert [f["path"] for f in out["files"]] == ["billing/cart.py"] and not _of_other(out), out


async def test_a_capped_path_scan_the_repo_gate_empties_still_says_truncated(monkeypatch) -> None:
    """Before the backfill the scan cap counts the other repo's rows: a sample of only those proves no miss."""
    monkeypatch.setattr(ops, "_SCOPED_ORGS", set())
    monkeypatch.setattr(query, "_SELECT_SCAN_LIMIT", 1)
    rows, capped = await query._select_by_path(World(), ORG, "billing/*", CONN, "acme/shop", USER)
    assert rows == [] and capped is True
