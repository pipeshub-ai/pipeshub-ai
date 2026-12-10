"""The indexing gate: what an org's AI mode lets indexing do, and what an undecidable mode does.

Cloud and an unset mode gate nothing (the golden rule); a Private mode turns model-backed steps off and bounds the
ones it keeps; an undecidable mode refuses as ``app.ai_mode.errors.for_indexing`` says.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.ai_mode.budget import STARTING_BUDGETS, UNCHANGED
from app.ai_mode.errors import AiModeNotUnderstoodError
from app.ai_mode.resolver import AiModeResolver
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.modules.pipeline import ai_mode
from app.modules.pipeline.ai_mode import (
    CLASSIFY,
    IMAGE_DESCRIPTION,
    KNOWLEDGE,
    NER,
    RELATIONS,
    SITES,
    TABLE_LLM,
    IndexingModeGate,
    ai_mode_reason,
    indexing_allows,
    indexing_mode,
    install_indexing_gate,
    parse_ai_mode_reason,
)
from app.modules.pipeline.policy import DEFAULT_POLICY
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

ORG = "org-1"



@pytest.mark.parametrize("stored", ["no gate", None, "cloud"])
async def test_cloud_and_no_mode_gate_nothing(stored: str | None) -> None:
    if stored != "no gate":
        use_gate(FakeAiConfig(stored))
    mode = await indexing_mode(ORG)
    assert not mode.private
    assert all(mode.allows(site) for site in SITES)
    assert mode.off == ()
    assert mode.budget == UNCHANGED
    assert mode.pipeline_policy() == DEFAULT_POLICY
    for site in SITES:
        assert await indexing_allows(site, ORG)


async def test_private_modes_map_to_steps_and_budget() -> None:
    use_gate(FakeAiConfig("cpu"))
    cpu = await indexing_mode(ORG)
    assert cpu.private and cpu.mode == "cpu"
    assert cpu.off == tuple(sorted(SITES))
    assert cpu.budget == STARTING_BUDGETS["cpu"]
    policy = cpu.pipeline_policy()
    assert not policy.classification and not policy.named_entities
    assert policy.ai_mode_off == {"classify": CLASSIFY, "entities": NER}
    assert parse_ai_mode_reason(policy.skip_reason("classify")) == (CLASSIFY,)
    assert parse_ai_mode_reason(policy.skip_reason("entities")) == (NER,)
    assert policy.skip_reason("some-other-stage") == "not applicable to this record"

    use_gate(FakeAiConfig("gpu_small"))
    small = await indexing_mode(ORG)
    assert small.allows(CLASSIFY) and small.allows(TABLE_LLM)
    assert not any(small.allows(site) for site in (IMAGE_DESCRIPTION, KNOWLEDGE, NER, RELATIONS))
    assert small.budget == STARTING_BUDGETS["gpu_small"]
    assert small.pipeline_policy().classification
    assert small.pipeline_policy().ai_mode_off == {"entities": NER}


async def test_an_admin_override_turns_one_step_back_on() -> None:
    use_gate(FakeAiConfig("cpu", overrides={"indexing.tableLlm": True}))
    mode = await indexing_mode(ORG)
    assert mode.allows(TABLE_LLM)
    assert not mode.allows(CLASSIFY)


async def test_undecidable_mode_refuses_as_s1_defines() -> None:
    config = FakeAiConfig(None)
    config.fail = ConnectionError("store down")
    use_gate(config)
    with pytest.raises(AISettingsUnavailableError):
        await indexing_mode(ORG)

    use_gate(FakeAiConfig("a-mode-from-a-newer-release"))
    with pytest.raises(AiModeNotUnderstoodError):
        await indexing_mode(ORG)


async def test_dispatch_policy_never_raises() -> None:
    """Dispatch happens after the record is searchable: a settings blip there must not fail the record. The default
    policy dispatches the stage, and the worker decides with a fresh read before any model call."""
    config = FakeAiConfig(None)
    config.fail = ConnectionError("store down")
    gate = use_gate(config)
    assert await gate.dispatch_policy(ORG) == DEFAULT_POLICY
    use_gate(FakeAiConfig("a-mode-from-a-newer-release"))
    assert await ai_mode.installed_indexing_gate().dispatch_policy(ORG) == DEFAULT_POLICY


async def test_the_bound_org_is_used_when_none_is_given() -> None:
    from app.core.org_context import for_org

    use_gate(FakeAiConfig("cpu"))
    with for_org(ORG, job="test"):
        assert not await indexing_allows(TABLE_LLM)


async def test_without_an_org_only_a_private_deployment_floor_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    use_gate(FakeAiConfig("cpu"))
    monkeypatch.delenv("PIPESHUB_AI_MODE", raising=False)
    assert await indexing_allows(TABLE_LLM)
    monkeypatch.setenv("PIPESHUB_AI_MODE", "cpu")
    assert not await indexing_allows(TABLE_LLM)
    assert (await indexing_mode()).budget == STARTING_BUDGETS["cpu"]


def test_reason_round_trip() -> None:
    reason = ai_mode_reason([TABLE_LLM, IMAGE_DESCRIPTION])
    assert reason.startswith("ai_mode[image_description,table_llm]: ")
    assert parse_ai_mode_reason(reason) == (IMAGE_DESCRIPTION, TABLE_LLM)
    assert parse_ai_mode_reason("not applicable to this record") is None
    assert parse_ai_mode_reason(None) is None


def test_install_is_once_per_process() -> None:
    config: Any = FakeAiConfig(None)
    first = install_indexing_gate(config)
    assert install_indexing_gate(config) is first
    assert isinstance(first, IndexingModeGate)
    assert isinstance(first.resolver, AiModeResolver)


def test_every_indexing_service_installs_the_gate() -> None:
    """Indexing model calls run in the indexing, parsing and extraction services: each installs the gate when it
    starts, or that service would ignore the org's mode."""
    app = Path(__file__).resolve().parents[4] / "app"
    starters = {
        "indexing (pipeline runtime)": app / "containers" / "utils" / "utils.py",
        "parsing": app / "parsing_main.py",
        "extraction": app / "extraction_main.py",
    }
    for service, path in starters.items():
        assert "install_indexing_gate(" in path.read_text(encoding="utf-8"), f"{service} does not install the gate"
