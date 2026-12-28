"""The census of every route and MCP tool that answers record documents.

A record document names its parents (``parentNodeId``, ``externalParentId``, the record group ids) and its source
path, which name folders a reader of the record may not open. One cut decides them for the reader:
``app/api/record_parents.py::hide_record_parents_from_reader``. This census keeps that true as routes and tools are
added:

- every function that applies a connected app's cut to record documents (``hide_record_parents_outside_connection``,
  ``hide_record_source_paths``) also applies the reader's cut, or is a helper only such functions call;
- those functions are exactly the routes listed in ``ROUTES``, and each is driven on all three graph stores by
  ``tests/integration/graph_permissions/connectors/record_parent_twins.py::case_census`` (``CENSUS_SURFACES``), or
  says why it is not;
- every MCP tool the app serves is listed in ``MCP_TOOLS``: the route it answers record documents through, or why it
  answers none.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[3] / "app"
NODE_MCP = Path(__file__).resolve().parents[4] / "nodejs/apps/src/modules/mcp"

READER_CUT = "hide_record_parents_from_reader"
CONNECTION_CUTS = frozenset({"hide_record_parents_outside_connection", "hide_record_source_paths"})

#: ``(path under app/, function)`` -> the route it is. Every route that answers record documents.
ROUTES: dict[tuple[str, str], str] = {
    ("connectors/api/router.py", "get_record_by_id"): "GET /api/v1/records/{record_id}",
    ("api/routes/search.py", "search"): "POST /api/v1/search",
    ("api/routes/search.py", "retrieve"): "POST /api/v1/retrieve",
    ("connectors/sources/localKB/api/kb_router.py", "update_record"): "PUT /api/v1/kb/record/{record_id}",
    ("api/routes/entity_tools.py", "records_by_entities"): "POST /api/v1/search/records/by-entities",
}

#: Helpers that apply a connected app's cut for a route that applies the reader's cut itself.
HELPERS: dict[tuple[str, str], str] = {
    ("connectors/sources/localKB/api/kb_router.py", "_keep_update_inside_connection"): "update_record",
}

#: Routes the census drives on the stores without a row in ``ROUTES`` (their rows carry the reader's own answer from
#: the store's listing, not a stored record document), and routes in ``ROUTES`` it does not drive, with why.
DRIVEN_ELSEWHERE = {"GET /api/v1/knowledge-hub/nodes": "Knowledge Hub rows: placement and links from the store's listing"}
NOT_DRIVEN = {
    "POST /api/v1/search/records/by-entities": (
        "needs an entity graph the twins' worlds do not build; it applies the same cut (checked above) "
        "and its unit suite drives it (tests/unit/api/routes/test_entity_tools.py)"
    ),
}

NO_RECORD_DOCUMENTS = "answers no record document"

#: Every MCP tool: the route it answers record documents through, or why it answers none.
MCP_TOOLS: dict[str, str] = {
    "pipeshub_search": "POST /api/v1/search",
    "pipeshub_find_records": "POST /api/v1/search/records/by-entities",
    "pipeshub_directory": "GET /api/v1/knowledge-hub/nodes",
    "pipeshub_preview_record": "GET /api/v1/records/{record_id}",
    "pipeshub_get_record_content": "text: the record header names no parent and its Location is the reader's trail",
    "pipeshub_chat": "an answer: its citations carry the reader's own provenance, no parent ids or stored paths",
    "pipeshub_show_citations": "stored citations, shown through the Node stored-copy rule (no parents or paths)",
    "pipeshub_indexing_status": NO_RECORD_DOCUMENTS,
    "pipeshub_download_record": "the file's bytes: " + NO_RECORD_DOCUMENTS,
    "pipeshub_sources": NO_RECORD_DOCUMENTS,
    "pipeshub_agents": NO_RECORD_DOCUMENTS,
    "pipeshub_add_web_source": "a write: " + NO_RECORD_DOCUMENTS,
    "pipeshub_connect_source": "a write: " + NO_RECORD_DOCUMENTS,
    "pipeshub_create_collection": "a write: " + NO_RECORD_DOCUMENTS,
    "pipeshub_upload": "a write: " + NO_RECORD_DOCUMENTS,
    "pipeshub_entities": "entities, not records: " + NO_RECORD_DOCUMENTS,
    **{
        f"pipeshub_code_{name}": "code graph: files of repositories the reader reads whole, by repository path"
        for name in ("entry_points", "history", "impact", "impact_of_diff", "neighbours", "outline", "path", "read",
                     "repos", "search", "semantic_search", "symbols")
    },
}


def _calls(fn: ast.AST) -> set[str]:
    return {
        name for node in ast.walk(fn) if isinstance(node, ast.Call)
        if (name := getattr(node.func, "id", None) or getattr(node.func, "attr", None))
    }


def _functions(root: Path = APP) -> dict[tuple[str, str], set[str]]:
    """Every function under ``root`` with the names it calls."""
    out: dict[tuple[str, str], set[str]] = {}
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if READER_CUT not in text and not any(cut in text for cut in CONNECTION_CUTS):
            continue
        for fn in ast.walk(ast.parse(text, filename=str(path))):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out[(path.relative_to(root).as_posix(), fn.name)] = _calls(fn)
    return out


def _census(functions: dict[tuple[str, str], set[str]]) -> tuple[set[tuple[str, str]], list[str]]:
    """The functions that apply either cut to record documents, and what is wrong with them."""
    cuts = CONNECTION_CUTS | {READER_CUT}
    cut = {key for key, calls in functions.items() if calls & cuts and key[1] not in cuts}
    wrong = []
    for key in sorted(cut):
        if READER_CUT in functions[key]:
            continue
        caller = HELPERS.get(key)
        if caller is None:
            wrong.append(f"{key}: applies a connected app's cut to record documents but not the reader's ({READER_CUT})")
        elif READER_CUT not in functions.get((key[0], caller), set()):
            wrong.append(f"{key}: a helper of {caller}, which no longer applies the reader's cut")
    return cut, wrong


def test_every_function_that_cuts_record_documents_for_a_connected_app_also_cuts_them_for_the_reader() -> None:
    _, wrong = _census(_functions())
    assert not wrong, "\n".join(wrong)


def test_the_functions_that_answer_record_documents_are_exactly_the_listed_routes_and_helpers() -> None:
    cut, _ = _census(_functions())
    assert cut == set(ROUTES) | set(HELPERS), {"unlisted": sorted(cut - set(ROUTES) - set(HELPERS)),
                                               "stale": sorted((set(ROUTES) | set(HELPERS)) - cut)}


def test_each_listed_function_is_a_route_of_that_method_and_path() -> None:
    for (rel, name), route in ROUTES.items():
        method, path = route.split(" ", 1)
        tree = ast.parse((APP / rel).read_text(encoding="utf-8"))
        [fn] = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name]
        decorated = [
            d for d in fn.decorator_list
            if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == method.lower()
            and d.args and isinstance(d.args[0], ast.Constant) and path.endswith(d.args[0].value)
        ]
        assert decorated, (rel, name, route)


def test_every_listed_route_is_driven_on_the_stores_or_says_why_not() -> None:
    from tests.integration.graph_permissions.connectors.record_parent_twins import (
        CENSUS_SURFACES,
    )

    listed = set(ROUTES.values()) | set(DRIVEN_ELSEWHERE)
    assert set(CENSUS_SURFACES) | set(NOT_DRIVEN) == listed, {
        "not driven": sorted(listed - set(CENSUS_SURFACES) - set(NOT_DRIVEN)),
        "unknown": sorted((set(CENSUS_SURFACES) | set(NOT_DRIVEN)) - listed),
    }


def _mcp_tools() -> set[str]:
    public = (NODE_MCP / "constants/allowed-tools.ts").read_text(encoding="utf-8")
    [block] = re.findall(r"PUBLIC_MCP_TOOLS = Object\.freeze\(\[(.*?)\]", public, re.S)
    tools = set(re.findall(r"'(pipeshub_[a-z_]+)'", block))
    for name in ("entity.tools.ts", "code-graph.tools.ts"):
        tools |= set(re.findall(r"['\"`](pipeshub_[a-z_]+)['\"`]", (NODE_MCP / name).read_text(encoding="utf-8")))
    return tools


def test_every_mcp_tool_is_listed_with_the_route_it_answers_records_through_or_why_none() -> None:
    tools = _mcp_tools()
    assert tools == set(MCP_TOOLS), {"unlisted": sorted(tools - set(MCP_TOOLS)), "stale": sorted(set(MCP_TOOLS) - tools)}
    routes = set(ROUTES.values()) | set(DRIVEN_ELSEWHERE)
    for tool, answer in MCP_TOOLS.items():
        if answer.split(" ", 1)[0] in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            assert answer in routes, (tool, answer)


# --- the census bites --------------------------------------------------------------------------------------------

PLANTS = {
    "connection_cut_only": "async def route(request, results):\n    await hide_record_parents_outside_connection(request, 1, 2, 3, results)\n",
    "source_paths_only": "async def route(request, results):\n    hide_record_source_paths(request, results)\n",
}


@pytest.mark.parametrize("plant", sorted(PLANTS))
def test_a_route_that_cuts_only_for_a_connected_app_fails_the_census(tmp_path: Path, plant: str) -> None:
    (tmp_path / "routes.py").write_text(PLANTS[plant], encoding="utf-8")
    cut, wrong = _census(_functions(tmp_path))
    assert cut == {("routes.py", "route")} and wrong, wrong


def test_a_route_that_applies_both_cuts_passes(tmp_path: Path) -> None:
    (tmp_path / "routes.py").write_text(
        "async def route(request, results):\n"
        "    await hide_record_parents_from_reader(1, 2, 3, results)\n"
        "    hide_record_source_paths(request, results)\n",
        encoding="utf-8",
    )
    _, wrong = _census(_functions(tmp_path))
    assert not wrong
