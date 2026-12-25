# ruff: noqa: ANN401
# Payloads, wrapped callables and untyped container objects of other modules pass through here unchanged.
"""Computes a record's ``Caps`` from the org's AI mode and saved AI models.

Two callers: the issuer that mints the parse grant (indexing, before it calls parsing) and the endpoint, which
recomputes the plan on each call and refuses a grant that allows more than its own plan (``caps.violation``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from app.config.constants.ai_models import OCRProvider
from app.modules.ocr.provider import OcrModelNotLocalError
from app.modules.ocr.selection import select_route
from app.services.paid_calls.caps import (
    AiMode,
    Caps,
    OcrPlan,
    OcrRoute,
    TablesPlan,
    caps_digest,
    route_from_selection,
)
from app.utils.aimodels import is_multimodal_llm

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService


def _entries(models: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    raw = models.get(key)
    return [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []


def _cloud_route(models: Mapping[str, Any]) -> OcrRoute:
    ocr = _entries(models, "ocr")
    azure_first = bool(ocr) and ocr[0].get("provider") == OCRProvider.AZURE_DI.value
    has_vlm = any(e.get("provider") == OCRProvider.VLM_OCR.value for e in ocr) or any(
        is_multimodal_llm(dict(e)) for e in _entries(models, "llm")
    )
    return route_from_selection("legacy", azure_di_first=azure_first, has_vlm=has_vlm)


async def compute_caps(
    config_service: ConfigurationService, org_id: str, *, resolver: Any = None,
) -> Caps:
    """The plan for ``org_id``. Raises what the mode resolver raises when the mode cannot be read (the caller
    retries; a plan is never guessed)."""
    from app.ai_mode.runtime import shared_resolver
    from app.modules.pipeline.ai_mode import TABLE_LLM, indexing_allows
    from app.utils.llm import load_ai_models

    resolver = resolver or shared_resolver(config_service)
    resolved = await resolver.resolve_for_indexing(org_id)
    models = await load_ai_models(config_service, raise_on_error=True)
    if resolved.private:
        mode = AiMode.PRIVATE
        try:
            route = route_from_selection(select_route(resolved.policy.ocr_class, private=True, ai_models=models).kind)
            reason = "private"
        except OcrModelNotLocalError:
            route, reason = OcrRoute.REFUSED, "vision_model_not_local"
    else:
        mode = AiMode.CLOUD
        route, reason = _cloud_route(models), "cloud"
    # The AI mode's decision only. The caller's ``skip_table_enrichment`` is a field of the parse request and is applied by
    # the pod after this one (they differ in the Docling converter), so it is not folded into the plan.
    plain = not await indexing_allows(TABLE_LLM, org_id)
    tables = TablesPlan.PLAIN if plain else TablesPlan.ALLOWED
    return Caps(mode, OcrPlan(route, reason), tables, caps_digest(mode.value, route.value, tables.value, models))
