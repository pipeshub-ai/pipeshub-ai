"""Every module reads the AI mode through the process's one resolver, and sizes calls with the endpoint's probe.

``app.ai_mode.runtime.shared_resolver`` is the resolver the model funnel and every request hook read: it carries the
endpoint clamp and one cache per configuration service. A second resolver would keep its own cache, so two readers in
one process could disagree about an org's mode after a change. ``budget_for`` without a probe gives the mode's
starting budget even when the local endpoint was probed smaller, so a call could ask for more than the server holds.

Two halves: the source has no other resolver and no unprobed budget, and each reader's budget follows a probed endpoint.
"""

from __future__ import annotations

import ast
import secrets
from pathlib import Path

import pytest

from app.ai_mode import cache_params, runtime
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.caps import CapsStore, EndpointCaps
from app.ai_mode.probe import budget_from_caps
from tests.support.ai_mode_world import ModeConfig

APP = Path(__file__).resolve().parents[3] / "app"
# The resolver's own module and the one place that builds the process's resolver.
RESOLVER_HOMES = {APP / "ai_mode" / "resolver.py", APP / "ai_mode" / "runtime.py"}

ENDPOINT = "http://llm.internal:8080/v1"
ENTRY = {
    "provider": "openAICompatible", "modelKey": "k1", "isDefault": True, "locality": "local",
    "configuration": {"endpoint": ENDPOINT, "model": "gemma", "apiKey": "server-key"},
}
# One slot of 3,000 tokens: smaller than the cpu mode's starting prompt budget of 4,000.
SMALL = EndpointCaps("llama_cpp", 3_000, 2, "gemma", "b1", 1e12)


def _calls(name: str) -> list[tuple[Path, ast.Call]]:
    found = []
    for path in APP.rglob("*.py"):
        source = path.read_text(encoding="utf-8-sig")
        if name not in source:
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
                if called == name:
                    found.append((path, node))
    return found


def test_no_module_builds_its_own_mode_resolver() -> None:
    others = [f"{p.relative_to(APP)}:{c.lineno}" for p, c in _calls("AiModeResolver") if p not in RESOLVER_HOMES]
    assert others == [], f"use app.ai_mode.runtime.shared_resolver(config_service): {others}"


def test_every_budget_outside_the_ai_mode_package_is_probed() -> None:
    unprobed = [
        f"{p.relative_to(APP)}:{c.lineno}"
        for p, c in _calls("budget_for")
        if APP / "ai_mode" not in p.parents and len(c.args) < 3 and not any(k.arg == "probe" for k in c.keywords)
    ]
    assert unprobed == [], f"pass CapsBudgetProbe(config_service) to budget_for: {unprobed}"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> ModeConfig:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()
    config = ModeConfig("cpu", ai_models={"llm": [ENTRY]})
    await CapsStore(config).put(ENDPOINT, SMALL)
    return config


def _probed_prompt() -> int:
    probed = budget_from_caps("cpu", SMALL)
    assert probed is not None and probed.max_prompt_tokens is not None
    start = STARTING_BUDGETS["cpu"].max_prompt_tokens
    assert start is not None and probed.max_prompt_tokens < start, "the probed endpoint must be the smaller one"
    return probed.max_prompt_tokens


async def test_the_chat_profile_reads_the_shared_resolver_and_the_probed_budget(world: ModeConfig) -> None:
    from app.agents.chat_modes import private_mode

    assert private_mode._resolver_for(world) is runtime.shared_resolver(world)
    profile = await private_mode.chat_profile(world, "org-1")
    assert profile.private
    assert profile.budget.max_prompt_tokens == _probed_prompt()


async def test_the_indexing_gate_reads_the_shared_resolver_and_the_probed_budget(world: ModeConfig) -> None:
    from app.modules.pipeline import ai_mode

    try:
        gate = ai_mode.install_indexing_gate(world)  # type: ignore[arg-type]
        assert gate.resolver is runtime.shared_resolver(world)
        mode = await gate.mode_for("org-1")
    finally:
        ai_mode.reset_indexing_gate()
    assert mode.private
    assert mode.budget.max_prompt_tokens == _probed_prompt()


async def test_retrieval_cuts_evidence_to_the_probed_budget(world: ModeConfig) -> None:
    from app.modules.retrieval.retrieval_service import RetrievalService

    service = object.__new__(RetrievalService)
    service.config_service = world
    service._ai_mode_resolver = None
    plan = await service.evidence_plan("org-1", "what causes the tides in the ocean")
    assert plan is not None
    probed = budget_from_caps("cpu", SMALL)
    assert probed is not None and probed.evidence_tokens is not None
    assert plan.evidence_tokens == min(STARTING_BUDGETS["cpu"].evidence_tokens or 0, probed.evidence_tokens)
    assert service._ai_mode_resolver is runtime.shared_resolver(world)


def test_the_ocr_dispatch_and_the_parsing_service_take_the_shared_resolver() -> None:
    """Both build the resolver at start-up from the process's configuration service (source check: starting either
    service here would start its containers)."""
    for module in (APP / "containers" / "utils" / "utils.py", APP / "parsing_main.py"):
        assert "shared_resolver(config_service)" in module.read_text(encoding="utf-8"), module


async def test_the_retrieval_plan_without_a_probe_keeps_the_starting_budget() -> None:
    """The probe is what lowers it: the same plan with no probe answers the mode's starting values."""
    from app.ai_mode.contract import load_contract
    from app.ai_mode.resolver import ResolvedMode
    from app.modules.retrieval.evidence_plan import evidence_plan_for

    contract = load_contract()
    resolved = ResolvedMode("cpu", contract.policy("cpu"), "stored", False, None, contract.version, {})
    plan = await evidence_plan_for(resolved, "what causes the tides", reranker_for=lambda _: None)
    assert plan is not None and plan.evidence_tokens == STARTING_BUDGETS["cpu"].evidence_tokens

