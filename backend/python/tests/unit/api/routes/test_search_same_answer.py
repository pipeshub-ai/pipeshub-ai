"""POST /search answers a repeated query the same.

A chat model words its rewrite and its extra queries differently on every call, and
the search runs on that text, so a repeated query found other records in another
order. The model's versions of a query are kept for a while, per organization.
"""
from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.runnables import RunnableLambda

# The route module only loads cleanly once app.edition_config is imported first.
import app.edition_config  # noqa: F401
from app.api.routes import search as search_route
from app.api.routes.search import SearchQuery, search
from app.core.org_context import OrgContext, bind

ROUTE = "app.api.routes.search"


class _Model:
    """A chat model that never answers the same text twice; ``fail`` makes the next calls raise."""

    def __init__(self) -> None:
        self.calls = 0
        self.fail = 0
        self.runnable = RunnableLambda(self._answer)

    def _answer(self, _prompt: object) -> str:
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise RuntimeError("model down")
        return f"wording {self.calls}"


async def _ask(model: _Model, query: str = "setting up a connector", org: str = "org1", user: str = "u1") -> list[str]:
    """The record ids of one search, in a store where each query finds records of its own."""
    async def content(**kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        ids = [f"{q}/{n}" for q in kwargs["queries"] for n in range(2)]
        return {
            "searchResults": [
                {"content": i, "score": 1 / (2 + int(i[-1])), "metadata": {"recordId": i}} for i in ids
            ],
            "records": [{"_key": i} for i in ids], "status": "success", "status_code": 200,
        }

    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(side_effect=content)
    request = MagicMock()
    request.state.user = {"userId": user, "orgId": org}
    with (
        patch(f"{ROUTE}._unindexed_matches", AsyncMock(return_value=[])),
        patch(f"{ROUTE}._model_rewrite_allowed", AsyncMock(return_value=True)),
        patch(f"{ROUTE}.resolve_llm_for_search", AsyncMock(return_value=model.runnable)),
        patch(f"{ROUTE}.get_llm_invoke_config", return_value=None),
        bind(OrgContext(org, user, "user", "jwt", "req-1")),
    ):
        response = await search(
            request=request, body=SearchQuery(query=query, limit=4),
            retrieval_service=retrieval, graph_provider=MagicMock(),
        )
    return [hit["metadata"]["recordId"] for hit in json.loads(response.body)["searchResults"]]


@pytest.mark.asyncio
async def test_a_repeated_search_gives_the_same_records_in_the_same_order() -> None:
    model = _Model()
    answers = [await _ask(model) for _ in range(4)]
    assert all(answer == answers[0] for answer in answers)
    assert model.calls == 2  # one rewrite and one expansion, for the first search only


@pytest.mark.asyncio
async def test_two_people_of_one_organization_search_with_the_same_wording() -> None:
    model = _Model()
    assert await _ask(model, user="u1") == await _ask(model, user="u2")


@pytest.mark.asyncio
async def test_another_organization_or_query_never_gets_the_kept_wording() -> None:
    model = _Model()
    first = await _ask(model)
    assert await _ask(model, org="org2") != first
    assert model.calls == 4
    await _ask(model, query="setting up a connector for mail")
    assert model.calls == 6


@pytest.mark.asyncio
async def test_a_failed_step_is_not_kept() -> None:
    """A model that was down for a moment must not leave the query without its rewrite for as long as an entry lives."""
    model = _Model()
    model.fail = 1
    await _ask(model)
    again = await _ask(model)
    assert model.calls == 4
    assert await _ask(model) == again
    assert model.calls == 4


@pytest.mark.asyncio
async def test_searches_that_start_together_agree() -> None:
    """Both ask the model, as neither found a kept wording; the second to finish takes the first's."""
    wording = itertools.count()

    async def answer(_prompt: object) -> str:
        await asyncio.sleep(0.01)
        return f"wording {next(wording)}"

    with bind(OrgContext("org1", "u1", "user", "jwt", "req-1")), patch(
        f"{ROUTE}.resolve_llm_for_search", AsyncMock(return_value=RunnableLambda(answer)),
    ):
        first, second = await asyncio.gather(*(
            search_route._rewritten_queries(MagicMock(), MagicMock(), "q", MagicMock()) for _ in range(2)
        ))
    assert next(wording) == 4
    assert first == second


@pytest.mark.asyncio
@pytest.mark.parametrize(("length", "calls"), [(1000, 2), (1001, 4)])
async def test_the_wording_of_a_long_query_is_not_kept(length: int, calls: int) -> None:
    """The memory holds a bounded number of entries, so each of them is bounded too."""
    model = _Model()
    for _ in range(2):
        await _ask(model, query="q" * length)
    assert model.calls == calls


@pytest.mark.asyncio
async def test_a_wordy_answer_of_the_model_is_not_kept() -> None:
    model = _Model()
    model.runnable = RunnableLambda(lambda prompt: model._answer(prompt) + "x" * 5000)
    for _ in range(2):
        await _ask(model)
    assert model.calls == 4
