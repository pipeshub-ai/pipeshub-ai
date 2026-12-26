"""Which OCR backend reads an org's scanned pages, from the AI mode's ``ocrClass`` and the saved AI models.

| ``ocrClass`` | Route |
| --- | --- |
| ``admin`` (cloud) | Today's route (``legacy``: the VLM OCR strategy, or "no OCR model" when none can read images), whatever is saved |
| any class, Private mode | ``api`` when an ``ocr`` entry with provider ``azureDI`` is local by the provider table (a container on this network); otherwise the rows below |
| ``cpu`` | ``cpu_local``: OnnxTR for Latin pages, RapidOCR for other scripts, Tesseract when OnnxTR cannot run (``cpu_chain``); OCRia-nano-1 instead only once an admin has enabled it (``ocria``) |
| ``gpu_local`` | ``gpu_local`` on a vision model that is local by the provider table; ``cpu_local`` when no model can read images; refused when the only ones that can are not local |
| anything else | ``cpu_local`` in a private mode (local whatever it means), today's route otherwise |

Nothing here sends anything: a refusal happens before a provider exists.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from app.ai_mode.provider_targets import entry_is_local
from app.config.constants.ai_models import OCRProvider
from app.modules.ocr.provider import OcrModelNotLocalError, OcrProvider
from app.utils.aimodels import is_multimodal_llm

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence

    from app.ai_mode.resolver import AiModeResolver
    from app.config.configuration_service import ConfigurationService
    from app.modules.ocr.limits import OcrLimits
    from app.modules.ocr.result import OcrIdentity, OcrResult

RouteKind = Literal["legacy", "cpu_local", "gpu_local", "api", "refused"]
VLM_MODEL_TYPE = "llm"
# The provider table has no OCR builder yet, so no OCR entry is local until one is added with its target field.
OCR_MODEL_TYPE = "ocr"


@dataclass(frozen=True)
class OcrRoute:
    # ``refused``: a Private org whose only vision model is not local; refused once a page needs OCR.
    kind: RouteKind
    # Why this route, as a short code (logged).
    reason: str
    entry: Mapping[str, Any] | None = None

    @property
    def generic(self) -> bool:
        """True when pages go through the contract and a text layer, not today's per-page markdown route."""
        return self.kind != "legacy"


def _entries(ai_models: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    raw = ai_models.get(key)
    return [e for e in raw if isinstance(e, Mapping)] if isinstance(raw, list) else []


def _local_vision_model(ai_models: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, bool]:
    """The vision model a ``gpu_local`` route uses (the default one first), and whether any model reads images."""
    vision = [e for e in _entries(ai_models, "llm") if is_multimodal_llm(dict(e))]
    ordered = sorted(vision, key=lambda e: not bool(e.get("isDefault")))
    local = next((e for e in ordered if entry_is_local(VLM_MODEL_TYPE, e)), None)
    return local, bool(vision)


def select_route(ocr_class: str, *, private: bool, ai_models: Mapping[str, Any] | None) -> OcrRoute:
    """The route for ``ocr_class``. Raises ``OcrModelNotLocalError`` for ``gpu_local`` when every model that can
    read images sends requests off this network."""
    models = ai_models if isinstance(ai_models, Mapping) else {}
    if not private:
        return OcrRoute("legacy", "admin_setting" if ocr_class == "admin" else "unknown_class")
    api = next(
        (
            e for e in _entries(models, "ocr")
            if e.get("provider") == OCRProvider.AZURE_DI.value and entry_is_local(OCR_MODEL_TYPE, e)
        ),
        None,
    )
    if api is not None:
        return OcrRoute("api", "local_api_entry", api)
    if ocr_class == "gpu_local":
        local, any_vision = _local_vision_model(models)
        if local is not None:
            return OcrRoute("gpu_local", "local_vision_model", local)
        if any_vision:
            raise OcrModelNotLocalError()
        return OcrRoute("cpu_local", "no_vision_model")
    if ocr_class == "cpu":
        return OcrRoute("cpu_local", "mode")
    return OcrRoute("cpu_local", "unknown_class_private")


def build_provider(
    route: OcrRoute, *, limits: OcrLimits, config: ConfigurationService, logger: logging.Logger
) -> OcrProvider:
    """The provider for a generic route."""
    if route.kind == "refused":
        return RefusedOcrProvider()
    if route.kind == "cpu_local":
        from app.modules.ocr.ocria import OcriaProvider, ocria_dir, ocria_status

        status = ocria_status()
        if status.ready:
            return OcriaProvider(limits, ocria_dir())
        if status.reason != "off":
            # Switched on but not set up (licence not accepted, runtime or weights missing): the default engines read.
            logger.warning("ocr.ocria.not_ready", extra={"reason": status.reason})
        from app.modules.ocr.cpu_chain import CpuOcrProvider

        return CpuOcrProvider(limits)
    if route.kind == "gpu_local" and route.entry is not None:
        from app.modules.ocr.vlm import LocalVlmProvider

        return LocalVlmProvider(route.entry, config, logger)
    if route.kind == "api" and route.entry is not None:
        if not entry_is_local(OCR_MODEL_TYPE, route.entry):
            raise OcrModelNotLocalError()
        from app.modules.ocr.azure_di import AzureDocumentIntelligenceProvider

        return AzureDocumentIntelligenceProvider(route.entry)
    raise ValueError(f"no OCR provider for route {route.kind}")


class RefusedOcrProvider:
    """The route of a Private org whose only vision model sends requests off this network: the record is refused
    with ``OcrModelNotLocalError`` once a page needs OCR, and nothing is sent anywhere."""

    @property
    def identity(self) -> OcrIdentity:
        raise OcrModelNotLocalError()

    async def recognize(
        self, pdf: bytes, page_numbers: Sequence[int], *, timeout_s: float, script: str | None = None
    ) -> OcrResult:
        raise OcrModelNotLocalError()


async def route_for_org(
    resolver: AiModeResolver, config: ConfigurationService, org_id: str, *, needs_ocr: bool, logger: logging.Logger
) -> OcrRoute | None:
    """The org's route for a PDF, or None for today's route with no OCR decision taken here.

    ``needs_ocr`` is today's whole-document verdict. A cloud org keeps today's route for every PDF, without reading
    the AI models. When the mode cannot be decided, a PDF today's check calls scanned fails as the resolver says
    (retried, or the admin's reason); a text PDF takes today's text route, which sends nothing anywhere.
    """
    try:
        resolved = await resolver.resolve_for_indexing(org_id)
    except Exception:
        if needs_ocr:
            raise
        logger.info("ocr.route.mode_undecided", extra={"org_id": org_id})
        return None
    if not resolved.private:
        return None
    try:
        route = select_route(resolved.policy.ocr_class, private=True, ai_models=await _read_ai_models(config))
    except OcrModelNotLocalError:
        # Refused only when a page needs OCR (``RefusedOcrProvider``): a PDF whose pages all have text still reads.
        route = OcrRoute("refused", "vision_model_not_local")
    logger.debug("ocr.route", extra={"org_id": org_id, "ocr_route": route.kind, "ocr_route_reason": route.reason})
    return route


async def _read_ai_models(config: ConfigurationService) -> Mapping[str, Any]:
    from app.config.constants.service import config_node_constants
    from app.exceptions.indexing_exceptions import AISettingsUnavailableError

    try:
        document = await config.get_config(config_node_constants.AI_MODELS.value, raise_on_error=True)
    except Exception as exc:
        raise AISettingsUnavailableError("Could not read the workspace's AI settings") from exc
    return document if isinstance(document, Mapping) else {}
