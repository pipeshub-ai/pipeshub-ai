"""The values pass's chunk rules, its call budget, and the serialisation rule for claim maps."""

from __future__ import annotations

import ast
import asyncio
import functools
import json
from pathlib import Path
from typing import Any

import pytest

from app.modules.attributes import values_pass as vp
from app.modules.attributes.claims import (
    ATTR_REV,
    SOURCE_ATTRIBUTES,
    SOURCE_VERSION,
    STRIPPED,
    VALUES_AS_OF,
    strip_claims,
)
from app.services.graph_db.common.utils import (
    INTERNAL_RECORD_FIELDS,
    api_record,
    api_records,
)
from tests.support.app_tree import sources

APP = Path(__file__).resolve().parents[4] / "app"


def _node(attrs: dict[str, Any] | None = None, as_of: dict[str, int] | None = None, version: int | None = None,
          rev: int = 1) -> dict[str, Any]:
    node: dict[str, Any] = {"_key": "r1", ATTR_REV: rev}
    if attrs is not None:
        node[SOURCE_ATTRIBUTES] = json.dumps(attrs)
    if as_of is not None:
        node[VALUES_AS_OF] = json.dumps(as_of)
    if version is not None:
        node[SOURCE_VERSION] = version
    return node


# ---- chunk assignment --------------------------------------------------------------------------------------------


def test_a_field_keeps_its_chunk_when_fields_are_added_before_it() -> None:
    first = vp.assign_chunks([f"k{i:04d}" for i in range(vp.CHUNK_SIZE + 10)], {})
    again = vp.assign_chunks(["a-new-field", *first], first)
    assert {k: again[k] for k in first} == first
    assert again["a-new-field"] == 2


def test_fields_past_the_last_pass_are_not_assigned() -> None:
    keys = [f"k{i:05d}" for i in range(vp.CHUNK_SIZE * vp.MAX_VALUE_PASSES + 7)]
    got = vp.assign_chunks(keys, {})
    assert len(got) == vp.CHUNK_SIZE * vp.MAX_VALUE_PASSES
    assert max(got.values()) == vp.MAX_VALUE_PASSES
    assert all(len(v) == vp.CHUNK_SIZE for v in vp.chunks_of(got).values())


# ---- merge and the stale rule ------------------------------------------------------------------------------------


def test_a_chunk_write_replaces_its_own_keys_and_keeps_the_others() -> None:
    node = _node({"a": 1, "b": 2, "other": "kept"}, {"2": 5})
    out = vp.merge_chunk(node, 1, ["a", "b"], {"a": 10}, read_at=7, read_gen=3)
    assert json.loads(out[SOURCE_ATTRIBUTES]) == {"a": 10, "other": "kept"}
    assert json.loads(out[VALUES_AS_OF]) == {"1": 7, "g1": 3, "2": 5}


def test_an_older_read_never_replaces_a_newer_one() -> None:
    assert vp.merge_chunk(_node({"a": 2}, {"1": 9}), 1, ["a"], {"a": 1}, read_at=8, read_gen=0) is None


def test_a_chunk_read_before_the_source_changed_is_stale() -> None:
    assert vp.chunk_is_current(_node({}, {"1": 9}, version=9), 1)
    assert not vp.chunk_is_current(_node({}, {"1": 8}, version=9), 1)
    assert not vp.chunk_is_current(_node({}, {}, version=9), 2)


def test_a_clear_removes_every_claim_and_stamps_the_chunk_so_its_keys_read_absent() -> None:
    out = vp.clear_claims(_node({"a": 1, "z": 2}, {"1": 9, "2": 4}), 1, read_at=9, read_gen=2)
    assert out[SOURCE_ATTRIBUTES] is None
    assert json.loads(out[VALUES_AS_OF]) == {"1": 9, "g1": 2, "2": 4}


def test_a_clear_writes_nothing_over_a_record_without_claims_or_over_a_newer_read() -> None:
    assert vp.clear_claims(_node(), 1, read_at=9, read_gen=0) is None
    assert vp.clear_claims(_node({}, {"1": 9, "g1": 0}), 1, read_at=9, read_gen=0) is None
    assert vp.clear_claims(_node({"a": 1}, {"1": 10}), 1, read_at=9, read_gen=0) is None
    assert json.loads(vp.clear_claims(_node({}, {"1": 8}), 1, read_at=9, read_gen=0)[VALUES_AS_OF]) == {"1": 9, "g1": 0}


def test_a_clear_read_in_a_chunk_write_is_cleared_beside_the_merged_ones() -> None:
    graph = _Graph({"r1": _node({"a": 1}, {"1": 5}, version=5), "r2": _node({"a": 1}) | {"_key": "r2"}})
    reads = [vp.ChunkRead("r1", {}, read_at=5, read_gen=0, clears=True), vp.ChunkRead("r2", {"a": 2}, read_at=5, read_gen=0)]
    asyncio.run(vp.write_chunk(graph, "records", 1, ["a"], reads, connector_id="c1"))
    assert SOURCE_ATTRIBUTES not in graph.nodes["r1"] and vp.chunk_is_current(graph.nodes["r1"], 1)
    assert json.loads(graph.nodes["r2"][SOURCE_ATTRIBUTES]) == {"a": 2}


# ---- the write and its budget ------------------------------------------------------------------------------------


class _Graph:
    """Nodes in memory, CAS on attrRev as the providers do."""

    def __init__(self, nodes: dict[str, dict[str, Any]]) -> None:
        self.nodes = nodes
        self.reads = 0

    async def get_nodes_to_compare_and_set(self, collection: str, values: list[str]) -> list[dict]:
        self.reads += 1
        return [dict(self.nodes[k]) for k in values if k in self.nodes]

    async def compare_and_set_nodes(self, collection: str, field: str, rows: list[tuple[str, dict, object]]) -> list[str]:
        done = []
        for key, updates, expected in rows:
            node = self.nodes.get(key)
            if node is None or node.get(field) != expected:
                continue
            node.update({k: v for k, v in updates.items() if v is not None})
            for k in [k for k, v in updates.items() if v is None]:
                node.pop(k, None)
            node[ATTR_REV] = node.get(ATTR_REV, 0) + 1
            done.append(key)
        return done


def test_one_chunk_of_many_records_is_one_read_and_one_write_round() -> None:
    graph = _Graph({f"r{i}": _node({"old": i}, rev=1) | {"_key": f"r{i}"} for i in range(100)})
    reads = [vp.ChunkRead(f"r{i}", {"a": i}, read_at=3, read_gen=0) for i in range(100)]
    out = asyncio.run(vp.write_chunk(graph, "records", 1, ["a"], reads, connector_id="c1", api_calls=1))
    assert len(out.written) == 100 and out.cas_retries == 0
    assert graph.reads == 1
    assert json.loads(graph.nodes["r7"][SOURCE_ATTRIBUTES]) == {"a": 7, "old": 7}


def test_the_jira_budget_is_one_call_per_hundred_issues_per_chunk() -> None:
    # Jira returns 100 issues a page, so a pass over 1M issues is 10k calls per chunk, 40k at the bound.
    issues, page = 1_000_000, 100
    calls_per_chunk = -(-issues // page)
    assert calls_per_chunk == 10_000
    assert calls_per_chunk * vp.MAX_VALUE_PASSES == 40_000


# ---- serialisation -----------------------------------------------------------------------------------------------


def test_strip_claims_drops_every_claim_map_and_the_write_machinery() -> None:
    row = {"_key": "r1", "recordName": "x", **dict.fromkeys(STRIPPED, "v")}
    assert strip_claims(row) == {"_key": "r1", "recordName": "x"}


def test_the_record_routes_never_return_a_claim_map() -> None:
    assert set(STRIPPED) <= INTERNAL_RECORD_FIELDS
    doc = {"_key": "r1", "recordName": "x", **{f: json.dumps({"customfield_1": "secret"}) for f in STRIPPED}}
    assert set(api_record(doc)) == {"_key", "recordName"}
    assert all(set(r) == {"_key", "recordName"} for r in api_records([doc]))


# Modules that may name a claim field: the writers, the schema, the stores' raw readers and the planner side.
_CLAIM_READERS = {
    "models/entities.py", "schema/arango/documents.py", "modules/attributes/claims.py",
    "modules/attributes/values_pass.py", "modules/attributes/resolver.py", "modules/record_index/backfill.py",
    "services/graph_db/common/utils.py", "services/graph_db/interface/graph_db_provider.py",
    "services/graph_db/neo4j/neo4j_provider.py", "services/graph_db/arango/arango_http_provider.py",
    "services/graph_db/postgres/records.py", "services/graph_db/postgres/record_query.py",
    # names the claim fields a whole-record replacement keeps and refuses; reads no value
    "services/graph_db/attr_rev.py",
    # empties the map when the text it was read from is replaced; hands no value on
    "modules/indexing/replaced_content.py",
    # compares a record's stored map with the one just read from Salesforce, to skip an unchanged row; returns only a yes or no
    "connectors/sources/salesforce/connector.py",
}
#: The one statement of each of these modules that may name a claim map: it takes the map out of a copy and reads no value.
_TAKES_OUT = {
    "agents/actions/knowledge_graph/listing_citations.py": "listed[record_id].pop('sourceAttributes', None)",
    "utils/pattern_match.py": "graph_rec.pop('sourceAttributes', None)",
}


_CLAIM_MAPS = ("sourceAttributes", "extractedAttributes")


def _claim_maps_named(text: str, takes_out: str | None = None) -> set[str]:
    """The claim maps ``text`` holds as a string anywhere but in the statement ``takes_out``."""
    tree = ast.parse(text)
    allowed = {
        id(inner) for node in ast.walk(tree) if takes_out and isinstance(node, (ast.Expr, ast.Assign))
        and ast.unparse(node) == takes_out for inner in ast.walk(node)
    }
    return {
        n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value in _CLAIM_MAPS and id(n) not in allowed
    }


@functools.cache
def _claim_map_readers() -> dict[str, tuple[str, ...]]:
    """For each claim map, the modules outside ``_CLAIM_READERS`` that hold its name as a string, from one parse of
    ``app/``. A string can be spelled with escapes or split across adjacent pieces, so no file is skipped by its text."""
    found: dict[str, list[str]] = {name: [] for name in _CLAIM_MAPS}
    for path, text in sources():
        rel = path.relative_to(APP).as_posix()
        if rel in _CLAIM_READERS:
            continue
        for name in _claim_maps_named(text, _TAKES_OUT.get(rel)):
            found[name].append(rel)
    return {name: tuple(rels) for name, rels in found.items()}


# parses every module under app/ once, for both maps: over a minute on a loaded runner under coverage
@pytest.mark.timeout(240)
@pytest.mark.parametrize("name", _CLAIM_MAPS)
def test_no_other_module_reads_a_claim_map(name: str) -> None:
    """A route or tool that reads a claim map by name would send it past ``strip_claims``: a new reader is added
    here only with the reason it is safe."""
    assert _claim_map_readers()[name] == ()


@pytest.mark.parametrize(("rel", "takes_out"), _TAKES_OUT.items())
def test_a_module_that_takes_a_claim_map_out_may_not_read_one(rel: str, takes_out: str) -> None:
    text = (APP / rel).read_text(encoding="utf-8")
    assert _claim_maps_named(text) == {"sourceAttributes"}  # the statement is still there
    assert _claim_maps_named(text, takes_out) == set()
    for read in (f"value = {takes_out}", "x = doc['sourceAttributes']", "x = doc.get('extractedAttributes')"):
        assert _claim_maps_named(f"{text}\n{read}\n", takes_out), read


def test_a_pass_pages_through_the_source_one_call_a_page_and_writes_each_page() -> None:
    graph = _Graph({f"r{i}": _node({}, rev=1) | {"_key": f"r{i}"} for i in range(250)})
    pages = {None: ("p2", range(0, 100)), "p2": ("p3", range(100, 200)), "p3": (None, range(200, 250))}

    async def fetch(cursor: str | None) -> tuple[list[vp.ChunkRead], str | None]:
        nxt, ids = pages[cursor]
        return [vp.ChunkRead(f"r{i}", {"b": i}, 3, 0) for i in ids], nxt

    stats = asyncio.run(vp.run_chunk_pass(graph, 2, ["b"], fetch, connector_id="c1"))
    assert (stats.api_calls, stats.records, stats.written, stats.missing) == (3, 250, 250, 0)
    assert json.loads(graph.nodes["r249"][VALUES_AS_OF]) == {"2": 3, "g2": 0}
    with pytest.raises(ValueError):
        asyncio.run(vp.run_chunk_pass(graph, 1, ["b"], fetch, connector_id="c1"))
