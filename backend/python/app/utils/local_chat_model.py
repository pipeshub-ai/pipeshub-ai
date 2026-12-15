"""The chat model class of an OpenAI-compatible model on a local server (llama.cpp, vLLM)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain_openai import ChatOpenAI as _ChatOpenAI

if TYPE_CHECKING:
    from langchain_core.outputs import ChatGenerationChunk


class ChatOpenAI(_ChatOpenAI):
    """``ChatOpenAI`` that keeps the thinking a local server streams in ``reasoning_content``, which the stock class
    drops on Chat Completions, so it reaches the chat as reasoning the way a cloud model's does.

    Named like its base on purpose: code that picks a transport or a client by class name treats it as ChatOpenAI.
    """

    def _convert_chunk_to_generation_chunk(
        self, chunk: dict, default_chunk_class: type, base_generation_info: dict | None,
    ) -> ChatGenerationChunk | None:
        generation = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        choices: Any = chunk.get("choices") or []
        delta = choices[0].get("delta") if choices and isinstance(choices[0], dict) else None
        reasoning = delta.get("reasoning_content") if isinstance(delta, dict) else None
        if generation is not None and isinstance(reasoning, str) and reasoning:
            message = generation.message
            message.additional_kwargs["reasoning_content"] = reasoning
            # LangChain's OpenAI reader ignores reasoning_content; a chunk with no provider is read field by field.
            message.response_metadata.pop("model_provider", None)
        return generation
