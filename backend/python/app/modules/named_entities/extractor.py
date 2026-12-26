"""Run deterministic recognizers, then the selected model strategy."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app import platform_events
from app.modules.named_entities.domain.config import NamedEntityBudgets
from app.modules.named_entities.domain.kinds import (
    EntityKind,
    default_enabled_kinds,
    semantic_kinds,
)
from app.modules.named_entities.domain.models import (
    ExtractionStats,
    NamedEntityExtraction,
    TerminationReason,
)
from app.modules.named_entities.guardrails import apply_caps
from app.modules.named_entities.merge import mentions_to_entities, resolve_overlaps
from app.modules.named_entities.normalizers import normalize_value
from app.modules.named_entities.normalizers.dates import (
    NormalizationContext,
    writes_day_first,
)
from app.modules.named_entities.recognizers.pattern import PatternRecognizer
from app.modules.named_entities.recognizers.values import ValueCandidateRecognizer
from app.modules.named_entities.strategies.agentic import AgenticExtractionStrategy
from app.modules.named_entities.strategies.base import (
    ExtractionContext,
    ExtractionDocument,
    StrategyResult,
)
from app.modules.named_entities.strategies.selector import (
    ExtractionStrategySelector,
    remember_tool_capability,
)
from app.modules.named_entities.strategies.single_call import (
    SingleCallExtractionStrategy,
)
from app.modules.named_entities.text import TextUnit, text_units_from_blocks

if TYPE_CHECKING:
    from langchain_core.language_models.chat_models import BaseChatModel

    from app.config.configuration_service import ConfigurationService
    from app.modules.named_entities.mentions import RawMention
    from app.modules.named_entities.strategies.agent.transport import SlottedTransport

logger = logging.getLogger(__name__)

_MAX_RECORD_CHARS = 1_000_000
_COMPLETED = {"deterministic", "finish_ok", "single_call", "empty"}
# The agent stopped without accepting anything: the single call gets the document.
_AGENT_GAVE_UP = {"llm_error", "no_progress", "budget_turns", "budget_tokens", "timeout"}


@dataclass
class NamedEntityRequest:
    blocks: list = field(default_factory=list)
    org_id: str = ""
    record_name: str = ""
    record_type: str = ""
    reference_time_ms: int | None = None
    tz: str = "UTC"
    enabled: frozenset[EntityKind] | None = None
    budgets: NamedEntityBudgets | None = None
    llm: object | None = None
    transport: object | None = None
    model_name: str = "indexing"
    provider_name: str = "indexing"
    supports_tools: bool | None = None
    under_pressure: bool = False


def _cap_units(units: list[TextUnit]) -> tuple[list[TextUnit], bool]:
    """Units up to ``_MAX_RECORD_CHARS``, and whether any text was cut."""
    kept: list[TextUnit] = []
    total = 0
    for unit in units:
        room = _MAX_RECORD_CHARS - total
        if len(unit.text) > room:
            if room > 0:
                kept.append(TextUnit(unit.block_index, unit.block_id, unit.text[:room]))
            return kept, True
        kept.append(TextUnit(unit.block_index, unit.block_id, unit.text))
        total += len(unit.text)
    return kept, False


def _deterministic(units: list[TextUnit], enabled: frozenset[EntityKind], norm: NormalizationContext) -> list[RawMention]:
    found = PatternRecognizer(enabled).recognize(units) + ValueCandidateRecognizer(enabled).recognize(units)
    kept: list[RawMention] = []
    for mention in found:
        if mention.extractor == "value" and normalize_value(mention.kind, mention.surface, norm) is None:
            continue
        kept.append(mention)
    # The single dates inside a range are proposed in case the range does not read;
    # when it does, they are the same text counted twice.
    return sorted(resolve_overlaps(kept), key=lambda mention: (mention.block_index, mention.char_start))


class NamedEntityExtractor:
    def __init__(
        self,
        *,
        agent: AgenticExtractionStrategy | None = None,
        single: SingleCallExtractionStrategy | None = None,
        selector: ExtractionStrategySelector | None = None,
    ) -> None:
        self._agent = agent or AgenticExtractionStrategy()
        self._single = single or SingleCallExtractionStrategy()
        self._selector = selector or ExtractionStrategySelector()

    async def extract(self, request: NamedEntityRequest) -> NamedEntityExtraction:
        started = time.perf_counter()
        units, chars_truncated = _cap_units(text_units_from_blocks(request.blocks))
        enabled = request.enabled if request.enabled is not None else default_enabled_kinds()
        budgets = request.budgets or NamedEntityBudgets()
        norm = NormalizationContext(
            reference_time_ms=request.reference_time_ms,
            tz=request.tz or "UTC",
            day_first=await asyncio.to_thread(writes_day_first, [unit.text for unit in units]),
        )
        if not units:
            return NamedEntityExtraction(
                strategy="deterministic",
                termination_reason="empty",
                status="SKIPPED",
            )
        seed = await asyncio.to_thread(_deterministic, units, enabled, norm)
        doc = ExtractionDocument(
            units=units,
            record_name=request.record_name,
            record_type=request.record_type,
            token_estimate=max(1, sum(len(unit.text) for unit in units) // 4),
        )
        ctx = ExtractionContext(
            org_id=request.org_id,
            norm=norm,
            enabled=enabled,
            budgets=budgets,
            llm=request.llm,
            transport=request.transport,
            model_name=request.model_name,
            provider_name=request.provider_name,
            supports_tools=request.supports_tools,
            under_pressure=request.under_pressure,
        )
        choice = self._selector.choose(doc, ctx)
        model = StrategyResult()
        strategy = "deterministic"
        reason: TerminationReason = "deterministic"
        if choice == "agent":
            model = await self._agent.extract(doc, seed, ctx)
            if model.tools_unsupported:
                remember_tool_capability(ctx.provider_name, ctx.model_name, False)
            if model.termination_reason in _AGENT_GAVE_UP and not model.mentions:
                gave_up = model.termination_reason
                model = await self._single.extract(doc, seed, ctx)
                strategy, reason = _single_outcome(model)
                platform_events.emit("named_entity.extraction.fell_back", to_strategy=strategy, reason=gave_up)
            else:
                strategy = "agent"
                reason = model.termination_reason
        elif choice == "single_call":
            model = await self._single.extract(doc, seed, ctx)
            strategy, reason = _single_outcome(model)
        entities, dropped = await asyncio.to_thread(
            lambda: apply_caps(mentions_to_entities(seed + model.mentions, norm), budgets, enabled)
        )
        status = "COMPLETED" if reason in _COMPLETED else "PARTIAL"
        if reason == "llm_error":
            status = "PARTIAL" if entities else "FAILED"
        if status == "COMPLETED" and (model.incomplete or chars_truncated):
            status = "PARTIAL"
        return NamedEntityExtraction(
            reference_time_ms=request.reference_time_ms,
            tz=norm.tz,
            strategy=strategy,
            termination_reason=reason,
            status=status,
            entities=entities,
            stats=ExtractionStats(
                units=len(units),
                deterministic=len(seed),
                submitted=model.submitted,
                accepted=len(model.mentions),
                rejected=model.rejected,
                dropped_cap=dropped,
                turns=model.turns,
                tool_calls=model.tool_calls,
                tokens_in=model.tokens_in,
                tokens_out=model.tokens_out,
                windows_total=model.windows_total,
                windows_run=model.windows_run,
                windows_failed=model.windows_failed,
                windows_unavailable=model.windows_unavailable,
                chars_truncated=chars_truncated,
                rejected_reasons=dict(model.rejected_reasons),
                extract_ms=int((time.perf_counter() - started) * 1000),
            ),
        )


def _single_outcome(model: StrategyResult) -> tuple[str, TerminationReason]:
    if model.termination_reason == "llm_error" and not model.mentions:
        return "deterministic", "llm_error"
    return "single_call", "single_call"


PROMPT_FAMILY = "named-entities"


async def indexing_llm(
    config_service: ConfigurationService, *, org_id: str = "", shard_key: str = "",
) -> tuple[BaseChatModel, SlottedTransport, str, str]:
    """The indexing-role model, wrapped so each agent turn takes a slot. Every
    turn of one record (``shard_key``) goes to the same prompt cache."""
    from app.agents.agent_loop.langchain_transport import LangChainTransport
    from app.agents.agent_loop.prompt_cache import family_cache_strategy
    from app.modules.named_entities.strategies.agent.transport import SlottedTransport
    from app.utils.aimodels import INDEXING_SDK_RETRIES
    from app.utils.llm import get_llm_for_role

    llm, config = await get_llm_for_role(
        config_service, "indexing", reasoning_effort="low", sdk_retries=INDEXING_SDK_RETRIES,
    )
    provider = str((config or {}).get("provider") or "indexing")
    configuration = (config or {}).get("configuration") or {}
    model = str(configuration.get("model") or (config or {}).get("modelKey") or "indexing")
    # The transport records a refused cache parameter under this same name.
    # tail: each turn of the agent over one record reads the previous turn's request back from the cache.
    cache = family_cache_strategy(
        llm, family=PROMPT_FAMILY, org_id=org_id, shard_key=shard_key, model_name=model, tail=True,
    )
    transport = LangChainTransport(llm, model_name=model, cache_strategy=cache)
    return llm, SlottedTransport(transport), provider, model


async def indexing_llm_or_none(
    config_service: ConfigurationService,
    enabled: frozenset[EntityKind],
    *,
    org_id: str = "",
    shard_key: str = "",
) -> tuple[BaseChatModel | None, SlottedTransport | None, str, str, frozenset[EntityKind]]:
    """``indexing_llm`` and the kinds this run looks for. With no model configured only the
    deterministic kinds are looked for, so the run is complete; a model that cannot be built
    now leaves ``llm`` None, the run ends ``llm_error``, and the entities stage retries it.

    "No model" is decided by the rule the entities stage fingerprints (``indexing_model_identity``),
    read so that a config store that cannot be read is an error, never "no model": a run settled
    without names under a fingerprint that names a model is never run again."""
    from app.utils.llm import indexing_model_identity, load_ai_models

    try:
        if indexing_model_identity(await load_ai_models(config_service, raise_on_error=True)) == "none":
            return None, None, "indexing", "indexing", enabled - semantic_kinds(enabled)
        llm, transport, provider, model = await indexing_llm(config_service, org_id=org_id, shard_key=shard_key)
    except Exception as exc:
        logger.warning(
            "Named-entity model unavailable for org '%s'; keeping deterministic spans: %s", org_id, type(exc).__name__
        )
        return None, None, "indexing", "indexing", enabled
    return llm, transport, provider, model, enabled
