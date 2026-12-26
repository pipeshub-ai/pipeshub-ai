"""A listing over every gated connector reads the viewer's grants in the other connectors once for all of its pages.

Each page needs the grants of every connector but its own (`_kh_v3_cross`); read per page, n pages read n near-whole copies.
The reads go through ``_kh_query``, as the listing's other statements do: each text is planned once, whoever the viewer is and
however many connectors they enter, and the plan keeper keeps that plan young.
"""

import asyncio
import logging

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

BY_APP = {"a1": ["x1"], "a2": ["y1", "y2"], "a3": []}


@pytest.fixture(autouse=True)
def _plans(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    monkeypatch.setattr(Neo4jProvider, "_KH_SERVER_CHECK_S", 0)  # no read of the server's start time among the calls


class Client:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, str | None]] = []

    @property
    def planned(self) -> list[str]:
        return [query for query, _, _ in self.calls if " EXPLAIN " in query]

    @property
    def read(self) -> list[str]:
        return [query for query, _, _ in self.calls if " EXPLAIN " not in query]

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        self.calls.append((query, parameters, txn_id))
        await asyncio.sleep(0.01)
        if " EXPLAIN " in query:
            return []
        if "AUTHENTICATED_AS" in query:
            return [{"user": parameters["user_key"], "orgs": ["o1"], "badges": [], "linked": []}]
        others = parameters["kh_lists"]["others"]
        if "RETURN app, ids" in query:
            return [{"app": a, "ids": ids} for a, ids in BY_APP.items() if a in others]
        if "RETURN collect(id) AS ids" in query:
            return [{"ids": sorted(i for a in others for i in BY_APP[a])}]
        raise AssertionError(query)


def provider() -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_cross_every")
    p.client = Client()
    return p


@pytest.mark.asyncio
async def test_every_page_gets_the_other_connectors_grants_from_one_read() -> None:
    p = provider()
    gated = ["a1", "a2", "a3"]
    got = await asyncio.gather(*(p._kh_v3_cross("u1", "o1", gated, a, None, every_app=True) for a in gated))
    assert got == [["y1", "y2"], ["x1"], ["x1", "y1", "y2"]]
    assert len(p.client.read) == 2


@pytest.mark.asyncio
async def test_past_the_bound_the_page_tests_the_holders_on_each_node() -> None:
    p = provider()
    p._KH_CROSS_MAX = 2
    got = await p._kh_v3_cross("u1", "o1", ["a1", "a2", "a3"], "a2", None, every_app=True)
    assert got == ["x1"]
    got = await p._kh_v3_cross("u1", "o1", ["a1", "a2", "a3"], "a3", None, every_app=True)
    assert got["probe"] == ["a1", "a2"] and got["common"] == ["u1", "o1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("every_app", [False, True], ids=["one-page", "every-page"])
async def test_another_viewer_with_more_connectors_finds_the_plans_of_the_first(every_app: bool) -> None:
    p = provider()
    assert await p._kh_v3_cross("u1", "o1", ["a1", "a2"], "a2", None, every_app=every_app) == ["x1"]
    assert await p._kh_v3_cross("u2", "o1", ["a1", "a2", "a3"], "a3", None, every_app=every_app) == ["x1", "y1", "y2"]
    assert len(p.client.planned) == 2 and len(p.client.read) == 4  # the holders' statement and the grants', planned once each
    assert len(set(p.client.read)) == 2 and all(q.startswith("CYPHER replan=skip ") for q in p.client.read)
    assert len(p._kh_statements()) == 2  # known to the plan refresh


@pytest.mark.asyncio
async def test_inside_a_transaction_both_reads_run_in_it() -> None:
    p = provider()
    assert await p._kh_v3_cross("u1", "o1", ["a1", "a2"], "a2", "txn-1") == ["x1"]
    assert [txn_id for _, _, txn_id in p.client.calls] == ["txn-1", "txn-1"] and not p.client.planned
