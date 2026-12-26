"""Every Python reader of the AI models document works unchanged when the document holds an ``aiMode`` key.

Node stores the mode as a top-level ``aiMode`` object beside the model buckets. A release from before the mode, or a
reader that does not know it, must read the document exactly as it did. Two halves:

- behaviour: the readers that can be called alone answer the same with and without ``aiMode``;
- source: every module that reads the document is listed here, and none indexes ``aiMode`` or walks the document's
  values without checking each one is a list (the shape a model bucket has and ``aiMode`` has not).
"""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from typing import Any

import pytest

from app.services.ai_models.openai_catalog import openai_model_list
from app.utils import llm

APP = Path(__file__).resolve().parents[3] / "app"
AI_MODE = {
    "mode": "cpu",
    "overrides": {"webSearch": False},
    "contractVersion": 1,
    "appliedPreset": {"diffHash": "sha256:" + "0" * 64, "at": "2026-12-02T00:00:00Z", "by": "u1"},
}
BASE: dict[str, Any] = {
    "llm": [
        {"provider": "openAI", "modelKey": "k-cloud", "isDefault": False, "configuration": {"model": "gpt-x"}},
        {
            "provider": "openAICompatible",
            "modelKey": "k-local",
            "isDefault": True,
            "locality": "local",
            "configuration": {"model": "gemma", "endpoint": "http://llama:8080/v1"},
        },
    ],
    "embedding": [{"provider": "default", "modelKey": "k-emb", "isDefault": True, "configuration": {"model": "bge-m3"}}],
    "tts": [{"provider": "openAI", "modelKey": "k-tts", "isDefault": True, "configuration": {"model": "tts-1"}}],
    "modelRoles": {"indexing": {"modelType": "llm", "modelKey": "k-local"}},
}
WITH_MODE = {**copy.deepcopy(BASE), "aiMode": AI_MODE}

# Every module under app/ that reads /services/aiModels by its constant, except app/ai_mode/, which owns the mode.
# A new reader fails
# test_every_reader_is_listed until it is added here and the source check below passes for it.
READERS = {
    "api/routes/agent.py",
    "api/routes/chatbot.py",
    "api/routes/health.py",
    "api/routes/openai_models.py",
    "edition_services.py",
    "embedding_main.py",
    "events/processor.py",
    "harness/credentials/sources.py",
    "modules/memory_index/host.py",
    "modules/ocr/selection.py",
    "modules/parsers/pdf/page_ocr.py",
    "modules/retrieval/retrieval_service.py",
    "modules/transformers/entity_vectorstore.py",
    "modules/transformers/vectorstore.py",
    "services/extraction/client.py",
    "services/vector_db/manifest_repair.py",
    "utils/llm.py",
}
# Walks over the whole document's values, each checked: the walk skips anything that is not a list of entries.
GUARDED_WALKS = {"services/extraction/client.py": 1}


class Config:
    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document

    async def get_config(self, key: str, *args: object, **kwargs: object) -> object:
        assert key == "/services/aiModels"
        return copy.deepcopy(self.document)


async def _answers(document: dict[str, Any]) -> dict[str, Any]:
    from app.edition_services import startup_embedding_configs
    from app.harness.credentials.sources import configured_llm_entries

    config = Config(document)
    ai_models = await llm.load_ai_models(config, raise_on_error=True)  # type: ignore[arg-type]
    return {
        "indexing_identity": llm.indexing_model_identity(ai_models),
        "chat_identity": llm.indexing_model_identity(ai_models, role="chat"),
        "embedding": await llm.get_embedding_model_config(config),  # type: ignore[arg-type]
        "tts": await llm.get_tts_config(config),  # type: ignore[arg-type]
        "stt": await llm.get_stt_config(config),  # type: ignore[arg-type]
        "decision": await llm.get_decision_config(config),  # type: ignore[arg-type]
        "image_generation": await llm.get_image_generation_config(config),  # type: ignore[arg-type]
        "startup_embedding": await startup_embedding_configs(config),  # type: ignore[arg-type]
        "harness_llm_entries": await configured_llm_entries(config),
        "openai_catalog": openai_model_list(ai_models),
    }


@pytest.mark.asyncio
async def test_readers_answer_the_same_with_and_without_ai_mode() -> None:
    assert await _answers(WITH_MODE) == await _answers(BASE)


@pytest.mark.asyncio
async def test_the_extraction_client_skips_ai_mode_in_its_walk_and_keeps_its_ceiling() -> None:
    """Its walk over every bucket (the one GUARDED_WALKS counts) must skip the ``aiMode`` object, not stop at it: a
    reader that gave up there would send every block untrimmed whatever the models' context lengths."""
    from app.services.extraction.client import ExtractionClient

    base = copy.deepcopy(BASE)
    base["llm"][1]["contextLength"] = 4096
    ceilings = [
        await ExtractionClient(config_service=Config(document))._context_length_ceiling()  # type: ignore[arg-type]
        for document in (base, {**base, "aiMode": AI_MODE}, {"aiMode": AI_MODE, **base})
    ]
    assert ceilings[0] is not None
    assert ceilings == [ceilings[0]] * 3


def _reader_modules() -> set[str]:
    found = set()
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(APP).as_posix()
        if "AI_MODELS.value" in text and relative != "config/constants/service.py" and not relative.startswith("ai_mode/"):
            found.add(relative)
    return found


def test_every_reader_is_listed() -> None:
    assert _reader_modules() == READERS


def _ai_mode_reads(source: str) -> list[int]:
    """Lines that read ``aiMode`` by literal key."""
    tree = ast.parse(source)
    return [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "aiMode")
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "aiMode"
        )
    ]


def _document_walks(source: str) -> int:
    """``for ... in <name>.values()`` / ``.items()`` over a name that holds the AI models document."""
    tree = ast.parse(source)
    walks = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.For, ast.comprehension)):
            continue
        it = node.iter
        if (
            isinstance(it, ast.Call)
            and isinstance(it.func, ast.Attribute)
            and it.func.attr in ("values", "items")
            and isinstance(it.func.value, ast.Name)
            and it.func.value.id in ("ai_models", "ai_raw", "document", "stored", "config", "aiModels")
        ):
            walks += 1
    return walks


@pytest.mark.parametrize("reader", sorted(READERS))
def test_no_reader_indexes_ai_mode_or_walks_the_document_unchecked(reader: str) -> None:
    source = (APP / reader).read_text(encoding="utf-8")
    indexed = _ai_mode_reads(source)
    assert indexed == [], f"{reader} reads aiMode directly at lines {indexed}: read the mode through app.ai_mode"
    assert _document_walks(source) == GUARDED_WALKS.get(reader, 0)


def test_the_source_check_catches_an_unguarded_read() -> None:
    """Negative control: a reader that indexes the mode by hand is caught."""
    indexed = _ai_mode_reads('def f(ai_models):\n    return ai_models["aiMode"]["mode"]\n')
    assert indexed == [2]
    assert _document_walks("def f(ai_models):\n    for k, v in ai_models.items():\n        pass\n") == 1
