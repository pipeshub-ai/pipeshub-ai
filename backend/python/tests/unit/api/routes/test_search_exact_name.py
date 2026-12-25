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
from app.modules.retrieval.degraded_notice import STORAGE_INCOMPLETE_MESSAGE
from app.modules.retrieval.retrieval_service import SEARCH_STORAGE_OUTAGE_MESSAGE
from app.modules.retrieval.title_hits import NameMatches, UnindexedMatch

ROUTE = "app.api.routes.search"
NAME = "Harbour ferry timetable 2027.txt"
STORED = {"recordName": "Harbour ferry timetable 2027", "mimeType": "text/plain"}  # an upload loses its extension


def _answer(*records: str, score: float = 0.5, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    return {
        "searchResults": [
            {"content": f"text of {r}", "score": score - i / 100,
             "metadata": {"recordId": r, "virtualRecordId": f"v-{r}", **STORED}}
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
            return await named(**kwargs)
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
    said = {"searchIncomplete": "One source could not be searched.", "narrowingIncomplete": True, "accessNotices": [{"connectorId": "wiki"}]}
    content = _answer("r0", **(said if partial == "content" else {"accessNotices": said["accessNotices"]}))
    _, body, _ = await _search(content, {**named, **said} if partial == "named" else named)
    assert body["searchIncomplete"] == said["searchIncomplete"]
    assert body["narrowingIncomplete"] is True
    assert body["accessNotices"] == said["accessNotices"]


async def _hang(**_kwargs: object) -> dict[str, Any]:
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


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [DOWN, RuntimeError("store"), _hang])
@pytest.mark.parametrize("nothing", [EMPTY, {**EMPTY, "status": "empty_response", "status_code": 200}])
async def test_records_not_indexed_yet_are_listed_when_the_named_one_cannot_be_read(
    failure: Any, nothing: dict, monkeypatch: pytest.MonkeyPatch,  # noqa: ANN401
) -> None:
    monkeypatch.setattr(search_route, "NAMED_SEARCH_TIMEOUT_SECONDS", 0.05)
    waiting = UnindexedMatch(record_id="r9", name=NAME, score=0.9, indexing_status="QUEUED")
    status, body, _ = await _search(nothing, failure, unindexed=[waiting])
    assert status == 200 and body["status"] == "success"
    assert [m["recordId"] for m in body["unindexedMatches"]] == ["r9"]
    assert body["searchDegraded"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cited", [
    {"recordName": "copy", "mimeType": "text/plain"}, {**STORED, "mimeType": "application/pdf"},
])
async def test_only_a_cited_record_of_that_name_leads(cited: dict[str, str]) -> None:
    """Files of one content share their passages, and the search cites one of the records: it may have another name."""
    named = _answer("ferry")
    named["searchResults"][0]["metadata"].update(cited)
    _, plain, _ = await _search(_answer("r0", "ferry"), None, exact=())
    _, body, _ = await _search(_answer("r0", "ferry"), named)
    assert body == plain
    _, plain, _ = await _search(_answer("r0"), None, exact=())
    _, body, _ = await _search(_answer("r0"), named)
    assert body == plain


def _long_file_first(readable: list[str]) -> Any:  # noqa: ANN401
    """A search whose first readable record fills the whole page with its passages."""
    async def named(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        left = [r for r in readable if f"v-{r}" in kwargs["virtual_record_ids_from_tool"]]
        if not left:
            return dict(EMPTY)
        answer = _answer(left[0])
        answer["searchResults"] = [
            {**answer["searchResults"][0], "content": f"passage {n} of {left[0]}"} for n in range(kwargs["limit"])
        ]
        return answer

    return named


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [2, 10])
async def test_a_long_file_leaves_a_place_for_each_file_of_the_name(limit: int) -> None:
    exact = tuple(f"v-{r}" for r in "abcde")
    _, body, calls = await _search(_answer(*(f"r{n}" for n in range(12))), _long_file_first(["b", "a", "d"]), exact=exact, limit=limit)
    assert _ids(body) == ["a", "b", "d", *(f"r{n}" for n in range(7))][:limit]
    assert [r["_key"] for r in body["records"]] == _ids(body)
    # One search a record found, and one that finds no more; the two nobody may read cost no search of their own.
    assert calls.await_count == 1 + 4


@pytest.mark.asyncio
async def test_files_found_together_take_one_search() -> None:
    _, _, calls = await _search(_answer("r0"), _answer("a", "b"), exact=("v-a", "v-b"))
    assert calls.await_count == 2


@pytest.mark.asyncio
async def test_what_was_found_before_a_failure_still_leads() -> None:
    first = _long_file_first(["a", "b"])

    async def named(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return await first(**kwargs) if "v-a" in kwargs["virtual_record_ids_from_tool"] else dict(DOWN)

    status, body, _ = await _search(_answer("r0"), named, exact=("v-a", "v-b"))
    assert status == 200 and _ids(body) == ["a", "r0"]
    assert body["searchDegraded"] is True


class TestTheRequestsDeadline:
    """What the content search found goes out, whatever the lookup by name still waits for."""

    @pytest.fixture(autouse=True)
    def _short(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "0.6")
        monkeypatch.setattr(search_route, "BY_NAME_MARGIN_SECONDS", 0.2)

    @pytest.mark.asyncio
    async def test_a_slow_search_of_the_named_records_ends_before_it(self) -> None:
        status, body, _ = await _search(_answer("r0"), _hang)
        assert status == 200 and _ids(body) == ["r0"] and body["searchDegraded"] is True

    @pytest.mark.asyncio
    async def test_records_not_indexed_yet_are_not_lost_with_it(self) -> None:
        waiting = UnindexedMatch(record_id="r9", name=NAME, score=0.9, indexing_status="QUEUED")
        _, body, _ = await _search(_answer("r0"), _hang, unindexed=[waiting])
        assert [m["recordId"] for m in body["unindexedMatches"]] == ["r9"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("content", "code"), [(_answer("r0"), 200), (EMPTY, 503)])
    async def test_so_does_a_slow_lookup_even_one_slow_to_stop(self, content: dict, code: int) -> None:
        async def lookup(*_args: object) -> NameMatches:
            try:
                await asyncio.sleep(60)
            finally:
                await asyncio.sleep(1)
            return NameMatches()

        retrieval, request = MagicMock(), MagicMock()
        retrieval.search_with_filters = AsyncMock(return_value=content)
        request.state.user = {"userId": "u1", "orgId": "org1"}
        with patch(f"{ROUTE}._unindexed_matches", lookup):
            response = await search(
                request=request, body=SearchQuery(query=NAME, rewriteQuery=False),
                retrieval_service=retrieval, graph_provider=MagicMock(),
            )
        assert response.status_code == code
        assert _ids(json.loads(response.body)) == [h["metadata"]["recordId"] for h in content["searchResults"]]


STORAGE_DOWN = {
    "searchResults": [], "records": [], "status": "storage_unavailable", "status_code": 503,
    "message": SEARCH_STORAGE_OUTAGE_MESSAGE, "searchIncomplete": STORAGE_INCOMPLETE_MESSAGE, "searchDegraded": True,
}


class TestAStorageOutage:
    """A storage failure in either search is said, and never costs what the other one found."""

    @pytest.mark.asyncio
    async def test_in_the_named_search_keeps_the_answer_and_says_why_it_is_incomplete(self) -> None:
        status, body, _ = await _search(_answer("r0"), STORAGE_DOWN)
        assert status == 200 and _ids(body) == ["r0"]
        assert body["searchDegraded"] is True
        assert body["searchIncomplete"] == body["message"] == STORAGE_INCOMPLETE_MESSAGE

    @pytest.mark.asyncio
    async def test_in_a_later_named_read_keeps_what_was_found_and_says_why_it_is_incomplete(self) -> None:
        async def second_read_fails(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            return _answer("a") if "v-a" in kwargs["virtual_record_ids_from_tool"] else dict(STORAGE_DOWN)

        status, body, _ = await _search(_answer("r0"), second_read_fails, exact=("v-a", "v-b"))
        assert status == 200 and _ids(body) == ["a", "r0"]
        assert body["searchDegraded"] is True
        assert body["searchIncomplete"] == body["message"] == STORAGE_INCOMPLETE_MESSAGE

    @pytest.mark.asyncio
    async def test_in_the_content_search_keeps_the_file_found_by_name(self) -> None:
        status, body, _ = await _search(STORAGE_DOWN, _answer("ferry"))
        assert status == 200 and body["status"] == "success" and _ids(body) == ["ferry"]
        assert body["searchIncomplete"] == body["message"] == STORAGE_INCOMPLETE_MESSAGE

    @pytest.mark.asyncio
    @pytest.mark.parametrize("named", [STORAGE_DOWN, DOWN, EMPTY])
    async def test_with_nothing_found_by_name_either_stays_the_outage(self, named: dict[str, Any]) -> None:
        status, body, _ = await _search(STORAGE_DOWN, named)
        assert (status, body["status"], body["message"]) == (503, "storage_unavailable", SEARCH_STORAGE_OUTAGE_MESSAGE)

    @pytest.mark.asyncio
    async def test_a_failed_named_search_keeps_an_empty_answer_storage_left_incomplete(self) -> None:
        """A search in parts answers an empty, incomplete 200 when one part lost its matches to storage: a named search
        that failed after it does not replace that answer with its own error."""
        incomplete = {
            "searchResults": [], "records": [], "status": "empty_response", "status_code": 200,
            "message": STORAGE_INCOMPLETE_MESSAGE, "searchIncomplete": STORAGE_INCOMPLETE_MESSAGE,
            "searchDegraded": True, "storageIncomplete": True,
        }
        status, body, _ = await _search(incomplete, DOWN)
        assert status == 200 and body["searchResults"] == []
        assert body["storageIncomplete"] is True and body["message"] == STORAGE_INCOMPLETE_MESSAGE
