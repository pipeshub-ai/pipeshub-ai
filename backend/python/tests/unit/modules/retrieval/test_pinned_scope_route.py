"""A search pinned to given virtual record ids reads the access map of those ids only, and takes the route and gives the answer it gave
with the whole map.

Each search runs twice over the same corpus: against a graph that reads the whole map whatever it is asked (what every search read
before), and against one that honours the pin, as the stores do (the whole map cut to the pinned ids). The answers, the vector
requests and the route memo must be the same. A revoke between two pinned searches is seen by the second.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
from tests.unit.modules.retrieval.test_narrow_access_fallback import (
    ORG,
    _Access,
    _corpus,
    _FakeStore,
    _graph,
    _isolated,  # noqa: F401 - the env and memo resets of that suite
    _search,
    _service,
    _vrids,
)


def _pinning_graph(access: _Access, *, honours_pin: bool):  # noqa: ANN202
    graph = _graph(access)
    whole = graph.get_accessible_virtual_record_ids.side_effect

    async def read(user_id: str, org_id: str, **kw: Any) -> dict[str, str]:  # noqa: ANN401
        pinned = kw.pop("virtual_record_ids", None)
        found = await whole(user_id, org_id, **kw)
        return found if pinned is None or not honours_pin else {v: found[v] for v in pinned if v in found}
    graph.get_accessible_virtual_record_ids.side_effect = read
    return graph


async def _run(corpus, access: _Access, *, honours_pin: bool, containers: bool, remembered: bool, pinned: list[str], limit: int = 10):  # noqa: ANN202
    mod.narrow_access_memo.clear()
    store = _FakeStore(list(corpus.points))
    graph = _pinning_graph(access, honours_pin=honours_pin)
    service = _service(store, graph, containers=containers)
    key = mod.narrow_access_memo.key(ORG, "alice", {})
    if remembered:
        mod.narrow_access_memo.mark(key)
    response = await _search(service, limit, virtual_record_ids_from_tool=pinned)
    memo = mod.narrow_access_memo.is_narrow(key)
    return response, [r.filter for r in store.requests], memo, graph


def _cases(seed: int) -> list[tuple[str, set[str], list[str]]]:
    corpus = _corpus(seed, records=200)
    rnd = random.Random(seed)
    readable = set(rnd.sample(corpus.vrids, 40))
    unreadable = sorted(set(corpus.vrids) - readable)
    some = rnd.sample(sorted(readable), 3) + rnd.sample(unreadable, 3) + ["no-such-vrid"]
    return [
        ("some readable", readable, some),
        ("none readable", readable, rnd.sample(unreadable, 4)),
        ("nothing readable at all", set(), rnd.sample(corpus.vrids, 4)),
        ("all readable", readable, sorted(readable)[:5]),
    ]


@pytest.mark.parametrize("seed", range(3))
@pytest.mark.parametrize("containers", [True, False], ids=["containers", "record-ids"])
@pytest.mark.parametrize("remembered", [False, True], ids=["fresh", "remembered"])
async def test_a_pinned_search_takes_the_same_route_and_gives_the_same_answer(seed: int, containers: bool, remembered: bool) -> None:
    corpus = _corpus(seed, records=200)
    for name, readable, pinned in _cases(seed):
        access = _Access(readable, set(readable))
        before = await _run(corpus, access, honours_pin=False, containers=containers, remembered=remembered, pinned=pinned)
        after = await _run(corpus, access, honours_pin=True, containers=containers, remembered=remembered, pinned=pinned)
        assert after[0] == before[0], name
        assert after[1] == before[1], name          # the same vector requests: route, filter, retries
        assert after[2] == before[2], name          # the route memo left as it was
        assert _vrids(after[0]) <= readable


async def test_the_record_id_path_reads_the_pinned_ids_and_the_whole_map_only_when_none_is_accessible() -> None:
    corpus = _corpus(1, records=200)
    readable = set(corpus.vrids[:20])
    hit = [corpus.vrids[3], corpus.vrids[150]]
    _, _, _, graph = await _run(corpus, _Access(readable, set(readable)), honours_pin=True, containers=False, remembered=False, pinned=hit)
    assert [c.kwargs.get("virtual_record_ids") for c in graph.get_accessible_virtual_record_ids.await_args_list] == [hit]

    miss = [corpus.vrids[150], corpus.vrids[151]]
    _, _, _, graph = await _run(corpus, _Access(readable, set(readable)), honours_pin=True, containers=False, remembered=False, pinned=miss)
    assert [c.kwargs.get("virtual_record_ids") for c in graph.get_accessible_virtual_record_ids.await_args_list] == [miss, None]


async def test_an_unpinned_search_reads_the_whole_map() -> None:
    corpus = _corpus(2, records=200)
    readable = set(corpus.vrids[:20])
    _, _, _, graph = await _run(corpus, _Access(readable, set(readable)), honours_pin=True, containers=False, remembered=False, pinned=[])
    assert [c.kwargs.get("virtual_record_ids") for c in graph.get_accessible_virtual_record_ids.await_args_list] == [None]


async def test_a_revoke_between_two_pinned_searches_is_seen_by_the_second() -> None:
    corpus = _corpus(3, records=200)
    readable = set(corpus.vrids[:30])
    access = _Access(set(readable), set(readable))
    store = _FakeStore(list(corpus.points))
    graph = _pinning_graph(access, honours_pin=True)
    service = _service(store, graph)
    graph.get_accessible_containers.return_value = AccessibleContainers(fallback_reason="record ids")
    pinned = corpus.vrids[:3]

    first = await _search(service, 10, virtual_record_ids_from_tool=pinned)
    assert _vrids(first) == set(pinned)

    revoked = pinned[0]
    access.readable.discard(revoked)
    access.enumerated.discard(revoked)
    second = await _search(service, 10, virtual_record_ids_from_tool=pinned)
    assert _vrids(second) == set(pinned[1:])

    for v in pinned[1:]:
        access.readable.discard(v)
        access.enumerated.discard(v)
    third = await _search(service, 10, virtual_record_ids_from_tool=pinned)
    assert not _vrids(third)
    assert third.get("searchResults", []) == []
