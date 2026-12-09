"""Choosing the evidence a small local model reads: rank, rerank and cut, in one place.

Only the context builder calls ``select_evidence``, on the units built from what retrieval returned after its
final permission filter, on every retrieval path. Nothing that failed that filter may be scored, counted or shown,
so the function first checks every unit against the readable records and drops (and reports as a defect) any that
is not among them. Then, in this order:

1. the first stage: the best ``first_stage`` units by retrieval score;
2. rerank, for English queries only: a cross-encoder scores the first-stage units (up to what it takes), best
   first stage first and ``rerank_top_n`` per call, within a time budget that follows how many it scores; the best
   ``rerank_top_n`` are kept;
3. the score floor: units whose reranker score is under the language's floor are dropped (never all of them);
4. ``keep_max`` units at most;
5. the token budget: units are kept in order while the rendered evidence stays within ``evidence_tokens``.

A reranker that fails or runs out of time keeps the order of the passages it scored in time, ahead of the rest in
retrieval order. Unless every passage was scored there is no top score, no floor and nothing downstream may read
"nothing relevant" from it. Every timeout and fallback is counted on the ``evidence.selected`` line.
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
from app.modules.reranker.interface import RerankerLoading
from app.modules.reranker.local_model import MAX_RERANK_DOCUMENTS
from app.modules.retrieval.context.ranking import rank_units
from app.modules.retrieval.context.renderer import render_knowledge
from app.modules.retrieval.context.targeted import _child_order
from app.modules.retrieval.context.units import unit_children
from app.utils import error_class
from app.utils.chat_helpers import CitationRefMapper, is_base64_image

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from app.modules.reranker.interface import IReranker
    from app.modules.retrieval.context.units import Unit

logger = logging.getLogger(__name__)

RERANK_SCORE_KEY: Final = "rerank_score"
# Characters of one passage sent to the reranker: about its 320-token window, the record name included.
RERANK_MAX_DOCUMENT_CHARS: Final = 1_600
# The built-in CPU reranker's cost per passage of up to 1,600 characters: 16-20 ms on its default 4 threads (33-38 ms
# on 2) on a busy 16-CPU container, so a first stage of 50 takes about 0.8-1.0 s.
RERANK_MS_PER_DOCUMENT: Final = 18
# Allowance for a busier host than that (a shared host measured 2-3x), and the fixed cost of one call (placement check,
# HTTP, tokenizing).
RERANK_HEADROOM: Final = 3.0
RERANK_CALL_OVERHEAD_S: Final = 0.25
# The most a rerank may add to the time to the first word, when the mode's budget names none. Past the budget the
# passages not yet scored keep their retrieval order.
RERANK_TIMEOUT_S: Final = 1.8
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
    # The ceiling of the rerank's time budget; the budget itself follows the passage count (rerank_time_budget_s).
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
    # The rerank's outcome, counts only: documents sent, scored, unscored (kept in retrieval order), timeouts, errors,
    # and loading (the reranker was still loading its model, so nothing was scored).
    rerank: dict[str, int] = field(default_factory=dict)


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


# The rerank's clock. A test replaces it to check the time budget without waiting on the wall clock.
_now = time.monotonic


def rerank_time_budget_s(documents: int, *, ceiling_s: float) -> float:
    """Seconds a rerank of ``documents`` passages may take: their measured cost with room for a busy host, at most
    ``ceiling_s`` (what the time to the first word can spare)."""
    return min(ceiling_s, RERANK_CALL_OVERHEAD_S + documents * RERANK_MS_PER_DOCUMENT * RERANK_HEADROOM / 1000)


async def _rerank(
    plan: EvidencePlan, candidates: list[Unit], records: Mapping[str, Any], outcome: dict[str, int],
) -> tuple[list[Unit], bool] | None:
    """The candidates in their new order and whether every one was scored; None when none was. Passages go best
    first stage first, ``rerank_top_n`` per call, so when time runs out the ones most likely kept are already
    scored; those not scored follow, in retrieval order. ``outcome`` gets the counts."""
    reranker = plan.reranker
    if reranker is None or not candidates:
        return None
    documents = [ranking_text(unit, records) for unit in candidates]
    outcome.update(documents=len(documents), scored=0, unscored=len(documents), timeouts=0, errors=0, loading=0)
    step = max(1, plan.rerank_top_n or len(documents))
    deadline = _now() + rerank_time_budget_s(len(documents), ceiling_s=plan.rerank_timeout_s)
    scores: dict[int, float] = {}
    for start in range(0, len(documents), step):
        batch = documents[start:start + step]
        try:
            if _now() >= deadline:
                raise TimeoutError  # the budget is spent: no call is started past it
            hits = await asyncio.wait_for(reranker.rerank(plan.query, batch), timeout=max(0.0, deadline - _now()))
            if _now() > deadline:
                raise TimeoutError  # answered after the budget: as late as a call the wait would have cancelled
        except RerankerLoading:
            outcome["loading"] += 1
            logger.warning(
                "evidence.rerank_skipped",
                extra={"reason": "reranker_loading", "documents": len(documents), "scored": len(scores)},
            )
            break
        except Exception as exc:  # the passages not scored keep the retrieval order
            outcome["timeouts" if isinstance(exc, TimeoutError) else "errors"] += 1
            error_class.log_failure(
                logger, "evidence.rerank_failed", exc, level=logging.WARNING, include_error_text=False,
                documents=len(documents), scored=len(scores),
            )
            break
        for hit in hits:
            if 0 <= hit.index < len(batch):
                scores.setdefault(start + hit.index, hit.score)
    outcome.update(scored=len(scores), unscored=len(documents) - len(scores))
    if not scores:
        return None
    best = sorted(scores, key=lambda index: scores[index], reverse=True)
    ranked = [{**candidates[index], RERANK_SCORE_KEY: scores[index]} for index in best]
    ranked += [unit for index, unit in enumerate(candidates) if index not in scores]
    return ranked, len(scores) == len(documents)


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
    """``unit`` shortened to fit ``room``, its shape and citation metadata kept: a text's tail is cut; a table or
    group keeps the rows that fit, the matched ones first, else its summary (or, with none, its best child's text)
    is cut. None when nothing useful fits."""

    def longest(size: int, make: Callable[[int], Unit]) -> int:
        low, high = 0, size
        while low < high:
            middle = (low + high + 1) // 2
            if evidence_tokens_of([make(middle)], records) <= room:
                low = middle
            else:
                high = middle - 1
        return low

    content = unit.get("content")
    if isinstance(content, str):
        length = longest(len(content), lambda n: {**unit, "content": content[:n]})
        return {**unit, "content": content[:length]} if length else None
    if not (isinstance(content, tuple) and len(content) == 2 and isinstance(content[0], str)):
        return None
    summary, children = content[0], [child for child in content[1] or () if isinstance(child, dict)]
    # The items the search matched first, then the nearest to them; the ones kept are shown in document order.
    order = _child_order(unit, children, lambda _index: False)

    def rows_of(n: int) -> list[dict[str, Any]]:
        return [children[i] for i in sorted(order[:n])]

    rows = longest(len(children), lambda n: {**unit, "content": (summary, rows_of(n))})
    if rows:
        return {**unit, "content": (summary, rows_of(rows))}
    if summary:
        length = longest(len(summary), lambda n: {**unit, "content": (summary[:n], [])})
        return {**unit, "content": (summary[:length], [])} if length else None
    first = children[order[0]] if children else {}
    text = first.get("content")
    if not isinstance(text, str) or not text:
        return None
    length = longest(len(text), lambda n: {**unit, "content": ("", [{**first, "content": text[:n]}])})
    return {**unit, "content": ("", [{**first, "content": text[:length]}])} if length else None


def fit_to_budget(selection: SelectedEvidence, records: dict[str, Any], budget: int) -> list[Unit]:
    """Cut ``selection``'s units again to ``budget``, after enrichment added related tables and record headers,
    and keep its counts true to what is returned."""
    units = _within_budget(selection.units, records, budget)
    # The best passage was cut short or left out (a unit kept whole is the same object).
    cut = bool(selection.units) and (not units or units[0] is not selection.units[0])
    best = records.get(selection.units[0].get("virtual_record_id")) if cut else None
    if best and (best.get("node_relations") or best.get("address_links")):
        # The related records a header lists are optional, the passage is not: they go before it does.
        records[selection.units[0].get("virtual_record_id")] = {**best, "node_relations": [], "address_links": None}
        units = _within_budget(selection.units, records, budget)
    selection.units = units
    selection.counts["kept"] = len(selection.units)
    return selection.units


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
        reranked = await _rerank(plan, ranked[:MAX_RERANK_DOCUMENTS], records, result.rerank)
        if reranked is not None:
            ranked = reranked[0][: plan.rerank_top_n]
            # Scores for only some passages say nothing about the rest: no top score, so no floor and no "not found".
            result.reranked = reranked[1]
            if result.reranked:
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
            **{f"rerank_{key}": value for key, value in result.rerank.items()},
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
