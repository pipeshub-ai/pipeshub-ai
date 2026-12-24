"""Every write that can change the membership or scope keys of a virtual record's points is preceded by a bump of that record's token.

A walk over ``app/`` finds each such write and requires it inside a ``bump_before_write`` block or on a short list of sites with the reason
they need none; a new writer fails it until it is bumped or listed. Behaviour tests then check the order on the paths that matter:
``VectorStore.apply`` (before the rekey and the kept-point refresh), the decline paths of the sync, the batch write, the rewrite job's
batches, and that no flag gates any of it."""

# ruff: noqa: ANN401
from __future__ import annotations

import ast
import functools
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.indexing.embed_resume import end_attempt, mark_fresh_vrid
from app.modules.transformers.vectorstore import VectorStore
from app.services.vector_db import membership as membership_mod
from app.services.vector_db import membership_seq as seq
from app.services.vector_db.membership import (
    sync_vector_membership,
    write_membership_batch_locked,
)
from app.services.vector_db.scope_rewrite import ScopeRewriteJob

if TYPE_CHECKING:
    from collections.abc import Iterator

APP = Path(__file__).resolve().parents[4] / "app"
WRITERS = {"set_payload", "update_payloads_by_ids", "update_payload_by_ids", "overwrite_payload", "swap_array_value"}
#: Sites that write payload fields and need no bump, with why. Entity points carry no record virtual record id.
NO_BUMP_NEEDED = {
    "app/modules/transformers/entity_vectorstore.py": "entity points carry no record virtual record id (their payloads are entity facets)",
    "app/services/vector_db/interface/vector_db.py": "the interface's own default that forwards to a store; its callers are listed here",
    "app/modules/memory_index/index.py": "memory points carry no record virtual record id or membership arrays (only metadata.scope, a memory field)",
}
#: Single payload writes (file, enclosing function, writer method, the payload as written) that need no bump, with why. Narrower than a file: any other write
#: in the same file, or this one with another payload, fails the walk.
NO_BUMP_WRITES = {
    ("app/modules/indexing/symbol_unit_kind_backfill.py", "mark_page", "set_payload", "{UNIT_KIND_FIELD: SYMBOL_UNIT_KIND}"):
        "writes only the symbol points' metadata.unitKind marker: not a connector, record group or scope key, so no membership token depends on it",
}
ADAPTER_DIRS = ("app/services/vector_db/qdrant/", "app/services/vector_db/pgvector/", "app/services/vector_db/opensearch/", "app/services/vector_db/redis/")


def _is_bump_with(node: ast.AST) -> bool:
    if not isinstance(node, ast.AsyncWith):
        return False
    return any(
        isinstance(item.context_expr, ast.Call) and "bump_before_write" in ast.unparse(item.context_expr.func)
        for item in node.items
    )


def _enclosing_function(tree: ast.AST, call: ast.Call) -> str:
    """The name of the innermost function that holds ``call``."""
    best = ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(child is call for child in ast.walk(node)):
            best = node.name
    return best


def _writer_calls(tree: ast.AST) -> list[tuple[ast.Call, bool]]:
    """(call, inside a bump_before_write block) for each call of a payload writer."""
    found: list[tuple[ast.Call, bool]] = []

    def visit(node: ast.AST, bumped: bool) -> None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in WRITERS:
            found.append((node, bumped))
        inner = bumped or _is_bump_with(node)
        for child in ast.iter_child_nodes(node):
            visit(child, inner)

    visit(tree, False)
    return found


def _app_files() -> list[Path]:
    root = APP.parent
    return [p for p in APP.rglob("*.py") if not str(p.relative_to(root)).startswith(ADAPTER_DIRS)]


@functools.cache
def _texts() -> dict[str, str]:
    """Every file of the walk, read once: (path relative to backend/python) -> source."""
    return {str(p.relative_to(APP.parent)): p.read_text(encoding="utf-8-sig") for p in _app_files()}


def _parsed_files_naming(*needles: str) -> Iterator[tuple[str, ast.Module]]:
    """The files whose source names one of ``needles`` (a substring check first: parsing every file of ``app/`` is what made the walks slow)."""
    for rel, text in _texts().items():
        if any(n in text for n in needles):
            yield rel, ast.parse(text)


def test_the_walk_sees_the_app_tree() -> None:
    assert (APP / "services" / "vector_db" / "membership.py").is_file() and len(_app_files()) > 500


def test_the_list_of_unbumped_writes_names_writes_that_still_exist() -> None:
    for rel, function, method, payload in NO_BUMP_WRITES:
        tree = ast.parse((APP.parent / rel).read_text(encoding="utf-8"))
        found = [
            (_enclosing_function(tree, call), call.func.attr, ast.unparse(call.args[1]) if len(call.args) > 1 else "")  # type: ignore[attr-defined]
            for call, _ in _writer_calls(tree)
        ]
        assert (function, method, payload) in found, f"{rel}::{function} no longer writes {payload}: drop it from the list"


def test_every_payload_writer_is_bumped_or_listed() -> None:
    unbumped: list[str] = []
    for rel, tree in _parsed_files_naming(*WRITERS):
        if rel in NO_BUMP_NEEDED:
            continue
        for call, bumped in _writer_calls(tree):
            if not bumped and (rel, _enclosing_function(tree, call), call.func.attr, ast.unparse(call.args[1]) if len(call.args) > 1 else "") not in NO_BUMP_WRITES:
                unbumped.append(f"{rel}:{call.lineno} {call.func.attr}")  # type: ignore[attr-defined]
    assert not unbumped, "payload writes outside a bump_before_write block:\n" + "\n".join(unbumped)


def test_the_list_of_unbumped_sites_names_files_that_still_write() -> None:
    for rel in NO_BUMP_NEEDED:
        calls = _writer_calls(ast.parse((APP.parent / rel).read_text(encoding="utf-8")))
        assert calls, f"{rel} no longer writes payloads: drop it from the list"


def _function(path: str, name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse((APP.parent / path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{path}::{name} not found")


@pytest.mark.parametrize("name", ["index_record_summary", "index_class_units"])
def test_binds_outside_apply_sit_inside_a_bump_scope(name: str) -> None:
    fn = _function("app/modules/transformers/vectorstore.py", name)

    def inside(node: ast.AST, bumped: bool) -> list[bool]:
        out: list[bool] = []
        if isinstance(node, ast.Call) and "_bind_membership" in ast.unparse(node.func):
            out.append(bumped)
        for child in ast.iter_child_nodes(node):
            out += inside(child, bumped or (isinstance(node, ast.AsyncWith) and "_bump_unless_fresh" in ast.unparse(node)))
        return out

    assert inside(fn, False) == [True]


def test_every_vector_store_registers_the_refused_mark_writer() -> None:
    graph = MagicMock()
    seq.set_refused_mark_writer(None)
    VectorStore(MagicMock(), MagicMock(), graph, MagicMock(), MagicMock())
    assert seq._wiring.graph is graph


# ---- order -------------------------------------------------------------------------------------------------------------------------
def _store_for_apply(order: list[str]) -> VectorStore:
    vs = object.__new__(VectorStore)
    vs.logger = MagicMock()
    sent = seq.membership_seq()

    class _Lease:
        async def __aenter__(self) -> None:
            order.append("lease")

        async def __aexit__(self, *a: object) -> None:
            return None

    vs._vrid_lease = lambda *a, **k: _Lease()  # type: ignore[method-assign]

    async def apply_locked(ctx: Any) -> bool:
        order.append(f"apply_locked(bumps={len(sent.bumps())})")  # type: ignore[attr-defined]
        return True

    async def refresh(record: Any) -> None:
        order.append(f"refresh(bumps={len(sent.bumps())})")  # type: ignore[attr-defined]

    vs._apply_locked = apply_locked  # type: ignore[method-assign]
    vs._record_pointed_blocks = lambda ctx: None  # type: ignore[method-assign]
    vs._refresh_kept_points = refresh  # type: ignore[method-assign]
    return vs


def _ctx(vrid: str) -> Any:
    return SimpleNamespace(
        record=SimpleNamespace(id="rec", org_id="org-1", virtual_record_id=vrid),
        reconciliation_context=SimpleNamespace(blocks_to_index_ids={"b"}),
        settings={},
    )


@pytest.mark.asyncio
async def test_apply_bumps_a_vrid_it_did_not_mint_right_after_the_lease_and_before_the_rewrites() -> None:
    end_attempt()
    order: list[str] = []
    vs = _store_for_apply(order)
    await vs.apply(_ctx("vr-old"))
    assert order == ["lease", "apply_locked(bumps=1)", "refresh(bumps=1)"]
    assert seq.membership_seq().bumps() == [("vr-old",)]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_apply_sends_no_bump_for_the_vrid_this_run_minted() -> None:
    order: list[str] = []
    vs = _store_for_apply(order)
    mark_fresh_vrid("vr-new", token="b:x", mark="m")
    try:
        await vs.apply(_ctx("vr-new"))
    finally:
        end_attempt()
    assert seq.membership_seq().bumps() == []  # type: ignore[attr-defined]


# ---- the sync's declines, the batch write, the rewrite job ------------------------------------------------------------------------
def _graph(records: list[dict]) -> AsyncMock:
    gp = AsyncMock()
    gp.get_records_by_virtual_record_id = AsyncMock(return_value=[r["_key"] for r in records])
    by_key = {r["_key"]: r for r in records}
    gp.get_document = AsyncMock(side_effect=lambda key, _c, *a, **k: by_key.get(key))
    gp.get_edges_from_node = AsyncMock(return_value=[])
    return gp


class _Locator:
    def __init__(self, collections: list[str]) -> None:
        self._c = collections

    def collections_for_records(self, records: Any) -> list[str]:
        return self._c

    async def all_collections(self, *, fresh: bool = False, strict: bool = False) -> list[str]:
        return ["records"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("bound_org")
@pytest.mark.parametrize("decline", ["incomplete", "no_connector", "no_collections"])
@pytest.mark.parametrize("with_expected", [False, True])
async def test_each_decline_path_bumps_exactly_once_before_its_stale_write(
    monkeypatch: pytest.MonkeyPatch, decline: str, with_expected: bool
) -> None:
    monkeypatch.setattr(membership_mod, "scope_fields_enabled", lambda: True)
    rec = {"_key": "rec-a", "orgId": "org-1", "connectorId": "" if decline == "no_connector" else "c1", "recordGroupId": "rg"}
    gp = _graph([rec])
    if decline == "incomplete":
        gp.get_document = AsyncMock(return_value=None)
    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(return_value={"f": 1})
    order: list[str] = []
    store = seq.membership_seq()
    real_bump = store.bump

    async def bump(vrids: Any) -> None:
        order.append("bump")
        await real_bump(vrids)

    store.bump = bump  # type: ignore[method-assign]
    vdb.set_payload = AsyncMock(side_effect=lambda *a, **k: order.append("write"))
    expected = None
    if with_expected:
        expected = membership_mod.BoundMembership(
            "vr-1", "org-1", ("c1",), ("rg-c1",), (), True, True, None, "b:t", "m"
        )
    await sync_vector_membership(
        vdb, _Locator([] if decline == "no_collections" else ["records"]), gp, "vr-1", MagicMock(), expected=expected, written_collection="records"
    )
    assert order == ["bump", "write"]


@pytest.mark.asyncio
async def test_the_batch_write_bumps_every_record_once_before_its_write() -> None:
    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(return_value={"f": 1})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(membership_mod, "org_for_filter", lambda *a, **k: "org-1")
        await write_membership_batch_locked(vdb, "records", ["b", "a", "b"], ["c"], None, MagicMock())
    assert seq.membership_seq().bumps() == [("a", "b")]  # type: ignore[attr-defined]
    vdb.set_payload.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_rewrite_job_bumps_the_records_of_each_request_batch_before_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.vector_db import scope_rewrite

    monkeypatch.setattr(scope_rewrite, "WRITE_BATCH", 2)
    job = object.__new__(ScopeRewriteJob)
    order: list[str] = []
    job._vdb = MagicMock()
    job._vdb.generation_fence = True
    job._vdb.update_payloads_by_ids = AsyncMock(side_effect=lambda name, batch, **k: order.append(f"write{sorted(batch)}"))
    job._guard = AsyncMock()  # type: ignore[method-assign]
    store = seq.membership_seq()
    real = store.bump

    async def bump(vrids: Any) -> None:
        order.append(f"bump{sorted(vrids)}")
        await real(vrids)

    store.bump = bump  # type: ignore[method-assign]
    updates = {"p1": {"x": 1}, "p2": {"x": 1}, "p3": {"x": 1}}
    await job._put("org-1", "conn", "records", updates, MagicMock(), 5, MagicMock(), vrid_of={"p1": "va", "p2": "vb", "p3": "va"})
    assert order == ["bump['va', 'vb']", "write['p1', 'p2']", "bump['va']", "write['p3']"]


@pytest.mark.asyncio
async def test_no_flag_gates_a_bump(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(seq.ENV_RESYNC_SKIP, raising=False)
    async with seq.bump_before_write(["v"]):
        pass
    assert seq.membership_seq().bumps() == [("v",)]  # type: ignore[attr-defined]
    monkeypatch.setenv(seq.ENV_RESYNC_SKIP, "off")
    async with seq.bump_before_write(["w"]):
        pass
    assert len(seq.membership_seq().bumps()) == 2  # type: ignore[attr-defined]


# ---- every process that can reach a bump point has a config source and a mark writer --------------------------------------------------
def _registered(graph: object, config: object) -> None:
    assert seq._wiring.graph is graph and seq._wiring.config_service is config


def test_a_vector_store_registers_the_graph_and_the_config_source() -> None:
    graph, config = MagicMock(), MagicMock()
    VectorStore(MagicMock(), config, graph, MagicMock(), MagicMock())
    _registered(graph, config)


def test_an_indexing_pipeline_registers_them_whoever_builds_it() -> None:
    """The indexing service's processor and the Kafka handlers' pipeline, the connector purge, the scope jobs and sweeps, and the scripts
    (``scope_projection``, ``record_index_backfill``) all reach their bump points through an ``IndexingPipeline``."""
    from app.modules.indexing.run import IndexingPipeline

    graph, config = MagicMock(), MagicMock()
    IndexingPipeline(logger=MagicMock(), config_service=config, graph_provider=graph, collection_registry=MagicMock(), vector_db_service=MagicMock())
    _registered(graph, config)


@pytest.mark.asyncio
async def test_the_container_factory_of_the_pipeline_registers_them() -> None:
    from app.containers.utils.utils import ContainerUtils

    graph, config = MagicMock(), MagicMock()
    await ContainerUtils().create_indexing_pipeline(MagicMock(), config, graph, MagicMock(), MagicMock())
    _registered(graph, config)


@pytest.mark.parametrize(
    "path",
    ["app/indexing_main.py", "app/scripts/scope_projection.py", "app/scripts/record_index_backfill.py", "app/modules/indexing/scope_sweep_loop.py"],
)
def test_the_entry_points_that_reach_bump_points_get_their_vector_db_from_the_pipeline(path: str) -> None:
    """Each builds its scope jobs and syncs from ``pipeline.vector_db_service`` (an ``IndexingPipeline``, which registers), never from a
    vector store client of its own."""
    text = (APP.parent / path).read_text(encoding="utf-8-sig")
    assert "indexing_pipeline" in text or "pipeline.vector_db_service" in text


def test_nothing_that_can_bump_is_built_without_a_pipeline_or_a_store() -> None:
    """Every constructor of a scope job or sweep outside ``app/services/vector_db`` passes ``pipeline.vector_db_service``."""
    offenders = [
        f"{rel}:{node.lineno}"
        for rel, tree in _parsed_files_naming("ScopeRewriteJob", "ScopeSweep", "ScopeBackfill")
        if not rel.startswith("app/services/vector_db/")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"ScopeRewriteJob", "ScopeSweep", "ScopeBackfill"}
        and "pipeline.vector_db_service" not in ast.unparse(node)
    ]
    assert not offenders, offenders


@pytest.mark.asyncio
async def test_with_no_org_bound_a_scope_write_that_loses_its_bump_leaves_a_mark_in_each_org_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """write_scope_fields finds the orgs from the points; a refused bump must leave the mark in each of them (one per org on PostgreSQL)."""
    from app.core import org_context
    from tests.support.membership_seq import InMemoryMarkGraph

    graph = InMemoryMarkGraph()
    seen: list[str] = []
    real = graph.batch_upsert_nodes

    async def put(nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        seen.append(org_context.current_org_id())
        return await real(nodes, collection, transaction)

    graph.batch_upsert_nodes = put  # type: ignore[method-assign]
    seq.set_refused_mark_writer(graph)  # type: ignore[arg-type]
    seq.membership_seq().fail_bump = True  # type: ignore[attr-defined]

    async def orgs(*a: Any, **k: Any) -> set[str]:
        return {"org-b", "org-a"}

    monkeypatch.setattr(membership_mod, "orgs_holding_points", orgs)
    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(return_value={"f": 1})
    await membership_mod.write_scope_fields(vdb, ["records"], ["v1"], membership_mod.STALE_SCOPE, None)
    assert seen == ["org-a", "org-b"]


@pytest.mark.asyncio
async def test_the_swap_retire_bumps_the_old_copy_before_it_clears_its_membership(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import org_context
    from app.modules.transformers import swap_commit as sc

    order: list[str] = []
    store = seq.membership_seq()
    real_bump = store.bump

    async def bump(vrids: Any) -> None:
        order.append(f"bump{list(vrids)}")
        await real_bump(vrids)

    store.bump = bump  # type: ignore[method-assign]
    db = AsyncMock()
    db.filter_collection = AsyncMock(return_value={"f": 1})
    db.set_payload = AsyncMock(side_effect=lambda *a, **k: order.append("clear"))
    graph = AsyncMock()
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=[])
    vs = SimpleNamespace(vector_db_service=db, collection_locator=_Locator(["records"]))
    committer = sc.SwapCommitter(SimpleNamespace(graph_provider=graph, vector_store=vs))
    committer.logger = MagicMock()
    monkeypatch.setattr(sc, "mark_scope_stale", AsyncMock())
    with org_context.bind(org_context.OrgContext("org-1", None, "job", "job:test", "-")):
        await committer._retire_membership(SimpleNamespace(old_vrid="vr-old", org_id="org-1"))
    assert order[:2] == ["bump['vr-old']", "clear"], order


# ---- every upsert site is reached only through a bump scope ------------------------------------------------------------------------
UPSERT_SITES = {
    ("app/modules/transformers/point_writer.py", "_run_flush"): "the writer's flush: reached through VectorStore._write_and_verify (checked below)",
    ("app/modules/transformers/vectorstore.py", "_refresh_kept_points"): "from apply",
    ("app/modules/transformers/vectorstore.py", "_move_points_to_new_ids"): "from apply",
    ("app/modules/transformers/vectorstore.py", "_store_image_points"): "from apply",
    ("app/modules/transformers/entity_vectorstore.py", "*"): "entity points carry no record virtual record id",
    ("app/modules/memory_index/index.py", "upsert"): "memory points carry no record virtual record id",
}
#: The functions that open a bump scope (``_bump_unless_fresh``) before they write points under a virtual record.
BUMP_SCOPE_ROOTS = {"apply", "index_record_summary", "index_class_units"}


def _enclosing_functions(tree: ast.AST) -> dict[ast.AST, str]:
    out: dict[ast.AST, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                out[node] = fn.name
    return out


def test_every_upsert_site_is_known() -> None:
    found: set[tuple[str, str]] = set()
    for rel, tree in _parsed_files_naming("upsert_points"):
        owner = _enclosing_functions(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "upsert_points":
                found.add((rel, "*" if rel in {r for r, f in UPSERT_SITES if f == "*"} else owner.get(node, "?")))
    unknown = found - set(UPSERT_SITES)
    assert not unknown, f"a new upsert site: route it through a bump scope (apply, index_record_summary, index_class_units) and list it: {sorted(unknown)}"
    gone = set(UPSERT_SITES) - found
    assert not gone, f"listed sites that no longer upsert: {sorted(gone)}"


def _roots_in_module(path: str, start: str) -> set[str]:
    tree = ast.parse((APP.parent / path).read_text(encoding="utf-8-sig"))
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    callers: dict[str, set[str]] = {}
    for name, fn in funcs.items():
        for c in ast.walk(fn):
            if isinstance(c, ast.Call):
                callee = c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", None)
                if callee in funcs:
                    callers.setdefault(callee, set()).add(name)

    def roots(name: str, seen: set[str]) -> set[str]:
        if name in seen:
            return set()
        seen.add(name)
        return {name} if not callers.get(name) else set().union(*(roots(c, seen) for c in callers[name]))

    return roots(start, set())


@pytest.mark.parametrize("site", ["_refresh_kept_points", "_move_points_to_new_ids", "_store_image_points", "_write_and_verify"])
def test_every_record_path_upsert_is_reached_only_from_a_function_that_opens_a_bump_scope(site: str) -> None:
    roots = _roots_in_module("app/modules/transformers/vectorstore.py", site)
    assert roots and roots <= BUMP_SCOPE_ROOTS, (site, roots)


def test_the_functions_named_as_bump_scope_roots_open_one() -> None:
    tree = ast.parse((APP.parent / "app/modules/transformers/vectorstore.py").read_text(encoding="utf-8-sig"))
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name in BUMP_SCOPE_ROOTS:
            assert "_bump_unless_fresh" in ast.unparse(fn), fn.name


@pytest.mark.asyncio
@pytest.mark.parametrize(("holder", "answer"), [("org-1", {"org-1"}), ("org-2", set())])
async def test_a_store_that_refuses_a_read_without_an_org_answers_for_the_bound_org(holder: str, answer: set[str]) -> None:
    from app.core import org_context
    from app.services.vector_db.errors import OrgRequired

    async def count(_collection: str, filt: dict[str, Any]) -> int:
        return int(filt["must"]["orgId"] == holder)

    vdb = AsyncMock()
    vdb.filter_collection = AsyncMock(side_effect=lambda **kw: kw)
    vdb.scroll = AsyncMock(side_effect=OrgRequired("the filter carries no organisation"))
    vdb.count_points = AsyncMock(side_effect=count)
    with org_context.bind(org_context.OrgContext("org-1", None, "job", "job:test", "-")):
        assert await membership_mod.orgs_holding_points(vdb, ["records"], "v1") == answer
    with org_context.system("test"), pytest.raises(OrgRequired):
        await membership_mod.orgs_holding_points(vdb, ["records"], "v1")
