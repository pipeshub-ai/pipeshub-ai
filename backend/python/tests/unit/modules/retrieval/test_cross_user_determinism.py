"""Two readers with the same access, the same question: the same sources in the same order.

``search_with_filters`` over an in-memory vector store and a graph that lists the same records in a
different order for each reader (tests/support/cross_user_world.py). Every chunk ties on every leg, so
an order left to the caller's order, a set or a store's tie choice shows up. A reader with one more
direct grant is the contrast: the extra record may appear for them, and the other never sees it.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.services.vector_db.models import CollectionConfig
from tests.support import cross_user_world as world
from tests.support.in_memory_vector_db import InMemoryVectorDBService

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    mod._user_cache.clear()
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})), \
            patch.object(mod, "describe_search_records", AsyncMock()):
        yield
    mod._user_cache.clear()


async def _store() -> InMemoryVectorDBService:
    store = InMemoryVectorDBService()
    await store.create_collection("records", CollectionConfig(embedding_size=world.DIM))
    await store.upsert_points("records", world.points())
    return store


async def _sources(user: str, *, limit: int = 10) -> list[tuple[str, str, str]]:
    return await world.sources(await _store(), "records", user, limit=limit)


async def test_equal_access_same_sources() -> None:
    runs = {user: [await _sources(user) for _ in range(3)] for user in (world.USER_U, world.USER_W)}

    first = runs[world.USER_U][0]
    assert len(first) == 10
    for user, seen in runs.items():
        for run in seen:
            assert run == first, f"{user} saw a different order"


async def test_equal_access_same_sources_across_limits() -> None:
    """A tie at the cut-off picks the same members for both readers, at any page size."""
    for limit in (1, 3, 7, 10):
        assert await _sources(world.USER_U, limit=limit) == await _sources(world.USER_W, limit=limit), f"limit {limit}"


async def test_direct_grant_differs() -> None:
    """V's extra grant may show up for V; U never gets it, whatever the page size."""
    for limit in (10, 60):
        u, v = await _sources(world.USER_U, limit=limit), await _sources(world.USER_V, limit=limit)
        assert world.EXTRA not in {s[0] for s in u}
        assert {s[0] for s in u} <= {s[0] for s in v}
    assert world.EXTRA in {s[0] for s in await _sources(world.USER_V, limit=60)}


def _under_hash_seeds(seeds: tuple[str, ...], users: tuple[str, ...]) -> list[dict]:
    """The probe (tests/support/cross_user_hash_probe.py) once per seed, the seeds in parallel; one process answers for every user."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]  # backend/python
    procs = [
        subprocess.Popen(
            [sys.executable, "-m", "tests.support.cross_user_hash_probe", *users], cwd=root, text=True,
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(root)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for seed in seeds
    ]
    outputs = []
    try:
        for proc in procs:
            out, err = proc.communicate(timeout=180)
            assert proc.returncode == 0, err[-2000:]
            outputs.append(json.loads(out.strip().splitlines()[-1]))
    finally:
        # communicate() does not kill on timeout, and a failed probe skips the rest: none may outlive the test
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    return outputs


def test_the_response_prefetch_tool_and_citations_do_not_depend_on_the_hash_seed() -> None:
    """Two replicas have different hash seeds. With the real flatten step: the search response (its `records` list included), the records the
    model is given, their order in the journaled state, the references and the cited chunks must be the same for the same ranking, and the
    same for two readers with equal access."""
    first, second = _under_hash_seeds(("1", "2"), (world.USER_U, world.USER_W))

    assert first[world.USER_U]["prefetch"]["tool_records"] and first[world.USER_U]["tool"]["tool_records"], "nothing was retrieved"
    # Compared as text: dict equality ignores key order, and the order of `virtual_to_record_map` is part of the response.
    assert json.dumps(first) == json.dumps(second)
    assert json.dumps(first[world.USER_U]) == json.dumps(first[world.USER_W])


async def test_records_come_in_the_order_of_their_best_passage_then_by_id() -> None:
    store = await _store()
    response = await world.service(store, "records").search_with_filters([world.QUERY], world.USER_U, world.ORG, limit=10, knowledge_search=True)

    in_results = list(dict.fromkeys(hit["metadata"]["recordId"] for hit in response["searchResults"]))
    keys = [record["_key"] for record in response["records"]]
    assert keys[: len(in_results)] == in_results
    assert keys[len(in_results):] == sorted(keys[len(in_results):])


async def test_the_records_the_model_is_given_keep_their_order_when_the_reads_finish_in_reverse(monkeypatch: pytest.MonkeyPatch) -> None:
    """The blob reads of the records finish in the opposite order to the one they were asked in; the order of the records, which is
    journaled and used to resolve citations, is still the order of the ranking."""
    from tests.support import cross_user_hash_probe as probe

    monkeypatch.setattr(probe, "latency", lambda vrid: 0.0)
    in_request_order = (await probe.prefetch(world.USER_U))["vr_map_order"]
    monkeypatch.setattr(probe, "latency", lambda vrid: (40 - int(vrid.removeprefix("vr-"))) / 1000)

    in_reverse = (await probe.prefetch(world.USER_U))["vr_map_order"]

    assert len(in_request_order) >= 5 and in_reverse == in_request_order
