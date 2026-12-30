"""One `complete` flag on every result; impact and search_code page with `offset`; impact_of_diff gets impact's
call-site scan. Graph status is stubbed READY (fixture `ready`) where `complete` must be decided by the flag under
test, not by the fake repo's missing build state."""
import inspect
import json

import pytest

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph import diff_impact, neighbours
from app.agents.actions.code_graph.results import with_completeness
from app.api.routes import code_graph as routes

from .conftest import (
    BLOCKS,
    CONN,
    ORG,
    USER,
    FakeGraphProvider,
    QueryGraphProvider,
    _block,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture
def ready(monkeypatch) -> None:
    async def no_status(result, *_a, **_k) -> object:
        return cg.without_marker(result)
    monkeypatch.setattr(cg, "attach_graph_status", no_status)

PATCH = "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n@@ -2 +2 @@\n-a\n+b\n"


def _graph(callers: int = 0) -> QueryGraphProvider:
    """The shared fake graph (src/a.py:caller -> src/b.py:target), target at lines 1-5, plus *callers* more callers
    of target, one per file."""
    g = QueryGraphProvider()
    for key, (start, end) in {"k_target": (1, 5), "k_class": (10, 30), "k_method": (12, 20)}.items():
        g.blocks[key].update(startLine=start, endLine=end)
    for n in range(callers):
        rid, path = f"rec-x{n}", f"src/x{n}.py"
        block = _block(f"k_x{n}", rid, path, f"x{n}", f"caller{n}")
        block.pop("filePath")
        g.blocks[f"k_x{n}"] = block
        g.code_files[rid] = path
        g.records[rid] = {"_key": rid, "orgId": ORG, "connectorId": CONN, "virtualRecordId": f"v-x{n}",
                          "recordGroupId": "repo-1"}
        g.edges.append({"_from": f"{BLOCKS}/k_x{n}", "_to": f"{BLOCKS}/k_target", "relationshipType": "CALLS"})
    return g


def _tool(g: QueryGraphProvider) -> cg.CodeGraph:
    return cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": g, "blob_store": object()})


def _unlinked_search(monkeypatch) -> None:
    """The text scan finds one call the graph did not link: `worker.target()` in src/c.py."""
    async def search(**_kwargs) -> dict:
        return {"matches": [{"file_path": "src/c.py", "line": 7, "text": "    worker.target()"}]}

    monkeypatch.setattr(cg, "search_code_impl", search)


# --- 1. impact_of_diff skips the wrapper's unlinked call sites -------------------------------------------------

async def test_impact_names_the_unlinked_call_site(monkeypatch) -> None:
    """Control (passes on main): impact through the wrapper adds `unlinked_call_sites`."""
    _unlinked_search(monkeypatch)
    _ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target")
    sites = json.loads(raw)["unlinked_call_sites"]["sites"]
    assert [(s["file_path"], s["line"]) for s in sites] == [("src/c.py", 7)]


async def test_impact_of_diff_names_the_same_unlinked_call_site(monkeypatch) -> None:
    """Before CG08: impact_of_diff calls impact_impl directly (diff_impact.py `walk`), so the
    same changed symbol loses the call site impact names, although the description says
    'for one symbol, impact is the same walk'."""
    _unlinked_search(monkeypatch)
    _ok, raw = await _tool(_graph()).impact_of_diff(CONN, patch=PATCH)
    out = json.loads(raw)
    assert [c.get("qualified_name") for c in out["changed"]] == ["function:target"]
    assert "unlinked_call_sites" in out, sorted(out)


async def test_impact_of_diff_keeps_override_dispatch() -> None:
    """Control (passes on main): override dispatch lives in impact_impl (override_bases=True), so
    impact_of_diff already reaches a caller typed to the base. The brief's 'no override dispatch' is wrong."""
    g = _graph()
    g.blocks["k_base"] = {**_block("k_base", "rec-a", "src/a.py", "base", "Base.target", "method")}
    g.blocks["k_base"].pop("filePath")
    g.blocks["k_sub"] = {**_block("k_sub", "rec-b", "src/b.py", "sub", "Sub.target", "method"),
                         "startLine": 40, "endLine": 45}
    g.blocks["k_sub"].pop("filePath")
    g.blocks["k_far"] = _block("k_far", "rec-y", "src/y.py", "far", "far")
    g.blocks["k_far"].pop("filePath")
    g.code_files["rec-y"] = "src/y.py"
    g.records["rec-y"] = {"_key": "rec-y", "orgId": ORG, "connectorId": CONN, "virtualRecordId": "v-y",
                          "recordGroupId": "repo-1"}
    g.edges += [{"_from": f"{BLOCKS}/k_sub", "_to": f"{BLOCKS}/k_base", "relationshipType": "OVERRIDES"},
                {"_from": f"{BLOCKS}/k_far", "_to": f"{BLOCKS}/k_base", "relationshipType": "CALLS"}]
    patch = "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n@@ -42 +42 @@\n-a\n+b\n"
    _ok, raw = await _tool(g).impact_of_diff(CONN, patch=patch)
    files = {f["file_path"]: f for f in json.loads(raw)["impacted_files"]}
    assert files["src/y.py"]["via_override"] == {"function:far": "src/a.py#method:Base.target"}


# --- 2. impact past its row cap has no way to continue ---------------------------------------------------------

async def test_impact_past_its_row_cap_says_how_to_continue(monkeypatch) -> None:
    """Before CG08: past _IMPACT_ROWS impact says `truncated: true` and drops the walk's `next`
    (neighbours.py impact_impl `out = {... if k not in (..., "next", ...)}`); impact takes no offset."""
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", lambda **_k: _empty())
    _ok, raw = await _tool(_graph(callers=3)).impact(CONN, file_path="src/b.py", qualified_name="function:target",
                                                     edge_types=["CALLS"])
    out = json.loads(raw)
    assert out["truncated"] is True and out["total"] == 4 and len(out["impacted_files"]) == 2
    assert "next" in out, "4 callers, 2 listed, and nothing says how to see the other 2"


async def _empty() -> dict:
    return {"matches": []}


def test_impact_and_search_code_take_an_offset() -> None:
    """Before CG08: get_neighbour pages (offset + next); impact and search_code have no offset."""
    for method in (cg.CodeGraph.impact, cg.CodeGraph.search_code):
        assert "offset" in inspect.signature(method).parameters, method.__name__


# --- 3. no single flag says "this answer may be missing something" ---------------------------------------------

async def test_a_capped_call_site_scan_marks_the_whole_result_incomplete(monkeypatch, ready) -> None:
    """Before CG08: the text scan behind `unlinked_call_sites` was cut short (its own `truncated`), yet the
    top level says `truncated: false` and carries no `complete`: a reader of the top level reads a full answer."""
    async def capped(**_kwargs) -> dict:
        return {"matches": [], "truncated": True}

    monkeypatch.setattr(cg, "search_code_impl", capped)
    _ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target")
    out = json.loads(raw)
    assert out["unlinked_call_sites"]["truncated"] is True
    assert out["truncated"] is False  # main today: the top level says nothing is missing
    assert out.get("complete") is False and out["incomplete_because"] == ["unlinked_call_sites.truncated"], out


async def test_every_tool_says_complete_the_same_way(monkeypatch, ready) -> None:
    """Before CG08: only search_code's index path and search_semantic ever set `complete`; get_neighbour,
    impact and impact_of_diff never do, whatever they hit."""
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", lambda **_k: _empty())
    tool = _tool(_graph(callers=3))
    results = {
        "get_neighbour": await tool.get_neighbour(CONN, file_path="src/b.py", qualified_name="function:target",
                                                  direction="inbound", limit=2),
        "impact": await tool.impact(CONN, file_path="src/b.py", qualified_name="function:target"),
    }
    seen = {name: json.loads(raw) for name, (_ok, raw) in results.items()}
    assert all(out["truncated"] for out in seen.values())
    assert {name: out.get("complete") for name, out in seen.items()} == dict.fromkeys(seen, False)
    assert {name: out["incomplete_because"] for name, out in seen.items()} == {n: ["truncated"] for n in seen}


# --- the plan review's killers ----------------------------------------------------------------------------------

FLAGS = ["truncated", "fanout_capped", "incomplete", "degree_capped", "scan_capped", "depth_capped",
         "importers_omitted", "implementations_omitted", "changed_omitted", "untested_unchecked", "failed_walks",
         "files_unreadable", "omitted_for_size", "coverage", "graph_status", "capped", "not_indexed", "parse_error_line"]




@pytest.mark.parametrize("flag", FLAGS)
def test_each_flag_alone_makes_it_incomplete(flag) -> None:
    out = with_completeness({"x": 1, flag: {"a": 1} if flag in ("coverage", "graph_status") else True})
    assert out["complete"] is False and out["incomplete_because"] == [flag]


def test_clean_result_is_complete_and_has_no_reasons() -> None:
    out = with_completeness({"x": 1, "hidden_tests": 3, "unlinked_call_sites": {"sites": [1]}, "offset": 5,
                             "incomplete_because": ["stale"]})
    assert out["complete"] is True and "incomplete_because" not in out


def test_outline_with_a_parse_error_is_incomplete() -> None:
    """An outline that warns definitions after a syntax error may be missing is not complete."""
    out = with_completeness({"file_path": "b.py", "symbols": [], "parse_error_line": 5, "note": "syntax error"})
    assert out["complete"] is False and out["incomplete_because"] == ["parse_error_line"]


def test_search_own_complete_false_stays_false() -> None:
    out = with_completeness({"matches": [], "complete": False})
    assert out["complete"] is False and out["incomplete_because"] == ["complete"]


def test_capped_scan_alone() -> None:
    out = with_completeness({"unlinked_call_sites": {"truncated": True}})
    assert out["incomplete_because"] == ["unlinked_call_sites.truncated"]


def test_errors_get_no_complete() -> None:
    assert with_completeness({"error": "x", "truncated": True}) == {"error": "x", "truncated": True}
    ok, raw = _tool(_graph())._to_output({"error": "boom"})
    assert not ok and json.loads(raw) == {"error": "boom"}


def test_path_cap_counts_as_incomplete() -> None:
    assert with_completeness({"found": False, "capped": True})["complete"] is False


async def test_capped_call_site_scan_alone_marks_impact_incomplete(monkeypatch, ready) -> None:
    async def capped(**_k) -> dict:
        return {"matches": [], "truncated": True}
    monkeypatch.setattr(cg, "search_code_impl", capped)
    _ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target")
    out = json.loads(raw)
    assert out["incomplete_because"] == ["unlinked_call_sites.truncated"], out


async def test_failed_call_site_scan_is_not_complete(monkeypatch, ready) -> None:
    """An outage is not an absence: a scan that raised never reads as 'no unlinked sites'."""
    async def broken(**_k) -> dict:
        raise RuntimeError("blob store down")
    monkeypatch.setattr(cg, "search_code_impl", broken)
    _ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target")
    assert json.loads(raw)["complete"] is False


async def _no_sites(**_k) -> dict:
    return {"matches": []}


def _names(out) -> list:
    return sorted((f["file_path"], s) for f in out["impacted_files"] for s in f["symbols"])


async def test_impact_pages_cover_every_caller_once(monkeypatch, ready) -> None:
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    tool = _tool(_graph(callers=3))
    args = {"file_path": "src/b.py", "qualified_name": "function:target", "edge_types": ["CALLS"]}
    p1 = json.loads((await tool.impact(CONN, **args))[1])
    assert "offset=2 " in p1["next"] and p1["complete"] is False
    p2 = json.loads((await tool.impact(CONN, offset=2, **args))[1])
    assert "next" not in p2 and p2["offset"] == 2 and "unlinked_call_sites" not in p2
    assert p2["complete"] is True and p2["truncated"] is False
    assert len(_names(p1) + _names(p2)) == 4 and len(set(_names(p1) + _names(p2))) == 4


async def test_impact_exactly_at_cap_has_no_next(monkeypatch, ready) -> None:
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    out = json.loads((await _tool(_graph(callers=1)).impact(
        CONN, file_path="src/b.py", qualified_name="function:target", edge_types=["CALLS"]))[1])
    assert out["total"] == 2 and "next" not in out and out["complete"] is True


def _fake_search(n) -> object:
    async def search(**k) -> dict:
        rows = [{"file_path": f"f{i}.py", "line": i, "text": "x"} for i in range(n)]
        return {"matches": rows[:k["limit"]], "total": n, "truncated": n > k["limit"]}
    return search


async def test_search_pages(monkeypatch, ready) -> None:
    monkeypatch.setattr(cg, "search_code_impl", _fake_search(5))
    tool = _tool(_graph())
    lines = []
    page = json.loads((await tool.search_code(CONN, pattern="x", limit=2))[1])
    assert "offset=2 " in page["next"] and page["complete"] is False
    lines += [m["line"] for m in page["matches"]]
    page = json.loads((await tool.search_code(CONN, pattern="x", limit=2, offset=2))[1])
    assert "offset=4 " in page["next"]
    lines += [m["line"] for m in page["matches"]]
    page = json.loads((await tool.search_code(CONN, pattern="x", limit=2, offset=4))[1])
    assert "next" not in page and page["complete"] is True
    lines += [m["line"] for m in page["matches"]]
    assert lines == [0, 1, 2, 3, 4]


async def test_search_negative_offset(monkeypatch) -> None:
    monkeypatch.setattr(cg, "search_code_impl", _fake_search(5))
    ok, raw = await _tool(_graph()).search_code(CONN, pattern="x", offset=-1)
    assert not ok and "complete" not in json.loads(raw)


async def test_diff_sites_scan_first_five_named_symbols_with_of(monkeypatch) -> None:
    seen = []

    async def sites(self, result, connector_id, repo, qn, known, *, include_tests, target_path=None) -> dict:
        seen.append(qn)
        return {"unlinked_call_sites": {"count": 1, "sites": [{"file_path": "c.py", "line": 1, "text": qn}]}}
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", sites)
    changed = [{"file_path": "a.py"}] + [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(7)]
    out = await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False)
    assert seen == [f"function:f{i}" for i in range(5)]
    u = out["unlinked_call_sites"]
    assert [s["of"] for s in u["sites"]] == seen and u["truncated"] is True and u["count"] == 5


async def test_diff_sites_five_or_fewer_not_truncated(monkeypatch) -> None:
    async def sites(self, result, *a, **k) -> dict:
        return {"unlinked_call_sites": {"count": 1, "sites": [{"file_path": "c.py", "line": 1, "text": "t"}]}}
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", sites)
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(5)]
    out = await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False)
    assert "truncated" not in out["unlinked_call_sites"]


def test_fit_to_budget_row_cut_is_incomplete() -> None:
    out = routes.fit_to_budget({"matches": [{"t": "x" * 100}] * 100, "complete": True}, max_chars=2000)
    assert out["complete"] is False and "omitted_for_size" in out["incomplete_because"]


def test_fit_to_budget_string_clip_is_incomplete() -> None:
    out = routes.fit_to_budget({"code": "x" * 10_000, "complete": True}, max_chars=2000)
    assert out["complete"] is False and "truncated" in out["incomplete_because"]


def test_fit_to_budget_cut_page_keeps_a_true_next() -> None:
    """A search page cut to fit continues at the first match left out, not at the tool's offset=100."""
    rows = [{"t": "x" * 100}] * 100
    out = routes.fit_to_budget({"mode": "text", "matches": rows, "total": 500,
                                "next": "Showing matches 1-100 of 500. Continue with offset=100 (same arguments) "
                                        "for the rest."}, max_chars=4000)
    assert f"offset={len(out['matches'])} " in out["next"]


def test_fit_to_budget_cut_semantic_matches_names_no_offset() -> None:
    """search_semantic takes no offset: its cut matches get no `Continue with offset=` it cannot follow."""
    rows = [{"file_path": f"f{i}.py", "summary": "x" * 100, "score": 0.5} for i in range(50)]
    out = routes.fit_to_budget({"connector_id": "c", "matches": rows, "total": 50, "truncated": False,
                                "complete": True}, max_chars=4000)
    assert out["omitted_for_size"]["matches"] > 0 and out["complete"] is False
    assert "offset=" not in (out.get("next") or "")


async def test_impact_one_past_cap_has_next(monkeypatch, ready) -> None:
    """Killer for M12: one row past the cap still says how to continue."""
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    out = json.loads((await _tool(_graph(callers=2)).impact(
        CONN, file_path="src/b.py", qualified_name="function:target", edge_types=["CALLS"]))[1])
    assert out["total"] == 3 and "offset=2 " in out["next"]


async def test_impact_page_two_has_no_importers_or_tests(monkeypatch, ready) -> None:
    """Killer for M22: importers and the test walk belong to page 1 only."""
    calls = []
    real = neighbours.get_neighbour_impl

    async def spy(**k) -> dict:
        calls.append((k.get("offset"), k.get("with_importers"), k.get("include_tests")))
        return await real(**k)
    monkeypatch.setattr(neighbours, "get_neighbour_impl", spy)
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    await _tool(_graph(callers=3)).impact(CONN, file_path="src/b.py", qualified_name="function:target", offset=2)
    assert calls and all(not imp for _o, imp, _t in calls) and len(calls) == 1, calls


async def test_impact_page_two_skips_the_call_site_scan(monkeypatch, ready) -> None:
    """Killer for M21: the scan is per symbol, so page 2 neither repeats nor re-runs it."""
    _unlinked_search(monkeypatch)
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    out = json.loads((await _tool(_graph(callers=3)).impact(
        CONN, file_path="src/b.py", qualified_name="function:target", offset=2))[1])
    assert "unlinked_call_sites" not in out


# --- implementation: the gaps the plan review named, and the rest of the plan's test list ----------------------

async def test_a_call_site_scan_that_answers_an_error_is_not_complete(monkeypatch, ready) -> None:
    async def unavailable(**_k) -> dict:
        return {"error": "Blob storage is not available."}
    monkeypatch.setattr(cg, "search_code_impl", unavailable)
    _ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target")
    out = json.loads(raw)
    assert out["unlinked_call_sites"]["truncated"] is True and out["unlinked_call_sites"]["sites"] == []
    assert out["incomplete_because"] == ["unlinked_call_sites.truncated"]


async def test_impact_negative_offset_is_an_error() -> None:
    ok, raw = await _tool(_graph()).impact(CONN, file_path="src/b.py", qualified_name="function:target", offset=-1)
    assert not ok and "offset" in json.loads(raw)["error"] and "complete" not in json.loads(raw)


async def test_impact_of_diff_keeps_its_walks_coverage(monkeypatch, ready) -> None:
    g = _graph()
    g.blocks["k_target"]["language"] = "go"
    monkeypatch.setattr(cg, "search_code_impl", lambda **_k: _empty())
    impact = json.loads((await _tool(g).impact(CONN, file_path="src/b.py", qualified_name="function:target"))[1])
    diff = json.loads((await _tool(g).impact_of_diff(CONN, patch=PATCH))[1])
    assert impact["coverage"] and diff["coverage"] == impact["coverage"]
    assert diff["incomplete_because"] == ["coverage"]


async def test_impact_of_diff_with_nothing_missing_is_complete(monkeypatch, ready) -> None:
    monkeypatch.setattr(cg, "search_code_impl", lambda **_k: _empty())
    out = json.loads((await _tool(_graph()).impact_of_diff(CONN, patch=PATCH))[1])
    assert "unlinked_call_sites" not in out and out["complete"] is True, out


async def test_impact_of_diff_names_the_symbol_whose_walk_was_cut(monkeypatch, ready) -> None:
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", lambda **_k: _empty())
    out = json.loads((await _tool(_graph(callers=3)).impact_of_diff(CONN, patch=PATCH))[1])
    assert "function:target in src/b.py" in out["next"] and out["complete"] is False


def test_fit_to_budget_cut_impact_files_replaces_the_symbol_offset() -> None:
    files = [{"file_path": f"f{i}.py", "symbols": ["x" * 100]} for i in range(100)]
    out = routes.fit_to_budget({"impacted_files": files, "total": 900, "complete": True,
                                "next": "Showing affected symbols 1-500 of 900. Continue with offset=500 (same "
                                        "arguments) for the rest."}, max_chars=4000)
    assert out["next"] == routes._FILES_CUT and "offset=" not in out["next"]
    assert out["omitted_for_size"] == {"impacted_files": 100 - len(out["impacted_files"])}
    assert out["complete"] is False and out["incomplete_because"] == ["omitted_for_size", "truncated"]


def test_fit_to_budget_leaves_a_non_tool_payload_without_complete() -> None:
    out = routes.fit_to_budget({"repos": [{"t": "x" * 100}] * 100}, max_chars=2000)
    assert "complete" not in out and out["truncated"] is True


async def test_search_page_note_reaches_mcp_in_the_same_words_as_neighbours(monkeypatch, ready) -> None:
    monkeypatch.setattr(cg, "search_code_impl", _fake_search(5))
    page = json.loads((await _tool(_graph()).search_code(CONN, pattern="x", limit=2, offset=2))[1])
    assert page["next"] == neighbours.page_note(2, 4, 5, "matches") and page["offset"] == 2


# --- the implementation review's killers (N1, N6, N12-N17, N19) -------------------------------------------------

def test_every_reason_is_named_not_just_the_first() -> None:  # N1
    out = with_completeness({"truncated": True, "coverage": {"note": "n"},
                             "unlinked_call_sites": {"truncated": True}})
    assert out["incomplete_because"] == ["truncated", "coverage", "unlinked_call_sites.truncated"]


def test_a_size_cut_does_not_name_a_reason_twice() -> None:  # N17
    out = routes.fit_to_budget({"matches": [{"t": "x" * 100}] * 100, "total": 100, "truncated": True,
                                "complete": False, "incomplete_because": ["truncated"]}, max_chars=2000)
    assert out["incomplete_because"].count("truncated") == 1 and "omitted_for_size" in out["incomplete_because"]


async def test_search_page_two_keeps_the_path_filter(monkeypatch, ready) -> None:  # N6
    seen = []
    inner = _fake_search(5)

    async def search(**k) -> dict:
        seen.append(k.get("path"))
        return await inner(**k)
    monkeypatch.setattr(cg, "search_code_impl", search)
    await _tool(_graph()).search_code(CONN, pattern="x", mode="text", path="src/", limit=2, offset=2)
    assert seen == ["src/"]


async def test_impact_page_two_runs_no_test_walk(monkeypatch, ready) -> None:  # N13
    calls = []
    real = neighbours.get_neighbour_impl

    async def spy(**k) -> dict:
        calls.append(k.get("include_tests"))
        out = await real(**k)
        if isinstance(out, dict) and "neighbors" in out:
            out["hidden_tests"] = 1
        return out
    monkeypatch.setattr(neighbours, "get_neighbour_impl", spy)
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    out = json.loads((await _tool(_graph(callers=3)).impact(
        CONN, file_path="src/b.py", qualified_name="function:target", offset=2))[1])
    assert len(calls) == 1 and "impacted_tests" not in out, (calls, sorted(out))


async def test_impact_page_two_note_counts_from_its_offset(monkeypatch, ready) -> None:  # N19
    monkeypatch.setattr(neighbours, "_IMPACT_ROWS", 2)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    out = json.loads((await _tool(_graph(callers=5)).impact(
        CONN, file_path="src/b.py", qualified_name="function:target", edge_types=["CALLS"], offset=2))[1])
    assert out["next"].startswith("Showing affected symbols 3-4 of 6.") and "offset=4 " in out["next"]


async def test_impact_of_diff_next_names_every_cut_walk(monkeypatch, ready) -> None:  # N12
    async def walk(**k) -> dict:
        return {"impacted_files": [], "impacted_tests": [], "impacted_symbols": 0, "total": 900, "next": "n",
                "neighbors": []}
    monkeypatch.setattr(diff_impact, "impact_impl", walk)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    patch = ("diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n"
             "@@ -2 +2 @@\n-a\n+b\n@@ -15 +15 @@\n-a\n+b\n")
    out = json.loads((await _tool(_graph()).impact_of_diff(CONN, patch=patch))[1])
    named = [c["qualified_name"] for c in out["changed"] if c.get("qualified_name")]
    assert len(named) >= 2, out["changed"]
    assert all(f"{q} in src/b.py" in out["next"] for q in named), out["next"]


async def test_diff_sites_more_than_five_symbols_and_no_site_still_truncated(monkeypatch) -> None:  # N14
    async def none(self, result, *a, **k) -> dict:
        return result
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", none)
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(6)]
    out = await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False)
    assert out["unlinked_call_sites"]["truncated"] is True and out["unlinked_call_sites"]["count"] == 0


async def test_diff_sites_merge_counts_and_caps_the_list(monkeypatch) -> None:  # N15, N16
    async def many(self, result, *a, **k) -> dict:
        sites = [{"file_path": "c.py", "line": i, "text": "t"} for i in range(cg._SITES_SHOWN)]
        return {"unlinked_call_sites": {"count": 40, "sites": sites}}
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", many)
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(2)]
    u = (await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False))[
        "unlinked_call_sites"]
    assert u["count"] == 80 and len(u["sites"]) == cg._SITES_SHOWN


# --- Q-A / Q-B (approved): unindexed changed files and hidden call sites are incomplete; F3 diff files cut ------

async def test_impact_of_diff_with_an_unindexed_changed_file_is_incomplete(monkeypatch, ready) -> None:
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    patch = PATCH + "diff --git a/src/zz.py b/src/zz.py\n--- a/src/zz.py\n+++ b/src/zz.py\n@@ -2 +2 @@\n-a\n+b\n"
    out = json.loads((await _tool(_graph()).impact_of_diff(CONN, patch=patch))[1])
    assert out["not_indexed"] == ["src/zz.py"] and out["incomplete_because"] == ["not_indexed"], out


def _sites_once(monkeypatch, n: int) -> None:
    """The first scan finds *n* unlinked calls of target; any later scan (other globs) finds none."""
    calls = []

    async def search(**_k) -> dict:
        calls.append(1)
        return {"matches": [{"file_path": "src/c.py", "line": 100 + i, "text": "w.target()"}
                            for i in range(n)] if len(calls) == 1 else []}
    monkeypatch.setattr(cg, "search_code_impl", search)


@pytest.mark.parametrize(("n", "hidden"), [(cg._SITES_SHOWN, False), (cg._SITES_SHOWN + 1, True)])
async def test_call_sites_past_those_shown_are_incomplete(monkeypatch, ready, n, hidden) -> None:
    _sites_once(monkeypatch, n)
    out = json.loads((await _tool(_graph()).impact(CONN, file_path="src/b.py",
                                                    qualified_name="function:target"))[1])
    u = out["unlinked_call_sites"]
    assert u["count"] == n and len(u["sites"]) == min(n, cg._SITES_SHOWN)
    assert u.get("truncated", False) is hidden and out["complete"] is not hidden, out
    if hidden:
        assert out["incomplete_because"] == ["unlinked_call_sites.truncated"]


async def test_diff_sites_shown_count_below_the_merged_count_is_truncated(monkeypatch) -> None:
    async def two(self, result, *a, **k) -> dict:
        return {"unlinked_call_sites": {"count": 9, "sites": [{"file_path": "c.py", "line": i, "text": "t"}
                                                              for i in range(9)]}}
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", two)
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(2)]
    u = (await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False))[
        "unlinked_call_sites"]
    assert u["count"] == 18 and len(u["sites"]) == cg._SITES_SHOWN and u["truncated"] is True


async def test_diff_sites_the_first_symbol_does_not_crowd_out_the_rest(monkeypatch) -> None:
    async def many(self, result, connector_id, repo, qn, *a, **k) -> dict:
        return {"unlinked_call_sites": {"count": 15, "truncated": True, "sites": [
            {"file_path": "c.py", "line": i, "text": qn} for i in range(cg._SITES_SHOWN)]}}
    monkeypatch.setattr(cg.CodeGraph, "_with_unlinked_sites", many)
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(5)]
    u = (await _tool(_graph())._with_diff_sites({"changed": changed}, CONN, None, include_tests=False))[
        "unlinked_call_sites"]
    assert [s["of"] for s in u["sites"][:5]] == [c["qualified_name"] for c in changed]
    assert all(sum(s["of"] == c["qualified_name"] for s in u["sites"]) == 3 for c in changed)


def test_fit_to_budget_cut_diff_files_keeps_the_walks_next_and_no_edge_types() -> None:
    files = [{"file_path": f"f{i}.py", "symbols": ["x" * 100]} for i in range(100)]
    walks = "impact lists the rest of what reaches function:f in a.py (follow its `next`)."
    out = routes.fit_to_budget({"changed": [{"file_path": "a.py"}], "impacted_files": files, "complete": False,
                                "incomplete_because": ["truncated"], "truncated": True, "next": walks},
                               max_chars=4000)
    assert out["next"] == f"{routes._DIFF_FILES_CUT} {walks}" and "edge_types" not in out["next"]
    assert out["omitted_for_size"] == {"impacted_files": 100 - len(out["impacted_files"])}


# --- CodeRabbit round 1 ----------------------------------------------------------------------------------------

_BASE = {"relation": "OVERRIDES", "file_path": "src/base.py", "qualified_name": "method:Base.run"}


@pytest.mark.parametrize(("up", "walk"), [
    ({"neighbors": [_BASE]}, {"neighbors": [{"file_path": "c.py", "qualified_name": "f", "line": 1}],
                              "truncated": True}),  # more base callers than one page
    ({"neighbors": [_BASE]}, {"error": "gone"}),
    ({"error": "down"}, {}),
])
async def test_a_cut_or_failed_overridden_method_walk_is_incomplete(monkeypatch, up, walk) -> None:
    async def neighbour(**k) -> dict:
        return up if k["direction"] == "outbound" else walk
    monkeypatch.setattr(cg, "get_neighbour_impl", neighbour)
    out = with_completeness(await _tool(_graph())._with_dispatch(
        {}, CONN, "src/sub.py", None, "method:Sub.run", include_tests=False))
    assert out["complete"] is False and out["incomplete_because"] == ["through_overridden_methods.truncated"]


async def test_a_whole_overridden_method_walk_stays_complete(monkeypatch) -> None:
    async def neighbour(**k) -> dict:
        if k["direction"] == "outbound":
            return {"neighbors": [_BASE]}
        return {"neighbors": [{"file_path": "c.py", "qualified_name": "f", "line": 1}]}
    monkeypatch.setattr(cg, "get_neighbour_impl", neighbour)
    out = with_completeness(await _tool(_graph())._with_dispatch(
        {}, CONN, "src/sub.py", None, "method:Sub.run", include_tests=False))
    assert out["complete"] is True and "truncated" not in out["through_overridden_methods"]


async def test_a_non_ready_graph_keeps_its_status_when_repo_names_fail(monkeypatch) -> None:
    from app.agents.actions.code_graph import results

    from .test_graph_status_outcomes import _state

    class Store:
        def __init__(self, *_a) -> None:
            pass

        async def read(self, org, group) -> object:
            return _state("partial")

    async def names(groups) -> dict:
        raise RuntimeError("names down")
    monkeypatch.setattr(results, "BuildStateStore", Store)
    out = with_completeness(await results.attach_graph_status({results._GROUPS_KEY: ["g1"]}, None, ORG, names))
    assert out["graph_status"] == {"g1": "partial"} and out["complete"] is False


async def test_a_ready_graph_still_indexing_is_not_complete(monkeypatch) -> None:
    from app.agents.actions.code_graph import results
    from app.modules.code_graph import edge_build_trigger

    from .test_graph_status_outcomes import _state

    class Store:
        def __init__(self, *_a) -> None:
            pass

        async def read(self, org, group) -> object:
            return _state("ready")

    async def unfinished(*_a) -> bool:
        return True

    async def names(groups) -> dict:
        return {"g1": "repo"}
    monkeypatch.setattr(results, "BuildStateStore", Store)
    monkeypatch.setattr(edge_build_trigger, "group_has_unfinished_records", unfinished)
    out = with_completeness(await results.attach_graph_status({results._GROUPS_KEY: ["g1"]}, None, ORG, names))
    assert out["graph_status"] == {"repo": "waiting_on_indexing"}
    assert out["complete"] is False and "graph_status" in out["incomplete_because"]


async def test_impact_of_diff_call_sites_are_read_before_the_commit_is_set(monkeypatch, ready) -> None:
    _unlinked_search(monkeypatch)
    seen: dict = {}

    async def commit(result, commits, **_k) -> dict:
        seen.update(result)
        return result
    monkeypatch.setattr(cg, "attach_indexed_commit", commit)
    await _tool(_graph()).impact_of_diff(CONN, patch=PATCH)
    assert "unlinked_call_sites" in seen, sorted(seen)


async def test_impact_of_diff_merges_every_walks_coverage_and_keeps_a_depth_cap(monkeypatch, ready) -> None:
    from app.agents.actions.code_graph.ops import coverage_for
    langs = iter(["go", "dart"])

    async def walk(**k) -> dict:
        lang = next(langs, "python")  # the changed symbols' walks run first, then the untested-callers walks
        return {"impacted_files": [], "impacted_tests": [], "neighbors": [], "total": 0,
                **({"coverage": gap} if (gap := coverage_for([{"language": lang}])) else {}),
                **({"depth_capped": "depth 6 asked, 5 walked"} if lang == "dart" else {})}
    monkeypatch.setattr(diff_impact, "impact_impl", walk)
    monkeypatch.setattr(cg, "search_code_impl", _no_sites)
    patch = ("diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n"
             "@@ -2 +2 @@\n-a\n+b\n@@ -15 +15 @@\n-a\n+b\n")
    out = json.loads((await _tool(_graph()).impact_of_diff(CONN, patch=patch))[1])
    assert out["coverage"]["languages"] == ["dart"] and out["coverage"]["no_heritage_edges"] == ["go"]
    assert out["depth_capped"] and {"coverage", "depth_capped"} <= set(out["incomplete_because"])


def test_fit_to_budget_files_cut_after_the_tests_still_replaces_the_symbol_offset() -> None:
    files = [{"file_path": f"f{i}.py", "symbols": ["x" * 100]} for i in range(30)]
    tests = [{"file_path": f"t{i}.py", "symbols": ["x" * 100]} for i in range(60)]  # the largest list
    out = routes.fit_to_budget({"impacted_files": files, "impacted_tests": tests, "total": 900, "complete": True,
                                "next": "Showing affected symbols 1-500 of 900. Continue with offset=500 (same "
                                        "arguments) for the rest."}, max_chars=2000)
    assert out["omitted_for_size"]["impacted_files"] > 0
    assert out["next"] == routes._FILES_CUT and "offset=" not in out["next"]


@pytest.mark.parametrize(("absent", "complete"), [
    ({"error": "No indexed file is under '*.mts'; nothing was searched."}, True),
    ({"error": "Blob storage is not available."}, False),
])
async def test_a_sibling_extension_with_no_file_keeps_the_scan_complete(monkeypatch, absent, complete) -> None:
    """A `.ts`-only repo: `*.mts` selects no file, which misses no call; a failed search still does."""
    async def search(**kwargs) -> dict:
        return {"matches": []} if kwargs["path"] in ("*.ts", "*.tsx") else absent

    monkeypatch.setattr(cg, "search_code_impl", search)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    out = await tool._with_unlinked_sites({"neighbors": []}, CONN, None, "method:Fmt.render", set(),
                                          include_tests=False, target_path="web/fmt.ts")
    assert ("unlinked_call_sites" not in out) is complete
    assert with_completeness(out)["complete"] is complete


def test_fit_to_budget_counts_the_completeness_flags_it_adds() -> None:
    """A symbol read cut to whole lines stays inside the budget once `complete: false` and its reasons are added."""
    code = "\n".join("x" * 105 for _ in range(1000))
    out = routes.fit_to_budget({"code": code, "start_line": 1, "end_line": 1000, "complete": True}, max_chars=32_000)
    assert out["complete"] is False and routes._size(out) <= 32_000
