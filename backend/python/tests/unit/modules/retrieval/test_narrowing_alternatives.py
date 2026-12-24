"""A narrowing with alternatives: one search per alternative, each under its own condition, then one search that ranks the records they found together.

Without alternatives nothing changes: one search (or one per chunk), as before.
"""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.exceptions.fastapi_responses import Status
from app.modules.retrieval.selection_scope import VectorNarrowing
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator

OK = Status.SUCCESS.value


def _hit(point: str, score: float, rid: str) -> dict:
    return {"score": score, "content": point, "metadata": {"point_id": point, "recordId": rid, "virtualRecordId": f"v-{rid}"}}


def _answer(hits: list[dict], **extra) -> dict:
    rids = list(dict.fromkeys(h["metadata"]["recordId"] for h in hits))
    return {"searchResults": hits, "records": [{"_key": r} for r in rids], "virtual_to_record_map": {f"v-{r}": r for r in rids},
            "status": OK, "status_code": 200, **extra}


@pytest.fixture(autouse=True)
def _a_user_with_a_graph_key(mock_graph_provider) -> Iterator[None]:
    mod._user_cache.clear()
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@example.com"}
    yield
    mod._user_cache.clear()


@pytest.fixture
def service(logger, mock_config_service, mock_vector_db_service, mock_graph_provider, mock_blob_store) -> Iterator[mod.RetrievalService]:
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder") as cls:
        inst = AsyncMock()
        inst.embed_query = AsyncMock(return_value=MagicMock(indices=[0], values=[1.0]))
        cls.return_value = inst
        registry = MagicMock()
        registry.strategy_name = "single"
        registry.resolve_for_query = AsyncMock(return_value=["test_collection"])
        svc = mod.RetrievalService(
            logger=logger, config_service=mock_config_service, collection_registry=registry,
            vector_db_service=mock_vector_db_service, graph_provider=mock_graph_provider, blob_store=mock_blob_store,
        )
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({"a"})))
        svc._execute_parallel_searches = AsyncMock(return_value=[])
        svc._resolve_selection = AsyncMock(return_value=(None, []))
        yield svc


def _search(service: mod.RetrievalService) -> Awaitable[dict]:
    return service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})


APPS = VectorNarrowing(key="connectorIds", values=["c1"])
RECORDS = VectorNarrowing(key="virtualRecordId", values=["v1", "v2"])


def _either(*alternatives: VectorNarrowing) -> VectorNarrowing:
    return VectorNarrowing(key=alternatives[0].key, values=alternatives[0].values, alternatives=list(alternatives))


def test_a_narrowing_has_no_alternatives_by_default() -> None:
    assert VectorNarrowing().alternatives == []
    assert VectorNarrowing(key="k", values=["a"], chunks=[["a"]]).alternatives == []


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.asyncio
async def test_each_alternative_is_one_search_under_the_same_filter_with_its_own_condition(service) -> None:
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=_either(APPS, RECORDS))) as hook:
        await _search(service)
    assert hook.await_count == 1, "the narrowing is built once, not once per alternative"
    calls = service.vector_db_service.filter_collection.await_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["must"]["connectorIds"] == ["c1"] and "virtualRecordId" not in calls[0].kwargs["must"]
    assert calls[1].kwargs["must"]["virtualRecordId"] == ["v1", "v2"] and "connectorIds" not in calls[1].kwargs["must"]
    assert all(c.kwargs["must"]["orgId"] == "o1" for c in calls)
    assert calls[0].kwargs.get("should") == calls[1].kwargs.get("should")


def _run_by_key(service: mod.RetrievalService, plan: VectorNarrowing, by_key: dict) -> list[VectorNarrowing]:
    runs: list[VectorNarrowing] = []

    async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
        if _chunk_sink is not None:
            _chunk_sink["narrowing"] = plan
        n = plan.alternatives[0] if _narrowing is None else _narrowing
        runs.append(n)
        return by_key[(n.key, tuple(n.values))]

    service._search_with_filters_once = once
    return runs


@pytest.mark.asyncio
async def test_the_records_the_alternatives_found_are_ranked_together_by_one_final_search(service) -> None:
    # Every point of a virtual record carries the same membership, so the final search over the records found keeps each alternative's condition.
    by_key = {
        ("connectorIds", ("c1",)): _answer([_hit("p1", 0.9, "r1"), _hit("p2", 0.8, "r2")]),
        ("virtualRecordId", ("v1", "v2")): _answer([_hit("p3", 0.7, "r3")]),
        ("virtualRecordId", ("v-r1", "v-r2", "v-r3")): _answer([_hit("pf3", 0.03, "r3"), _hit("pf1", 0.02, "r1")], marker="final"),
    }
    runs = _run_by_key(service, _either(APPS, RECORDS), by_key)
    out = await _search(service)
    assert [(r.key, r.values) for r in runs] == [("connectorIds", ["c1"]), ("virtualRecordId", ["v1", "v2"]), ("virtualRecordId", ["v-r1", "v-r2", "v-r3"])]
    assert runs[-1].alternatives == [] and runs[-1].chunks == []
    assert out["marker"] == "final"
    assert [h["metadata"]["point_id"] for h in out["searchResults"]] == ["pf3", "pf1"], "the final search's own order"


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.asyncio
async def test_a_narrowing_flagged_as_a_whole_flags_the_answer_even_when_its_alternatives_are_not(service) -> None:
    plan = dataclasses.replace(_either(APPS, RECORDS), incomplete=True)
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)):
        out = await _search(service)
    assert out.get("narrowingIncomplete") is True


@pytest.mark.asyncio
async def test_a_flag_one_alternative_raised_reaches_the_answer(service) -> None:
    plan = _either(APPS, RECORDS)

    async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
        if _chunk_sink is not None:
            _chunk_sink["narrowing"] = plan
        if _narrowing is None:
            return _answer([_hit("p1", 0.9, "r1")], narrowingIncomplete=True)
        return _answer([_hit("p2", 0.5, "r2")])

    service._search_with_filters_once = once
    out = await _search(service)
    assert out["narrowingIncomplete"] is True


@pytest.mark.asyncio
async def test_alternatives_that_find_nothing_give_the_answer_of_a_search_that_found_nothing(service) -> None:
    plan = _either(APPS, RECORDS)
    nothing = {"searchResults": [], "records": [], "status": Status.EMPTY_RESPONSE.value, "status_code": 200}
    runs = []

    async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
        if _chunk_sink is not None:
            _chunk_sink["narrowing"] = plan
        runs.append(_narrowing)
        return dict(nothing)

    service._search_with_filters_once = once
    out = await _search(service)
    assert len(runs) == 2, "no final search when nothing was found"
    assert out["status"] == Status.EMPTY_RESPONSE.value and out["searchResults"] == []


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.asyncio
async def test_a_flagged_narrowing_whose_first_alternative_names_nothing_never_searches_without_a_condition(service) -> None:
    plan = dataclasses.replace(_either(VectorNarrowing(key="connectorIds", values=[]), RECORDS), incomplete=True)
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=plan)):
        out = await _search(service)
    calls = service.vector_db_service.filter_collection.await_args_list
    assert len(calls) == 1, "the empty first alternative runs no query; the second still runs"
    assert calls[0].kwargs["must"]["virtualRecordId"] == ["v1", "v2"]
    assert out.get("narrowingIncomplete") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("first_stage", "kept"), [(None, 20), (50, 30)], ids=["no evidence plan", "evidence plan"])
async def test_merged_chunks_keep_the_evidence_plans_first_stage_not_the_callers_limit(service, first_stage, kept) -> None:
    from app.modules.retrieval.context.evidence import EvidencePlan

    plan = VectorNarrowing(key="connectorIds", values=["c1"], chunks=[["c1"], ["c2"]])
    extra = {} if first_stage is None else {"evidencePlan": EvidencePlan(
        query="q", language="en", first_stage=first_stage, rerank_top_n=None, keep_max=None, evidence_tokens=None,
    )}

    async def once(*a: object, _narrowing: VectorNarrowing | None = None, _chunk_sink: dict | None = None, **k: object) -> dict:
        if _chunk_sink is not None:
            _chunk_sink["narrowing"] = plan
        chunk = "c1" if _narrowing is None else _narrowing.values[0]
        return _answer([_hit(f"{chunk}-p{i}", 1.0 - i / 100, f"{chunk}-r{i}") for i in range(15)], **extra)

    service._search_with_filters_once = once
    out = await service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", limit=20)
    assert len(out["searchResults"]) == kept


@pytest.mark.usefixtures("container_filter_off")
@pytest.mark.asyncio
async def test_on_the_record_id_route_a_narrowing_that_shares_no_readable_record_is_an_empty_answer(service, mock_graph_provider) -> None:
    """The user reads records, the narrowing (a tag, a collection) names others: a search that matched nothing, as on the container
    route. Not "no documents are available to you", which tells them to upload files."""
    mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"v9": "r9"})
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=RECORDS)):
        result = await _search(service)
    assert (result["status"], result["status_code"]) == (Status.EMPTY_RESPONSE.value, 200)
    assert result["message"] == mod.NO_RELEVANT_DOCUMENTS_MESSAGE
    assert result["searchResults"] == []


@pytest.mark.usefixtures("container_filter_off")
@pytest.mark.asyncio
async def test_on_the_record_id_route_a_user_who_reads_nothing_still_hears_so(service, mock_graph_provider) -> None:
    mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={})
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=RECORDS)):
        result = await _search(service)
    assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value


@pytest.mark.usefixtures("container_filter_on")
@pytest.mark.asyncio
async def test_on_the_container_route_the_same_narrowing_is_an_empty_answer(service, mock_graph_provider) -> None:
    mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"v9": "r9"})
    with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=RECORDS)):
        result = await _search(service)
    mock_graph_provider.get_accessible_containers.assert_awaited()
    assert (result["status"], result["status_code"]) == (Status.EMPTY_RESPONSE.value, 200)
