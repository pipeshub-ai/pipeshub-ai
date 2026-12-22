"""T-13d: no memory index call exists without the partition key.

Static: only ``MemoryIndex`` talks to the vector store in the memory module, and in it every filter is built by ``_pin``
(org + partition + owner), with one named exception (the owner sweep's listing). Runtime: every filter the index hands the
store, for every public method, pins the org and the partition key.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

from app.core.org_context import for_org
from app.modules.memory_index import index as index_module
from app.modules.memory_index.index import MemoryIndex
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import PERSON, World

MODULE = Path(index_module.__file__).parent
# The one call without a partition: the sweep lists the partitions nobody names any more.
WITHOUT_PARTITION = {"partitions_held"}
STORE_CALLS = {"filter_collection", "delete_points", "set_payload", "overwrite_payload", "update_payload_by_ids", "update_payloads_by_ids",
               "scroll", "query_nearest_points", "upsert_points", "existing_point_ids", "retrieve_points", "count_points"}


def _functions(tree: ast.AST) -> list[ast.AsyncFunctionDef | ast.FunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def test_only_the_index_reaches_the_vector_store_in_the_memory_module() -> None:
    for path in MODULE.glob("*.py"):
        if path.name == "index.py":
            continue
        text = path.read_text(encoding="utf-8")
        calls = {n.func.attr for n in ast.walk(ast.parse(text)) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert not calls & STORE_CALLS, f"{path.name} calls the vector store itself: {sorted(calls & STORE_CALLS)}"


def test_every_filter_the_index_builds_is_pinned_to_a_partition() -> None:
    tree = ast.parse(Path(index_module.__file__).read_text(encoding="utf-8"))
    for fn in _functions(tree):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "filter_collection":
                must = next((k.value for k in node.keywords if k.arg == "must"), None)
                pinned = isinstance(must, ast.Call) and isinstance(must.func, ast.Name) and must.func.id == "_pin"
                # _delete forwards the filter its callers built with _pin (checked below)
                forwarded = fn.name == "_delete" and isinstance(must, ast.Name) and must.id == "must"
                assert pinned or forwarded or fn.name in WITHOUT_PARTITION, f"MemoryIndex.{fn.name} builds a filter without _pin"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_delete":
                arg = node.args[0] if node.args else None
                assert isinstance(arg, ast.Call) and getattr(arg.func, "id", None) == "_pin", f"MemoryIndex.{fn.name} deletes without _pin"


def test_every_public_method_that_reaches_the_store_takes_a_partition() -> None:
    plumbing = {"ensure", "fence", "moved", "generation", "begin_reset", "finish_reset", "known_epochs"}  # epochs and generations: no point is read or written
    for name, method in inspect.getmembers(MemoryIndex, inspect.iscoroutinefunction):
        if name.startswith("_") or name in plumbing | WITHOUT_PARTITION:
            continue
        params = inspect.signature(method).parameters
        takes = "partition" in params or name == "upsert"  # upsert: each item carries its partition
        assert takes, f"MemoryIndex.{name} takes no partition"


class _Spy(InMemoryVectorDBService):
    def __init__(self) -> None:
        super().__init__()
        self.filters: list[tuple[str, dict]] = []

    async def filter_collection(self, *args, must=None, **kw):  # noqa: ANN202
        self.filters.append((inspect.stack()[1].function, dict(must or {})))
        return await super().filter_collection(*args, must=must, **kw)


async def test_at_run_time_every_filter_pins_the_org_and_the_partition_key() -> None:
    spy = _Spy()
    w = World(spy, "in-memory")
    for n in (1, 2):
        w.authority.put(w.org, w.item(PERSON, n))
    await w.run(w.projector().catch_up(w.org, PERSON))
    fence = await w.index.fence()
    with for_org(w.org, job="t"):
        await w.index.set_scope(w.org, PERSON, "chat-1", "project:p")
        await w.index.delete_version(w.org, PERSON, "item-1", "v0")
        await w.index.delete_epochs(w.org, PERSON, [fence.token])
        await w.index.indexed(w.org, PERSON)
        await w.index.present(w.org, PERSON, [w.item(PERSON, 1)], fence)
        await w.index.delete_items(w.org, PERSON, ["item-2"])
        await w.index.partitions_held(w.org)
        await w.index.delete_partition(w.org, PERSON)
    assert spy.filters
    for caller, must in spy.filters:
        assert must.get("metadata.orgId") == w.org, caller
        if caller not in WITHOUT_PARTITION:
            assert must.get("metadata.partitionKey") == str(PERSON), f"{caller} filtered without the partition key"


# Outside the memory module, only collection-level code may name the memory collection, each for a stated reason; none of it
# reads or writes a memory point by item (QA-V13-7 residual).
APP = Path(index_module.__file__).parents[2]
COLLECTION_LEVEL = {
    "services/vector_db/collections.py": "defines the type",
    "services/vector_db/strategy.py": "names its one collection",
    "services/vector_db/collection_registry.py": "creates, indexes and drops it (manifest, epochs)",
    "services/vector_db/memory_fields.py": "the payload index names",
    "services/vector_db/org_delete.py": "an erased org's points by org filter",
    "api/routes/health.py": "the model-change guard skips its points; the route asks the memory module to reset it",
}
MARKERS = ("CollectionType.MEMORY", "memory_collection_name", "memory_fields", "drop_memory_collections", "FIXED_NAME_TYPES")


def test_only_the_memory_module_and_collection_level_code_name_the_memory_collection() -> None:
    found = set()
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel.startswith("modules/memory_index/"):
            continue
        if any(m in path.read_text(encoding="utf-8") for m in MARKERS):
            found.add(rel)
    assert found == set(COLLECTION_LEVEL), f"memory collection named outside the memory module: {sorted(found ^ set(COLLECTION_LEVEL))}"
