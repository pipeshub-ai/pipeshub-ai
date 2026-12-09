"""The OCR and image paths of indexing in a Private mode: the model funnel guards every model they build.

- The OCR backend's vision model (``gpu_local``) is built by ``build_chat_model``, so it gets the funnel's refusal and
  the per-request guard on its HTTP clients, independently of the backend's own entry check.
- The text-less pages of a text PDF (``ocr_textless_pages``) and image records (``process_image``) refuse a cloud
  multimodal model: nothing is sent.
"""

from __future__ import annotations

import logging
import secrets
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from app.ai_mode import cache_params, runtime
from app.ai_mode.funnel import ModelNotLocalError
from app.ai_mode.guard import GUARD_MARKER
from tests.support.ai_mode_world import ModeConfig

CLOUD_MM = {"provider": "openAI", "modelKey": "cloud", "isDefault": True, "isMultimodal": True,
            "configuration": {"model": "gpt-4o", "apiKey": "k"}}
LOCAL_MM = {"provider": "openAICompatible", "modelKey": "local", "locality": "local", "isMultimodal": True,
            "configuration": {"model": "gemma", "endpoint": "http://llm.internal:8080/v1", "apiKey": "k"}}


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", secrets.token_urlsafe(48))
    cache_params.reset_for_tests()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Every request any httpx client would put on the wire."""
    seen: list[httpx.Request] = []

    async def send(self: httpx.AsyncClient, request: httpx.Request, **_: Any) -> httpx.Response:  # noqa: ANN401
        seen.append(request)
        return httpx.Response(200, json={}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return seen


def _cpu(*llm: dict[str, Any]) -> ModeConfig:
    config = ModeConfig("cpu", ai_models={"llm": list(llm)})
    runtime.remember_config_service(config)
    return config


def _http_clients(model: Any) -> list[Any]:  # noqa: ANN401
    from app.services.llm_gateway.wire import find_http_clients

    return [c for c in find_http_clients(model) if isinstance(c, (httpx.AsyncClient, httpx.Client))]


async def test_the_ocr_vision_model_is_built_through_the_funnel_with_the_request_guard() -> None:
    from app.modules.ocr.vlm import _PinnedVlmStrategy

    config = _cpu(LOCAL_MM)
    model = await _PinnedVlmStrategy(logging.getLogger("test"), config, LOCAL_MM)._get_multimodal_llm()  # type: ignore[arg-type]
    clients = _http_clients(model)
    assert clients
    assert all(getattr(c, GUARD_MARKER, None) is True for c in clients)


async def test_the_funnel_refuses_a_cloud_ocr_model_even_past_the_backends_own_check(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
) -> None:
    """The backend checks the entry first; with that check gone, the funnel still refuses."""
    from app.modules.ocr import vlm

    monkeypatch.setattr(vlm, "entry_is_local", lambda *_: True)
    config = _cpu(CLOUD_MM)
    with pytest.raises(ModelNotLocalError):
        await vlm._PinnedVlmStrategy(logging.getLogger("test"), config, CLOUD_MM)._get_multimodal_llm()  # type: ignore[arg-type]
    assert sent == []


async def test_textless_pages_are_not_sent_to_a_cloud_multimodal_model(
    monkeypatch: pytest.MonkeyPatch, sent: list[httpx.Request]
) -> None:
    from app.modules.parsers.pdf import page_ocr
    from app.modules.parsers.pdf.pdf_inspection import TextlessScan
    from app.modules.parsers.pdf.vlm_ocr_strategy import VLMOCRStrategy

    async def submit(fn: Any, *_: Any, label: str, **__: Any) -> Any:  # noqa: ANN401
        return TextlessScan([1], [], []) if label == "page-ocr-detect" else b"%PDF-1.7 page 1"

    async def opened(self: Any, content: bytes) -> tuple[None, None, int]:  # noqa: ANN401
        return None, None, 1

    refused: list[BaseException] = []
    build = VLMOCRStrategy._create_llm_from_config

    async def create(self: Any, entry: dict[str, Any]) -> Any:  # noqa: ANN401
        try:
            return await build(self, entry)
        except ModelNotLocalError as exc:
            refused.append(exc)
            raise

    monkeypatch.setattr(page_ocr.parse_pool, "submit", submit)
    monkeypatch.setattr(VLMOCRStrategy, "_open_pdf_off_loop", opened)
    monkeypatch.setattr(VLMOCRStrategy, "_create_llm_from_config", create)
    page = SimpleNamespace(page_number=1, regions=[])
    config = _cpu(CLOUD_MM)

    plan = await page_ocr.plan_page_ocr(b"%PDF-1.7", config, logging.getLogger("test"))  # type: ignore[arg-type]
    parsed = await plan.apply(b"%PDF-1.7", [page])  # type: ignore[list-item]

    assert parsed.ocr_pages == []
    assert refused, "the cloud multimodal model was never asked for, so the refusal was not exercised"
    assert sent == []


async def test_an_image_record_refuses_a_cloud_multimodal_indexing_model(sent: list[httpx.Request]) -> None:
    from app.events.processor import Processor

    processor = object.__new__(Processor)
    processor.logger = logging.getLogger("test")
    processor.config_service = _cpu(CLOUD_MM)
    processor.graph_provider = AsyncMock()
    processor.graph_provider.get_document.return_value = {"_key": "r1", "mimeType": "image/png"}

    with pytest.raises(ModelNotLocalError):
        async for _ in processor.process_image("r1", b"\x89PNG", "vr1"):
            pass
    processor.graph_provider.update_node.assert_not_called()
    assert sent == []


async def test_the_rerank_client_takes_the_real_guard_and_its_placement_check_admits_it_in_cpu() -> None:
    """The query side of the built-in reranker: the request guard is the funnel's (marked local), and the placement
    check it asks before each call lets the built-in server through in a Private mode."""
    from app.modules.reranker.factory import (
        CPU_RERANKER_CLASS,
        builtin_client,
        reranker_for_class,
    )

    config = _cpu(LOCAL_MM)
    client = builtin_client("http://embedding:8002/v1/rerank", 2.5)
    try:
        assert getattr(client, GUARD_MARKER, None) is True
    finally:
        await client.aclose()
    reranker = reranker_for_class(CPU_RERANKER_CLASS, config)  # type: ignore[arg-type]
    assert reranker is not None
    await reranker._allowed()
