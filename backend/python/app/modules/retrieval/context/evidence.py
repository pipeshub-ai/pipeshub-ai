"""Choosing the evidence a small local model reads: rank, rerank and cut, in one place.

Only the context builder calls ``select_evidence``, on the units built from what retrieval returned after its
final permission filter, on every retrieval path. Nothing that failed that filter may be scored, counted or shown,
so the function first checks every unit against the readable records and drops (and reports as a defect) any that
is not among them. Then, in this order:

1. the first stage: the best ``first_stage`` units by retrieval score;
2. rerank, for English queries only: a cross-encoder scores every first-stage unit (up to what it takes in one
   call) and the best ``rerank_top_n`` are kept;
3. the score floor: units whose reranker score is under the language's floor are dropped (never all of them);
4. ``keep_max`` units at most;
5. the token budget: units are kept in order while the rendered evidence stays within ``evidence_tokens``.

A reranker that fails or times out leaves the retrieval order and no scores, so no floor applies and nothing
downstream may read "nothing relevant" from it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from app.ai_mode.tokens import estimate_tokens
from app.modules.reranker.local_model import MAX_RERANK_DOCUMENTS
from app.modules.retrieval.context.ranking import rank_units
from app.modules.retrieval.context.renderer import render_knowledge
from app.modules.retrieval.context.units import unit_children
from app.utils.chat_helpers import CitationRefMapper, is_base64_image

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.modules.reranker.interface import IReranker
    from app.modules.retrieval.context.units import Unit

logger = logging.getLogger(__name__)

RERANK_SCORE_KEY: Final = "rerank_score"
# Characters of one passage sent to the reranker: about its 320-token window, the record name included.
RERANK_MAX_DOCUMENT_CHARS: Final = 1_600
# A local rerank of 16 passages takes about 0.5 s on 2 cores (so about 1.6 s for a first stage of 50); past this the
# retrieval order is used.
RERANK_TIMEOUT_S: Final = 2.5
# Room left for what a real render adds that a measuring render cannot know (longer citation refs further into a
# conversation): the cut keeps the measured evidence this far under the budget.
RENDER_SLACK_TOKENS: Final = 32
# Room under which no further passage is tried: a record's header alone takes about this much.
MIN_USEFUL_TOKENS: Final = 24
_FLOORS_FILE: Final = Path(__file__).with_name("evidence_floors.json")


@dataclass(frozen=True)
class EvidencePlan:
    """How to choose evidence for one query. Built only for an org in a Private mode."""

    query: str
    language: str
    first_stage: int
    rerank_top_n: int | None
    keep_max: int | None
    evidence_tokens: int | None
    reranker: IReranker | None = None
    floor: float | None = None
    rerank_timeout_s: float = RERANK_TIMEOUT_S
    # The search's own stages for this query, in milliseconds (``query_embed_ms``, ``first_stage_ms``,
    # ``permission_check_ms``): set by retrieval, logged with the cut.
    timings_ms: dict[str, int] = field(default_factory=dict, compare=False)

    @property
    def search_limit(self) -> int:
        """How many readable passages to ask retrieval for: the first stage."""
        return self.first_stage


@dataclass
class SelectedEvidence:
    units: list[Unit]
    language: str
    reranked: bool = False
    # The best reranker score, None when no reranker scored this query.
    top_score: float | None = None
    # Every reranked unit was under the floor; the best one was kept anyway.
    all_below_floor: bool = False
    unreadable_dropped: int = 0
    counts: dict[str, int] = field(default_factory=dict)


@cache
def _floor_table() -> tuple[str | None, dict[str, float]]:
    data = json.loads(_FLOORS_FILE.read_text())
    return data.get("reranker"), {language: float(value) for language, value in data["floors"].items()}


def floor_for(language: str, reranker_model: str | None) -> float | None:
    """The calibrated floor for ``reranker_model``'s scores on a query in ``language``; None when none was calibrated."""
    model, floors = _floor_table()
    if reranker_model is None or reranker_model != model:
        return None
    return floors.get(language)


def ranking_text(unit: Unit, records: Mapping[str, Any]) -> str:
    """What the reranker reads for a unit: its record's name, then its text; an image's description, never its bytes."""
    record = records.get(unit.get("virtual_record_id") or "") or {}
    parts = [record.get("record_name"), unit.get("qualified_name"), *_texts(unit)]
    text = "\n".join(str(part).strip() for part in parts if isinstance(part, str) and part.strip())
    return text[:RERANK_MAX_DOCUMENT_CHARS]


def _texts(unit: Unit) -> list[str]:
    content = unit.get("content")
    if isinstance(content, str):
        return [] if (content.startswith("data:") or is_base64_image(content)) else [content]
    if isinstance(content, tuple) and content and isinstance(content[0], str):
        texts = [content[0]]
        for child in unit_children(unit):
            texts.extend(_texts(child))
        return texts
    return []


def evidence_tokens_of(units: list[Unit], records: dict[str, Any]) -> int:
    """Tokens of ``units`` as the model reads them: rendered as the chat path renders them, text only."""
    if not units:
        return 0
    rendered = render_knowledge(
        units, records, ref_mapper=CitationRefMapper(), is_multimodal_llm=False, by_relevance=False,
    )
    return estimate_tokens(rendered.text)


async def _rerank(plan: EvidencePlan, candidates: list[Unit], records: Mapping[str, Any]) -> list[Unit] | None:
    reranker = plan.reranker
    if reranker is None or not candidates:
        return None
    documents = [ranking_text(unit, records) for unit in candidates]
    try:
        hits = await asyncio.wait_for(reranker.rerank(plan.query, documents), timeout=plan.rerank_timeout_s)
    except Exception as exc:  # any failure keeps the retrieval order
        logger.warning(
            "evidence.rerank_failed", extra={"error_class": type(exc).__name__, "documents": len(documents)},
        )
        return None
    ranked: list[Unit] = []
    seen: set[int] = set()
    for hit in hits:
        if hit.index in seen or not 0 <= hit.index < len(candidates):
            continue
        seen.add(hit.index)
        ranked.append({**candidates[hit.index], RERANK_SCORE_KEY: hit.score})
    return ranked or None


def _within_budget(units: list[Unit], records: dict[str, Any], budget: int) -> list[Unit]:
    """The units, best first, whose rendered evidence fits ``budget``. A unit that does not fit is skipped and the
    next one tried, so one large table does not push out every smaller passage after it. When not even one fits,
    the best unit's text is shortened to fit, so readable evidence never becomes none because of its size."""
    room = max(budget - RENDER_SLACK_TOKENS, 0)
    kept: list[Unit] = []
    used = 0
    for unit in units:
        if room - used < MIN_USEFUL_TOKENS:
            break
        size = evidence_tokens_of([*kept, unit], records)
        if size <= room:
            kept.append(unit)
            used = size
    if not kept and units:
        trimmed = _trimmed_to(units[0], records, room)
        kept = [trimmed] if trimmed is not None else []
    return kept


def _trimmed_to(unit: Unit, records: dict[str, Any], room: int) -> Unit | None:
    content = unit.get("content")
    if not isinstance(content, str) or not content:
        return None
    low, high = 0, len(content)
    while low < high:
        middle = (low + high + 1) // 2
        if evidence_tokens_of([{**unit, "content": content[:middle]}], records) <= room:
            low = middle
        else:
            high = middle - 1
    return {**unit, "content": content[:low]} if low else None


async def select_evidence(
    units: list[Unit],
    *,
    readable: Mapping[str, Any],
    records: dict[str, Any],
    plan: EvidencePlan,
) -> SelectedEvidence:
    """The units to show, best first. ``readable`` is retrieval's map of the records that passed its permission
    filter (virtual record id -> record); ``records`` the loaded record contents."""
    admitted = [unit for unit in units if unit.get("virtual_record_id") in readable]
    unreadable = len(units) - len(admitted)
    if unreadable:
        # A unit outside the permission filter's answer can only come from a bug upstream: never score it.
        logger.error("evidence.unreadable_passage", extra={"dropped": unreadable})
    result = SelectedEvidence(units=[], language=plan.language, unreadable_dropped=unreadable)

    ranked = rank_units(admitted, plan.first_stage)
    result.counts["first_stage"] = len(ranked)
    started = time.perf_counter()
    if plan.language == "en" and plan.rerank_top_n:
        # The reranker scores the whole first stage (as many as it takes), then the best N are kept: a larger K
        # reaches the model only this way.
        reranked = await _rerank(plan, ranked[:MAX_RERANK_DOCUMENTS], records)
        if reranked is not None:
            ranked = reranked[: plan.rerank_top_n]
            result.reranked = True
            result.top_score = max(unit[RERANK_SCORE_KEY] for unit in ranked)
    reranked_at = time.perf_counter()
    if result.reranked and plan.floor is not None:
        above = [unit for unit in ranked if unit[RERANK_SCORE_KEY] >= plan.floor]
        result.all_below_floor = not above
        # Never cut to nothing here: whether there is an answer is decided where every not-found condition is known.
        ranked = above or ranked[:1]
    if plan.keep_max is not None:
        ranked = ranked[: plan.keep_max]
    result.counts["before_budget"] = len(ranked)
    if plan.evidence_tokens is not None:
        ranked = _within_budget(ranked, records, plan.evidence_tokens)
    result.units = ranked
    result.counts["kept"] = len(ranked)
    logger.info(
        "evidence.selected",
        extra={
            "language": plan.language, "reranked": result.reranked, "unreadable_dropped": unreadable,
            **{f"units_{key}": value for key, value in result.counts.items()},
            **plan.timings_ms,
            "rerank_ms": round((reranked_at - started) * 1000),
            "cut_ms": round((time.perf_counter() - reranked_at) * 1000),
        },
    )
    return result


@dataclass(frozen=True)
class TurnFacts:
    """What the chat path knows about the turn that the evidence cut does not."""

    first_turn: bool
    knowledge_only: bool
    has_attachments_or_selected_records: bool
    about_the_conversation: bool
    # The search ran in full: no failure, incomplete or filter notice and no permission-check outage.
    search_complete: bool


def is_nothing_relevant(selection: SelectedEvidence | None, turn: TurnFacts) -> bool:
    """Whether the turn may be answered "not found" without calling the model. Only when every condition holds:
    the first turn of a knowledge-only chat, nothing attached or selected, a question not about the conversation,
    a complete search, reranker scores present and even the best passage under the floor. In every other case the
    model is called (told to say so when the evidence does not answer); a permission-check outage is an error,
    never "not found"."""
    return (
        selection is not None
        and selection.reranked
        and selection.top_score is not None
        and selection.all_below_floor
        and turn.first_turn
        and turn.knowledge_only
        and not turn.has_attachments_or_selected_records
        and not turn.about_the_conversation
        and turn.search_complete
    )
