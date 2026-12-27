"""Every BuildOutcome the bounded build writes can be read by every status consumer.

The bounded build adds outcomes partial / waiting_on_memory / deferred_disk. The agent toolset's graph note, the graph-view status and
the local-repo route must accept them.
"""
from __future__ import annotations

import pytest

from app.agents.actions.code_graph import results
from app.modules.code_graph.build_state import (
    BuildOutcome,
    BuildState,
    GraphStatus,
    graph_status,
)
from app.modules.graph_view.sources import code as graph_view_code

NEW = ("partial", "waiting_on_memory", "deferred_disk")


def _state(outcome: str) -> BuildState:
    fields = dict.fromkeys(BuildState._fields)
    fields.update(outcome=outcome, last_build=1, pending=False, attempts=0, skipped=(), selection=None)
    return BuildState(**{k: fields[k] for k in BuildState._fields})


@pytest.mark.parametrize("outcome", NEW)
def test_graph_status_maps_new_outcome(outcome):  # noqa: ANN201
    assert graph_status(_state(outcome)).value == outcome


@pytest.mark.parametrize("status", list(GraphStatus))
def test_agent_note_explains_every_status(status):  # noqa: ANN201
    assert status is GraphStatus.READY or status in results._EXPLAIN, f"_EXPLAIN has no entry for {status}"


@pytest.mark.parametrize("status", list(GraphStatus))
def test_graph_view_orders_every_status(status):  # noqa: ANN201
    assert status.value in graph_view_code._STATUS_ORDER, f"_STATUS_ORDER has no {status.value}"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", NEW)
async def test_attach_graph_status_does_not_raise(outcome, monkeypatch):  # noqa: ANN201
    class Store:
        def __init__(self, *_):  # noqa: ANN204
            pass

        async def read(self, org, group):  # noqa: ANN202
            return _state(outcome)

    monkeypatch.setattr(results, "BuildStateStore", Store)

    async def names(groups):  # noqa: ANN202
        return {g: g for g in groups}

    out = await results.attach_graph_status({results._GROUPS_KEY: ["g1"]}, None, "org", names)
    assert out["graph_status"] == {"g1": outcome}


def test_every_outcome_the_build_writes_is_a_graph_status():  # noqa: ANN201
    """A new BuildOutcome that no GraphStatus carries would be unreadable by every consumer."""
    assert {o.value for o in BuildOutcome} <= {s.value for s in GraphStatus}


def test_the_graph_view_ranks_the_unfinished_states_between_building_and_failed():  # noqa: ANN201
    order = graph_view_code._STATUS_ORDER
    assert order.index("building") < order.index("waiting_on_memory") < order.index("failed")
    assert order.index("partial") < order.index("failed")
