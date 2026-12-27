"""SYNC4 S9 and S11 (MAINSTUDY test 8): on a scoped turn the scope wins over publications.

A record outside the turn's selection is neither searched nor read by id, even when a publication would disclose it
to the reader. On an unscoped turn publications apply as before. ``ENABLE_KNOWLEDGE_PUBLICATIONS`` on throughout.

Written test-first, before ``origin/main`` was merged: red until S9 (the publications search arm builds its filter from
the enumerated record ids and skips the per-hit check and every scope).
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.scope import ids_outside_scope
from app.harness.knowledge.read_gate import RecordReadGate
from app.services.graph_db.interface.graph_db_provider import (
    AccessibleContainers,
    IGraphDBProvider,
)
from harness_core.knowledge.publications import ReadGrant
from tests.support import scope_world as sw

PUBLISHED = {sw.VRID[sw.REC_B]: sw.REC_B}


@pytest.fixture(autouse=True)
def _fresh_memo() -> None:
    from app.modules.retrieval import selection_scope

    selection_scope._memo.clear()


def _graph() -> tuple[Any, sw.ScopeWorld]:
    world = sw.ScopeWorld.build()
    world.revoke(sw.APP_B)  # the reader's own access stops at app-a: app-b's record reaches them only published
    graph = MagicMock(spec=IGraphDBProvider)
    return world.install(graph), world


class Published:
    """The reader's publications: app-b's record, disclosed in full."""

    async def enabled(self) -> bool:
        return True

    async def read_grants(self, user_id: str | None, org_id: str, record_ids: list[str], *, own: Any) -> dict[str, ReadGrant]:  # noqa: ANN401
        return {
            rid: ReadGrant("own") if rid in own else ReadGrant("published_full" if rid == sw.REC_B else "denied")
            for rid in record_ids
        }


async def test_s11_unscoped_a_publication_still_opens_a_record_by_id() -> None:
    graph, _ = _graph()
    gate = RecordReadGate(graph, sw.ORG, sw.USER, publications=Published())  # type: ignore[arg-type]
    assert await gate.decide_many([sw.REC_B]) == {sw.REC_B: "published_full"}


async def test_s11_scoped_a_record_outside_the_selection_is_refused_even_when_published() -> None:
    graph, _ = _graph()
    state = {"filters": {"apps": [], "kb": [], "records": [sw.FOLDER], "strictScope": True}}
    assert await ids_outside_scope(state, graph, sw.USER, sw.ORG, [sw.REC_IN, sw.REC_B]) == [sw.REC_B]


# S9: the search's publications arm.


def _service(graph: Any) -> Any:  # noqa: ANN401
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder"):
        from app.modules.retrieval.retrieval_service import RetrievalService

        registry = MagicMock()
        registry.strategy_name = "single"
        vector = MagicMock()
        vector.filter_collection = AsyncMock(return_value=MagicMock())
        config = MagicMock()
        config.get_config = AsyncMock(return_value={})
        service = RetrievalService(
            logger=MagicMock(), config_service=config, collection_registry=registry,
            vector_db_service=vector, graph_provider=graph, blob_store=MagicMock(),
        )
    pubs = service.publications
    pubs.enabled = AsyncMock(return_value=True)
    pubs.principal = AsyncMock(return_value=MagicMock(org_id=sw.ORG, user_id=sw.USER))
    pubs.published_map = AsyncMock(return_value={
        vrid: (rid, MagicMock(id="pub-1", mode="full")) for vrid, rid in PUBLISHED.items()
    })
    hits = [sw.VRID[r] for r in (sw.REC_IN, sw.REC_OUT, sw.REC_B)]
    pubs.admitting = AsyncMock(return_value=(MagicMock(id="pub-1"),))
    service._execute_parallel_searches = AsyncMock(return_value=[
        {"score": 0.9, "content": "c", "citationType": "vectordb|document", "metadata": {"virtualRecordId": v, "orgId": sw.ORG}}
        for v in hits
    ])
    return service


async def _returned(filters: dict[str, Any]) -> set[str]:
    graph, _ = _graph()
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, *_a, **_k: [
        {"_key": i, "id": i, "virtualRecordId": sw.VRID.get(i), "origin": "CONNECTOR", "recordName": i,
         "mimeType": "text/plain", "connectorName": "X", "connectorId": sw.APP_A, "webUrl": "http://x/" + i} for i in ids
    ])
    service = _service(graph)
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        result = await service.search_with_filters(
            queries=["q"], user_id=sw.USER, org_id=sw.ORG, filter_groups=filters,
        )
    return {r["metadata"]["virtualRecordId"] for r in result.get("searchResults", [])}


async def test_s9_a_scoped_search_never_returns_a_published_record_outside_the_selection() -> None:
    returned = await _returned({"apps": [], "kb": [], "records": [sw.FOLDER], "strictScope": True})
    assert sw.VRID[sw.REC_B] not in returned
    assert sw.VRID[sw.REC_OUT] not in returned


async def test_s9_a_scoped_search_still_returns_a_published_record_inside_the_scope() -> None:
    """MAINSTUDY B4: a publication is admitted where every scope admits its record; an agent whose sources hold the
    published record finds it (the engine matrix's KN cell)."""
    returned = await _returned({"apps": [sw.APP_B], "kb": [], "allowedApps": [sw.APP_B]})
    assert sw.VRID[sw.REC_B] in returned
    returned = await _returned({"apps": [sw.APP_A], "kb": [], "allowedApps": [sw.APP_A]})
    assert sw.VRID[sw.REC_B] not in returned


async def test_s9_an_unscoped_search_still_returns_what_is_published_to_the_reader() -> None:
    returned = await _returned({})
    assert sw.VRID[sw.REC_B] in returned


# S11 group membership: a record published under a selected record group lies inside the selection by place.


def _published_world(shape: str) -> Any:  # noqa: ANN401
    world = sw.ScopeWorld.build()
    world.revoke(sw.REC_B)  # the reader reaches grp-b but not rec-b on their own: rec-b reaches them only published
    return world.install(MagicMock(spec=IGraphDBProvider), shape=shape)


async def _published_inside(shape: str, filters: dict[str, Any], ids: list[str]) -> set[str]:
    from app.harness.knowledge.scope_overlay import published_within_scope

    graph = _published_world(shape)
    with patch("app.harness.knowledge.service.KnowledgePublications.enabled", AsyncMock(return_value=True)):
        return await published_within_scope({"filters": filters}, graph, sw.USER_KEY, sw.ORG, ids)


@pytest.mark.parametrize("shape", ["neo4j", "arango"])
async def test_s11_a_record_published_under_a_selected_group_passes_on_to_the_gate(shape: str) -> None:
    filters = {"apps": [], "kb": [], "recordGroups": [sw.GRP_B], "strictScope": True}
    assert await _published_inside(shape, filters, [sw.REC_B]) == {sw.REC_B}


@pytest.mark.parametrize("shape", ["neo4j", "arango"])
async def test_s11_a_record_under_another_group_stays_outside_the_selection(shape: str) -> None:
    """Scope wins: the app edge a record also carries and a group the turn did not select admit nothing."""
    filters = {"apps": [], "kb": [], "recordGroups": [sw.GRP_1], "strictScope": True}
    assert await _published_inside(shape, filters, [sw.REC_B, sw.REC_G2]) == set()


@pytest.mark.parametrize("shape", ["neo4j", "arango"])
async def test_s11_a_nested_record_under_a_selected_group_is_inside_by_place(shape: str) -> None:
    """rec-in sits in a folder under grp-1: its group comes from its own BELONGS_TO edge, not the folder."""
    filters = {"apps": [], "kb": [], "recordGroups": [sw.GRP_1], "strictScope": True}
    assert await _published_inside(shape, filters, [sw.REC_IN, sw.REC_OUT, sw.REC_G2]) == {sw.REC_IN, sw.REC_OUT}


# What is published is searched apart from the reader's own access.


async def _scope(**kwargs: Any) -> tuple[Any, Any]:  # noqa: ANN401
    graph, _ = _graph()
    graph.get_accessible_virtual_record_ids = AsyncMock(return_value={})
    graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({sw.APP_A})))
    return graph, await _service(graph).allowed_scope(sw.USER, sw.ORG, {}, **kwargs)


@pytest.mark.usefixtures("container_filter_on")
async def test_the_readers_own_access_keeps_its_containers_beside_a_publication() -> None:
    """No list of every record the reader can read is built: a search index refuses one that is too long."""
    published: dict[str, Any] = {}
    graph, scope = await _scope(published_apart=published)
    assert scope.use_containers and not scope.accessible and not scope.published_via
    graph.get_accessible_virtual_record_ids.assert_not_awaited()
    assert {vrid: rid for vrid, (rid, _) in published.items()} == PUBLISHED


def _published_map() -> dict[str, Any]:
    return {vrid: (rid, MagicMock(id="pub-1", mode="full")) for vrid, rid in PUBLISHED.items()}


async def test_the_second_scope_is_the_own_answers_records_and_the_published_ones() -> None:
    from app.modules.retrieval.retrieval_service import _BesideOwn

    own = {sw.VRID[sw.REC_IN]: sw.REC_IN}
    graph, scope = await _scope(beside_own=_BesideOwn(own, _published_map()))
    assert not scope.use_containers
    assert scope.accessible == {**own, **PUBLISHED}
    assert set(scope.published_via) == set(PUBLISHED), "the reader's own record is decided by their own access"
    graph.get_accessible_virtual_record_ids.assert_not_awaited()
    graph.get_accessible_containers.assert_not_awaited()


async def test_a_record_of_the_own_answer_that_is_published_too_stays_the_readers_own() -> None:
    from app.modules.retrieval.retrieval_service import _BesideOwn

    _, scope = await _scope(beside_own=_BesideOwn(dict(PUBLISHED), _published_map()))
    assert scope.accessible == PUBLISHED and not scope.published_via


async def _search_end_to_end(change: Any = None, **kwargs: Any) -> tuple[Any, dict[str, Any]]:  # noqa: ANN401
    """An unscoped search of a reader with one published record; ``change(service)`` alters the stand-ins first."""
    graph, _ = _graph()
    graph.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, *_a, **_k: [
        {"_key": i, "id": i, "virtualRecordId": sw.VRID.get(i), "origin": "CONNECTOR", "recordName": i,
         "mimeType": "text/plain", "connectorName": "X", "connectorId": sw.APP_A, "webUrl": "http://x/" + i} for i in ids
    ])
    service = _service(graph)
    if change is not None:
        change(service)
    with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})):
        answer = await service.search_with_filters(queries=["q"], user_id=sw.USER, org_id=sw.ORG, filter_groups={}, **kwargs)
    return service, answer


def _vrids(answer: dict[str, Any]) -> set[str]:
    return {hit["metadata"]["virtualRecordId"] for hit in answer["searchResults"]}


async def test_both_searches_filter_by_organization_and_the_second_by_its_records() -> None:
    service, answer = await _search_end_to_end()
    own, joint = [c.kwargs["must"] for c in service.vector_db_service.filter_collection.await_args_list]
    assert own["orgId"] == joint["orgId"] == sw.ORG
    assert not set(PUBLISHED) & set(own.get("virtualRecordId") or [])
    assert set(PUBLISHED) < set(joint["virtualRecordId"]) <= {*PUBLISHED, sw.VRID[sw.REC_IN], sw.VRID[sw.REC_OUT]}
    assert set(PUBLISHED) < _vrids(answer), "the reader's own records and the published one"


async def test_a_publication_withdrawn_between_the_two_searches_discloses_nothing() -> None:
    def withdraw(service: Any) -> None:  # noqa: ANN401
        service.publications.admitting = AsyncMock(return_value=())     # it was live when ``published_map`` was read

    _, answer = await _search_end_to_end(withdraw)
    assert answer["searchResults"] and not set(PUBLISHED) & _vrids(answer)
    assert "searchIncomplete" not in answer


async def test_when_it_cannot_be_told_whether_a_publication_is_live_the_own_answer_stands_alone() -> None:
    def unreadable(service: Any) -> None:  # noqa: ANN401
        service.publications.admitting = AsyncMock(side_effect=RuntimeError("graph down"))

    _, answer = await _search_end_to_end(unreadable)
    assert answer["searchResults"] and not set(PUBLISHED) & _vrids(answer)
    assert answer["searchIncomplete"] and answer["searchDegraded"] is True


async def _searches(own: dict[str, Any], joint: Any, *, published: bool = True, **kwargs: Any) -> tuple[dict[str, Any], list[Any]]:  # noqa: ANN401
    """``search_with_filters`` over two canned answers (``joint``: an answer, or what the second search raises)."""
    service = _service(_graph()[0])
    calls: list[Any] = []

    async def once(*_: Any, _published_apart: Any = None, _beside_own: Any = None, **__: Any) -> dict[str, Any]:  # noqa: ANN401
        calls.append(_beside_own)
        if _published_apart is not None:
            _published_apart.update({"p": ("r-p", MagicMock())} if published else {})
            return own
        if isinstance(joint, Exception):
            raise joint
        return joint

    service._search_with_filters_once = once
    return await service.search_with_filters(["q"], sw.USER, sw.ORG, {}, **kwargs), calls


def _answer(*vrids: str, status: str = "success", passages: int = 1) -> dict[str, Any]:
    """Records in this order, each with ``passages`` passages (a matched table or thread brings back all of its own)."""
    return {
        "status": status, "message": status, "records": [{"_key": f"r-{v}"} for v in vrids],
        "searchResults": [
            {"score": 0.5, "content": f"{v}{n}", "metadata": {"point_id": f"{v}{n}", "virtualRecordId": v, "recordId": f"r-{v}"}}
            for v in vrids for n in range(passages)
        ],
        "virtual_to_record_map": {v: {} for v in vrids},
    }


async def test_nothing_published_makes_no_second_search() -> None:
    answer, calls = await _searches(_answer("a"), None, published=False)
    assert calls == [None]
    assert answer == _answer("a")


@pytest.mark.parametrize("joint", [_answer(status="empty_response"), _answer("a")])
async def test_an_expanded_own_answer_is_returned_whole_when_nothing_published_matches(joint: dict[str, Any]) -> None:
    own = _answer("a", "b", passages=40)
    answer, calls = await _searches(own, joint, limit=2)
    assert calls[1].own == {"a": "r-a", "b": "r-b"} and set(calls[1].published) == {"p"}
    assert answer["searchResults"] == own["searchResults"], "every passage, in the own answer's order"
    assert answer["records"] == own["records"]


def _order(answer: dict[str, Any]) -> list[str]:
    return [hit["content"] for hit in answer["searchResults"]]


async def test_the_own_answer_keeps_its_order_and_only_the_cut_removes_from_it() -> None:
    """The second search ranks other passages of the own records first, and some of the own records not at all."""
    joint = _answer("c", "p", "c2", "a")
    joint["searchResults"][2]["metadata"].update(virtualRecordId="c", recordId="r-c")
    answer, _ = await _searches(_answer("a", "b", "c", "d"), joint, limit=4)
    assert _order(answer) == ["a0", "p0", "b0", "c0"]
    assert [r["_key"] for r in answer["records"]] == ["r-a", "r-p", "r-b", "r-c"]
    answer, _ = await _searches(_answer("a", "b", "c", "d"), joint, limit=5)
    assert _order(answer) == ["a0", "p0", "b0", "c0", "d0"], "room for every match: nothing is cut"


def _sorted_later(answer: dict[str, Any]) -> list[str]:
    """The order the search API and the context builder read an answer in."""
    return [h["content"] for h in sorted(answer["searchResults"], key=lambda h: (-(h["score"] or 0.0), h.get("distanceFromMatch") or 0))]


@pytest.mark.parametrize(("joint", "placed"), [
    (("p", "q", "a", "b", "c"), ["p0", "q0", "a0", "b0", "c0"]),
    (("a", "p", "q", "b", "c"), ["a0", "p0", "q0", "b0", "c0"]),
    (("a", "b", "p", "c", "q"), ["a0", "b0", "p0", "c0", "q0"]),
])
@pytest.mark.parametrize("published_score", [0.001, 0.99])
async def test_a_later_sort_by_score_keeps_the_places(joint: tuple[str, ...], placed: list[str], published_score: float) -> None:
    """The two searches' scores do not compare; the own passages keep theirs (two of them equal here)."""
    own, second = _answer("a", "b", "c"), _answer(*joint)
    for hit, score in zip(own["searchResults"], (0.9, 0.5, 0.5), strict=True):
        hit["score"] = score
    for hit in second["searchResults"]:
        hit["score"] = published_score
    answer, _ = await _searches(own, second)
    assert _order(answer) == _sorted_later(answer) == placed
    assert [h["score"] for h in answer["searchResults"] if h["content"] in ("a0", "b0", "c0")] == [0.9, 0.5, 0.5]


async def test_with_source_variety_on_a_published_hit_takes_the_place_a_full_source_gave_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """One record per source on the first page: the second own record of source X follows the published one of source Y."""
    for name, value in {"SEARCH_SOURCE_DIVERSITY": "true", "SEARCH_DIVERSITY_WINDOW": "10",
                        "SEARCH_DIVERSITY_PER_SOURCE": "1", "SEARCH_DIVERSITY_POOL": "1"}.items():
        monkeypatch.setenv(name, value)
    first, second, published = (sw.VRID[r] for r in (sw.REC_IN, sw.REC_OUT, sw.REC_B))

    def two_sources(service: Any) -> None:  # noqa: ANN401
        service.graph_provider.get_records_by_record_ids = AsyncMock(side_effect=lambda ids, *_a, **_k: [
            {"_key": i, "id": i, "virtualRecordId": sw.VRID.get(i), "origin": "CONNECTOR", "recordName": i, "mimeType": "text/plain",
             "connectorName": "Y" if i == sw.REC_B else "X", "connectorId": sw.APP_A, "webUrl": "http://x/" + i} for i in ids
        ])
        service._execute_parallel_searches = AsyncMock(side_effect=lambda *_a, **_k: [
            {"score": score, "content": v, "citationType": "vectordb|document",
             "metadata": {"virtualRecordId": v, "orgId": sw.ORG, "point_id": v}}
            for v, score in ((first, 0.9), (second, 0.8), (published, 0.7))
        ])

    retrieval = "app.modules.retrieval.retrieval_service."
    with patch(retrieval + "describe_search_records", AsyncMock()), patch(retrieval + "attach_provenance", AsyncMock()):
        _, answer = await _search_end_to_end(two_sources, knowledge_search=True)
    assert _order(answer) == _sorted_later(answer) == [first, published, second]


def _expanded(answer: dict[str, Any]) -> dict[str, Any]:
    """Each record's passages are one section, of which the search matched the first."""
    for hit in answer["searchResults"]:
        hit.update(block_group_index=0, distanceFromMatch=int(hit["content"][1:]))
    return answer


async def test_a_published_section_takes_as_many_places_as_it_has_matches_not_passages() -> None:
    own, joint = _expanded(_answer("a", "b", "c", passages=40)), _expanded(_answer("p", "a", "b", passages=40))
    answer, _ = await _searches(own, joint, limit=3)
    assert list(dict.fromkeys(h["metadata"]["virtualRecordId"] for h in answer["searchResults"])) == ["p", "a", "b"]
    assert len(answer["searchResults"]) == 120, "a kept section keeps all its passages"


async def test_an_irrelevant_published_collection_does_not_move_the_best_own_hit() -> None:
    answer, _ = await _searches(_answer("a", "b"), _answer("a", "b", "p"))
    assert _order(answer) == ["a0", "b0", "p0"]
    answer, _ = await _searches(_answer("a", "b"), _answer("a", "b"))
    assert _order(answer) == ["a0", "b0"]


@pytest.mark.parametrize("refused", [{"status": "error", "exactRefused": "too_many"}, {"status": "invalid_filter"}])
async def test_a_refused_own_search_is_the_answer_even_when_something_is_published(refused: dict[str, Any]) -> None:
    own = {**_answer(), **refused}
    answer, calls = await _searches(own, _answer("p"))
    assert answer == own and calls == [None]


@pytest.mark.parametrize("failed", ["own", "published", "raised"])
async def test_one_failed_search_leaves_the_other_and_marks_the_answer_and_the_turn(failed: str) -> None:
    from app.modules.retrieval import degraded_notice
    from app.utils.encryption.encryption_service import SecretUnavailable

    broken = _answer(status="error")
    own, joint, left = {
        "own": (broken, _answer("p"), ["p0"]),
        "published": (_answer("a"), broken, ["a0"]),
        "raised": (_answer("a"), SecretUnavailable("k", "the settings store is down"), ["a0"]),
    }[failed]
    with degraded_notice.tracking():
        answer, calls = await _searches(own, joint)
        final = degraded_notice.flag({})
    assert len(calls) == 2, "never searched again more widely"
    assert [h["content"] for h in answer["searchResults"]] == left
    assert answer["searchIncomplete"] and answer["searchDegraded"] is True
    assert final["searchDegraded"] is True, "the chat's final answer carries the mark"


@pytest.mark.parametrize("other", ["error", "empty_response", "accessible_records_not_found"])
async def test_a_failure_is_the_answer_when_the_other_search_found_nothing(other: str) -> None:
    answer, _ = await _searches(_answer(status="permission_check_unavailable"), _answer(status=other))
    assert answer["status"] == "permission_check_unavailable"
    assert "searchIncomplete" not in answer


async def test_a_notice_both_searches_carry_is_said_once() -> None:
    notice = {"connector": "X", "state": "syncing"}
    answer, _ = await _searches({**_answer("a"), "accessNotices": [notice]}, {**_answer("a", "p"), "accessNotices": [dict(notice)]})
    assert answer["accessNotices"] == [notice]


async def test_places_found_by_words_alone_are_not_said_to_be_ranked_by_meaning() -> None:
    joint = {**_answer("p", "a"), "sparseOnly": True}
    answer, _ = await _searches(_answer("a"), joint)
    assert _order(answer) == ["p0", "a0"] and answer["sparseOnly"] is True


async def test_both_searches_share_one_wait_for_the_question_vector() -> None:
    service = _service(_graph()[0])
    ends: list[float | None] = []

    async def once(*_: Any, _published_apart: Any = None, dense_by: float | None = None, **__: Any) -> dict[str, Any]:  # noqa: ANN401
        ends.append(dense_by)
        if _published_apart is not None:
            _published_apart.update({"p": ("r-p", MagicMock())})
        return _answer("a")

    service._search_with_filters_once = once
    before = time.monotonic()
    await service.search_with_filters(["q"], sw.USER, sw.ORG, {}, dense_wait_seconds=2.0)
    assert ends[0] is None
    assert ends[1] is not None
    assert before + 2.0 <= ends[1] <= time.monotonic() + 2.0
    ends.clear()
    await service.search_with_filters(["q"], sw.USER, sw.ORG, {}, dense_wait_seconds=2.0, dense_by=before)
    assert ends == [before, before], "never past the caller's own moment"


async def test_a_search_on_a_callers_behalf_stays_one_bounded_search() -> None:
    graph, _ = _graph()
    service = _service(graph)
    apart: dict[str, Any] = {}
    scope = await service.allowed_scope("agent-creator", sw.ORG, {}, caller_user_id=sw.USER, published_apart=apart)
    assert apart == {} and not scope.use_containers
