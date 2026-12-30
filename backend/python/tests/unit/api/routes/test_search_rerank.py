"""POST /search and POST /retrieve reorder their passages with the deployment's hosted reranker.

Only when the deployment names one (``RERANKER_URL``, ``RERANKER_MODEL``), the Labs flag ``ENABLE_SEARCH_RERANK`` is
on and the org is outside a Private mode. In every other case the routes answer what they always answered.
"""
from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

# The route module only loads cleanly once app.edition_config is imported first.
import app.edition_config  # noqa: F401
from app.api.routes.search import RetrieveQuery, SearchQuery, retrieve, search
from app.core.org_context import OrgContext, bind
from app.modules.retrieval.title_hits import NameMatches
from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY
from tests.support.ai_mode_world import ModeConfig, clear_proxy_env
from tests.support.log_capture import assert_not_logged, assert_not_logged_mock

ROUTE = "app.api.routes.search"
ROUTES = ("search", "retrieve")
QUERY = "canary rollback"
SERVICE = "https://rerank.example/v2/rerank"


def _hit(record: str, score: float, block: int = 0, text: str | None = None) -> dict[str, Any]:
    return {
        "content": text or f"passage {block} of {record}", "score": score, "block_index": block,
        "metadata": {
            "recordId": record, "virtualRecordId": f"v-{record}", "recordName": f"{record}.md",
            "mimeType": "text/markdown", "webUrl": f"https://pipeshub.test/record/{record}",
        },
    }


def _answer(*hits: dict[str, Any], **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    records = list(dict.fromkeys(hit["metadata"]["recordId"] for hit in hits))
    return {
        "searchResults": list(hits),
        "records": [{"_key": r} for r in records],
        "virtual_to_record_map": {f"v-{r}": {"_key": r} for r in records},
        "status": "success", "status_code": 200, "message": "ok", **extra,
    }


# Four records, best first as the search ranks them.
FOUND = _answer(*(_hit(f"r{n}", 0.9 - n / 10) for n in range(4)))


@pytest.fixture(autouse=True)
def _the_rerank_is_never_late(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service here answers at once. The rerank's clock stands still, so a runner that stalls for the 1.8 s a rerank
    may take does not turn its answer into a late one."""
    monkeypatch.setattr("app.modules.retrieval.context.evidence._now", lambda: 0.0)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The body of every request put on the wire to the rerank service. It answers the passages in reverse order,
    until ``wire.answer`` is set to answer something else."""
    class Wire(list):
        answer = None

    sent = Wire()

    async def handle(self: object, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if sent.answer is not None:
            return sent.answer()
        count = len(body["documents"])
        return httpx.Response(200, json={"results": [{"index": i, "relevance_score": (i + 1) / count} for i in range(count)]})

    clear_proxy_env(monkeypatch)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return sent


def _deployment(monkeypatch: pytest.MonkeyPatch, mode: str = "cloud", *, flag: object = True, named: bool = True) -> ModeConfig:
    """A deployment that names the rerank service (``named``), in ``mode``, with the Labs flag saved as ``flag``."""
    from app.ai_mode import runtime

    for name in ("RERANKER_URL", "RERANKER_MODEL", "RERANKER_API_KEY", "RERANKER_WIRE_FORMAT"):
        monkeypatch.delenv(name, raising=False)
    if named:
        monkeypatch.setenv("RERANKER_URL", SERVICE)
        monkeypatch.setenv("RERANKER_MODEL", "rerank-v3.5")
    config = ModeConfig(mode)
    config.values[PLATFORM_SETTINGS_KEY] = {"featureFlags": {"ENABLE_SEARCH_RERANK": flag}}
    runtime.remember_config_service(config)
    return config


async def _call(
    route: str, found: dict[str, Any], config: ModeConfig | None = None, *, named: dict[str, Any] | None = None,
    **body: Any,  # noqa: ANN401
) -> tuple[Any, AsyncMock, MagicMock]:
    """The route's response, its search, and its logger. ``named``: the passages of a record named as the query."""
    async def answer(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        return copy.deepcopy(named if kwargs.get("virtual_record_ids_from_tool") else found)

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=answer)
    retrieval.blob_store.get_record_from_storage = AsyncMock(return_value=None)
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "org1", "email": "dev@example.com"}
    if config is not None:
        request.app.container.config_service.return_value = config
    exact = tuple(named["virtual_to_record_map"]) if named else ()
    with patch(f"{ROUTE}._unindexed_matches", AsyncMock(return_value=NameMatches([], exact=exact))), bind(
        OrgContext("org1", "u1", "user", "jwt", "req-1"),
    ):
        if route == "search":
            response = await search(
                request=request, body=SearchQuery(query=QUERY, **{"rewriteQuery": False, **body}),
                retrieval_service=retrieval, graph_provider=MagicMock(),
            )
        else:
            response = await retrieve(
                request=request, body=RetrieveQuery(query=QUERY, **body), retrieval_service=retrieval,
                graph_provider=MagicMock(),
            )
    return response, retrieval.search_with_filters, request.app.container.logger.return_value


def _records(response: Any) -> list[str]:  # noqa: ANN401
    body = json.loads(response.body)
    if "chunks" in body:
        return [chunk["record"]["recordId"] for chunk in body["chunks"]]
    return [hit["metadata"]["recordId"] for hit in body["searchResults"]]


def _limits(search_mock: AsyncMock) -> list[int]:
    return [call.kwargs["limit"] for call in search_mock.await_args_list]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_the_passages_come_back_in_the_rerankers_order_and_as_many_as_asked(route, wire, monkeypatch, caplog) -> None:
    before, _, _ = await _call(route, FOUND, limit=2)
    assert _records(before) == ["r0", "r1"]

    with caplog.at_level("DEBUG"):
        after, searched, logger = await _call(route, FOUND, _deployment(monkeypatch), limit=2)
    # The search read the first stage, not the two asked for, so the reranker could bring a deeper passage up.
    assert _limits(searched) == [50]
    assert _records(after) == ["r3", "r2"]
    [sent] = wire
    assert sent["query"] == QUERY
    assert sent["documents"] == [f"r{n}.md\npassage 0 of r{n}" for n in range(4)]
    body = json.loads(after.body)
    assert "evidencePlan" not in body
    scores = [entry["score"] for entry in body.get("chunks") or body["searchResults"]]
    assert scores == sorted(scores, reverse=True) and len(set(scores)) == len(scores)
    # The timing line names the rerank; no log line carries a passage.
    [timing] = [call for call in logger.info.call_args_list if call.args and str(call.args[0]).startswith("%s total=")]
    assert "rerank=" in timing.args[3]
    assert_not_logged_mock(logger, "passage 0 of")
    assert_not_logged(caplog.records, "passage 0 of", QUERY)
    [selected] = [r for r in caplog.records if r.getMessage() == "evidence.selected"]
    assert (selected.rerank_documents, selected.rerank_scored, selected.units_kept) == (4, 4, 4)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "deployment",
    [{"flag": False}, {"flag": None}, {"named": False}, {"mode": "cpu"}, {"mode": "gpu_small"}],
    ids=["flag-off", "flag-unset", "no-service-named", "private-cpu", "private-gpu"],
)
async def test_without_the_flag_a_named_service_or_outside_the_standard_mode_the_answer_is_unchanged(
    route, deployment, wire, monkeypatch,
) -> None:
    before, searched_before, _ = await _call(route, FOUND, limit=2)
    after, searched, _ = await _call(route, FOUND, _deployment(monkeypatch, **deployment), limit=2)
    assert after.body == before.body and after.status_code == before.status_code
    assert searched.await_args_list == searched_before.await_args_list
    assert wire == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("failure", ["status", "transport", "not-json", "no-scores"])
async def test_a_reranker_that_fails_leaves_the_searchs_own_order_and_count(route, failure, wire, monkeypatch) -> None:
    def answer() -> httpx.Response:
        if failure == "transport":
            raise httpx.ConnectError("refused")
        if failure == "no-scores":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(500 if failure == "status" else 200, text="passage 0 of r0")

    before, _, _ = await _call(route, FOUND, limit=2)
    wire.answer = answer
    after, _, logger = await _call(route, FOUND, _deployment(monkeypatch), limit=2)
    assert len(wire) == 1
    assert after.body == before.body and after.status_code == 200
    assert_not_logged_mock(logger, "passage 0 of")


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_an_org_whose_mode_cannot_be_read_is_searched_and_nothing_is_sent(route, wire, monkeypatch) -> None:
    before, searched_before, _ = await _call(route, FOUND, limit=2)
    config = _deployment(monkeypatch)
    with patch("app.ai_mode.runtime.shared_resolver") as resolver:
        resolver.return_value.resolve_for_chat = AsyncMock(side_effect=ConnectionError("store down"))
        after, searched, logger = await _call(route, FOUND, config, limit=2)
    assert after.body == before.body and searched.await_args_list == searched_before.await_args_list
    assert wire == []
    assert any("rerank skipped" in str(call.args[0]) for call in logger.warning.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_no_rerank_is_started_when_the_deadline_leaves_no_room_for_it(route, wire, monkeypatch) -> None:
    before, _, _ = await _call(route, FOUND, limit=2)
    # Less than the margin the rest of the request keeps.
    monkeypatch.setenv("SEARCH_DEADLINE_SECONDS", "1.5")
    after, _, _ = await _call(route, FOUND, _deployment(monkeypatch), limit=2)
    assert after.body == before.body
    assert wire == []


@pytest.mark.asyncio
async def test_a_timeline_search_is_not_reranked(wire, monkeypatch) -> None:
    dates = {"timeline": "created", "createdAfter": "2026-01-01", "createdBefore": "2026-06-30"}
    before, searched_before, _ = await _call("search", FOUND, limit=2, **dates)
    config = _deployment(monkeypatch)
    after, searched, _ = await _call("search", FOUND, config, limit=2, **dates)
    assert json.loads(after.body)["timeline"] and after.body == before.body
    assert sorted(_limits(searched)) == sorted(_limits(searched_before))
    assert wire == []
    # Not even the flag was read.
    assert PLATFORM_SETTINGS_KEY not in config.read_at


@pytest.mark.asyncio
async def test_the_reranker_reads_what_was_typed_not_the_models_rewrites(wire, monkeypatch) -> None:
    config = _deployment(monkeypatch)
    with patch(f"{ROUTE}._model_rewrite_allowed", AsyncMock(return_value=True)), patch(
        f"{ROUTE}._rewritten_queries", AsyncMock(return_value=[QUERY, "undo a staged release"]),
    ):
        after, searched, _ = await _call("search", FOUND, config, limit=2, rewriteQuery=True)
    assert searched.await_args.kwargs["queries"] == [QUERY, "undo a staged release"]
    assert [sent["query"] for sent in wire] == [QUERY]
    assert _records(after) == ["r3", "r2"]


@pytest.mark.asyncio
async def test_a_record_named_as_the_query_still_leads_and_the_rest_follow_in_the_rerankers_order(wire, monkeypatch) -> None:
    named = _answer(_hit("named", 0.1))
    named["searchResults"][0]["metadata"]["recordName"] = QUERY
    after, _, _ = await _call("search", FOUND, _deployment(monkeypatch), named=named, limit=3)
    assert _records(after) == ["named", "r3", "r2"]
    # Only the content search went to the reranker.
    assert [len(sent["documents"]) for sent in wire] == [4]


@pytest.mark.asyncio
async def test_the_per_record_cap_keeps_the_passage_the_reranker_put_first(wire, monkeypatch) -> None:
    found = _answer(_hit("r0", 0.9, 0), _hit("r0", 0.8, 1), _hit("r1", 0.7, 0))
    before, searched_before, _ = await _call("retrieve", found, limit=2, maxChunksPerRecord=1)
    assert [chunk["id"] for chunk in json.loads(before.body)["chunks"]] == ["v-r0:0", "v-r1:0"]
    after, searched, _ = await _call("retrieve", found, _deployment(monkeypatch), limit=2, maxChunksPerRecord=1)
    assert [chunk["id"] for chunk in json.loads(after.body)["chunks"]] == ["v-r1:0", "v-r0:1"]
    # The candidates the cap already reads are not fewer than the first stage.
    assert (_limits(searched_before), _limits(searched)) == ([8], [50])


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_passages_the_reranker_did_not_score_keep_their_place_after_the_scored_ones(route, wire, monkeypatch) -> None:
    # The service scores two of four: they lead, best first, and the other two follow as the search ranked them.
    wire.answer = lambda: httpx.Response(200, json={"results": [
        {"index": 3, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.4},
    ]})
    after, _, _ = await _call(route, FOUND, _deployment(monkeypatch), limit=4)
    assert _records(after) == ["r3", "r1", "r0", "r2"]


# More than the two asked for; two of the weaker passages hold the typed query, and the last one answers it in
# other words.
WORDED = _answer(
    _hit("r0", 0.9, text="deploy checklist"),
    _hit("r1", 0.8, text="the canary rollback form"),
    _hit("r2", 0.7, text="canary rollback history"),
    _hit("r3", 0.6, text="how to undo a staged release"),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_the_cut_keeps_the_rerankers_best_over_passages_that_only_hold_the_typed_words(route, wire, monkeypatch) -> None:
    after, _, _ = await _call(route, WORDED, _deployment(monkeypatch), limit=2)
    assert _records(after) == ["r3", "r2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ROUTES)
async def test_without_a_rerank_the_cut_still_keeps_the_passages_holding_the_typed_words(route, wire, monkeypatch) -> None:
    before, _, _ = await _call(route, WORDED, limit=2)
    assert _records(before) == ["r1", "r2"]
    wire.answer = lambda: httpx.Response(500)
    after, _, _ = await _call(route, WORDED, _deployment(monkeypatch), limit=2)
    assert len(wire) == 1 and after.body == before.body
