"""A text search is asked for only where the result says the server's own search was cut or did not run.

The unlinked-call-site scan reports a failure or a skipped name instead of reading as "no unlinked calls";
the MCP descriptions claim a scan only where the server runs one; the prompt names only callable tools; the
MCP symbols limit is the cap; the REST symbols limit clamps to it.
"""
import json
import re
from pathlib import Path

import pytest
from annotated_types import Le

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph.query import MAX_QUERY_LIMIT, query_code_graph_impl
from app.agents.actions.code_graph.search import NO_FILE_UNDER
from app.agents.agent_loop.prompt_builder import _build_code_navigation_section
from app.api.routes import code_graph as routes

from .conftest import CONN, ORG, USER, FakeGraphProvider, QueryGraphProvider, _block

NODE = Path(__file__).resolve().parents[6] / "nodejs/apps"
TS = NODE / "src/modules/mcp/code-graph.tools.ts"
ROUTES = NODE / "src/modules/enterprise_search/routes/code-graph.routes.ts"
OPENAPI = NODE / "src/modules/api-docs/pipeshub-openapi.yaml"
FIXTURE = NODE / "tests/contract/mcp-tools-list.fixture.json"


async def _scan(monkeypatch, search, name="method:Thing.run", target="src/b.py") -> dict:
    monkeypatch.setattr(cg, "search_code_impl", search)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER,
                         "graph_provider": FakeGraphProvider(), "blob_store": object()})
    return await tool._with_unlinked_sites({"neighbors": []}, CONN, None, name, set(),
                                           include_tests=False, target_path=target)


# ---- the scan says when it did not run ---------------------------------------------------------

@pytest.mark.asyncio
async def test_a_scan_that_raises_says_the_sites_are_unknown(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        raise ConnectionError("blob store down")
    out = await _scan(monkeypatch, search)
    sites = out["unlinked_call_sites"]
    assert sites["truncated"] is True and sites["count"] == 0 and sites["sites"] == []
    assert "failed" in sites["note"]


@pytest.mark.asyncio
async def test_a_scan_whose_search_returns_an_error_says_the_sites_are_unknown(monkeypatch) -> None:
    """search_code_impl reports blob-store and repo errors as a dict, not an exception."""
    async def search(**_kw) -> dict:
        return {"error": "Blob storage is not available."}
    out = await _scan(monkeypatch, search)
    assert out["unlinked_call_sites"]["truncated"] is True
    assert "failed" in out["unlinked_call_sites"]["note"]


@pytest.mark.asyncio
async def test_a_sibling_extension_with_no_files_is_not_an_outage(monkeypatch) -> None:
    """A .ts target also reads *.mts; a repo without .mts files is not a failed scan."""
    async def search(**kw) -> dict:
        if kw["path"] == "*.ts":
            return {"matches": []}
        return {"error": f"{NO_FILE_UNDER}'*.mts'; nothing was searched."}
    out = await _scan(monkeypatch, search, target="web/fmt.ts")
    assert "unlinked_call_sites" not in out


@pytest.mark.asyncio
async def test_an_error_on_the_targets_own_extension_is_an_outage(monkeypatch) -> None:
    """The target's own glob holds at least the target, so an error there is a scan that failed."""
    async def search(**kw) -> dict:
        if kw["path"] == "*.tsx":
            return {"error": "Blob storage is not available."}
        return {"matches": []}
    out = await _scan(monkeypatch, search, target="web/view.tsx")
    assert out["unlinked_call_sites"]["truncated"] is True


@pytest.mark.asyncio
async def test_a_clean_scan_adds_nothing(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        return {"matches": []}
    out = await _scan(monkeypatch, search)
    assert "unlinked_call_sites" not in out


@pytest.mark.asyncio
async def test_a_found_site_list_is_not_marked_incomplete(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        return {"matches": [{"file_path": "src/c.py", "line": 7, "text": "worker.run()"}]}
    out = await _scan(monkeypatch, search)
    assert "truncated" not in out["unlinked_call_sites"]
    assert "failed" not in out["unlinked_call_sites"]["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["method:Thing.__eq__", "method:Thing.__enter__", "method:__init__",
                                  "function:$init", "function:<lambda>"])
async def test_a_name_the_scan_skips_says_it_was_not_searched(monkeypatch, name) -> None:
    """Dunders run by syntax, an `__init__` with no class, and a non-identifier have no call text to scan."""
    called = []

    async def search(**kw) -> dict:
        called.append(kw)
        return {"matches": []}
    out = await _scan(monkeypatch, search, name=name)
    sites = out["unlinked_call_sites"]
    assert called == [] and sites["truncated"] is True and sites["sites"] == []
    assert "not searched" in sites["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,call,lines", [
    ("method:Thing.__init__", r"(?<![\w$])Thing(?:\s*<[^()]*>)?\s*\(", ["x = Thing()", "class Thing:"]),
    ("method:Thing.__new__", r"(?<![\w$])Thing(?:\s*<[^()]*>)?\s*\(", ["x = Thing()", "class Thing:"]),
    ("method:Thing.__secret", r"\.__secret\s*\(", ["self.__secret()", "    def __secret(self):"]),
])
async def test_a_constructor_scans_its_class_and_a_mangled_name_scans_itself(monkeypatch, name, call, lines) -> None:
    """The definition line is dropped; the call is the one site."""
    patterns = []

    async def search(**kw) -> dict:
        patterns.append(kw["pattern"])
        return {"matches": [{"file_path": "src/c.py", "line": n, "text": t} for n, t in enumerate(lines, 1)]}
    sites = (await _scan(monkeypatch, search, name=name))["unlinked_call_sites"]
    assert patterns == [call]
    assert sites["count"] == 1 and "truncated" not in sites and "not searched" not in sites["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [None, "Makefile"])
async def test_an_error_on_the_only_glob_is_an_outage(monkeypatch, target) -> None:
    """No usable extension: one `**` glob, so its error is the whole scan failing."""
    seen = []

    async def search(**kw) -> dict:
        seen.append(kw["path"])
        return {"error": "Blob storage is not available."}
    out = await _scan(monkeypatch, search, target=target)
    assert seen == ["**"]
    assert out["unlinked_call_sites"]["truncated"] is True and "failed" in out["unlinked_call_sites"]["note"]


@pytest.mark.asyncio
async def test_a_partial_failure_keeps_the_found_sites_and_says_it_failed(monkeypatch) -> None:
    """Own glob failed, a sibling found a site: the site is listed with its own note plus the failure, truncated."""
    async def search(**kw) -> dict:
        if kw["path"] == "*.tsx":
            return {"error": "Blob storage is not available."}
        if kw["path"] == "*.ts":
            return {"matches": [{"file_path": "web/a.ts", "line": 3, "text": "w.run()"}]}
        return {"matches": []}
    sites = (await _scan(monkeypatch, search, target="web/view.tsx"))["unlinked_call_sites"]
    assert sites["count"] == 1 and sites["truncated"] is True
    assert sites["note"].startswith("Lines that call")
    assert "The search for text calls to run failed, so more calls may be missing." in sites["note"]


# ---- impact_of_diff's merged list names what was not searched -----------------------------------

async def _diff(monkeypatch, search, changed) -> dict:
    monkeypatch.setattr(cg, "search_code_impl", search)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": FakeGraphProvider(), "blob_store": object()})
    return (await tool._with_diff_sites({"changed": changed}, CONN, None, include_tests=False))["unlinked_call_sites"]


@pytest.mark.asyncio
async def test_the_diff_note_names_a_changed_symbol_that_was_not_searched(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        return {"matches": []}
    changed = [{"file_path": "a.py", "qualified_name": "method:Foo.__eq__"},
               {"file_path": "a.py", "qualified_name": "function:bar"}]
    sites = await _diff(monkeypatch, search, changed)
    assert sites["truncated"] is True and sites["count"] == 0
    assert "Not searched as text: method:Foo.__eq__;" in sites["note"] and "bar" not in sites["note"]
    assert "search failed" not in sites["note"]


@pytest.mark.asyncio
async def test_the_diff_note_names_a_failed_search_and_bounds_the_unscanned_list(monkeypatch) -> None:
    async def search(**kw) -> dict:
        return {"error": "Blob storage is not available."} if "f0" in kw["pattern"] else {"matches": []}
    changed = [{"file_path": "a.py", "qualified_name": f"function:f{i}"} for i in range(12)]
    note = (await _diff(monkeypatch, search, changed))["note"]
    assert "The search failed for: function:f0;" in note
    # f5-f11 are past the scanned five: five named, the rest counted.
    assert "Not searched as text: function:f5, function:f6, function:f7, function:f8, function:f9 and 2 more;" in note


@pytest.mark.asyncio
async def test_a_diff_constructor_change_is_searched_as_its_class(monkeypatch) -> None:
    async def search(**kw) -> dict:
        return {"matches": [{"file_path": "b.py", "line": 2, "text": "Foo()"}] if "Foo" in kw["pattern"] else []}
    sites = await _diff(monkeypatch, search, [{"file_path": "a.py", "qualified_name": "method:Foo.__init__"}])
    assert sites["count"] == 1 and sites["sites"][0]["of"] == "method:Foo.__init__"
    assert "truncated" not in sites and "Not searched" not in sites["note"]


async def _sites_for(monkeypatch, name, target, lines) -> tuple[list[str], dict]:
    """What the scan searched for, and its sites, when every searched file holds ``lines``."""
    patterns = []

    async def search(**kw) -> dict:
        patterns.append(kw["pattern"])
        ext = target[target.rfind("."):]
        if kw["path"] != f"*{ext}":  # the sibling extensions hold no file
            return {"matches": []}
        return {"matches": [{"file_path": f"src/c{ext}", "line": n, "text": t}
                            for n, t in enumerate(lines, 1) if re.search(kw["pattern"], t)]}
    out = await _scan(monkeypatch, search, name=name, target=target)
    return patterns, out.get("unlinked_call_sites") or {}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,target,lines,calls", [
    # JS/TS, Java, C# and PHP construct with `new`; the graph links that call to the class, not the method row.
    ("method:Thing.constructor", "web/thing.ts",
     ["const t = new Thing(1);", "const u = new mod.Thing<string>();", "  constructor(x) {}"], 2),
    ("method:Thing.Thing", "src/Thing.java",
     ["Thing t = new Thing(1);", "  public Thing(int x) {", "Thing::Thing(int x) {"], 1),
    ("method:Thing.__construct", "src/Thing.php", ["$t = new Thing(1);", "  public function __construct() {"], 1),
    # Python: bare and qualified class calls, never the class line.
    ("method:Thing.__init__", "src/b.py", ["x = Thing()", "y = mod.Thing()", "z = Outer.Thing()", "class Thing:"], 3),
])
async def test_a_constructor_scan_finds_new_and_qualified_class_calls(monkeypatch, name, target, lines, calls) -> None:
    patterns, sites = await _sites_for(monkeypatch, name, target, lines)
    assert patterns and all("Thing" in p and "constructor" not in p for p in patterns)
    # Two space runs that can match the same spaces backtrack quadratically on a long line with no `(`.
    assert all(r"\s*(?:<" not in p for p in patterns)
    assert sites["count"] == calls and "truncated" not in sites


@pytest.mark.asyncio
async def test_a_constructor_scan_still_finds_spaced_generic_calls(monkeypatch) -> None:
    lines = ["a = new Thing <T> (1);", "b = new Thing (2);", "c = new Thing<T>(3);", "Thing" + " " * 50 + "#"]
    _, sites = await _sites_for(monkeypatch, "method:Thing.constructor", "web/thing.ts", lines)
    assert sites["count"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(("asked", "stored", "file", "pattern", "caller"), [
    # A Python `Worker.constructor` is a method: `.constructor(`, not `Worker(`.
    ("method:Worker.constructor", "Worker.constructor", "src/w.py", r"\.constructor\s*\(", "w.constructor()"),
    # The name as stored, not as spelled: `Notify` resolved to `notify`.
    ("Notify", "notify", "src/n.py", r"notify\s*\(", "notify(x)"),
    # A bare `constructor` resolved to `Foo.constructor`: the scan looks for `new Foo(`.
    ("constructor", "Foo.constructor", "src/foo.ts", r"Foo(?:\s*<", "new Foo()"),
    # A JS function is still looked for in TS files: the two call each other.
    ("run", "run", "src/jobs.js", r"run\s*\(", "jobs.run()"),
])
async def test_a_name_only_walk_scans_the_resolved_symbol(monkeypatch, asked, stored, file, pattern, caller) -> None:
    """With no `file_path` the scan uses the symbol the name resolved to: its stored name, and its file's language
    for constructors, while still reading every file."""
    seen = []

    async def impl(**_kw) -> dict:
        return {"symbol": {"file_path": file, "qualified_name": stored}, "neighbors": []}

    async def search(**kw) -> dict:
        seen.append(kw)
        hit = pattern in kw["pattern"] and kw["path"] == "**"
        return {"matches": [{"file_path": "web/a.ts", "line": 3, "text": caller}] if hit else []}

    async def dispatch(self, result, *_a, **_k) -> dict:
        return result

    async def callers(self, *_a, **_k) -> None:
        return None
    monkeypatch.setattr(cg, "get_neighbour_impl", impl)
    monkeypatch.setattr(cg, "search_code_impl", search)
    monkeypatch.setattr(cg.CodeGraph, "_with_dispatch", dispatch)
    monkeypatch.setattr(cg.CodeGraph, "_name_site_callers", callers)
    tool = cg.CodeGraph({"org_id": ORG, "user_id": USER, "graph_provider": QueryGraphProvider(), "blob_store": object()})
    _ok, out = await tool.get_neighbour(CONN, qualified_name=asked, direction="inbound")
    assert [s["text"] for s in json.loads(out)["unlinked_call_sites"]["sites"]] == [caller], seen


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["method:Worker.constructor", "method:Worker.Worker"])
async def test_a_python_method_named_like_a_constructor_is_scanned_as_a_method(monkeypatch, name) -> None:
    """`Worker()` in Python runs `__init__`: a method called `constructor` (or `Worker`) is reached by `.name(`, and its
    calls on an untyped receiver must not be hidden behind a scan of the class name."""
    method = name.rpartition(".")[2]
    patterns, sites = await _sites_for(monkeypatch, name, "src/w.py",
                                       [f"worker.{method}()", "w = Worker()", f"    def {method}(self):"])
    assert patterns == [rf"\.{method}\s*\("]
    assert sites["count"] == 1 and "truncated" not in sites


@pytest.mark.asyncio
async def test_a_function_scan_finds_calls_through_a_module_but_not_methods_of_self(monkeypatch) -> None:
    lines = ["run()", "jobs.run()", "pkg.jobs.run(1)", "self.run()", "this.run()", "rerun()", "def run():"]
    _patterns, sites = await _sites_for(monkeypatch, "function:run", "src/b.py", lines)
    assert sorted(s["text"] for s in sites["sites"]) == ["jobs.run()", "pkg.jobs.run(1)", "run()"]


@pytest.mark.asyncio
async def test_the_diff_note_names_a_symbol_whose_search_failed_after_finding_sites(monkeypatch) -> None:
    async def search(**kw) -> dict:
        if kw["path"] == "*.tsx":
            return {"error": "Blob storage is not available."}
        return {"matches": [{"file_path": "web/a.ts", "line": 3, "text": "w.run()"}] if kw["path"] == "*.ts" else []}
    sites = await _diff(monkeypatch, search, [{"file_path": "web/view.tsx", "qualified_name": "method:Thing.run"}])
    assert sites["count"] == 1 and sites["truncated"] is True
    assert "The search failed for: method:Thing.run;" in sites["note"]


@pytest.mark.asyncio
async def test_more_sites_than_shown_asks_for_the_rest(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        return {"matches": [{"file_path": f"src/c{n}.py", "line": 1, "text": "w.run()"} for n in range(20)]}
    out = await _scan(monkeypatch, search)
    sites = out["unlinked_call_sites"]
    assert sites["count"] == 20 and len(sites["sites"]) == 15 and sites["truncated"] is True


# ---- symbols limit ------------------------------------------------------------------------------

# Interim, pending a decision: REST clamps a limit above the cap; MCP refuses it in its schema.
REST_MAX = 500


def test_the_rest_symbols_limit_clamps_rather_than_refuses() -> None:
    le = next(m.le for m in routes.QueryBody.model_fields["limit"].metadata if isinstance(m, Le))
    assert le == REST_MAX > MAX_QUERY_LIMIT
    assert routes.QueryBody(select="src", limit=REST_MAX).limit == REST_MAX
    src = ROUTES.read_text()
    block = src[src.index("'/query': z.object({"):]
    block = block[:block.index("'/outline'")]
    assert re.search(r"limit: z\.number\(\)\.int\(\)\.min\(1\)\.max\((\d+)\)", block).group(1) == str(REST_MAX)
    spec = OPENAPI.read_text()
    block = spec[spec.index("  /code-graph/query:"):]
    block = block[:block.index("responses:")]
    assert re.search(r"limit: \{ type: integer, minimum: 1, maximum: (\d+) \}", block).group(1) == str(REST_MAX)
    assert f"above {MAX_QUERY_LIMIT} returns" in " ".join(block.split())
    # A directory listing caps its subdirectories and its files each (query.py `_list_children`).
    assert "subdirectories and its files separately" in " ".join(block.split())


@pytest.mark.asyncio
async def test_a_limit_above_the_cap_returns_the_cap_marked_truncated() -> None:
    graph = QueryGraphProvider()
    for n in range(MAX_QUERY_LIMIT + 5):
        graph.blocks[f"k_x{n}"] = _block(f"k_x{n}", "rec-b", "src/b.py", f"src_b_x{n}", f"x{n}")
    result = await query_code_graph_impl(graph_provider=graph, org_id=ORG, user_id=USER, connector_id=CONN,
                                         select="src/b.py", limit=REST_MAX)
    assert len(result["nodes"]) == MAX_QUERY_LIMIT and result["truncated"] is True


def test_the_published_mcp_symbols_limit_is_the_cap() -> None:
    tools = json.loads(FIXTURE.read_text())
    symbols = next(t for t in tools if t.get("name") == "pipeshub_code_symbols")
    assert symbols["inputSchema"]["properties"]["limit"]["maximum"] == MAX_QUERY_LIMIT


def test_the_mcp_symbols_limit_matches_the_query_cap() -> None:
    src = TS.read_text()
    block = src[re.search(r"registerTool\(\s*'pipeshub_code_symbols'", src).end():]
    block = block[:block.index("registerTool(")]
    assert re.search(r"limit: z\.number\(\)\.int\(\)\.min\(1\)\.max\((\d+)\)", block).group(1) == str(MAX_QUERY_LIMIT)


# ---- in-product prompt --------------------------------------------------------------------------

def _registry() -> set[str]:
    return {m._agent_tool_meta.path.rsplit("/", 1)[-1] for m in vars(cg.CodeGraph).values()
            if getattr(m, "_agent_tool_meta", None) and m._agent_tool_meta.path.startswith("/tools/codegraph/")}


ALL = {f"codegraph__{t}" for t in _registry()}


@pytest.mark.parametrize("callable_names", [set(), {"codegraph__get_neighbour"}, ALL])
def test_the_code_prompt_names_only_tools_that_exist_and_can_be_called(callable_names) -> None:
    named = {f"codegraph__{n}" for n in re.findall(r"codegraph__(\w+)", _build_code_navigation_section(callable_names))}
    assert named and named <= ALL, named - ALL
    # The section's own tools are always named; impact and search_code only when callable.
    assert not ({"codegraph__impact", "codegraph__search_code"} & named) - set(callable_names)


def test_the_code_prompt_asks_for_a_search_only_when_the_scan_was_cut() -> None:
    text = _build_code_navigation_section(ALL)
    assert "afterwards to confirm" not in text
    assert "`unlinked_call_sites`" in text and "only when that list is `truncated`" in text
    # The scan matches calls, so a function passed as a value (a callback) still needs a search.
    assert "passed as a value" in text
    assert "`codegraph__impact` is one call" in text


# ---- MCP descriptions (static, on the .ts) ------------------------------------------------------

def _descriptions() -> dict[str, str]:
    src = TS.read_text()
    consts = {m.group(1): "".join(a or b for a, b in re.findall(r"'([^']*)'|\"([^\"]*)\"", m.group(2)))
              for m in re.finditer(r"^const (\w+) =\n((?:  .*\n)+)", src, re.M)}
    out = {}
    for m in re.finditer(r"registerTool\(\s*'(pipeshub_code_\w+)',\s*\{\s*description:\s*(.*?),\n\s+inputSchema", src, re.S):
        parts = re.findall(r"'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|`([^`]*)`", m.group(2))
        text = "".join(a or b or c for a, b, c in parts)
        out[m.group(1)] = re.sub(r"\$\{(\w+)\}", lambda k: consts.get(k.group(1), k.group(0)), text)
    return out


# The tools whose server route runs the call-text scan (impact_of_diff for its first changed symbols).
SCANS = {"pipeshub_code_neighbours", "pipeshub_code_impact", "pipeshub_code_impact_of_diff"}


def test_descriptions_parse() -> None:
    assert len(_descriptions()) >= 10, sorted(_descriptions())


def test_no_description_asks_for_a_text_search_at_each_level() -> None:
    assert not [n for n, d in _descriptions().items() if "at each level" in d]


def test_only_tools_the_server_scans_for_say_it_searched() -> None:
    assert {n for n, d in _descriptions().items() if "server also searches" in d} == SCANS


def test_a_scanning_tool_says_when_to_search_again_and_where_it_does_not_scan() -> None:
    d = _descriptions()
    for n in SCANS:
        assert "search the text yourself only when `unlinked_call_sites.truncated` is true" in d[n], n
    # The scope comes before the condition: an unscanned walk must not read as a clean one.
    for n in ("pipeshub_code_neighbours", "pipeshub_code_impact"):
        assert d[n].index("`qualified_name`") < d[n].index("server also searches"), n
    assert "Outbound, deeper or whole-file walks are not searched" in d["pipeshub_code_neighbours"]
    assert "a whole-file impact is not searched" in d["pipeshub_code_impact"]
    assert "first 5 changed symbols" in d["pipeshub_code_impact_of_diff"]
    assert "no path is found" in d["pipeshub_code_path"]
    assert 'mode: "text"' in d["pipeshub_code_entry_points"]


def test_descriptions_stay_short() -> None:
    assert {n: len(d) for n, d in _descriptions().items() if len(d) >= 1100} == {}


def test_the_server_instructions_ask_for_a_text_search_only_on_truncated_sites() -> None:
    src = TS.read_text()
    instructions = src[src.index("export const CODE_GRAPH_INSTRUCTIONS"):]
    instructions = re.sub(r"\s+", " ", instructions[:instructions.index("\n`;")])
    assert "grep only if they are \\`truncated\\` or X is used as a value" in instructions
    assert "complete: false" not in instructions


OLD = re.compile(r"at each level|also search the call text|afterwards to confirm", re.I)


def test_no_mcp_surface_keeps_the_unconditional_search() -> None:
    """Descriptions, server instructions and the OpenAPI /mcp paraphrase."""
    src = TS.read_text()
    instructions = src[src.index("export const CODE_GRAPH_INSTRUCTIONS"):]
    instructions = instructions[:instructions.index("`;")]
    spec = " ".join(OPENAPI.read_text().split())
    mcp = spec[spec.index("Their usage guidance"):][:400]
    surfaces = {**_descriptions(), "instructions": instructions, "openapi /mcp": mcp}
    assert {n: OLD.findall(t) for n, t in surfaces.items() if OLD.search(t)} == {}
    assert "only when a result says it is incomplete or the symbol is used as a value" in mcp
    assert "search the text yourself when it is `truncated`" in _descriptions()["pipeshub_code_path"]


def test_the_neighbours_text_names_its_scan_scope() -> None:
    """The depth limit is the scope an agent needs to know a depth-2 walk was not searched."""
    assert "`any` walk of one `qualified_name` at depth 1" in _descriptions()["pipeshub_code_neighbours"]


def test_the_code_prompt_scopes_the_scan_and_points_up_the_chain() -> None:
    """The prompt claims a scan only for inbound depth-1 walks and says how to cover a caller further up."""
    text = _build_code_navigation_section(ALL)
    assert "an inbound depth-1 `codegraph__get_neighbour`" in text
    assert "for a caller further up, an inbound `codegraph__get_neighbour` on it" in text
