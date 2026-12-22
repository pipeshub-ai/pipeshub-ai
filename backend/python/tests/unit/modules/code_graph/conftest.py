"""An in-memory stand-in for the graph provider.

Implements only what block projection and edge resolution actually call, so the
resolution ladder can be exercised without a database.
"""
import logging
from collections.abc import Awaitable, Callable, Iterator

import pytest

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph.block_projection import (
    BlockProjectionContext,
    write_code_file_blocks_to_graph,
)
from app.modules.code_graph.facts_source import RecordFacts, facts_from_blob_record
from app.modules.parsers.code_parser import CodeFileParser
from app.services.graph_db.interface.graph_db_provider import CodeFileInfo

ORG_ID = "org1"
GROUP_ID = "repo1"


class _Blocks(dict):
    """The blocks, with the keys of each record kept beside them as they are set and removed, so a lookup by record is not a scan
    of every block (a repo's whole projection asked for every record in turn: quadratic). Kept as it goes, not built on first use,
    so a test that measures memory around a build does not see an index appear in it."""

    def __init__(self) -> None:
        super().__init__()
        self.by_record: dict = {}

    def __setitem__(self, key, value) -> None:
        old = dict.get(self, key)
        if old is not None and old.get("recordId") != value.get("recordId"):
            self.by_record.get(old.get("recordId"), {}).pop(key, None)
        self.by_record.setdefault(value.get("recordId"), {})[key] = None
        super().__setitem__(key, value)

    def __delitem__(self, key) -> None:
        self.by_record.get(self[key].get("recordId"), {}).pop(key, None)
        super().__delitem__(key)

    def pop(self, key, *default) -> object:
        if key in self:
            self.by_record.get(self[key].get("recordId"), {}).pop(key, None)
        return super().pop(key, *default)


class FakeGraphProvider:
    def is_write_conflict(self, error: BaseException) -> bool:
        return False        # as the interface's default: the in-memory graph has no concurrent writer to collide with

    def __init__(self) -> None:
        self.blocks: dict[str, dict] = _Blocks()
        self.edges: list[dict] = []
        # recordId -> file path. The real graph keeps this on `codeFiles`, one
        # row per file, rather than on every block.
        self.code_files: dict[str, str] = {}
        # recordId -> referenced names. Also on codeFiles in production.
        self.referenced_names: dict[str, tuple[str, ...]] = {}
        # recordId -> {"changedNames", "changedNamesAt"}, also on codeFiles.
        self.changed_names: dict[str, dict] = {}
        # recordId -> the parsed record as the indexing pipeline uploads it.
        # Doubles as the `CodeFactsSource` (see `load`), so a test's blob is
        # the same parse that projected the blocks, as in production.
        self.blobs: dict[str, dict] = {}

    async def load(self, org_id, record_ids) -> dict[str, RecordFacts]:
        return {
            record_id: facts_from_blob_record(record_id, self.blobs[record_id])
            for record_id in record_ids
            if record_id in self.blobs
        }

    async def get_file_paths_for_records(self, org_id, record_ids, transaction=None,
                                         raise_on_error=False) -> dict:
        wanted = set(record_ids)
        return {
            record_id: CodeFileInfo(
                file_path=path,
                referenced_names=self.referenced_names.get(record_id, ()),
                changed_names=tuple(self.changed_names.get(record_id, {}).get("changedNames", ())),
            )
            for record_id, path in self.code_files.items()
            if record_id in wanted
        }

    async def get_document(self, key, collection, transaction=None, *, raise_on_error=False) -> dict | None:
        if collection == CollectionNames.CODE_FILES.value and key in self.code_files:
            return {"_key": key, "filePath": self.code_files[key], **self.changed_names.get(key, {})}
        return None

    async def update_node(self, key, collection, updates, transaction=None) -> bool:
        if collection == CollectionNames.CODE_FILES.value:
            if "referencedNames" in updates:
                self.referenced_names[key] = tuple(updates["referencedNames"] or ())
            if "changedNames" in updates:
                self.changed_names[key] = {
                    "changedNames": list(updates["changedNames"]),
                    "changedNamesAt": updates.get("changedNamesAt"),
                }
        return True

    async def get_documents_paginated(self, collection, skip=0, limit=50, filters=None,
                                      sort_field=None, transaction=None, raise_on_error=False,
                                      after_key=None, return_fields=None) -> list[dict]:
        if collection != CollectionNames.BLOCKS.value:
            return []
        rows = [
            doc for doc in self.blocks.values()
            if all(doc.get(field) == value for field, value in (filters or {}).items())
            and (after_key is None or (doc.get("_key") or "") > after_key)
        ]
        rows.sort(key=lambda d: d.get("_key") or "")
        page = rows[skip: skip + limit]
        if return_fields:
            return [{field: doc.get(field) for field in return_fields} for doc in page]
        return page

    async def get_edges_from_node(self, node_id, edge_collection, transaction=None, *,
                                  raise_on_error=False) -> list[dict]:
        return [dict(edge) for edge in self.edges if edge.get("_from") == node_id]

    async def get_edges_by_target_keys(
        self, target_keys, edge_collection, filters=None, return_field="_from",
        transaction=None, raise_on_error=False,
    ) -> list:
        targets = set(target_keys)
        return sorted({
            edge[return_field]
            for edge in self.edges
            if edge.get("_to") in targets
            and all(
                edge.get(field) == value
                for field, value in (filters or {}).items()
            )
        })

    async def delete_edges_by_source_keys(
        self, source_keys, edge_collection, filters=None, transaction=None, exclude=None, older_than=None,
    ) -> int:
        sources = set(source_keys)
        keep, removed = [], 0
        for edge in self.edges:
            matches = (
                edge.get("_from") in sources
                and all(
                    edge.get(field) == value
                    for field, value in (filters or {}).items()
                )
                and not any(edge.get(field) == value for field, value in (exclude or {}).items())
                and all(edge.get(field) is None or edge[field] < value for field, value in (older_than or {}).items())
            )
            if matches:
                removed += 1
            else:
                keep.append(edge)
        self.edges = keep
        return removed

    async def delete_edges_touching_nodes(
        self, node_keys, node_collection, edge_collection, transaction=None,
    ) -> int:
        node_ids = {f"{node_collection}/{key}" for key in node_keys}
        original_count = len(self.edges)
        self.edges = [
            edge for edge in self.edges
            if edge.get("_from") not in node_ids
            and edge.get("_to") not in node_ids
        ]
        return original_count - len(self.edges)

    async def get_nodes_by_filters(self, collection, filters, return_fields=None, transaction=None,
                                   *, raise_on_error=False) -> list[dict]:
        if collection == CollectionNames.RECORDS.value:
            # The repo's code files, empty ones included, as the builder lists them.
            return [{"_key": record_id} for record_id in self.code_files]
        fields = [f for f in return_fields or ("name", "kind") if f != "_key"]
        candidates = self.blocks.items()
        if "recordId" in filters and isinstance(self.blocks, _Blocks):
            candidates = [(key, self.blocks[key]) for key in self.blocks.by_record.get(filters["recordId"], ())]
        return [
            {"_key": key, **{f: doc.get(f) for f in fields}}
            for key, doc in candidates
            if all(doc.get(field) == value for field, value in filters.items())
        ]

    async def count_nodes_by_filters(self, collection, filters=None, in_filters=None,
                                     transaction=None) -> int:
        return sum(
            1 for doc in self.blocks.values()
            if all(doc.get(field) == value for field, value in (filters or {}).items())
        )

    async def delete_blocks_for_records(self, record_ids, transaction=None) -> None:
        doomed = [k for k, b in self.blocks.items() if b.get("recordId") in set(record_ids)]
        await self.delete_edges_touching_nodes(doomed, CollectionNames.BLOCKS.value,
                                               CollectionNames.RECORD_LINKS.value)
        records = {f"{CollectionNames.RECORDS.value}/{r}" for r in record_ids}
        self.edges = [e for e in self.edges if e["_from"] not in records and e["_to"] not in records]
        for key in doomed:
            self.blocks.pop(key)

    async def batch_upsert_nodes(self, nodes, collection, transaction=None) -> bool:
        for node in nodes:
            doc = dict(node)
            doc["_key"] = doc.pop("id")
            self.blocks[doc["_key"]] = doc
        return True

    async def batch_update_nodes(self, nodes, collection, transaction=None) -> bool:
        """A partial merge into blocks that exist, as both providers do; a missing one is skipped."""
        found = True
        for node in nodes:
            key = node.get("id") or node.get("_key")
            if "externalRefs" in node:
                self.ref_updates = [*getattr(self, "ref_updates", []), (key, node["externalRefs"])]
            if collection != CollectionNames.BLOCKS.value or key not in self.blocks:
                found = False
                continue
            self.blocks[key].update({k: v for k, v in node.items() if k not in ("id", "_key")})
        return found

    async def update_nodes_if(self, collection, updates_by_key, conditions) -> list[str]:
        """Each block's own updates, merged while every condition holds on that block (the reference ``holds``)."""
        from app.services.graph_db.conditions import holds
        done = []
        for key, fields in updates_by_key.items():
            block = self.blocks.get(key) if collection == CollectionNames.BLOCKS.value else None
            if block is None or not all(holds(c, block) for c in conditions):
                continue
            if "externalRefs" in fields:
                self.ref_updates = [*getattr(self, "ref_updates", []), (key, fields["externalRefs"])]
            block.update(fields)
            done.append(key)
        return done

    async def delete_nodes(self, keys, collection, transaction=None) -> bool:
        for key in keys:
            self.blocks.pop(key, None)
        return True

    async def batch_upsert_node_relations(self, edges, transaction=None, *, keep_newer=False) -> bool:
        # Both providers update a matching edge in place; ``keep_newer`` leaves a newer one as it is.
        # The index outlives the call (rebuilding it per batch made a whole-repo projection quadratic): it is the one built for this
        # list, and the list only grows here; every deletion assigns a new list.
        cached = getattr(self, "_edge_index", None)
        if cached is None or cached[0] is not self.edges or cached[1] != len(self.edges):
            cached = (self.edges, len(self.edges), {(e["_from"], e["_to"], e["relationshipType"]): e for e in self.edges})
        index = cached[2]
        for edge in edges:
            key = (edge["_from"], edge["_to"], edge["relationshipType"])
            if key in index:
                if keep_newer and (index[key].get("buildGeneration") or 0) > (edge.get("buildGeneration") or 0):
                    continue
                index[key].update(edge)
            else:
                self.edges.append(edge)
                index[key] = edge
        self._edge_index = (self.edges, len(self.edges), index)
        return True

    # -- assertions helpers ---------------------------------------------

    def code_edges(self, relation=None) -> list[dict]:
        return [
            e for e in self.edges
            if e.get("source") == "code_graph"
            and (relation is None or e["relationshipType"] == relation)
        ]

    def edge_targets(self, relation) -> list:
        out = []
        for edge in self.code_edges(relation):
            _, _, ident = edge["_to"].partition("/")
            doc = self.blocks.get(ident)
            out.append(doc.get("qualifiedName") if doc else edge["_to"])
        return sorted(filter(None, out))


@pytest.fixture
def graph() -> FakeGraphProvider:
    return FakeGraphProvider()


@pytest.fixture
def index_file(graph) -> Callable[..., Awaitable[dict[str, int]]]:
    parser = CodeFileParser()

    async def _index(record_id, file_path, source, language, name=None) -> dict[str, int]:
        container = parser.parse_to_blocks(
            source, name or file_path.rsplit("/", 1)[-1], file_path, language
        )
        graph.code_files[record_id] = file_path
        graph.blobs[record_id] = {
            "block_containers": container.model_dump(mode="json", exclude_none=True)
        }
        ctx = BlockProjectionContext(
            org_id=ORG_ID,
            record_id=record_id,
            record_group_id=GROUP_ID,
            connector_id="conn1",
            language=language,
            file_path=file_path,
        )
        return await write_code_file_blocks_to_graph(
            graph_provider=graph, context=ctx, block_containers=container
        )

    return _index


@pytest.fixture
def c_repo(index_file) -> Callable[[dict[str, bytes]], Awaitable[None]]:
    """Index C/C++ files by path: `.cpp`/`.hpp` as C++, the rest as C."""
    async def _repo(files: dict[str, bytes]) -> None:
        for i, (path, source) in enumerate(files.items()):
            await index_file(f"r{i}", path, source, "cpp" if path.endswith((".cpp", ".hpp")) else "c")
    return _repo


@pytest.fixture(autouse=True)
def _quiet_builder_warnings() -> Iterator[None]:
    """The builder's per-file warnings are noise in these tests; they are muted for each test and put back after it."""
    before = logging.root.manager.disable
    logging.disable(logging.WARNING)
    try:
        yield
    finally:
        logging.disable(before)


def ledger_owners() -> set[int]:
    """The budgets that hold a reservation now (the process-wide ledger's keys)."""
    from app.modules.code_graph import build_budget
    with build_budget._LEDGER_LOCK:
        return set(build_budget._LEDGER)


def drop_reservations_added_since(before: set[int]) -> None:
    """Remove the reservations that were not there at ``before``: while a test runs, every reservation made is the test's. Only those: one
    that was there and has been released since (a budget's finalizer, or the test itself) stays released, and one that was there and is
    still held is left alone."""
    from app.modules.code_graph import build_budget
    with build_budget._LEDGER_LOCK:
        for owner in set(build_budget._LEDGER) - before:
            build_budget._LEDGER.pop(owner, None)


@pytest.fixture(autouse=True)
def _budget_ledger_is_restored() -> Iterator[None]:
    """A build budget's reservation lives in a process-wide ledger; a test that admits one and does not release it must not leave it for the
    next test (a budget caught in a reference cycle is released only when the collector runs)."""
    before = ledger_owners()
    yield
    drop_reservations_added_since(before)
