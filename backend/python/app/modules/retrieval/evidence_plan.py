"""The evidence plan for a query: what the org's AI mode says about reranking and cutting its search results.

Cloud (and any deployment without a Private mode) gets no plan, so search and chat behave exactly as before.

The contract's override keys this module reads, through the resolver's policy: ``rerankTopN`` and ``keepMax``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from app.ai_mode.budget import budget_for
from app.modules.retrieval.context.evidence import EvidencePlan, floor_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.ai_mode.budget import BudgetProbe
    from app.ai_mode.resolver import ResolvedMode
    from app.modules.reranker.interface import IReranker

# Readable passages the first stage keeps (filled by retrieval's own over-fetch, after its permission filter).
FIRST_STAGE_PASSAGES: Final = 50
# Below this many letters a query is too short to tell its language; it is not treated as English.
_MIN_LETTERS_FOR_LANGUAGE: Final = 3


def query_language(query: str) -> str:
    """ISO 639-1 code of the query's language, ``und`` when it cannot be told."""
    if sum(ch.isalpha() for ch in query) < _MIN_LETTERS_FOR_LANGUAGE:
        return "und"
    from app.modules.parsers.text_splitting import detect_language

    return detect_language(query, default="und")


async def evidence_plan_for(
    resolved: ResolvedMode,
    query: str,
    *,
    reranker_for: Callable[[str], IReranker | None],
    probe: BudgetProbe | None = None,
) -> EvidencePlan | None:
    if not resolved.private:
        return None
    policy = resolved.policy
    budget = await budget_for(resolved, probe=probe)
    language = query_language(query)
    reranker = reranker_for(policy.reranker_class) if language == "en" else None
    return EvidencePlan(
        query=query,
        language=language,
        first_stage=FIRST_STAGE_PASSAGES,
        rerank_top_n=policy.retrieval.rerank_top_n,
        keep_max=policy.retrieval.keep_max,
        evidence_tokens=budget.evidence_tokens,
        reranker=reranker,
        floor=floor_for(language, reranker.model_name if reranker is not None else None),
        **({"rerank_timeout_s": budget.rerank_timeout_s} if budget.rerank_timeout_s is not None else {}),
    )
