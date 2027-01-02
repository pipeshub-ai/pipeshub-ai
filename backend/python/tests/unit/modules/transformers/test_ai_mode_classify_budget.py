"""Classification in a Private mode that keeps it (gpu_small, gpu_large) is bounded by the mode's call budget: the
document is cut to fit the prompt budget and each model call has the budget's timeout. Cloud sends what it sends
today (golden): the cut follows the model's context length and no timeout is added."""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai_mode.budget import STARTING_BUDGETS
from app.models.blocks import Block, BlockType, DataFormat
from app.modules.transformers import document_extraction as module
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate

ORG = "org-1"
# About 60K tokens of text: more than any Private prompt budget, less than 85 % of a 128K context.
BLOCKS = [Block(index=i, type=BlockType.TEXT, format=DataFormat.TXT, data=f"word{i} " * 700) for i in range(60)]



def _content_tokens(messages: list) -> int:
    # Each block is one line of the fenced text part.
    lines = [line for p in messages[-1].content if p.get("type") == "text" for line in p["text"].split("\n")]
    return sum(module.count_tokens(line) for line in lines if line.startswith("word"))


async def _classify(mode: str | None, *, structured_answers: bool = True) -> tuple[AsyncMock, AsyncMock]:
    if mode != "no gate":
        use_gate(FakeAiConfig(mode))
    ext = module.DocumentExtraction(logging.getLogger("t"), MagicMock(), MagicMock())
    structured = AsyncMock(return_value=MagicMock() if structured_answers else None)
    gateway = MagicMock()
    gateway.invoke = AsyncMock(return_value=MagicMock(content="a summary"))
    with patch.object(module, "get_llm_for_role", AsyncMock(return_value=(MagicMock(), {"contextLength": 128000}))), \
         patch.object(module, "invoke_with_structured_output_and_reflection", structured), \
         patch.object(module, "get_llm_gateway", return_value=gateway), \
         patch.object(ext, "to_semantic_metadata", return_value=MagicMock()):
        await ext._classify_blocks(BLOCKS, ORG, [], "r.txt", "FILE", allow_remote_image_uri=True)
    return structured, gateway.invoke


async def test_gpu_small_cuts_the_document_and_bounds_each_call() -> None:
    budget = STARTING_BUDGETS["gpu_small"]
    structured, fallback = await _classify("gpu_small", structured_answers=False)
    assert _content_tokens(structured.await_args.args[1]) <= budget.max_prompt_tokens - module.PRIVATE_PROMPT_RESERVE_TOKENS
    assert structured.await_args.kwargs["call_timeout"] == budget.call_timeout_s
    assert fallback.await_args.kwargs["timeout"] == budget.call_timeout_s


async def test_gpu_large_keeps_the_models_context_and_no_timeout() -> None:
    """gpu_large's budget leaves the prompt and the call time to the model (``None``): as today."""
    structured, fallback = await _classify("gpu_large", structured_answers=False)
    assert "call_timeout" not in structured.await_args.kwargs
    assert "timeout" not in fallback.await_args.kwargs


@pytest.mark.parametrize("mode", ["no gate", None, "cloud"])
async def test_cloud_classification_request_is_unchanged(mode: str | None) -> None:
    structured, fallback = await _classify(mode, structured_answers=False)
    assert _content_tokens(structured.await_args.args[1]) > STARTING_BUDGETS["gpu_small"].max_prompt_tokens
    assert "call_timeout" not in structured.await_args.kwargs
    assert "timeout" not in fallback.await_args.kwargs


@pytest.mark.parametrize("row", ["7", "Item 7, 12.50, EUR"])
def test_the_fenced_text_of_many_short_rows_stays_in_the_budget(row: str) -> None:
    rows = [Block(index=i, type=BlockType.TABLE_ROW, format=DataFormat.JSON, data={"row_natural_language_text": row}) for i in range(3000)]
    extraction = module.DocumentExtraction(MagicMock(), MagicMock(), MagicMock())
    content = extraction._prepare_content(rows, is_multimodal_llm=False, context_length=2000, allow_remote_image_uri=False)
    (fenced,) = module._fence_text_parts(content)
    budget = int(2000 * module.CONTENT_TOKEN_RATIO)
    fence = module.count_tokens("<file_content>\n\n</file_content>")
    assert budget * 0.9 < module.count_tokens(fenced["text"]) <= budget + fence
