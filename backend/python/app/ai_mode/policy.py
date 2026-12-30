"""What a mode allows (``ModePolicy``), the admin's overrides on top of it, and how two policies meet.

A policy holds only what is allowed. Budgets (tokens, slots, threads) belong to the endpoint that serves a model.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from harness_core.contracts.canonical_json import canonical_digest

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.ai_mode.contract import AiMode, Contract

logger = logging.getLogger(__name__)

Locality = Literal["any", "local_only"]
AgentChatMode = Literal["agent", "quick"]
PromptProfile = Literal["standard", "compact_plus", "compact"]
# Least to most compact: when two policies meet, the more compact profile wins.
_PROMPT_STRICTNESS: Final[tuple[PromptProfile, ...]] = ("standard", "compact_plus", "compact")


@dataclass(frozen=True)
class IndexingPolicy:
    classify: bool
    image_description: bool
    knowledge: bool
    ner: bool
    relations: bool
    table_llm: bool


@dataclass(frozen=True)
class RetrievalShape:
    """Counts, never tokens; ``None`` keeps the current default."""

    rerank_top_n: int | None
    keep_max: int | None
    sparse_list: bool


@dataclass(frozen=True)
class ModePolicy:
    mode: AiMode
    locality: Locality
    # Agent Builder agents, scheduled runs and MCP agents.
    built_agents: bool
    # How a chat in agent mode without an agent is served.
    agent_chat_mode: AgentChatMode
    side_calls: frozenset[str]
    web_search_default: bool
    indexing: IndexingPolicy
    prompt_profile: PromptProfile
    retrieval: RetrievalShape
    reranker_class: str
    ocr_class: str
    reasoning: str

    @property
    def local_only(self) -> bool:
        return self.locality == "local_only"


# The contract's camelCase names for the fields whose Python names differ.
_INDEXING_KEYS: Final = {
    "classify": "classify",
    "imageDescription": "image_description",
    "knowledge": "knowledge",
    "ner": "ner",
    "relations": "relations",
    "tableLlm": "table_llm",
}


def policy_from_json(mode: AiMode, policy: Mapping[str, Any]) -> ModePolicy:
    indexing = cast("Mapping[str, bool]", policy["indexing"])
    retrieval = cast("Mapping[str, Any]", policy["retrieval"])
    return ModePolicy(
        mode=mode,
        locality=policy["locality"],
        built_agents=bool(policy["builtAgents"]),
        agent_chat_mode=policy["agentChatMode"],
        side_calls=frozenset(policy["sideCalls"]),
        web_search_default=bool(policy["webSearchDefault"]),
        indexing=IndexingPolicy(**{field: bool(indexing[key]) for key, field in _INDEXING_KEYS.items()}),
        prompt_profile=policy["promptProfile"],
        retrieval=RetrievalShape(
            rerank_top_n=retrieval["rerankTopN"], keep_max=retrieval["keepMax"], sparse_list=bool(retrieval["sparseList"])
        ),
        reranker_class=policy["rerankerClass"],
        ocr_class=policy["ocrClass"],
        reasoning=policy["reasoning"],
    )


def policy_to_json(policy: ModePolicy) -> dict[str, Any]:
    """The policy in the contract's shape, side calls sorted: the normalised form Node's twin must produce too."""
    return {
        "mode": policy.mode,
        "locality": policy.locality,
        "builtAgents": policy.built_agents,
        "agentChatMode": policy.agent_chat_mode,
        "sideCalls": sorted(policy.side_calls),
        "webSearchDefault": policy.web_search_default,
        "indexing": {key: getattr(policy.indexing, field) for key, field in _INDEXING_KEYS.items()},
        "promptProfile": policy.prompt_profile,
        "retrieval": {
            "rerankTopN": policy.retrieval.rerank_top_n,
            "keepMax": policy.retrieval.keep_max,
            "sparseList": policy.retrieval.sparse_list,
        },
        "rerankerClass": policy.reranker_class,
        "ocrClass": policy.ocr_class,
        "reasoning": policy.reasoning,
    }


def policy_hash(policy: ModePolicy) -> str:
    return canonical_digest(policy_to_json(policy))


def _set_path(document: dict[str, Any], path: str, value: object) -> None:
    head, _, rest = path.partition(".")
    if rest:
        _set_path(cast("dict[str, Any]", document[head]), rest, value)
    else:
        document[head] = value


def apply_overrides(
    policy: ModePolicy, overrides: Mapping[str, object] | None, contract: Contract
) -> tuple[ModePolicy, tuple[str, ...]]:
    """``policy`` with the admin's overrides applied, and the keys that were dropped.

    Node refuses an unknown or out-of-range override when it is saved, so a dropped key here means the document was
    written by a newer release (a downgrade) or by hand. It is dropped with a warning, never a crash.
    """
    if not overrides:
        return policy, ()
    private = contract.is_private(policy.mode)
    document = policy_to_json(policy)
    dropped: list[str] = []
    for key, value in overrides.items():
        spec = contract.overrides.get(key)
        if spec is None or not spec.applies_to(private=private) or not spec.accepts(value):
            dropped.append(key)
            continue
        _set_path(document, spec.policy, value)
    if dropped:
        logger.warning("ai_mode.overrides.dropped", extra={"dropped_count": len(dropped), "mode": policy.mode})
    return policy_from_json(policy.mode, document), tuple(sorted(dropped))


def meet(pinned: ModePolicy, live: ModePolicy) -> ModePolicy:
    """What a run admitted under ``pinned`` may do now that the org's policy is ``live``: the stricter of the two.

    Local-only if either is; built agents, side calls, web search and indexing stages only where both allow them;
    the more compact prompt profile. Retrieval shape, reranker, OCR and reasoning follow the live policy, which
    only decides how a call is made, not where it may go. A run never gains the cloud after its org goes Private,
    and a run admitted under a Private mode never gains it either.
    """
    strictest_prompt = max(pinned.prompt_profile, live.prompt_profile, key=_PROMPT_STRICTNESS.index)
    private_mode = live.mode if live.local_only else pinned.mode
    return replace(
        live,
        mode=private_mode if (pinned.local_only or live.local_only) else live.mode,
        locality="local_only" if (pinned.local_only or live.local_only) else "any",
        built_agents=pinned.built_agents and live.built_agents,
        agent_chat_mode="quick" if "quick" in (pinned.agent_chat_mode, live.agent_chat_mode) else "agent",
        side_calls=pinned.side_calls & live.side_calls,
        web_search_default=pinned.web_search_default and live.web_search_default,
        indexing=IndexingPolicy(
            **{field: getattr(pinned.indexing, field) and getattr(live.indexing, field) for field in _INDEXING_KEYS.values()}
        ),
        prompt_profile=strictest_prompt,
    )
