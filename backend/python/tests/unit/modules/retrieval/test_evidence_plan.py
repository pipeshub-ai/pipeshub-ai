"""What each AI mode asks of retrieval, and that cloud (or no mode) changes nothing."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.contract import load_contract
from app.ai_mode.resolver import ResolvedMode
from app.modules.reranker.factory import reranker_for_class
from app.modules.retrieval.evidence_plan import (
    FIRST_STAGE_PASSAGES,
    evidence_plan_for,
    query_language,
)
from tests.unit.modules.retrieval.test_evidence_permission_order import _points
from tests.unit.modules.retrieval.test_narrow_access_fallback import (  # noqa: F401 - _isolated is an autouse fixture
    ORG,
    _Access,
    _FakeStore,
    _graph,
    _isolated,
    _service,
)


def _resolved(mode: str) -> ResolvedMode:
    contract = load_contract()
    return ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {})


def _rerankers(cls: str) -> Any:  # noqa: ANN401
    return reranker_for_class(cls, config_service=object())


@pytest.mark.parametrize(
    ("query", "language"),
    [("what causes the tides in the ocean", "en"), ("Was verursacht die Gezeiten im Meer?", "de"),
     ("ज्वार का कारण क्या है", "hi"), ("ok", "und"), ("42?", "und")],
)
def test_query_language(query: str, language: str) -> None:
    assert query_language(query) == language


async def test_cloud_has_no_plan() -> None:
    assert await evidence_plan_for(_resolved("cloud"), "what causes tides", reranker_for=_rerankers) is None


async def test_cpu_reranks_english_with_the_small_reranker_within_the_evidence_budget() -> None:
    plan = await evidence_plan_for(_resolved("cpu"), "what causes the tides in the ocean", reranker_for=_rerankers)
    assert plan is not None
    assert plan.first_stage == FIRST_STAGE_PASSAGES == plan.search_limit
    assert plan.rerank_top_n == 16 and plan.keep_max is None
    assert plan.evidence_tokens == 1_200
    assert plan.reranker is not None and plan.reranker.model_name == "cross-encoder/ettin-reranker-32m-v1"
    assert plan.floor is not None
    assert plan.rerank_timeout_s == STARTING_BUDGETS["cpu"].rerank_timeout_s


async def test_the_rerank_ceiling_comes_from_the_mode_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from app.ai_mode.budget import TUNING_ENV

    monkeypatch.setenv(TUNING_ENV, json.dumps({"cpu": {"rerank_timeout_s": 1.2}}))
    plan = await evidence_plan_for(_resolved("cpu"), "what causes the tides in the ocean", reranker_for=_rerankers)
    assert plan is not None and plan.rerank_timeout_s == 1.2


async def test_cpu_does_not_rerank_other_languages() -> None:
    plan = await evidence_plan_for(_resolved("cpu"), "Was verursacht die Gezeiten im Meer?", reranker_for=_rerankers)
    assert plan is not None and plan.language == "de"
    assert plan.reranker is None and plan.floor is None
    assert plan.evidence_tokens == 1_200


async def test_gpu_modes_cut_but_have_no_reranker_in_this_build() -> None:
    small = await evidence_plan_for(_resolved("gpu_small"), "what causes tides", reranker_for=_rerankers)
    assert small is not None and small.reranker is None
    assert (small.rerank_top_n, small.keep_max, small.evidence_tokens) == (50, 8, 6_000)
    large = await evidence_plan_for(_resolved("gpu_large"), "what causes tides", reranker_for=_rerankers)
    assert large is not None and large.evidence_tokens is None and large.keep_max == 12


class _Resolver:
    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.calls = 0

    async def resolve_for_chat(self, org_id: str) -> ResolvedMode:
        self.calls += 1
        return _resolved(self.mode)


def _cloud_service(resolver: _Resolver) -> Any:  # noqa: ANN401
    readable = {f"r{i}" for i in range(60)}
    service = _service(_FakeStore(_points(60, 3)), _graph(_Access(readable, readable)))
    service._ai_mode_resolver = resolver
    return service


async def test_a_search_without_evidence_for_never_reads_the_mode() -> None:
    resolver = _Resolver("cpu")
    response = await _cloud_service(resolver).search_with_filters(["q"], "alice", ORG, limit=10)
    assert resolver.calls == 0
    assert "evidencePlan" not in response
    assert len(response["searchResults"]) == 10


async def test_in_cloud_the_chat_search_returns_exactly_what_it_returned_before() -> None:
    resolver = _Resolver("cloud")
    before = await _cloud_service(_Resolver("cloud")).search_with_filters(["q"], "alice", ORG, limit=10)
    after = await _cloud_service(resolver).search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    assert resolver.calls == 1
    assert after == before


async def test_in_cpu_mode_the_chat_search_fills_the_first_stage_and_carries_the_plan() -> None:
    response = await _cloud_service(_Resolver("cpu")).search_with_filters(
        ["q"], "alice", ORG, limit=10, evidence_for="what causes the tides",
    )
    assert response["evidencePlan"].reranker is not None
    assert len(response["searchResults"]) == FIRST_STAGE_PASSAGES


async def test_a_mode_that_cannot_be_read_fails_the_search_and_sends_nothing() -> None:
    from app.ai_mode.errors import AiModeUnavailable

    resolver = AsyncMock()
    resolver.resolve_for_chat = AsyncMock(side_effect=AiModeUnavailable("transient"))
    service = _cloud_service(_Resolver("cpu"))
    service._ai_mode_resolver = resolver
    response = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="what causes tides")
    assert response.get("searchResults", []) == []
    assert response["status_code"] >= 500


# The standard mode's optional rerank: a plan only with a service named by the deployment and the Labs flag on.
def _hosted_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERANKER_URL", "https://rerank.example/v2/rerank")
    monkeypatch.setenv("RERANKER_MODEL", "rerank-v3.5")


def _flag(service: Any, value: object) -> None:  # noqa: ANN401
    """The Labs settings the service reads: ``ENABLE_SEARCH_RERANK`` saved as ``value`` (None: never saved)."""
    from unittest.mock import MagicMock

    from app.services.featureflag.platform_settings import PLATFORM_SETTINGS_KEY

    flags = {} if value is None else {"ENABLE_SEARCH_RERANK": value}

    async def get_config(key: str, default: object = None, **_: object) -> object:
        return {"featureFlags": flags} if key == PLATFORM_SETTINGS_KEY else MagicMock()

    service.config_service.get_config = get_config


@pytest.mark.parametrize("saved", [None, False], ids=["never-saved", "off"])
async def test_in_cloud_with_the_flag_off_a_configured_service_changes_nothing(monkeypatch: pytest.MonkeyPatch, saved) -> None:
    before = await _cloud_service(_Resolver("cloud")).search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    _hosted_env(monkeypatch)
    service = _cloud_service(_Resolver("cloud"))
    _flag(service, saved)
    after = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    assert after == before and "evidencePlan" not in after
    assert len(after["searchResults"]) == 10


async def test_a_caller_that_will_not_use_the_hosted_plan_gets_none_and_only_what_it_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = await _cloud_service(_Resolver("cloud")).search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    _hosted_env(monkeypatch)
    service = _cloud_service(_Resolver("cloud"))
    _flag(service, True)
    after = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q", hosted_rerank=False)
    assert after == before and "evidencePlan" not in after
    assert len(after["searchResults"]) == 10


async def test_in_cloud_with_the_flag_on_but_no_service_named_nothing_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("RERANKER_URL", "RERANKER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    before = await _cloud_service(_Resolver("cloud")).search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    service = _cloud_service(_Resolver("cloud"))
    _flag(service, True)
    service.config_service.get_config = AsyncMock(side_effect=AssertionError("no service is named: the flag is not read"))
    after = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    assert after == before and "evidencePlan" not in after


@pytest.mark.parametrize("query", ["what causes the tides", "Was verursacht die Gezeiten im Meer?"], ids=["en", "de"])
async def test_in_cloud_with_the_flag_on_and_a_service_named_the_search_fills_the_first_stage_for_the_callers_count(
    monkeypatch: pytest.MonkeyPatch, query: str,
) -> None:
    _hosted_env(monkeypatch)
    service = _cloud_service(_Resolver("cloud"))
    _flag(service, True)
    response = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for=query)
    plan = response["evidencePlan"]
    assert plan.hosted and plan.reranker is not None and plan.reranker.model_name == "rerank-v3.5"
    assert (plan.first_stage, plan.keep_max) == (FIRST_STAGE_PASSAGES, 10)
    # None of a Private mode's cuts.
    assert (plan.rerank_top_n, plan.evidence_tokens, plan.floor) == (None, None, None)
    assert len(response["searchResults"]) == FIRST_STAGE_PASSAGES
    # A search that is not the chat path's stays as it was.
    plain = await service.search_with_filters(["q"], "alice", ORG, limit=10)
    assert "evidencePlan" not in plain and len(plain["searchResults"]) == 10


async def test_a_caller_that_asks_for_more_than_the_first_stage_keeps_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    _hosted_env(monkeypatch)
    service = _cloud_service(_Resolver("cloud"))
    _flag(service, True)
    response = await service.search_with_filters(["q"], "alice", ORG, limit=55, evidence_for="q")
    assert (response["evidencePlan"].first_stage, response["evidencePlan"].keep_max) == (55, 55)
    assert len(response["searchResults"]) == 55


async def test_a_private_mode_keeps_its_own_plan_and_never_gets_the_hosted_reranker(monkeypatch: pytest.MonkeyPatch) -> None:
    _hosted_env(monkeypatch)
    for query in ("what causes the tides in the ocean", "Was verursacht die Gezeiten im Meer?"):
        service = _cloud_service(_Resolver("cpu"))
        _flag(service, True)
        service.config_service.get_config = AsyncMock(side_effect=AssertionError("a Private mode reads no rerank flag"))
        before = await evidence_plan_for(_resolved("cpu"), query, reranker_for=_rerankers)
        plan = (await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for=query))["evidencePlan"]
        assert not plan.hosted
        assert (plan.rerank_top_n, plan.keep_max, plan.evidence_tokens, plan.floor) == (
            before.rerank_top_n, before.keep_max, before.evidence_tokens, before.floor,
        )
        assert plan.reranker is None or plan.reranker.model_name == "cross-encoder/ettin-reranker-32m-v1"


async def test_settings_that_cannot_be_read_leave_the_search_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    _hosted_env(monkeypatch)
    service = _cloud_service(_Resolver("cloud"))
    service.config_service.get_config = AsyncMock(side_effect=ConnectionError("kv down"))
    response = await service.search_with_filters(["q"], "alice", ORG, limit=10, evidence_for="q")
    assert "evidencePlan" not in response and len(response["searchResults"]) == 10
