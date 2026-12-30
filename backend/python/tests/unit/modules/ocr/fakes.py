"""Fakes for the OCR route tests: the AI models document as ConfigurationService serves it, and model entries."""

from __future__ import annotations

from typing import Any

from app.ai_mode.resolver import AiModeResolver

AI_MODELS = "/services/aiModels"
LOCAL_URL = "http://10.0.0.5:8080/v1"
PUBLIC_URL = "https://api.example.com/v1"


class FakeConfig:
    def __init__(self, document: dict[str, Any] | None, *, fail: Exception | None = None) -> None:
        self.document = document
        self.fail = fail
        self.reads = 0

    def add_change_listener(self, listener: object) -> None:
        pass

    def change_feed_seen_at(self) -> float | None:
        return None

    async def publish_change_heartbeat(self) -> None:
        return None

    async def get_config(self, key: str, **kwargs: object) -> object:
        assert key == AI_MODELS
        self.reads += 1
        if self.fail is not None:
            raise self.fail
        return self.document


def models(mode: str | None = None, *, llm: list[dict[str, Any]] | None = None, ocr: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    document: dict[str, Any] = {"llm": llm or [], "embedding": [], "ocr": ocr or [], "modelRoles": {}}
    if mode is not None:
        document["aiMode"] = {"mode": mode, "overrides": {}, "contractVersion": 1}
    return document


def vision(url: str, *, local: bool, default: bool = False, multimodal: bool = True) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "provider": "openAICompatible",
        "configuration": {"model": "gemma-4-vision", "endpoint": url, "apiKey": "x"},
        "isMultimodal": multimodal,
        "isDefault": default,
    }
    if local:
        entry["locality"] = "local"
    return entry


def cloud_vision(default: bool = True) -> dict[str, Any]:
    return {"provider": "anthropic", "configuration": {"model": "claude", "apiKey": "x"}, "isMultimodal": True, "isDefault": default}


AZURE_DI = {"provider": "azureDI", "configuration": {"endpoint": "https://di.example.com", "apiKey": "k"}}
VLM_OCR = {"provider": "vlmOCR", "configuration": {}}


def resolver(config: FakeConfig) -> AiModeResolver:
    return AiModeResolver(config, env_mode=None)  # type: ignore[arg-type]
