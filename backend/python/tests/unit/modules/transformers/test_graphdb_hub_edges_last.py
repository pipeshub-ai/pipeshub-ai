"""The edges from a record to the shared taxonomy nodes are the last writes of its classification transaction.

Creating an edge locks its target until the commit. Every record links to the same few departments, categories, languages and
topics, so a hub edge written early made every concurrent classification queue on the hub for the rest of its transaction (1.6 s waits
on a live stack, holding the record's own lock, which blocked the record's status writes). The gate is the order of the calls in the
transaction, not time: after the first hub edge, only hub edges are written, in one fixed order, and then the status.
"""

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.modules.entity_resolution.models import (
    CATEGORY,
    LANGUAGE,
    EntityResolution,
    ResolutionMode,
    ResolvedEntity,
)

from .test_graphdb_entity_resolution import _metadata, _transformer, _tx_store

# the order they are written in: the node most records share (a language) last
HUBS = [C.BELONGS_TO_TOPIC.value, C.BELONGS_TO_CATEGORY.value, C.BELONGS_TO_DEPARTMENT.value, C.BELONGS_TO_LANGUAGE.value]


async def _run(write_status: bool, *, explicit: bool = True) -> list:
    store = _tx_store()
    store.explicit = explicit
    order: list[tuple[str, str]] = []

    def trace(name, arg_index=1) -> None:
        original = getattr(store, name)

        async def traced(*args, **kwargs) -> object:
            order.append((name, args[arg_index] if len(args) > arg_index else ""))
            return await original(*args, **kwargs)
        setattr(store, name, traced)
    trace("batch_create_edges")
    trace("batch_update_nodes")
    trace("batch_delete_edges")
    store.get_nodes_by_filters.return_value = [{"_key": "d1", "departmentName": "Engineering", "orgId": "org-1"}]
    resolution = EntityResolution(org_id="org-1", mode=ResolutionMode.APPLY)
    for kind, key in ((CATEGORY, "c1"), (LANGUAGE, "l1")):
        resolution.add(ResolvedEntity(kind=kind, key=key, name=key, normalized=key, is_new=False, decision="matched", extracted_names=[key]))
    metadata = _metadata(departments=["Engineering"], categories=["c1"], languages=["l1"])
    await _transformer(store).save_metadata_to_db("rec-1", metadata, "vr-1" if write_status else None, resolution=resolution,
                                                   write_status=write_status)
    return order


@pytest.mark.parametrize("write_status", [True, False])
async def test_after_the_first_hub_edge_only_hub_edges_are_written_in_one_fixed_order(write_status: bool) -> None:
    order = await _run(write_status)
    hub_positions = [i for i, (name, coll) in enumerate(order) if name == "batch_create_edges" and coll in HUBS]
    assert hub_positions, order
    tail = order[hub_positions[0]:]
    if write_status:
        assert tail.pop()[0] == "batch_update_nodes", order      # the status write, after the edges it describes
    assert all(name in ("batch_create_edges", "batch_delete_edges") and (coll in HUBS) for name, coll in tail if name != "batch_delete_edges"), order
    assert [coll for name, coll in tail if name == "batch_create_edges"] == sorted(
        {coll for name, coll in tail if name == "batch_create_edges"}, key=HUBS.index), order


@pytest.mark.parametrize("explicit", [True, False])
async def test_the_status_is_written_after_the_edges_it_describes(explicit: bool) -> None:
    """Where each statement commits alone (NEO4J_EXPLICIT_TRANSACTIONS false) a failed hub edge after the status write would leave the
    record COMPLETED with partial edges; in a real transaction the order is the same, so there is one order to reason about."""
    order = await _run(True, explicit=explicit)
    status = next(i for i, (name, _) in enumerate(order) if name == "batch_update_nodes")
    last_hub = max(i for i, (name, coll) in enumerate(order) if name == "batch_create_edges" and coll in HUBS)
    assert last_hub < status, order
