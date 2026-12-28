"""Declared section order and volatility for `PipesHubPromptBuilder`.

This module is the single source of truth for:
1. What named sections the builder produces.
2. Their order (stable-first, operative-content-last within each band).
3. Their volatility band — which determines the Anthropic cache split.

Three bands, ordered stable-first so the cache breakpoint sits just before
the first turn-volatile byte:

  Band A (STATIC)      — invariant for a given agent; never changes.
  Band B (CONV)        — stable within a conversation; grows on `fetch_tools`
                         or when `dynamic_fetch_full_record` is first granted,
                         but is otherwise unchanged across turns.
  Band C (TURN)        — changes per turn (time, follow-up context, attachments,
                         hook-injected extra sections).

`build()` renders all three bands joined by double-newlines.  `build_blocks()`
returns `(stable_block, volatile_block)` where:
  stable_block  = Band A + Band B joined
  volatile_block = Band C joined (may be empty string)

Anthropic puts `cache_control` on `stable_block` only, leaving `volatile_block`
uncached — so the ~85% of the prompt that doesn't change per turn is read from
cache at 10% of fresh-token cost on turns 2..N and on every follow-up message.
"""
from __future__ import annotations

from enum import StrEnum


class Volatility(StrEnum):
    STATIC = "static"
    CONV = "conv"
    TURN = "turn"


#: ``tool_state``: every part of the system prompt the request's model was given so far, as the builder reported it. A part
#: whose words this time came from somewhere else is reported under another name (``given_part``).
PROMPT_PARTS_STATE = "prompt_parts"

#: The parts that bring the model nothing whose source a saved skill would have to name: fixed text, the organization's
#: own settings, the person and the time, what the asker wrote, and what is counted where it is shown (skills, the
#: records an upfront search found). A part that is not here, a new one too, is not known.
SOURCE_FREE_PARTS: frozenset[str] = frozenset({
    "identity", "agent_instructions", "custom_instructions", "operating_rules", "response_language", "response_format",
    "citation_rules", "turn_citation_rules", "finding_information", "exact_numbers", "deep_research", "code_execution",
    "code_navigation", "available_tools", "preloaded_tools", "knowledge_sources", "capability_summary", "user_context",
    "answer_confidence", "worked_traces", "time_context", "output_language", "period_summary", "code_task",
    # The asker's words, and what the intent call made of them, of the earlier turns and of parts that are reported
    # themselves.
    "current_request", "request_interpretation", "goal_brief",
    "skills_overview", "preloaded_skills", "request_context",
})


def given_part(name: str) -> str:
    """How a part of `SOURCE_FREE_PARTS` is reported when its words are not the platform's own this time."""
    return f"{name}:given"


#: Ordered (name, volatility) pairs.  `build()` renders sections in this order;
#: `build_blocks()` splits at the first TURN section.
PIPESHUB_SECTION_ORDER: tuple[tuple[str, Volatility], ...] = (
    # ── Band A — static ──────────────────────────────────────────────────────
    ("identity",                   Volatility.STATIC),
    ("agent_instructions",         Volatility.STATIC),
    # Author-set instructions from a linked Project (Node ProjectService) —
    # set for any conversation (Chat Assistant, Universal Agent Mode, or a
    # real Agent Builder agent) that is linked to a project.
    ("project_instructions",       Volatility.STATIC),
    # Org-level "Custom Instructions" (workspace settings), mode-resolved by
    # `chat_modes.setup` — Chat Assistant only, never set for Agent Builder.
    ("custom_instructions",        Volatility.STATIC),
    ("operating_rules",            Volatility.STATIC),
    # Org-wide answer language chosen in Labs; absent when none is set.
    ("response_language",          Volatility.STATIC),
    ("response_format",            Volatility.STATIC),
    ("base_system_prompt",         Volatility.STATIC),
    ("citation_rules",             Volatility.STATIC),
    # The one source-precedence section (replaces web_search_rules,
    # internal_knowledge_first, full_record_policy, hybrid_strategy, and
    # tool_selection_strategy — see `_build_finding_information`).
    ("finding_information",        Volatility.STATIC),
    # When to reach for the calculator instead of mental arithmetic; depends
    # only on the grant and disclosure, so it is fixed for the request.
    ("exact_numbers",              Volatility.STATIC),
    # How to research when the person turned deep research on; absent otherwise.
    ("deep_research",              Volatility.STATIC),
    ("code_execution",             Volatility.STATIC),
    # ── Band B — conversation-stable ─────────────────────────────────────────
    # `available_tools` grows when fetch_tools loads new toolsets; everything
    # before it in Band A still caches even if this block invalidates.
    ("available_tools",            Volatility.CONV),
    # Appears mid-run on the same event that grows `available_tools` (a
    # `fetch_tools` call or the CODE_FILE unlock), so it belongs in the block
    # that already invalidates then rather than in byte-stable Band A.
    ("code_navigation",            Volatility.CONV),
    # Repo-shipped CLAUDE.md / AGENTS.md for the code this conversation
    # retrieved, resolved by the `repo_instructions` hook. CONV, not STATIC:
    # it appears on the same event as `code_navigation` above and is then
    # byte-stable for the rest of the conversation.
    # ("repo_instructions",          Volatility.CONV),
    ("knowledge_sources",          Volatility.CONV),
    ("capability_summary",         Volatility.CONV),
    ("conversation_rules",         Volatility.CONV),
    ("user_context",               Volatility.CONV),
    ("answer_confidence",          Volatility.CONV),
    # Worked examples — injected for SMALL and MID tiers only; omitted for
    # FRONTIER where the function schemas are sufficient scaffolding.
    ("worked_traces",              Volatility.CONV),
    # Last Band B section, deliberately: `preloaded_skills` (the first Band
    # C section below) is this turn's "here's the one that actually
    # matched" follow-up to this catalog — keeping any other CONV section
    # between them would put unrelated content in the way of a reader
    # connecting the two.
    ("skills_overview",            Volatility.CONV),
    # ── Band C — turn-volatile ────────────────────────────────────────────────
    # Adjacent to `skills_overview` above (see its comment) — written by the
    # `skill_preloading` PRE_AGENT middleware, never by this builder.
    ("preloaded_skills",           Volatility.TURN),
    # Same relationship to `available_tools` (Band B) that `preloaded_skills`
    # has to `skills_overview` — written by the `tool_preloading` middleware.
    ("preloaded_tools",            Volatility.TURN),
    # The person's words for this turn, verbatim: a second copy of the current
    # request that no compaction of the message list can drop.
    ("current_request",            Volatility.TURN),
    # The intent step's reading of the request, when one ran (never the
    # current user message, which stays the person's own words).
    ("request_interpretation",     Volatility.TURN),
    # The router's requirements, success criteria and gaps for this question.
    ("goal_brief",                 Volatility.TURN),
    ("time_context",               Volatility.TURN),
    # G-52: the person's answer language, from their locale; beside the time so the cached prefix never holds it.
    ("output_language",            Volatility.TURN),
    ("request_context",            Volatility.TURN),
    ("sender_context",             Volatility.TURN),
    # Per request: a client can send a different entity filter on every turn.
    ("entity_filter",              Volatility.TURN),
    ("attachments",                Volatility.TURN),
    # Citation rules for an agent that cites only what a question brought
    # (retrieved results, attachments); see `citation_rules` above otherwise.
    ("turn_citation_rules",        Volatility.TURN),
    ("extra_sections",             Volatility.TURN),
)

#: The set of section names whose content changes on every turn.
#: Used by `build_blocks()` to partition stable vs. volatile.
TURN_VOLATILE_NAMES: frozenset[str] = frozenset(
    name for name, v in PIPESHUB_SECTION_ORDER if v == Volatility.TURN
)

#: All declared section names in order — for test assertions.
SECTION_NAMES: tuple[str, ...] = tuple(name for name, _ in PIPESHUB_SECTION_ORDER)
