"""A text search is asked for only where the result says the server's own search was cut or did not run.

The unlinked-call-site scan reports a failure or a skipped name instead of reading as "no unlinked calls";
the MCP descriptions claim a scan only where the server runs one; the prompt names only callable tools; the
symbols limit matches the cap it is clamped to.
"""
import re
from pathlib import Path

import pytest
from annotated_types import Le

from app.agents.actions.code_graph import code_graph as cg
from app.agents.actions.code_graph.query import MAX_QUERY_LIMIT
from app.agents.agent_loop.prompt_builder import _build_code_navigation_section
from app.api.routes import code_graph as routes

from .conftest import CONN, ORG, USER, FakeGraphProvider

TS = Path(__file__).resolve().parents[6] / "nodejs/apps/src/modules/mcp/code-graph.tools.ts"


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
        return {"error": "No indexed file matches '*.mts'."}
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
@pytest.mark.parametrize("name", ["method:Thing.__init__", "method:Thing.__secret"])
async def test_a_name_the_scan_skips_says_it_was_not_searched(monkeypatch, name) -> None:
    called = []

    async def search(**kw) -> dict:
        called.append(kw)
        return {"matches": []}
    out = await _scan(monkeypatch, search, name=name)
    sites = out["unlinked_call_sites"]
    assert called == [] and sites["truncated"] is True and sites["sites"] == []
    assert "not searched" in sites["note"]


@pytest.mark.asyncio
async def test_more_sites_than_shown_asks_for_the_rest(monkeypatch) -> None:
    async def search(**_kw) -> dict:
        return {"matches": [{"file_path": f"src/c{n}.py", "line": 1, "text": "w.run()"} for n in range(20)]}
    out = await _scan(monkeypatch, search)
    sites = out["unlinked_call_sites"]
    assert sites["count"] == 20 and len(sites["sites"]) == 15 and sites["truncated"] is True


# ---- symbols limit ------------------------------------------------------------------------------

def test_symbols_route_limit_matches_query_cap() -> None:
    le = next(m.le for m in routes.QueryBody.model_fields["limit"].metadata if isinstance(m, Le))
    assert le == MAX_QUERY_LIMIT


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


def test_the_server_instructions_say_the_call_text_was_already_searched() -> None:
    src = TS.read_text()
    instructions = src[src.index("export const CODE_GRAPH_INSTRUCTIONS"):]
    instructions = re.sub(r"\s+", " ", instructions[:instructions.index("`;")])
    assert "For a symbol's direct callers the server has already searched the call text" in instructions
