"""A flatten that starts at a seed does not climb back up from every parent it meets.

Below a start the walk from the App does not reach, a child is listed by the seed hop only where its parent lies below a seed. When the start
is itself a seed, every parent the walk meets lies below it, so the climb that proves it is skipped. It is skipped only where every step of
the walk is a seed hop: with a declared scope, or in an App that opens everything, a step can pass by another arm.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

GATE = "($kh_start_is_seed AND NOT coalesce(appOpensEverything, true)) OR pa.id IN $kh_lists.seedIds OR any("


async def _sent(*, seeds: list[str], declared: list[str], flatten: bool = True) -> tuple[str, dict]:
    """The page statement of a listing started at the folder ``f1``, and its parameters."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider._kh_listing_state_ready = AsyncMock(return_value=True)
    provider._kh_v3_connector_and_size = AsyncMock(return_value=("app1", 0))
    provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], declared))
    provider._kh_v3_app_declared_scope = AsyncMock(return_value=[])
    provider._kh_v3_app_seeds = AsyncMock(return_value=seeds)
    provider._kh_v3_cross = AsyncMock(return_value=[])
    sent: list[tuple[str, dict]] = []

    async def run(query: str, parameters: dict, txn_id: str | None, *, timeout: float | None = None, behind: bool = False) -> list:
        sent.append((query, parameters))
        return []

    provider._kh_run = run
    await provider.get_knowledge_hub_connector_page_v3(
        "app1", "org1", ["uk1"], ["app1"], ["f1"], flatten=flatten, start_id="f1", start_type="folder",
    )
    return next((q, p) for q, p in sent if "rawNodes" in q)


@pytest.mark.parametrize(("seeds", "declared", "skips"), [
    (["f1"], [], True),
    (["other"], [], False),
    ([], [], False),
    (["f1"], ["g1"], False),
], ids=["seed", "another-seed", "no-seed", "declared-scope"])
async def test_the_climb_is_skipped_only_below_a_seed_with_no_declared_scope(
    seeds: list[str], declared: list[str], skips: bool,
) -> None:
    query, params = await _sent(seeds=seeds, declared=declared)

    assert GATE in query
    assert params["kh_start_is_seed"] is skips


async def test_a_browse_keeps_the_full_test(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KH_BROWSE_MODE", "legacy")
    query, _ = await _sent(seeds=["f1"], declared=[], flatten=False)

    assert "$kh_start_is_seed" not in query


def test_an_empty_declared_scope_is_ruled_out_before_a_group_edge_is_read() -> None:
    rule = Neo4jProvider.__new__(Neo4jProvider)._kh_v3_child_rule("c", "p", from_app="f", opens="o", state=True)

    scoped = rule.count("-[:BELONGS_TO]->(kh_mg:RecordGroup)") + rule.count("-[:BELONGS_TO]->(sg:RecordGroup)")
    assert scoped > 0
    assert rule.count("size($declaredScope) > 0 AND EXISTS {") == scoped
