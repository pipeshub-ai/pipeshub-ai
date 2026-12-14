"""What each mode allows: cloud is exactly today's behaviour, Private modes are local-only, and how policies meet."""

from __future__ import annotations

import json
import re
from dataclasses import replace

import pytest

from app.ai_mode.contract import CONTRACT_PATH, load_contract
from app.ai_mode.policy import (
    apply_overrides,
    meet,
    policy_from_json,
    policy_hash,
    policy_to_json,
)

ALL_SIDE_CALLS = {"compaction", "concept", "critics", "expansion", "grep", "intent", "planner", "rewrite", "verifier"}


def test_cloud_is_todays_behaviour_in_every_field() -> None:
    policy = load_contract().policy("cloud")
    assert policy_to_json(policy) == {
        "mode": "cloud",
        "locality": "any",
        "builtAgents": True,
        "agentChatMode": "agent",
        "sideCalls": sorted(ALL_SIDE_CALLS),
        "webSearchDefault": True,
        "indexing": {
            "classify": True,
            "imageDescription": True,
            "knowledge": True,
            "ner": True,
            "relations": True,
            "tableLlm": True,
        },
        "promptProfile": "standard",
        # null: the current default, untouched.
        "retrieval": {"rerankTopN": None, "keepMax": None, "sparseList": False},
        "rerankerClass": "admin",
        "ocrClass": "admin",
        "reasoning": "admin",
    }


@pytest.mark.parametrize("mode", ["cpu", "gpu_small", "gpu_large"])
def test_every_private_mode_is_local_only_and_off_the_web_by_default(mode: str) -> None:
    contract = load_contract()
    policy = contract.policy(mode)  # type: ignore[arg-type]
    assert contract.is_private(mode)
    assert policy.local_only
    assert policy.web_search_default is False
    assert contract.modes[mode]["requires"] == ["llm", "embedding"]


def test_cpu_refuses_built_agents_and_side_calls() -> None:
    policy = load_contract().policy("cpu")
    assert (policy.built_agents, policy.agent_chat_mode, policy.side_calls) == (False, "quick", frozenset())


_BUDGET = re.compile(r"token|slot|thread|max_?tokens|ctx|context", re.IGNORECASE)


def _keys(value: object) -> list[str]:
    if isinstance(value, dict):
        return [key for k, v in value.items() for key in (k, *_keys(v))]
    if isinstance(value, list):
        return [key for item in value for key in _keys(item)]
    return []


def test_the_contract_holds_no_token_slot_or_thread_budget() -> None:
    raw = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    budgets = [key for key in _keys({k: v for k, v in raw.items() if k != "description"}) if _BUDGET.search(key)]
    assert budgets == []


def test_policy_json_round_trips() -> None:
    contract = load_contract()
    for mode in contract.modes:
        policy = contract.policy(mode)  # type: ignore[arg-type]
        assert policy_from_json(mode, policy_to_json(policy)) == policy  # type: ignore[arg-type]


def test_overrides_apply_where_their_mode_scope_allows() -> None:
    contract = load_contract()
    cpu, dropped = apply_overrides(
        contract.policy("cpu"), {"webSearch": True, "agentChatMode": "agent", "indexing.classify": True}, contract
    )
    assert (cpu.web_search_default, cpu.agent_chat_mode, cpu.indexing.classify, dropped) == (True, "agent", True, ())
    cloud, dropped = apply_overrides(contract.policy("cloud"), {"agentChatMode": "quick", "reasoning": "off"}, contract)
    assert cloud == contract.policy("cloud")
    assert dropped == ("agentChatMode", "reasoning")  # Private-only keys


@pytest.mark.parametrize(("key", "value"), [("webSearch", True), ("promptProfile", "standard"), ("rerankTopN", 8), ("keepMax", 5)])
def test_settings_only_private_modes_read_are_dropped_in_cloud(key: str, value: object) -> None:
    contract = load_contract()
    cloud, dropped = apply_overrides(contract.policy("cloud"), {key: value}, contract)
    assert (cloud, dropped) == (contract.policy("cloud"), (key,))
    cpu, dropped = apply_overrides(contract.policy("cpu"), {key: value}, contract)
    assert dropped == () and cpu != contract.policy("cpu")


@pytest.mark.parametrize(
    "overrides",
    [{"rerankTopN": 201}, {"keepMax": 0}, {"keepMax": True}, {"webSearch": "yes"}, {"promptProfile": "tiny"}, {"x": 1}],
)
def test_bad_overrides_are_dropped_not_fatal(overrides: dict[str, object]) -> None:
    contract = load_contract()
    policy, dropped = apply_overrides(contract.policy("gpu_small"), overrides, contract)
    assert policy == contract.policy("gpu_small")
    assert dropped == tuple(overrides)


def test_the_policy_hash_changes_with_any_field() -> None:
    contract = load_contract()
    cpu = contract.policy("cpu")
    assert policy_hash(cpu) != policy_hash(replace(cpu, web_search_default=True))
    assert policy_hash(cpu) == policy_hash(contract.policy("cpu"))


# --- meet(pinned, live) --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pinned", "live"),
    [("cloud", "cpu"), ("cpu", "cloud"), ("gpu_large", "cloud"), ("cloud", "gpu_small"), ("cpu", "gpu_large")],
)
def test_meet_is_local_only_if_either_side_is(pinned: str, live: str) -> None:
    contract = load_contract()
    met = meet(contract.policy(pinned), contract.policy(live))  # type: ignore[arg-type]
    assert met.locality == "local_only"
    assert contract.is_private(met.mode)


def test_meet_of_two_cloud_policies_is_cloud() -> None:
    contract = load_contract()
    assert meet(contract.policy("cloud"), contract.policy("cloud")) == contract.policy("cloud")


def test_meet_allows_agents_and_side_calls_only_where_both_do() -> None:
    contract = load_contract()
    met = meet(contract.policy("gpu_large"), contract.policy("cloud"))
    assert met.built_agents is True
    assert met.side_calls == contract.policy("gpu_large").side_calls
    assert met.prompt_profile == "standard"
    met = meet(contract.policy("cloud"), contract.policy("cpu"))
    assert (met.built_agents, met.agent_chat_mode, met.side_calls) == (False, "quick", frozenset())
    assert met.prompt_profile == "compact"
    assert not any(vars(met.indexing).values())


def test_meet_follows_the_live_policy_for_how_calls_are_made() -> None:
    contract = load_contract()
    met = meet(contract.policy("cpu"), contract.policy("gpu_large"))
    live = contract.policy("gpu_large")
    assert (met.reranker_class, met.ocr_class, met.reasoning, met.retrieval) == (
        live.reranker_class,
        live.ocr_class,
        live.reasoning,
        live.retrieval,
    )
