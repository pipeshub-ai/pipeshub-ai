"""Prompt size regression guard.

`test_prompt_invariants.py` already pins one fixture's char ceiling; this
file tracks ALL fixture configurations across both tiers so a future change
that re-inflates any of them fails loudly here rather than being noticed only
in production token costs.

Two sets of ceilings are tracked:

``_MID_CHAR_CEILINGS``
    Default (UNKNOWN_PROFILE → MID tier) — includes worked traces.  These
    grew by ~1 900 chars compared to the pre-Phase-9 values when Phase 9 added
    the ``worked_traces`` section for SMALL and MID tiers.

``_FRONTIER_CHAR_CEILINGS``
    Anthropic/200 k context → FRONTIER tier — no worked traces.  These are
    set from the post-Phase-9 measured sizes (which are *smaller* than the
    pre-Phase-9 MID sizes because earlier phases trimmed duplicate/dead prose).
    The FRONTIER assertion guards that Phase 9 did not inflate the terse prompt.
"""

from __future__ import annotations

import pytest

from tests.unit.agents.adapter.test_prompt_invariants import (
    _FIXTURES,
    _build_registry_for_fixture,
    _tool_names_for_fixture,
    build_prompt_for_fixture,
)
from app.agent_loop_lib.agent.spec import AgentSpec, ModelSpec
from app.agent_loop_lib.core.types import Goal
from app.agent_loop_lib.runtime.runtime import AgentRuntime
from app.agents.agent_loop.context import AgentContext
from app.agents.agent_loop.prompt_builder import PipesHubPromptBuilder
from unittest.mock import MagicMock


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_frontier_prompt(fixture_name: str) -> str:
    """Build a prompt using an anthropic/200k context (FRONTIER tier → no traces)."""
    fx = _FIXTURES[fixture_name]
    ctx = AgentContext(
        org_id="org-test",
        user_id="user-test",
        user_email="test@example.com",
        user_info={"userId": "user-test", "orgId": "org-test"},
        org_info={"name": "TestOrg"},
        logger=MagicMock(),
        retrieval_service=MagicMock(),
        graph_provider=MagicMock(),
        config_service=MagicMock(),
        has_knowledge=fx.get("has_knowledge", False),
        agent_knowledge=fx.get("agent_knowledge"),
        agent_toolsets=fx.get("agent_toolsets", []),
        web_search_config=fx.get("web_search_config"),
        # Force FRONTIER: anthropic + 200k context window.
        llm_provider="anthropic",
        context_length=200_000,
    )
    ctx.tool_state.update({
        "agent_knowledge": fx.get("agent_knowledge") or [],
        "has_knowledge": fx.get("has_knowledge", False),
        "available_connectors": fx.get("available_connectors", []),
        "web_search_config": fx.get("web_search_config"),
        "agent_toolsets": fx.get("agent_toolsets") or [],
    })
    tool_names = _tool_names_for_fixture(fx)
    spec = AgentSpec(
        name="test-agent",
        system_prompt="BASE_REACT_PROMPT",
        tool_names=tool_names,
        tool_disclosure=fx.get("tool_disclosure", "eager"),
        pinned_toolsets=fx.get("pinned_toolsets", []),
        model=ModelSpec(provider="scripted", model="scripted-model"),
    )
    runtime = AgentRuntime(tool_registry=_build_registry_for_fixture(fx))
    return PipesHubPromptBuilder(ctx).build(spec, runtime, Goal(description="test query"), [], {})


# ---------------------------------------------------------------------------
# MID-tier ceilings (default UNKNOWN_PROFILE → MID, includes worked traces)
#
# Re-measured after the entity tools were cut to search_entities +
# find_records_by_entity and the "Entities" paragraph in `source_catalog.py`
# shrank to ~500 chars (rendered only when search_entities is granted). Only
# fixtures with `has_knowledge=True` changed. Baseline sizes / ceilings with
# ~10% headroom:
#   no_sources:             7,520 →  7,900  (unaffected: no knowledge sources)
#   kb_only:               12,607 → 13,900
#   kb_plus_3_apps:        12,816 → 14,100  (also checked in test_prompt_invariants.py)
#   duplicate_apps:        12,853 → 14,150
#   web_search_mode:       10,189 → 10,850  (unchanged ceiling)
#   kb_plus_service_tools: 13,262 → 14,600
#   run_code_no_web:        8,720 →  9,200  (unaffected: no knowledge sources)
#   composed_agents:       13,541 → 14,900
#   service_only:           8,280 →  8,750  (unaffected: no knowledge sources)
#   lazy_with_pinned:      14,504 → 16,000
#   kb_with_full_record:   13,727 → 15,100
#   kb_with_calculator:    13,238 → 14,550  (kb_only plus "## Exact Numbers")
#   lazy_with_calculator:  15,165 → 16,700
# ---------------------------------------------------------------------------
#
# The always-on rule for sources that disagree (in Citation Rules, +376 chars;
# a second, shorter copy left Finding Information) pushed the fixtures with
# the least headroom over; measured and moved:
#   kb_with_full_record:   15,275 → 16,000  (FRONTIER 12,537 → 13,100)
#   web_search_mode:       11,044 → 11,550  (FRONTIER  8,306 →  8,650)
#   *_codegraph FRONTIER:  12,866 → 13,400
# An agent with only connector or MCP tools now gets that rule on its own
# ("## Sources That Disagree", +402 chars), since it has no Citation Rules:
#   service_only:           9,133 →  9,500  (FRONTIER 6,395 → 6,650)
# ---------------------------------------------------------------------------
_MID_CHAR_CEILINGS: dict[str, int] = {
    "no_sources":            7_900,
    "kb_only":              13_900,
    "kb_plus_3_apps":       14_100,
    "duplicate_apps":       14_150,
    "web_search_mode":      11_550,
    # With the disagreeing-sources rule and the rule on who a write goes to: 14,620.
    "kb_plus_service_tools": 14_750,
    "run_code_no_web":       9_200,
    "composed_agents":      14_900,
    # 8,732 on main, plus 25 for the "Today (UTC): <date>" line a request that gives no time gets, plus the
    # disagreeing-sources section (see above), plus 237 for the rule on who a write goes to.
    "service_only":          9_750,
    "lazy_with_pinned":     16_000,
    "kb_with_full_record":  16_000,
    # Code knowledge graph fixtures: these carry the gated "Navigating Code"
    # section, which only renders when a codegraph tool is callable, so they
    # sit above the rest. Measured 16,891 / 14,488 on main → ~7% / ~5% headroom.
    # The find_records_by_person routing line (+153 chars) took them to
    # 18,026 / 15,205; the other knowledge fixtures still fit their ceilings.
    # 15,720 with main's search-again and citation link rules plus the disagreeing-sources rule.
    # 18,820 with the rule that names where the server already searched the call text (and the
    # search-again rule shortened to make room).
    "lazy_with_bound_codegraph":      18_950,
    "lazy_with_pinned_and_codegraph": 16_150,
    "kb_with_calculator":   14_550,
    "lazy_with_calculator": 16_700,
    # R36LIVE-FU-2: lazy_with_pinned's knowledge plus two attached MCP servers,
    # named in Finding Information and listed as toolsets. Measured 16,086.
    # With the disagreeing-sources rule and the rule on who a write goes to: 17,081.
    "lazy_with_attached_server": 17_200,
}

# ---------------------------------------------------------------------------
# FRONTIER-tier ceilings (anthropic/200k → FRONTIER, no worked traces)
#
# Re-measured for the same reason as `_MID_CHAR_CEILINGS` above (the
# "Entities" paragraph is tier-independent). `no_sources`, `run_code_no_web`,
# `service_only` and `web_search_mode` keep their ceilings.
#
# Baseline sizes / ceilings with ~10% headroom:
#   no_sources:            4,926 →  5,050
#   kb_only:              10,013 → 11,050
#   kb_plus_3_apps:       10,222 → 11,250
#   duplicate_apps:       10,259 → 11,300
#   web_search_mode:       7,595 →  8,000
#   kb_plus_service_tools: 10,668 → 11,750
#   run_code_no_web:       6,126 →  6,350
#   composed_agents:      10,947 → 12,050
#   service_only:          5,686 →  5,900
#   lazy_with_pinned:     11,910 → 13,100
#   kb_with_full_record:  11,133 → 12,250
#   kb_with_calculator:   10,644 → 11,700
#   lazy_with_calculator: 12,571 → 13,850
#
# The context-note rule (stable band) and the verbatim current-request anchor
# (turn band) add ~140 chars to every prompt; the two tightest ceilings moved:
#   no_sources:            5,063 →  5,200
#   service_only:          6,003 →  6,150
# ---------------------------------------------------------------------------
_FRONTIER_CHAR_CEILINGS: dict[str, int] = {
    "no_sources":            5_200,
    "kb_only":              11_050,
    "kb_plus_3_apps":       11_250,
    "duplicate_apps":       11_300,
    "web_search_mode":       8_650,
    # With the disagreeing-sources rule and the rule on who a write goes to: 11,882.
    "kb_plus_service_tools": 12_000,
    "run_code_no_web":       6_350,
    "composed_agents":      12_050,
    # With the rule on who a write goes to.
    "service_only":          6_800,
    "lazy_with_pinned":     13_100,
    # 12,276 on main with the search-again and citation link rules, plus this branch's disagreement rule.
    "kb_with_full_record":  13_250,
    # Both measured 11,894 on main (no worked traces, same gated section) → ~4%;
    # 12,467 with the find_records_by_person routing line → ~3%.
    "lazy_with_bound_codegraph":      13_400,
    "lazy_with_pinned_and_codegraph": 13_400,
    "kb_with_calculator":   11_700,
    "lazy_with_calculator": 13_850,
    # R36LIVE-FU-2: measured 12,769 (lazy_with_pinned 12,551).
    "lazy_with_attached_server": 13_400,
}


# ---------------------------------------------------------------------------
# Structural guards
# ---------------------------------------------------------------------------

def test_mid_ceilings_cover_every_fixture() -> None:
    """Guard against a new fixture being added without a matching MID ceiling."""
    assert set(_MID_CHAR_CEILINGS) == set(_FIXTURES)


def test_frontier_ceilings_cover_every_fixture() -> None:
    """Guard against a new fixture being added without a matching FRONTIER ceiling."""
    assert set(_FRONTIER_CHAR_CEILINGS) == set(_FIXTURES)


# ---------------------------------------------------------------------------
# MID-tier size tests (default tier; includes worked traces)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fixture_name", sorted(_FIXTURES))
def test_mid_prompt_stays_under_char_ceiling(fixture_name: str) -> None:
    prompt = build_prompt_for_fixture(fixture_name)
    ceiling = _MID_CHAR_CEILINGS[fixture_name]
    assert len(prompt) < ceiling, (
        f"[{fixture_name}/MID] prompt is {len(prompt)} chars; expected under {ceiling}. "
        "If this growth is intentional, trim elsewhere first or revisit the "
        "ceiling deliberately — don't just raise it to the new number."
    )


# ---------------------------------------------------------------------------
# FRONTIER-tier size tests (no traces; guards Phase 9 did not inflate terse path)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fixture_name", sorted(_FIXTURES))
def test_frontier_prompt_stays_under_char_ceiling(fixture_name: str) -> None:
    prompt = _build_frontier_prompt(fixture_name)
    ceiling = _FRONTIER_CHAR_CEILINGS[fixture_name]
    assert len(prompt) < ceiling, (
        f"[{fixture_name}/FRONTIER] prompt is {len(prompt)} chars; expected under {ceiling}. "
        "Phase 9 should not have grown the FRONTIER (no-traces) prompt path — "
        "check that worked_traces is gated on model_profile.inject_traces()."
    )


def test_frontier_prompt_has_no_worked_examples_header() -> None:
    """Phase 9 traces must not appear in any FRONTIER-tier prompt."""
    for fixture_name in _FIXTURES:
        prompt = _build_frontier_prompt(fixture_name)
        assert "## Worked Examples" not in prompt, (
            f"[{fixture_name}] FRONTIER prompt contains the worked traces section — "
            "inject_traces() must return False for the FRONTIER tier."
        )


def test_mid_prompt_has_worked_examples_header() -> None:
    """Phase 9 traces must appear in MID-tier prompts."""
    for fixture_name in _FIXTURES:
        prompt = build_prompt_for_fixture(fixture_name)
        assert "## Worked Examples" in prompt, (
            f"[{fixture_name}] MID prompt is missing the worked traces section — "
            "check prompt_builder.py's tier-gated injection."
        )
