"""POST /search puts a record whose name is the typed text first.

Content search reads the text of a file, which seldom repeats the file's name. The
records named exactly as the query come from the name lookup the route already runs;
their passages come from a search of the same person, filters and limits, held to
those records.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# The route module only loads cleanly once app.edition_config is imported first.
import app.edition_config  # noqa: F401
from app.api.routes import search as search_route
from app.api.routes.search import SearchQuery, search
from app.modules.retrieval.title_hits import NameMatches, UnindexedMatch

ROUTE = "app.api.routes.search"
NAME = "Harbour ferry timetable 2027.txt"


def _answer(*records: str, score: float = 0.5, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "searchResults": [
            {"content": f"text of {r}", "score": score - i / 100, "metadata": {"recordId": r, "virtualRecordId": f"v-{r}"}}
            for i, r in enumerate(records)
        ],
        "records": [{"_key": r} for r in records],
        "virtual_to_record_map": {f"v-{r}": {"_key": r} for r in records},
        "status": "success", "status_code": 200, "message": "ok", **extra,
    }


EMPTY = {"searchResults": [], "records": [], "status": "accessible_records_not_found", "status_code": 404, "message": "none"}
DOWN = {"searchResults": [], "records": [], "status": "search_index_unavailable", "status_code": 503, "message": "down"}


async def _search(
    content: dict[str, Any], named: Any, *, exact: tuple[str, ...] = ("v-ferry",),  # noqa: ANN401
    unindexed: list[UnindexedMatch] | None = None, **body: Any,  # noqa: ANN401
) -> tuple[int, dict[str, Any], AsyncMock]:
    async def answer(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        if not kwargs.get("virtual_record_ids_from_tool"):
            return json.loads(json.dumps(content))
        if isinstance(named, BaseException):
            raise named
        if callable(named):
            return await named()
        return json.loads(json.dumps(named))

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=answer)
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "org1"}
    lookup = AsyncMock(return_value=NameMatches(unindexed or [], exact=exact))
    with patch(f"{ROUTE}._unindexed_matches", lookup):
        response = await search(
            request=request, body=SearchQuery(query=NAME, rewriteQuery=False, **body),
            retrieval_service=retrieval, graph_provider=MagicMock(),
        )
    return response.status_code, json.loads(response.body), retrieval.search_with_filters


def _ids(body: dict[str, Any]) -> list[str]:
    return [hit["metadata"]["recordId"] for hit in body["searchResults"]]


@pytest.mark.asyncio
async def test_the_file_named_as_typed_is_first_though_its_text_never_says_so() -> None:
    others = [f"r{n}" for n in range(12)]
    status, body, _ = await _search(_answer(*others), _answer("ferry"), limit=10)
    assert status == 200
    assert _ids(body) == ["ferry", *others[:9]]
    assert [r["_key"] for r in body["records"]] == ["ferry", *others[:9]]
    assert body["virtual_to_record_map"]["v-ferry"] == {"_key": "ferry"}
    scores = [hit["score"] for hit in body["searchResults"]]
    assert scores == sorted(scores, reverse=True) and scores[0] > scores[1]


@pytest.mark.asyncio
async def test_passages_that_cite_the_name_do_not_push_the_file_out() -> None:
    citing = _answer(*(f"r{n}" for n in range(4)))
    for hit in citing["searchResults"]:
        hit["content"] = f"see {NAME}"
    _, body, _ = await _search(citing, _answer("ferry"), limit=3)
    assert _ids(body) == ["ferry", "r0", "r1"]


@pytest.mark.asyncio
async def test_a_file_already_found_moves_up_and_is_not_repeated() -> None:
    _, body, _ = await _search(_answer("r0", "ferry", "r1"), _answer("ferry", score=0.1))
    assert _ids(body) == ["ferry", "r0", "r1"]
    assert [r["_key"] for r in body["records"]] == ["ferry", "r0", "r1"]


@pytest.mark.asyncio
async def test_one_passage_a_record_and_files_of_one_name_keep_their_order() -> None:
    named = _answer("a", "b")
    named["searchResults"].append({**named["searchResults"][0], "content": "more of a", "score": 0.01})
    _, body, _ = await _search(_answer("r0"), named, exact=("v-a", "v-b"))
    assert _ids(body) == ["a", "b", "r0"]


@pytest.mark.asyncio
async def test_the_passages_come_from_the_same_search_held_to_the_named_records() -> None:
    """Person, organization, sources and limits are those of the content search, so no record comes in another way."""
    _, _, calls = await _search(_answer("r0"), _answer("ferry"), filters={"apps": ["wiki"]}, codeVectorScope="units")
    content, named = (call.kwargs for call in calls.await_args_list)
    assert named.pop("virtual_record_ids_from_tool") == ["v-ferry"]
    assert named.pop("queries") == [NAME] and content.pop("queries") == [NAME]
    named.pop("limit"), content.pop("limit")
    assert named == content
    assert named["filter_groups"] == {"apps": ["wiki"]} and (named["org_id"], named["user_id"]) == ("org1", "u1")


@pytest.mark.asyncio
@pytest.mark.parametrize("nothing", [EMPTY, {**EMPTY, "status": "empty_response", "status_code": 200}])
async def test_a_named_record_the_search_may_not_show_changes_nothing(nothing: dict) -> None:
    _, plain, _ = await _search(_answer("r0"), None, exact=())
    _, body, _ = await _search(_answer("r0"), nothing)
    assert body == plain


@pytest.mark.asyncio
async def test_no_record_of_that_name_costs_no_second_search() -> None:
    _, _, calls = await _search(_answer("r0"), None, exact=())
    assert calls.await_count == 1


@pytest.mark.asyncio
async def test_found_by_name_only_is_an_answer() -> None:
    status, body, _ = await _search(EMPTY, _answer("ferry"))
    assert status == 200 and body["status"] == "success"
    assert _ids(body) == ["ferry"] and [r["_key"] for r in body["records"]] == ["ferry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("named", [_answer("ferry"), EMPTY])
@pytest.mark.parametrize("partial", ["content", "named"])
async def test_a_partial_search_of_either_kind_is_said_once(named: dict, partial: str) -> None:
    said = {"searchIncomplete": "One source could not be searched.", "accessNotices": [{"connectorId": "wiki"}]}
    content = _answer("r0", **(said if partial == "content" else {"accessNotices": said["accessNotices"]}))
    _, body, _ = await _search(content, {**named, **said} if partial == "named" else named)
    assert body["searchIncomplete"] == said["searchIncomplete"]
    assert body["accessNotices"] == said["accessNotices"]


async def _hang() -> dict[str, Any]:
    await asyncio.sleep(60)
    return EMPTY


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [DOWN, RuntimeError("store"), _hang])
async def test_a_failed_second_search_keeps_the_answer_and_says_it_is_partial(
    failure: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    monkeypatch.setattr(search_route, "NAMED_SEARCH_TIMEOUT_SECONDS", 0.05)
    status, body, _ = await _search(_answer("r0"), failure)
    assert status == 200 and _ids(body) == ["r0"]
    assert body["searchDegraded"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("failure", "code"), [(DOWN, 503), (RuntimeError("store"), 500), (_hang, 503)])
async def test_a_failed_second_search_is_not_an_empty_answer(
    failure: Any, code: int, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    monkeypatch.setattr(search_route, "NAMED_SEARCH_TIMEOUT_SECONDS", 0.05)
    status, body, _ = await _search(EMPTY, failure)
    assert status == body["status_code"] == code and body["searchResults"] == []


@pytest.mark.asyncio
async def test_records_not_indexed_yet_are_still_listed_beside_it() -> None:
    waiting = UnindexedMatch(record_id="r9", name=NAME, score=0.9, indexing_status="QUEUED")
    _, body, _ = await _search(_answer("r0"), _answer("ferry"), unindexed=[waiting])
    assert _ids(body) == ["ferry", "r0"]
    assert [m["recordId"] for m in body["unindexedMatches"]] == ["r9"]
