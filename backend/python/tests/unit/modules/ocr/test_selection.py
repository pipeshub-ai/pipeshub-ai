"""Which OCR backend reads an org's scanned pages: cloud keeps today's choice, Private modes stay local."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.ai_mode.contract import load_contract
from app.ai_mode.errors import AiModeNotUnderstoodError
from app.exceptions.indexing_exceptions import AISettingsUnavailableError
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.provider import OcrModelNotLocalError
from app.modules.ocr.selection import (
    OcrRoute,
    build_provider,
    route_for_org,
    select_route,
)
from tests.unit.modules.ocr.fakes import (
    AZURE_DI,
    LOCAL_URL,
    PUBLIC_URL,
    VLM_OCR,
    FakeConfig,
    cloud_vision,
    models,
    resolver,
    vision,
)

LOG = logging.getLogger("test.ocr.selection")

# Today's choice for a scanned PDF in cloud, per saved configuration: every one keeps today's route (the VLM OCR
# strategy, or its "no OCR model" refusal). An Azure DI entry is ignored there, as it is today.
CLOUD_GOLDEN: list[tuple[str, dict[str, Any], str]] = [
    ("nothing-saved", {}, "legacy"),
    ("no-models", models(), "legacy"),
    ("cloud-multimodal", models(llm=[cloud_vision()]), "legacy"),
    ("local-multimodal", models(llm=[vision(LOCAL_URL, local=True, default=True)]), "legacy"),
    ("vlm-entry", models(ocr=[VLM_OCR]), "legacy"),
    ("vlm-and-azure", models(ocr=[AZURE_DI, VLM_OCR], llm=[cloud_vision()]), "legacy"),
    ("azure-only", models(ocr=[AZURE_DI]), "legacy"),
    ("azure-and-multimodal", models(ocr=[AZURE_DI], llm=[cloud_vision()]), "legacy"),
]


@pytest.mark.parametrize(("name", "document", "route"), CLOUD_GOLDEN, ids=[g[0] for g in CLOUD_GOLDEN])
def test_cloud_keeps_todays_choice(name: str, document: dict[str, Any], route: str) -> None:
    chosen = select_route("admin", private=False, ai_models=document)

    assert chosen.kind == route
    assert not chosen.generic


def test_cpu_mode_reads_with_tesseract_whatever_is_saved() -> None:
    for document in (models(), models(ocr=[AZURE_DI, VLM_OCR], llm=[cloud_vision()])):
        assert select_route("cpu", private=True, ai_models=document) == OcrRoute("cpu_local", "mode")


def test_gpu_mode_uses_a_local_vision_model_default_first() -> None:
    first = vision("http://10.0.0.6:8080/v1", local=True)
    default = vision(LOCAL_URL, local=True, default=True)

    route = select_route("gpu_local", private=True, ai_models=models(llm=[cloud_vision(), first, default]))

    assert (route.kind, route.entry) == ("gpu_local", default)


@pytest.mark.parametrize(
    "llm",
    [
        [cloud_vision()],
        [vision(PUBLIC_URL, local=True, default=True)],  # declared local, public address
        [vision(LOCAL_URL, local=False, default=True)],  # private address, never declared
    ],
    ids=["vendor", "public-address", "undeclared"],
)
def test_gpu_mode_refuses_vision_models_that_are_not_local(llm: list[dict[str, Any]]) -> None:
    with pytest.raises(OcrModelNotLocalError) as caught:
        select_route("gpu_local", private=True, ai_models=models(llm=llm))

    assert caught.value.code == "AI_MODE_PLACEMENT_REFUSED"


def test_gpu_mode_without_any_vision_model_reads_on_the_cpu() -> None:
    document = models(llm=[vision(LOCAL_URL, local=True, multimodal=False)])

    assert select_route("gpu_local", private=True, ai_models=document).kind == "cpu_local"


def test_an_unknown_class_stays_local_in_a_private_mode_and_is_todays_route_otherwise() -> None:
    assert select_route("newer_class", private=True, ai_models={}).kind == "cpu_local"
    assert select_route("admin", private=True, ai_models=models(ocr=[AZURE_DI])).kind == "cpu_local"
    assert select_route("newer_class", private=False, ai_models={}).kind == "legacy"


def test_every_ocr_class_the_contract_names_has_a_route_of_its_own() -> None:
    contract = load_contract()
    vocabulary = contract.raw["vocabulary"]["ocrClass"]
    reasons = {select_route(c, private=c != "admin", ai_models=models()).reason for c in vocabulary}

    assert not any(r.startswith("unknown_class") for r in reasons)
    for mode in ("cloud", "cpu", "gpu_small", "gpu_large"):
        assert contract.policy(mode).ocr_class in vocabulary


def test_a_provider_for_every_generic_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.ocr.selection.entry_is_local", _local_ocr_table)
    limits = OcrLimits()
    config = MagicMock()
    kinds = {
        type(build_provider(route, limits=limits, config=config, logger=LOG)).__name__
        for route in (
            OcrRoute("cpu_local", "mode"),
            OcrRoute("gpu_local", "local_vision_model", vision(LOCAL_URL, local=True)),
            OcrRoute("api", "local_api_entry", LOCAL_AZURE_DI),
        )
    }
    assert kinds == {"CpuOcrProvider", "LocalVlmProvider", "AzureDocumentIntelligenceProvider"}
    with pytest.raises(ValueError, match="legacy"):
        build_provider(OcrRoute("legacy", "admin_setting"), limits=limits, config=config, logger=LOG)


def test_the_vlm_provider_refuses_an_entry_that_is_not_local_at_construction() -> None:
    with pytest.raises(OcrModelNotLocalError):
        build_provider(OcrRoute("gpu_local", "forged", cloud_vision()), limits=OcrLimits(), config=MagicMock(), logger=LOG)


class TestRouteForOrg:
    async def test_a_cloud_text_pdf_keeps_todays_route_without_reading_the_models_again(self) -> None:
        config = FakeConfig(models())

        assert await route_for_org(resolver(config), config, "org-1", needs_ocr=False, logger=LOG) is None
        assert config.reads == 1  # the resolver's read only

    @pytest.mark.parametrize("ocr", [[], [AZURE_DI], [AZURE_DI, VLM_OCR]], ids=["none", "azure", "azure-and-vlm"])
    async def test_a_cloud_scan_keeps_todays_route_without_reading_the_models_again(self, ocr: list[dict[str, Any]]) -> None:
        config = FakeConfig(models("cloud", llm=[cloud_vision()], ocr=ocr))

        assert await route_for_org(resolver(config), config, "org-1", needs_ocr=True, logger=LOG) is None
        assert config.reads == 1

    async def test_a_private_org_decides_every_pdf_itself(self) -> None:
        config = FakeConfig(models("cpu"))

        route = await route_for_org(resolver(config), config, "org-1", needs_ocr=False, logger=LOG)

        assert route is not None and route.kind == "cpu_local"

    async def test_a_gpu_org_reads_its_models_and_refuses_a_cloud_vision_model(self) -> None:
        config = FakeConfig(models("gpu_small", llm=[cloud_vision()]))

        route = await route_for_org(resolver(config), config, "org-1", needs_ocr=True, logger=LOG)
        provider = build_provider(route, limits=OcrLimits(), config=config, logger=LOG)  # type: ignore[arg-type]

        assert route is not None and route.kind == "refused"
        with pytest.raises(OcrModelNotLocalError):
            await provider.recognize(b"%PDF", [1], timeout_s=60)

    @pytest.mark.parametrize(("kinds", "refused"), [(["text", "text"], False), (["text", "no_text"], True)])
    async def test_a_cloud_vision_model_refuses_only_a_pdf_with_a_page_to_read(
        self, kinds: list[str], refused: bool,
    ) -> None:
        """A gpu_small org with only a cloud vision model saved: a PDF whose pages all have text goes on to the text
        parser; one with a page that needs OCR is refused, and nothing is sent."""
        from app.modules.ocr.detector import PageVerdict
        from app.modules.ocr.pipeline import add_text_layer
        from tests.unit.modules.ocr.samples import scan_pdf

        pdf = scan_pdf([["a"], ["b"]], dpi=50)
        config = FakeConfig(models("gpu_small", llm=[cloud_vision()]))
        route = await route_for_org(resolver(config), config, "org-1", needs_ocr=False, logger=LOG)
        provider = build_provider(route, limits=OcrLimits(), config=config, logger=LOG)  # type: ignore[arg-type]
        verdicts = [PageVerdict(n, kind, "test") for n, kind in enumerate(kinds, 1)]  # type: ignore[arg-type]

        if refused:
            with pytest.raises(OcrModelNotLocalError):
                await add_text_layer(pdf, provider, OcrLimits(), LOG, verdicts=verdicts)
        else:
            outcome = await add_text_layer(pdf, provider, OcrLimits(), LOG, verdicts=verdicts)
            assert outcome.status == "not_needed"

    async def test_an_undecidable_mode_fails_a_scan_and_leaves_a_text_pdf_on_todays_route(self) -> None:
        down = FakeConfig(None, fail=ConnectionError("store down"))

        with pytest.raises(AISettingsUnavailableError):
            await route_for_org(resolver(down), down, "org-1", needs_ocr=True, logger=LOG)
        assert await route_for_org(resolver(down), down, "org-1", needs_ocr=False, logger=LOG) is None

    async def test_a_mode_this_release_does_not_know_is_never_read_as_cloud_for_a_scan(self) -> None:
        config = FakeConfig({"aiMode": {"mode": "npu_tiny", "overrides": {}}})

        with pytest.raises(AiModeNotUnderstoodError):
            await route_for_org(resolver(config), config, "org-1", needs_ocr=True, logger=LOG)

    async def test_models_that_cannot_be_read_are_an_outage_not_an_empty_list(self) -> None:
        config = FakeConfig(models("gpu_small"))
        mode_reader = resolver(config)
        await mode_reader.resolve("org-1")
        config.fail = ConnectionError("store down")
        mode_reader.resolve_for_indexing = AsyncMock(return_value=await mode_reader.resolve("org-1"))  # type: ignore[method-assign]

        with pytest.raises(AISettingsUnavailableError):
            await route_for_org(mode_reader, config, "org-1", needs_ocr=True, logger=LOG)


LOCAL_AZURE_DI = {
    "provider": "azureDI", "configuration": {"endpoint": "http://10.0.0.9:5000", "apiKey": "k"}, "locality": "local",
}


def _local_ocr_table(model_type: str, entry: object) -> bool:
    """The provider table as it would read with an OCR row whose target is the entry's endpoint."""
    from app.ai_mode.locality import endpoint_is_local
    from app.ai_mode.provider_targets import entry_is_local

    if model_type != "ocr":
        return entry_is_local(model_type, entry)
    configuration = entry.get("configuration") if isinstance(entry, dict) else None
    endpoint = configuration.get("endpoint") if isinstance(configuration, dict) else None
    return isinstance(entry, dict) and entry.get("locality") == "local" and isinstance(endpoint, str) and endpoint_is_local(endpoint)


@pytest.mark.parametrize("ocr_class", ["cpu", "gpu_local"])
def test_a_private_mode_never_picks_azure_while_the_provider_table_has_no_ocr_row(ocr_class: str) -> None:
    for entry in (AZURE_DI, LOCAL_AZURE_DI):
        assert select_route(ocr_class, private=True, ai_models=models(ocr=[entry])).kind == "cpu_local"
    with pytest.raises(OcrModelNotLocalError):
        build_provider(OcrRoute("api", "forged", LOCAL_AZURE_DI), limits=OcrLimits(), config=MagicMock(), logger=LOG)


@pytest.mark.parametrize("ocr_class", ["cpu", "gpu_local"])
def test_a_private_mode_picks_an_azure_entry_the_provider_table_calls_local(
    monkeypatch: pytest.MonkeyPatch, ocr_class: str
) -> None:
    monkeypatch.setattr("app.modules.ocr.selection.entry_is_local", _local_ocr_table)

    local = select_route(ocr_class, private=True, ai_models=models(ocr=[AZURE_DI, LOCAL_AZURE_DI]))
    public = select_route(ocr_class, private=True, ai_models=models(ocr=[AZURE_DI]))

    assert (local.kind, local.entry) == ("api", LOCAL_AZURE_DI)
    assert public.kind == "cpu_local"
    assert select_route("admin", private=False, ai_models=models(ocr=[LOCAL_AZURE_DI])).kind == "legacy"


VENDOR_AZURE_DI = {
    "provider": "azureDI",
    "configuration": {"endpoint": "https://contoso.cognitiveservices.azure.com", "apiKey": "k"},
    "locality": "local",
}


@pytest.mark.parametrize("ocr_class", ["cpu", "gpu_local", "newer_class"])
def test_a_private_mode_refuses_a_vendor_hosted_api_even_declared_local_and_even_with_an_ocr_row(
    monkeypatch: pytest.MonkeyPatch, ocr_class: str
) -> None:
    """Only a self-hosted endpoint the provider table calls local may serve ``api`` in a Private mode."""
    for table in (None, _local_ocr_table):
        if table is not None:
            monkeypatch.setattr("app.modules.ocr.selection.entry_is_local", table)
        route = select_route(ocr_class, private=True, ai_models=models(ocr=[VENDOR_AZURE_DI, AZURE_DI]))
        assert route.kind == "cpu_local"
        with pytest.raises(OcrModelNotLocalError):
            build_provider(OcrRoute("api", "forged", VENDOR_AZURE_DI), limits=OcrLimits(), config=MagicMock(), logger=LOG)
