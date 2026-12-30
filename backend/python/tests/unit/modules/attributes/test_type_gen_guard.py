"""A key retyped in place: values read under the old type are unknown until read again, on every path.

The catalog raises the scope's ``type_gen`` in the swap that publishes the new type; a writer stamps the number it took
before its source call (``"g<chunk>"`` in ``valuesAsOf``); ``values_pass.connector_stale`` is the one test the record
query and the projector share; the scan prunes nothing for a retyped key; extraction and corrections count only when
made against the current type.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from typing import Any

import pytest

from app.modules.attributes import catalog_store as cs
from app.modules.attributes import values_pass as vp
from app.modules.attributes.catalog_store import GenerationalCatalogStore
from app.modules.attributes.claims import SOURCE_ATTRIBUTES, VALUES_AS_OF, encode_map
from app.modules.attributes.definition import (
    AttributeDefinition,
    AttributeType,
    Cardinality,
    ClaimMethod,
)
from app.modules.attributes.governance import (
    InvalidVerdict,
    Verdict,
    VerdictAction,
    check_verdict,
)
from app.modules.attributes.resolver import (
    ResolvedState,
    parse_extracted_claims,
    resolve,
)
from app.modules.record_index.projection import project_record
from app.modules.retrieval.record_query import attributes as rq
from app.modules.retrieval.record_query.evaluate import evaluate
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_fragments import stamp_needles
from tests.support.in_memory_config import InMemoryConfigService

ORG, CONN = "org-1", "conn-a"
NOW_S = 1_800_000_000


def _def(field_id: str, t: AttributeType = AttributeType.KEYWORD, **kw: Any) -> AttributeDefinition:  # noqa: ANN401
    return AttributeDefinition(key=f"{CONN}/{field_id}", label=field_id, type=t, connector_name="JIRA",
                               connector_id=CONN, values_chunk=1, **kw)


def _store(config: InMemoryConfigService, now_s: int = NOW_S) -> GenerationalCatalogStore:
    return GenerationalCatalogStore(config, clock=lambda: float(now_s))  # type: ignore[arg-type]


async def _save(store: GenerationalCatalogStore, *defs: AttributeDefinition) -> dict[str, AttributeDefinition]:
    await store.save_scope(ORG, CONN, list(defs))
    return {d.key: d for d in await store.load_scope(ORG, CONN)}


async def _retyped_points() -> tuple[int, AttributeDefinition]:
    """``points`` saved as text, then as a number: the read gen before the change, and the definition after it."""
    store = _store(InMemoryConfigService())
    await _save(store, _def("points", AttributeType.TEXT), _def("team"))
    before = await store.type_gen(ORG, CONN)
    after = await _save(store, _def("points", AttributeType.NUMBER), _def("team"))
    return before, after[f"{CONN}/points"]


def _node(values: dict[str, Any] | None, as_of: dict[str, Any] | None, version: int | None = 100) -> dict[str, Any]:
    node: dict[str, Any] = {"_key": "r1", "connectorId": CONN, "recordType": "TICKET"}
    if values is not None:
        node[SOURCE_ATTRIBUTES] = encode_map(values)
    if as_of is not None:
        node[VALUES_AS_OF] = encode_map(as_of)
    if version is not None:
        node["sourceVersion"] = version
    return node


def _graph_state(node: dict[str, Any], d: AttributeDefinition) -> str:
    """The key's state on the record as the record query resolves it."""
    row = rq.resolve_row(dict(node), rq.AttributeBinding({d.key: d}, frozenset({d.key})))
    if d.key in row[rq.UNKNOWN]:
        return "unknown"
    return "value" if d.key in row[rq.VALUES] else "absent"


def _index_unknown(node: dict[str, Any], d: AttributeDefinition) -> bool:
    projected = project_record(node, {"recordType": "TICKET"}, org_id=ORG, connector_id=CONN, proj_epoch=1,
                               definitions={d.key: d})
    part = projected.document.attributes
    in_rv = projected.rv is not None and vp.key_is_unknown(projected.rv.values["rv_unknown"], d)
    in_doc = vp.key_is_unknown(part["attr_unknown"], d, present=part["attr_present"])
    assert in_doc == in_rv, "the index document and the resolved values disagree"
    return in_doc


# ---- the catalog's count -------------------------------------------------------------------------------------------


def test_a_change_of_type_raises_the_scope_count_in_the_same_swap_and_marks_only_the_retyped_key() -> None:
    async def run() -> None:
        config = InMemoryConfigService()
        store = _store(config)
        first = await _save(store, _def("points", AttributeType.TEXT), _def("team"))
        start = await store.type_gen(ORG, CONN)
        assert start == NOW_S, "a first pointer starts the count at the time in seconds"
        assert {d.type_gen for d in first.values()} == {0}
        after = await _save(store, _def("points", AttributeType.NUMBER), _def("team"))
        assert await store.type_gen(ORG, CONN) == start + 1
        assert after[f"{CONN}/points"].type_gen == start + 1 and after[f"{CONN}/team"].type_gen == 0
        pointer = await config.get_config(f"{cs.V2_ROOT}/{ORG}/{CONN}/pointer")
        assert pointer[cs.TYPE_GEN] == start + 1
        page = await config.get_config(f"{cs.V2_ROOT}/{ORG}/{CONN}/g/{pointer['gen']}/00000")
        assert {r["key"]: r.get("_type_gen") for r in page} == {f"{CONN}/points": start + 1, f"{CONN}/team": None}
        # A save that changes no type keeps every number.
        again = await _save(store, replace(_def("points", AttributeType.NUMBER), label="Points"), _def("team"))
        assert await store.type_gen(ORG, CONN) == start + 1 and again[f"{CONN}/points"].type_gen == start + 1

    asyncio.run(run())


def test_a_removed_key_that_returns_under_another_type_takes_a_new_number() -> None:
    """A removed key leaves no row, so the catalog cannot tell its return from a new key. Its records may still hold
    values read under the type it had: kept at 0, those values would read as current under the new one."""
    async def run() -> None:
        store = _store(InMemoryConfigService())
        await _save(store, _def("points", AttributeType.TEXT), _def("team"))
        stamp = await store.type_gen(ORG, CONN)
        await _save(store, _def("team"))
        back = await _save(store, _def("points", AttributeType.NUMBER), _def("team"))
        points = back[f"{CONN}/points"]
        assert points.type_gen > stamp and back[f"{CONN}/team"].type_gen == 0
        node = _node({points.key: "3"}, {"1": 100, vp.gen_entry(1): stamp})
        assert vp.connector_stale(node, points), "a value read before the key left reads as current after it returns"

    asyncio.run(run())


def test_a_change_of_cardinality_is_a_change_of_type() -> None:
    async def run() -> None:
        store = _store(InMemoryConfigService())
        await _save(store, _def("team"))
        after = await _save(store, _def("team", cardinality=Cardinality.MANY))
        assert after[f"{CONN}/team"].type_gen == NOW_S + 1

    asyncio.run(run())


def test_7_a_scope_rebuilt_in_the_same_second_after_a_lost_pointer_reads_every_old_stamp_as_stale() -> None:
    """The same-second rebuild: the later clock is the earlier one, and a record keeps the stamp the lost pointer's count
    gave it. The floor beside the records keeps the rebuilt numbers above it (``test_type_gen_floor.py``)."""
    from tests.unit.modules.attributes.test_type_gen_floor import _Floor

    async def run() -> tuple[int, dict[str, AttributeDefinition]]:
        config, floor = InMemoryConfigService(), _Floor()
        store = _store(config, NOW_S)
        await store.save_scope(ORG, CONN, [_def("points", AttributeType.TEXT)], floor=floor)
        await store.save_scope(ORG, CONN, [_def("points", AttributeType.NUMBER)], floor=floor)
        held = await store.type_gen(ORG, CONN)
        for key in await config.list_keys_in_directory(f"{cs.V2_ROOT}/{ORG}/"):
            await config.delete_config(key)
        later = _store(config, NOW_S)
        await later.save_scope(ORG, CONN, [_def("points", AttributeType.TEXT)], floor=floor)
        await later.save_scope(ORG, CONN, [_def("points", AttributeType.NUMBER)], floor=floor)
        return held, {d.key: d for d in await later.load_scope(ORG, CONN)}

    held, after = asyncio.run(run())
    points = after[f"{CONN}/points"]
    assert points.type_gen > held
    node = _node({points.key: 3}, {"1": 100, "g1": held})
    assert vp.connector_stale(node, points) and _graph_state(node, points) == "unknown"


def test_lost_pages_give_every_key_a_new_number() -> None:
    async def run() -> None:
        config = InMemoryConfigService()
        store = _store(config)
        await _save(store, _def("points"), _def("team"))
        pointer = await config.get_config(f"{cs.V2_ROOT}/{ORG}/{CONN}/pointer")
        await config.delete_config(f"{cs.V2_ROOT}/{ORG}/{CONN}/g/{pointer['gen']}/00000")
        # Another process: no cached copy of the lost generation.
        store = _store(config)
        await store.save_scope(ORG, CONN, [_def("points"), _def("team")], rebuild=True)
        loaded = await store.load_scope(ORG, CONN)
        assert {d.type_gen for d in loaded} == {await store.type_gen(ORG, CONN)} == {NOW_S + 1}

    asyncio.run(run())


def test_a_pointer_with_no_count_reads_zero_and_a_retype_over_it_starts_at_the_time() -> None:
    async def run() -> None:
        config = InMemoryConfigService()
        store = _store(config)
        await _save(store, _def("points", AttributeType.TEXT))
        key = f"{cs.V2_ROOT}/{ORG}/{CONN}/pointer"
        pointer = await config.get_config(key)
        assert await config.compare_and_set_config(key, pointer, {k: v for k, v in pointer.items() if k != cs.TYPE_GEN})
        assert await store.type_gen(ORG, CONN) == 0
        after = await _save(store, _def("points", AttributeType.NUMBER))
        assert after[f"{CONN}/points"].type_gen == NOW_S + 1

    asyncio.run(run())


# ---- the writer's stamp -------------------------------------------------------------------------------------------


def test_a_chunk_write_stamps_the_gen_its_read_took_and_a_lower_gen_never_replaces_a_higher_one_at_one_version() -> None:
    out = vp.merge_chunk(_node({"a": 1}, {"1": 90, "g1": 4}), 1, ["a"], {"a": 2}, read_at=100, read_gen=5)
    assert json.loads(out[VALUES_AS_OF]) == {"1": 100, "g1": 5}
    assert vp.merge_chunk(_node({"a": 2}, {"1": 100, "g1": 6}), 1, ["a"], {"a": 1}, read_at=100, read_gen=5) is None
    assert vp.clear_claims(_node({"a": 2}, {"1": 100, "g1": 6}), 1, read_at=100, read_gen=5) is None
    # A newer version wins whatever gen it was read under: its values are the source's newer ones.
    assert vp.merge_chunk(_node({"a": 2}, {"1": 100, "g1": 6}), 1, ["a"], {"a": 1}, read_at=101, read_gen=5)


def test_the_gen_entry_never_matches_a_stores_stamp_text() -> None:
    text = encode_map({"1": 7, "g1": 100, "g2": 7})
    assert not any(n in encode_map({"g1": 100, "g2": 7}) for n in stamp_needles(1, 7) + stamp_needles(2, 7))
    assert any(n in text for n in stamp_needles(1, 7))


def test_a_chunk_read_is_stamped_with_its_gen_through_write_chunk() -> None:
    class Graph:
        def __init__(self) -> None:
            self.node: dict[str, Any] = {"_key": "r1", "attrRev": 1, "sourceVersion": 100}

        async def get_nodes_to_compare_and_set(self, collection: str, keys: list[str]) -> list[dict[str, Any]]:
            return [dict(self.node)]

        async def compare_and_set_nodes(self, collection: str, field: str, rows: list[Any]) -> list[str]:
            for _, updates, _ in rows:
                self.node.update(updates)
            return [k for k, _, _ in rows]

    graph = Graph()
    asyncio.run(vp.write_chunk(graph, "records", 1, ["a"], [vp.ChunkRead("r1", {"a": 3}, 100, 9)],  # type: ignore[arg-type]
                               connector_id=CONN))
    assert json.loads(graph.node[VALUES_AS_OF]) == {"1": 100, "g1": 9}


# ---- one guard for every reader ------------------------------------------------------------------------------------


def test_1_a_number_written_under_text_reads_unknown_after_the_retype_on_both_paths() -> None:
    read_gen, points = asyncio.run(_retyped_points())
    node = _node({points.key: "3"}, {"1": 100, "g1": read_gen})
    assert _graph_state(node, points) == "unknown"
    assert _index_unknown(node, points)
    resolved = rq.resolve_row(dict(node), rq.AttributeBinding({points.key: points}, frozenset({points.key})))
    for cond in ({"field": points.key, "missing": True}, {"field": points.key, "from": 1}):
        verdict = evaluate(FieldCondition.model_validate(cond), resolved)
        assert verdict.value is None and points.key in verdict.unknown_fields, cond
    # The control: the same row under a key that was never retyped holds the number.
    assert _graph_state(node, replace(points, type_gen=0)) == "value"


def test_3_a_record_with_no_claim_and_an_old_stamp_is_unknown_not_absent() -> None:
    read_gen, points = asyncio.run(_retyped_points())
    node = _node({}, {"1": 100, "g1": read_gen})
    assert _graph_state(node, points) == "unknown"
    assert _index_unknown(node, points)
    assert _graph_state(node, replace(points, type_gen=0)) == "absent"
    assert not _index_unknown(node, replace(points, type_gen=0))


def test_4_a_read_that_took_its_gen_before_the_save_and_wrote_after_reads_unknown() -> None:
    read_gen, points = asyncio.run(_retyped_points())
    written = vp.merge_chunk(_node(None, None), 1, [points.key], {points.key: 3}, read_at=100, read_gen=read_gen)
    node = {**_node(None, None), **written}
    assert _graph_state(node, points) == "unknown" and _index_unknown(node, points)


def test_5_a_record_read_again_under_the_new_gen_holds_its_value() -> None:
    read_gen, points = asyncio.run(_retyped_points())
    stale = _node({points.key: "3"}, {"1": 100, "g1": read_gen})
    written = vp.merge_chunk(stale, 1, [points.key], {points.key: 3}, read_at=100, read_gen=points.type_gen)
    node = {**stale, **written}
    assert _graph_state(node, points) == "value" and not _index_unknown(node, points)


def test_6_a_writer_that_keeps_the_gen_entry_unraised_writes_values_that_read_unknown() -> None:
    read_gen, points = asyncio.run(_retyped_points())
    # A build without the guard merges the chunk's version only and keeps every other entry as it read it.
    node = _node({points.key: 3}, {"1": 200, "g1": read_gen}, version=200)
    assert _graph_state(node, points) == "unknown" and _index_unknown(node, points)
    no_entry = _node({points.key: 3}, {"1": 200}, version=200)
    assert _graph_state(no_entry, points) == "unknown" and _index_unknown(no_entry, points)


def test_a_map_written_with_the_record_gets_no_exemption_after_a_retype() -> None:
    _, points = asyncio.run(_retyped_points())
    node = _node({points.key: 3}, None, version=None)
    assert _graph_state(node, replace(points, type_gen=0)) == "value"
    assert _graph_state(node, points) == "unknown" and _index_unknown(node, points)


def test_an_unreadable_stamp_map_is_stale() -> None:
    node = {**_node({"conn-a/points": 3}, None), VALUES_AS_OF: "not json"}
    assert vp.connector_stale(node, _def("points", AttributeType.NUMBER))


def test_a_key_with_no_stored_chunk_is_judged_by_chunk_one_on_both_paths() -> None:
    d = replace(_def("points", AttributeType.NUMBER), values_chunk=0)
    node = _node({d.key: 3}, {"1": 50}, version=100)
    assert _graph_state(node, d) == "unknown" and _index_unknown(node, d)


# ---- the scan --------------------------------------------------------------------------------------------------------


def test_2_a_retyped_key_prunes_nothing_in_the_scan_and_a_holder_check_keeps_its_needle() -> None:
    team = _def("team")
    retyped = replace(team, cardinality=Cardinality.MANY, type_gen=NOW_S + 1)
    query = RecordQuery.model_validate({"where": [{"field": team.key, "in": ["High"]}]})
    assert pushdown(query, rq.AttributeBinding({team.key: team}, frozenset({team.key}))).get("attributes")
    assert not pushdown(query, rq.AttributeBinding({team.key: retyped}, frozenset({team.key}))).get("attributes")
    either = RecordQuery.model_validate({"where": [{"any_of": [{"field": team.key, "missing": False},
                                                               {"field": "conn-a/other", "missing": False}]}]})
    other = _def("other")
    assert not pushdown(either, rq.AttributeBinding({team.key: retyped, other.key: other},
                                                     frozenset({team.key, other.key}))).get("any_attributes")
    held = pushdown(query, rq.AttributeBinding({team.key: retyped}, frozenset({team.key})), holders_only=True)
    assert held["attributes"] == [{"needle": f'"{team.key}":', "values": [], "chunk": None}]
    # The row the store would have dropped (current stamp, another value) is unknown for the evaluator.
    node = _node({team.key: "Low"}, {"1": 100, "g1": NOW_S})
    assert _graph_state(node, retyped) == "unknown"


# ---- extraction and corrections -----------------------------------------------------------------------------------


EXTRACTED = (ClaimMethod.EXTRACTED, ClaimMethod.CORRECTION)


def test_an_extracted_claim_made_against_an_older_type_is_a_draft() -> None:
    d = replace(_def("risk", AttributeType.NUMBER, claim_methods=EXTRACTED), type_gen=8)
    claims = {"x@1": {d.key: [{"v": 3, "c": 0.9, "x": "x@1", "r": "auto", "cr": "c1", "tg": 7}]}}
    old = resolve(d, extracted=parse_extracted_claims(claims, d.key), content_rev="c1")
    assert (old.state, old.draft) == (ResolvedState.UNKNOWN, True)
    claims["x@1"][d.key][0]["tg"] = 8
    assert resolve(d, extracted=parse_extracted_claims(claims, d.key), content_rev="c1").state is ResolvedState.VALUE
    untagged = {"x@1": {d.key: [{"v": 3, "c": 0.9, "x": "x@1", "r": "auto", "cr": "c1"}]}}
    assert resolve(d, extracted=parse_extracted_claims(untagged, d.key), content_rev="c1").draft
    assert resolve(replace(d, type_gen=0), extracted=parse_extracted_claims(untagged, d.key),
                   content_rev="c1").state is ResolvedState.VALUE


def _verdict(d: AttributeDefinition, action: VerdictAction, value: object, type_gen: int) -> Verdict:
    return Verdict(ORG, "r1", d.key, action, value, "u1", 1, type_gen=type_gen)


def test_a_correction_made_against_an_older_type_is_skipped_and_a_rejection_still_holds() -> None:
    d = replace(_def("risk", AttributeType.NUMBER, claim_methods=EXTRACTED), type_gen=8)
    assert resolve(d, verdicts=[_verdict(d, VerdictAction.CORRECT, 5, 7)]).state is ResolvedState.ABSENT
    assert resolve(d, verdicts=[_verdict(d, VerdictAction.CORRECT, 5, 8)]).value == 5
    claims = {"x@1": {d.key: [{"v": 3, "c": 0.9, "x": "x@1", "r": "auto", "cr": "c1", "tg": 8}]}}
    rejected = resolve(d, extracted=parse_extracted_claims(claims, d.key), content_rev="c1",
                       verdicts=[_verdict(d, VerdictAction.REJECT, 3, 7)])
    assert rejected.state is ResolvedState.ABSENT


def test_a_verdict_is_written_against_the_keys_current_type() -> None:
    d = replace(_def("risk", AttributeType.NUMBER, claim_methods=EXTRACTED), type_gen=8)
    check_verdict(_verdict(d, VerdictAction.CORRECT, 5, 8), d)
    with pytest.raises(InvalidVerdict):
        check_verdict(_verdict(d, VerdictAction.CORRECT, 5, 7), d)
