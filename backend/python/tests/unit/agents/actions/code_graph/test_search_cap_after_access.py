"""The code-graph tools apply their row caps after the access check.

Two repos, the caller reads one. Rows in the repo the caller cannot read must neither take a
slot under a cap nor show up in ``truncated``, ``total``, a note or a hint, and a repo the caller
cannot read is answered as one that does not exist.
"""
import pytest

from app.agents.actions.code_graph import history, neighbours, ops, query, search
from app.agents.actions.code_graph.history import history_impl
from app.agents.actions.code_graph.neighbours import get_neighbour_impl
from app.agents.actions.code_graph.ops import RecordAccess, _readable_pages
from app.agents.actions.code_graph.query import query_code_graph_impl
from app.agents.actions.code_graph.search import search_code_impl
from app.agents.actions.code_graph.semantic import search_semantic_impl
from app.config.constants.arangodb import CollectionNames

from .conftest import CONN, ORG, USER, QueryGraphProvider

pytestmark = pytest.mark.asyncio

RECORDS = CollectionNames.RECORDS.value


def two_repos() -> QueryGraphProvider:
    """repo-1 (acme/shop) is readable; repo-2 (acme/admin, record rec-d) is not."""
    g = QueryGraphProvider(deny_records=["rec-d"])
    g.record_groups["repo-2"] = {"_key": "repo-2", "orgId": ORG, "connectorId": CONN, "groupName": "acme/admin"}
    g.records["rec-d"]["recordGroupId"] = "repo-2"
    g.blocks["k_client"]["recordGroupId"] = "repo-2"
    return g


async def _search(g: QueryGraphProvider, pattern: str, mode: str, blob=None, **kwargs) -> dict:
    return await search_code_impl(graph_provider=g, blob_store=blob, connector_id=CONN, org_id=ORG,
                                  user_id=USER, pattern=pattern, mode=mode, **kwargs)


# --- search_code mode=external --------------------------------------------------------------------------

async def test_external_rows_the_caller_cannot_read_take_no_slot_under_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 1)
    g = two_repos()
    g.blocks["k_client"]["externalRefs"] = ["react:useEffect"]   # unreadable; `k_client` sorts first
    g.blocks["k_panel"]["externalRefs"] = ["react:useState"]     # readable
    out = await _search(g, "react", "external")
    assert [m["qualified_name"] for m in out["matches"]] == ["function:renderPanel"]
    assert out["total"] == 1 and out["truncated"] is False
    assert "hint" not in out


async def test_external_empty_answer_does_not_hint_at_unreadable_callers(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 1)
    g = two_repos()
    # Two unreadable callers fill the cap; the caller's own repo has none.
    g.blocks["k_client"]["externalRefs"] = ["react:useEffect"]
    g.blocks["k_client2"] = {**g.blocks["k_client"], "_key": "k_client2", "id": "k_client2"}
    out = await _search(g, "react", "external", name="useEffect")
    assert out["matches"] == [] and out["total"] == 0 and out["truncated"] is False
    assert "among the first" not in out["hint"] and "stopped" not in out["hint"]


def mixed(n_hidden: int, n_mine: int) -> QueryGraphProvider:
    """n_hidden unreadable callers (keys sort first), n_mine readable ones, all calling react:useEffect."""
    g = two_repos()
    base, mine = g.blocks["k_client"], g.blocks["k_panel"]
    for k in list(g.blocks):
        g.blocks[k].pop("externalRefs", None)
    for i in range(n_hidden):
        g.blocks[f"a{i:03d}"] = {**base, "_key": f"a{i:03d}", "id": f"a{i:03d}", "externalRefs": ["react:useEffect"]}
    for i in range(n_mine):
        g.blocks[f"m{i:03d}"] = {**mine, "_key": f"m{i:03d}", "id": f"m{i:03d}", "startLine": 100 + i,
                                 "externalRefs": ["react:useEffect"]}
    reads = g.find_blocks_by_external_ref_prefix

    async def counted(*args, **kwargs) -> list[dict]:
        g.external_reads = getattr(g, "external_reads", 0) + 1
        return await reads(*args, **kwargs)

    g.find_blocks_by_external_ref_prefix = counted
    return g


async def test_external_hidden_rows_under_the_budget_change_nothing(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    out = await _search(mixed(n_hidden=5, n_mine=2), "react", "external")
    assert out["total"] == 2 and out["truncated"] is False and len(out["matches"]) == 2


async def test_external_more_readable_rows_than_the_cap_say_truncated(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    out = await _search(mixed(n_hidden=1, n_mine=3), "react", "external")
    assert out["total"] == 2 and out["truncated"] is True


async def test_external_cap_hint_counts_only_readable_rows(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    g = mixed(n_hidden=1, n_mine=3)
    g.blocks["a000"]["externalRefs"] = ["react:useState"]      # only an unreadable block calls useState
    for k in ("m000", "m001", "m002"):
        g.blocks[k]["externalRefs"] = ["react:useMemo"]
    out = await _search(g, "react", "external", name="useState")
    assert out["matches"] == [] and out["truncated"] is True    # three readable rows past the cap of two
    assert f"among the first {2} blocks you can read" in out["hint"]


async def test_external_budget_spent_says_the_search_stopped_without_a_count(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)   # budget: 8 raw rows
    out = await _search(mixed(n_hidden=9, n_mine=1), "react", "external")
    assert out["matches"] == [] and out["total"] == 0 and out["truncated"] is True
    assert "stopped before reading every block" in out["hint"] and "among the first" not in out["hint"]
    assert not any(ch.isdigit() for ch in out["hint"])


async def test_external_common_case_is_one_read(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    g = mixed(n_hidden=0, n_mine=3)
    await _search(g, "react", "external")
    assert g.external_reads == 1


async def test_external_mixed_case_is_at_most_two_reads(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    g = mixed(n_hidden=6, n_mine=1)
    out = await _search(g, "react", "external")
    assert g.external_reads == 2 and out["total"] == 1 and out["truncated"] is False


async def test_external_readable_rows_past_hidden_ones_fill_the_cap_in_two_reads(monkeypatch) -> None:
    monkeypatch.setattr(search, "_EXTERNAL_ROWS", 2)
    g = mixed(n_hidden=4, n_mine=3)
    out = await _search(g, "react", "external")
    assert g.external_reads == 2 and out["total"] == 2 and out["truncated"] is True


# --- search_code mode=identifier ------------------------------------------------------------------------

async def test_identifier_rows_the_caller_cannot_read_take_no_slot_under_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(search, "_IDENTIFIER_ROWS", 1)
    g = two_repos()
    g.blocks["k_client"].update(name="render", nameFolded="render")          # unreadable; sorts first
    g.blocks["k_panel"].update(name="Render", nameFolded="render")           # readable
    out = await _search(g, "render", "identifier")
    assert [m["qualified_name"] for m in out["matches"]] == ["function:renderPanel"]
    assert out["total"] == 1 and out["truncated"] is False


def _named(g: QueryGraphProvider, key: str, name: str, record: str) -> None:
    g.blocks[key] = {**g.blocks["k_panel"], "_key": key, "id": key, "name": name, "nameFolded": name.lower(),
                     "recordId": record}


async def test_identifier_budget_spent_is_truncated_without_a_hidden_count(monkeypatch) -> None:
    monkeypatch.setattr(search, "_IDENTIFIER_ROWS", 1)  # budget 4
    g = two_repos()
    for i in range(5):
        _named(g, f"a{i}", "render", "rec-d")
    out = await _search(g, "render", "identifier")
    assert out["matches"] == [] and out["truncated"] is True and out["total"] == 0


async def test_identifier_other_case_rows_past_the_cap_say_truncated(monkeypatch) -> None:
    monkeypatch.setattr(search, "_IDENTIFIER_ROWS", 1)
    g = two_repos()
    for i in range(3):
        _named(g, f"b{i}", "Render", "rec-c")        # readable, another case than the one asked
    out = await _search(g, "render", "identifier")
    assert out["total"] == 1 and out["truncated"] is True


async def test_identifier_other_case_hidden_rows_past_the_budget_say_truncated(monkeypatch) -> None:
    monkeypatch.setattr(search, "_IDENTIFIER_ROWS", 1)
    g = two_repos()
    for i in range(5):
        _named(g, f"b{i}", "Render", "rec-d")        # unreadable
    out = await _search(g, "render", "identifier")
    assert out["total"] == 0 and out["truncated"] is True


async def test_identifier_hidden_rows_under_the_budget_are_not_truncated(monkeypatch) -> None:
    monkeypatch.setattr(search, "_IDENTIFIER_ROWS", 1)
    g = two_repos()
    for i in range(2):
        _named(g, f"a{i}", "render", "rec-d")        # unreadable, sort first
    _named(g, "z", "render", "rec-c")
    out = await _search(g, "render", "identifier")
    assert out["total"] == 1 and out["truncated"] is False


# --- a repo the caller cannot read reads as one that does not exist -------------------------------------

async def test_an_unreadable_repo_and_a_missing_one_get_the_same_external_answer() -> None:
    g = two_repos()
    g.blocks["k_client"]["externalRefs"] = ["react:useEffect"]
    hidden = await _search(g, "react", "external", repo="acme/admin")
    missing = await _search(g, "react", "external", repo="acme/nowhere")
    assert hidden == {"error": missing["error"].replace("acme/nowhere", "acme/admin")}
    assert "matches" not in hidden


class _Lexical:
    """A keyword index that proposes every file and reports nothing missing."""
    config_service = None

    def __init__(self, g: QueryGraphProvider) -> None:
        self.g = g


async def test_an_unreadable_repo_and_a_missing_one_get_the_same_text_answer(monkeypatch) -> None:
    async def candidates(*_a, **_k) -> tuple[list[str], str | None]:
        return ["v-c", "v-d"], None

    async def behind(*_a, **_k) -> bool:
        return True       # would add the "not indexed yet" note for whatever groups it is asked about

    monkeypatch.setattr(search, "_lexical_candidates", candidates)
    monkeypatch.setattr(search, "indexing_behind", behind)
    g = two_repos()
    kw = {"blob": object(), "retrieval_service": _Lexical(g)}
    hidden = await _search(g, "fetch", "text", repo="acme/admin", **kw)
    missing = await _search(g, "fetch", "text", repo="acme/nowhere", **kw)
    assert hidden == {"error": missing["error"].replace("acme/nowhere", "acme/admin")}


async def test_an_unreadable_repo_and_a_missing_one_get_the_same_semantic_answer() -> None:
    class Retrieval:
        async def search_with_filters(self, **_k) -> dict:
            raise AssertionError("an unreadable repo is never searched")

    g = two_repos()
    answers = [await search_semantic_impl(graph_provider=g, retrieval_service=Retrieval(), connector_id=CONN,
                                          org_id=ORG, user_id=USER, query="fetch", repo=repo)
               for repo in ("acme/admin", "acme/nowhere")]
    assert answers[0] == {"error": answers[1]["error"].replace("acme/nowhere", "acme/admin")}


async def test_a_readable_repo_still_scopes_the_query_to_its_groups() -> None:
    g = two_repos()
    g.blocks["k_panel"]["externalRefs"] = ["react:useState"]
    out = await _search(g, "react", "external", repo="acme/shop")
    assert [m["qualified_name"] for m in out["matches"]] == ["function:renderPanel"]
    assert g.external_groups == [["repo-1"]]


async def test_a_name_that_also_matches_an_unreadable_repo_scopes_to_the_readable_one_only() -> None:
    g = two_repos()
    g.record_groups["repo-2"]["groupName"] = "other/shop"          # `shop` names both repos
    g.blocks["k_panel"]["externalRefs"] = ["react:useState"]
    out = await _search(g, "react", "external", repo="shop")
    assert [m["qualified_name"] for m in out["matches"]] == ["function:renderPanel"]
    assert g.external_groups == [["repo-1"]]


C2 = "conn-2"


class TwoConnectors(QueryGraphProvider):
    """CONN holds acme/shop. C2, another code connector the caller can read, holds a repo named exactly `shop`."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.record_groups["g-c2"] = {"_key": "g-c2", "orgId": ORG, "connectorId": C2, "groupName": "shop"}
        self.records["rec-z"] = {"_key": "rec-z", "orgId": ORG, "connectorId": C2, "virtualRecordId": "v-z",
                                 "recordGroupId": "g-c2"}

    async def get_user_connector_instances(self, collection, user_id, org_id, team_scope, personal_scope,
                                           *, raise_on_error=False) -> list[dict]:
        if user_id != self.allow_user:
            return []
        return [{"_key": CONN, "name": "Local Repository", "type": "LOCAL REPOSITORY"},
                {"_key": C2, "name": "Uploads", "type": "LOCAL REPOSITORY"}]


async def test_a_name_exact_in_another_connector_does_not_hide_this_connectors_repo() -> None:
    g = TwoConnectors()
    g.blocks["k_panel"]["externalRefs"] = ["react:useState"]
    out = await _search(g, "react", "external", repo="shop")          # acme/shop here, `shop` exactly in C2
    assert [m["qualified_name"] for m in out["matches"]] == ["function:renderPanel"]
    assert g.external_groups == [["repo-1"]]


async def test_a_name_exact_in_another_connector_does_not_hide_this_connectors_repo_semantic() -> None:
    class Retrieval:
        async def search_with_filters(self, **_k) -> dict:
            return {"searchResults": [], "status_code": 200}

    out = await search_semantic_impl(graph_provider=TwoConnectors(), retrieval_service=Retrieval(),
                                     connector_id=CONN, org_id=ORG, user_id=USER, query="fetch", repo="shop")
    assert "error" not in out, out


async def test_a_repo_readable_only_in_another_connector_scopes_nothing_here() -> None:
    """acme/admin is here (unreadable) and in C2 (readable): this connector's copy is answered as missing."""
    g = TwoConnectors(deny_records=["rec-d"])
    g.record_groups["repo-2"] = {"_key": "repo-2", "orgId": ORG, "connectorId": CONN, "groupName": "acme/admin"}
    g.records["rec-d"]["recordGroupId"] = "repo-2"
    g.blocks["k_client"]["recordGroupId"] = "repo-2"
    g.blocks["k_client"]["externalRefs"] = ["react:useEffect"]
    g.record_groups["g-c2"]["groupName"] = "acme/admin"
    hidden = await _search(g, "react", "external", repo="acme/admin")
    missing = await _search(g, "react", "external", repo="acme/nowhere")
    assert hidden == {"error": missing["error"].replace("acme/nowhere", "acme/admin")}


# --- query_code_graph by path, get_neighbour by name, history ------------------------------------------

async def test_a_path_sample_is_drawn_from_files_the_caller_can_read(monkeypatch) -> None:
    monkeypatch.setattr(query, "_PATH_FANOUT_FILES", 1)
    g = two_repos()          # web/api/client.ts (unreadable) sorts before web/ui/panel.ts
    out = await query_code_graph_impl(graph_provider=g, org_id=ORG, user_id=USER, connector_id=CONN,
                                      select="web/**")
    assert {n["qualified_name"] for n in out["nodes"]} == {"function:renderPanel", "imports:run"}
    assert out["truncated"] is False and "scan_capped" not in out


async def test_a_capped_path_scan_that_matched_nothing_still_says_it_was_capped(monkeypatch) -> None:
    monkeypatch.setattr(query, "_SELECT_SCAN_LIMIT", 1)
    g = QueryGraphProvider()
    g.code_files = dict(sorted(g.code_files.items(), key=lambda kv: kv[1]))  # web/api/client.ts is scanned first
    out = await query_code_graph_impl(graph_provider=g, org_id=ORG, user_id=USER, connector_id=CONN,
                                      select="web/*/panel.ts")              # it does not match; panel.ts lies past the cap
    assert out.get("scan_capped") is True or out.get("truncated") is True, out


async def test_a_name_resolves_past_symbols_of_that_name_the_caller_cannot_read(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)
    g = two_repos()
    g.blocks["k_client"].update(name="render", nameFolded="render")          # unreadable; sorts first
    g.blocks["k_panel"].update(name="render", nameFolded="render")
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render")
    assert out["symbol"]["qualified_name"] == "function:renderPanel"
    assert "fetchTarget" not in repr(out)


class _PRs(QueryGraphProvider):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.prs: dict[str, dict] = {}

    def pr(self, key: str, title: str) -> None:
        self.records[key] = {"_key": key, "orgId": ORG, "connectorId": CONN, "recordName": title,
                             "recordType": "PULL_REQUEST", "connectorName": "GITHUB TEAMS"}
        self.prs[key] = {"_key": key, "orgId": ORG, "mergedAtTimestamp": 1}
        self.edges.append({"_from": f"{RECORDS}/{key}", "_to": f"{RECORDS}/rec-b", "relationshipType": "MODIFIES"})

    async def get_nodes_by_field_in(self, collection, field_name, field_values, return_fields=None,
                                    transaction=None, raise_on_error=False) -> list[dict]:
        if collection == CollectionNames.PULLREQUESTS.value:
            return [d for d in self.prs.values() if d.get(field_name) in set(field_values)]
        return await super().get_nodes_by_field_in(collection, field_name, field_values, return_fields,
                                                   transaction, raise_on_error)


async def test_history_pr_links_the_caller_cannot_read_take_no_slot_and_set_no_note(monkeypatch) -> None:
    monkeypatch.setattr(history, "_ROW_LIMIT", 1)
    g = _PRs(deny_records=["pr-a", "pr-b"])
    g.pr("pr-a", "Hidden one")       # unreadable; sort first
    g.pr("pr-b", "Hidden two")
    g.pr("pr-c", "Mine")
    out = await history_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")
    assert [p["title"] for p in out["pull_requests"]] == ["Mine"]
    assert out["total"] == 1 and "truncated" not in out and "note" not in out


async def test_history_budget_spent_says_the_lookup_stopped_without_a_count(monkeypatch) -> None:
    monkeypatch.setattr(history, "_ROW_LIMIT", 1)   # budget: 4 links
    g = _PRs(deny_records=[f"pr-{i}" for i in range(5)])
    g.pr("pq-mine", "Mine")          # sorts before the hidden ones
    for i in range(5):
        g.pr(f"pr-{i}", "Hidden")
    out = await history_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")
    assert [p["title"] for p in out["pull_requests"]] == ["Mine"] and out["total"] == 1
    assert out["truncated"] is True and "stopped before reading every" in out["note"]
    assert not any(ch.isdigit() for ch in out["note"]) and "Hidden" not in repr(out)


async def test_history_readable_links_past_the_cap_say_truncated(monkeypatch) -> None:
    monkeypatch.setattr(history, "_ROW_LIMIT", 1)
    g = _PRs(deny_records=["pr-a"])
    g.pr("pr-a", "Hidden")
    g.pr("pr-b", "Mine")
    g.pr("pr-c", "Mine too")
    out = await history_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")
    assert out["truncated"] is True and "you can read" in out["note"]
    assert "Hidden" not in repr(out)


async def test_history_tickets_the_caller_cannot_read_take_no_slot(monkeypatch) -> None:
    monkeypatch.setattr(history, "_ROW_LIMIT", 1)
    g = _PRs(deny_records=["t-a"])
    g.pr("pr-c", "Mine")
    for key, title in (("t-a", "Hidden ticket"), ("t-b", "My ticket")):
        g.records[key] = {"_key": key, "orgId": ORG, "connectorId": "conn-jira", "recordName": title,
                          "recordType": "TICKET", "connectorName": "JIRA"}
        g.edges.append({"_from": f"{RECORDS}/pr-c", "_to": f"{RECORDS}/{key}", "relationshipType": "LINKED_TO"})
    out = await history_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")
    assert [t["title"] for t in out["pull_requests"][0]["tickets"]] == ["My ticket"]


# --- the helper -----------------------------------------------------------------------------------------

def _store(rows: list[dict]) -> tuple[list[tuple], object]:
    calls: list[tuple] = []

    async def read(after: str | None, n: int) -> list[dict]:
        calls.append((after, n))
        return [r for r in rows if after is None or r["_key"] > after][:n]

    return calls, read


async def test_readable_pages_first_reads_one_past_the_cap_then_the_rest_of_the_budget() -> None:
    g = two_repos()
    rows = [{"_key": f"a{i}", "recordId": "rec-d"} for i in range(3)] + [{"_key": "b0", "recordId": "rec-c"}]
    calls, read = _store(rows)
    kept, over, incomplete = await _readable_pages(read, RecordAccess(g, ORG, USER), 2)
    assert [r["_key"] for r in kept] == ["b0"] and (over, incomplete) == (False, False)
    assert calls == [(None, 3), ("a2", 5)]


async def test_readable_pages_stops_at_the_budget_and_says_so() -> None:
    g = two_repos()
    calls, read = _store([{"_key": f"a{i:02d}", "recordId": "rec-d"} for i in range(20)])
    kept, over, incomplete = await _readable_pages(read, RecordAccess(g, ORG, USER), 2)
    assert kept == [] and (over, incomplete) == (False, True)
    assert sum(n for _, n in calls) == ops._PAGE_BUDGET * 2 and len(calls) == 2


async def test_readable_pages_applies_accept_before_the_cap() -> None:
    g = two_repos()
    _, read = _store([{"_key": "a", "recordId": "rec-c", "orgId": "other"}, {"_key": "b", "recordId": "rec-c", "orgId": ORG}])
    kept, over, _ = await _readable_pages(read, RecordAccess(g, ORG, USER), 1, lambda r: r["orgId"] == ORG)
    assert [r["_key"] for r in kept] == ["b"] and over is False


async def test_a_name_lookup_that_stopped_early_lists_its_lone_match_instead_of_walking_it(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)  # budget 4
    g = two_repos()
    g.blocks["k_panel"].update(name="render", nameFolded="render")
    for i in range(4):
        _named(g, f"z{i}", "render", "rec-d")                          # unreadable; after the readable one
    _named(g, "zz", "render", g.blocks["k_panel"]["recordId"])           # readable, past the budget
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render")
    assert out["symbol"] is None and out["truncated"] is True and "stopped before reading every" in out["note"]
    assert [c["qualified_name"] for c in out["candidates"]] == ["function:renderPanel"]
    assert not any(ch.isdigit() for ch in out["note"])


async def test_a_name_lookup_over_its_cap_lists_its_exact_match_instead_of_walking_it(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)
    g = two_repos()
    g.blocks["k_panel"].update(name="render", nameFolded="render", qualifiedName="function:render")
    _named(g, "zz", "render", g.blocks["k_panel"]["recordId"])           # readable, same address, past the cap
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="function:render")
    assert out["symbol"] is None and out["truncated"] is True and "more symbols of that name" in out["note"]
    assert [c["qualified_name"] for c in out["candidates"]] == ["function:render"]
    assert not any(ch.isdigit() for ch in out["note"])


async def test_a_full_legacy_fallback_page_lists_its_lone_readable_match_instead_of_walking_it(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)
    g = two_repos()
    g.blocks["k_panel"].update(name="render", qualifiedName="function:render")
    g.blocks["k_panel"].pop("nameFolded", None)                          # legacy, readable, first in the fallback
    _named(g, "a0", "render", "rec-d")                                   # indexed but unreadable: the fallback runs
    _named(g, "zz", "render", g.blocks["k_panel"]["recordId"])
    g.blocks["zz"].pop("nameFolded")                                     # legacy, readable, past the fallback page
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render")
    assert out["symbol"] is None and out["truncated"] is True and "stopped before reading every" in out["note"]
    assert [c["qualified_name"] for c in out["candidates"]] == ["function:render"]


async def test_a_short_legacy_fallback_with_one_match_is_still_walked(monkeypatch) -> None:
    g = two_repos()
    g.blocks["k_panel"].update(name="render", qualifiedName="function:render")
    g.blocks["k_panel"].pop("nameFolded", None)
    _named(g, "a0", "render", "rec-d")
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render")
    assert out["symbol"]["qualified_name"] == "function:render" and "candidates" not in out and not out.get("truncated")


async def test_a_name_lookup_that_stopped_early_with_nothing_readable_says_one_may_be_missing(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)  # budget 4
    g = two_repos()
    for i in range(4):
        _named(g, f"a{i}", "render", "rec-d")                          # unreadable; fill the budget
    _named(g, "zz", "render", g.blocks["k_panel"]["recordId"])           # readable, past the budget
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render")
    assert out["neighbors"] == [] and out["truncated"] is True and "may be missing" in out["note"]
    assert not any(ch.isdigit() for ch in out["note"])


async def test_a_capped_name_lookup_whose_sample_the_repo_filter_empties_says_one_may_be_missing(monkeypatch) -> None:
    monkeypatch.setattr(neighbours, "_NAME_CANDIDATE_LIMIT", 1)
    g = two_repos()
    g.blocks["k_panel"].update(name="render", nameFolded="render")
    _named(g, "zz", "render", g.blocks["k_panel"]["recordId"])           # readable, past the cap
    out = await get_neighbour_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER,
                                   qualified_name="render", repo="acme/elsewhere")
    assert out["neighbors"] == [] and out["truncated"] is True and "may be missing" in out["note"]


async def test_history_with_no_readable_link_before_the_budget_ran_out_says_one_may_be_missing(monkeypatch) -> None:
    monkeypatch.setattr(history, "_ROW_LIMIT", 1)   # budget: 4 links
    g = _PRs(deny_records=[f"pr-{i}" for i in range(4)])
    for i in range(4):
        g.pr(f"pr-{i}", "Hidden")
    g.pr("pz-mine", "Mine")          # sorts after the hidden ones
    out = await history_impl(graph_provider=g, connector_id=CONN, org_id=ORG, user_id=USER, file_path="src/b.py")
    assert out["pull_requests"] == [] and out["total"] == 0 and out["truncated"] is True
    assert "may be missing" in out["note"] and "No indexed pull request" not in out["note"]
