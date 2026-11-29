"""Embedding and question providers for the point-policy eval, each behind a hard call budget.

``Budget`` is charged before a call is sent, so a cap stops the run before the call that would cross it,
never after. ``HashEmbeddings`` is deterministic and offline (word and word-pair feature hashing): it has
lexical signal only, enough to check the harness end to end, and says nothing about a real model.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from langchain_core.embeddings import Embeddings

if TYPE_CHECKING:
    from collections.abc import Callable

EMBED_ENDPOINT_ENV = "EVAL_EMBED_ENDPOINT"
EMBED_MODEL_ENV = "EVAL_EMBED_MODEL"
EMBED_KEY_ENV = "EVAL_EMBED_API_KEY"
EMBED_DIMENSIONS_ENV = "EVAL_EMBED_DIMENSIONS"
LLM_ENDPOINT_ENV = "EVAL_LLM_ENDPOINT"
LLM_MODEL_ENV = "EVAL_LLM_MODEL"
LLM_KEY_ENV = "EVAL_LLM_API_KEY"

_WORD = re.compile(r"\w+", re.UNICODE)


class BudgetExceeded(RuntimeError):
    """A call would cross a cap; nothing was sent."""


@dataclass
class Budget:
    """Caps on provider calls. ``None`` is no cap. Counts what was sent, for the report."""

    max_embed_calls: int | None = None
    max_llm_calls: int | None = None
    embed_calls: int = 0
    embed_texts: int = 0
    embed_chars: int = 0
    llm_calls: int = 0

    def charge_embed(self, texts: list[str]) -> None:
        if self.max_embed_calls is not None and self.embed_calls + 1 > self.max_embed_calls:
            raise BudgetExceeded(f"embedding call cap {self.max_embed_calls} reached")
        self.embed_calls += 1
        self.embed_texts += len(texts)
        self.embed_chars += sum(len(t) for t in texts)

    def charge_llm(self) -> None:
        if self.max_llm_calls is not None and self.llm_calls + 1 > self.max_llm_calls:
            raise BudgetExceeded(f"LLM call cap {self.max_llm_calls} reached")
        self.llm_calls += 1

    def to_dict(self) -> dict[str, int | None]:
        return {
            "embed_calls": self.embed_calls, "embed_texts": self.embed_texts, "embed_chars": self.embed_chars,
            "llm_calls": self.llm_calls, "max_embed_calls": self.max_embed_calls, "max_llm_calls": self.max_llm_calls,
        }


class CountingEmbeddings(Embeddings):
    """``inner`` with every call charged to ``budget`` first. One ``aembed_documents`` call is one request."""

    def __init__(self, inner: Embeddings, budget: Budget) -> None:
        self.inner = inner
        self.budget = budget
        # instruct_query reads the model name off the embeddings object.
        self.model = getattr(inner, "model", None) or getattr(inner, "model_name", None)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.budget.charge_embed(texts)
        return self.inner.embed_documents(texts)

    def embed_query(self, text: str) -> list[float]:
        self.budget.charge_embed([text])
        return self.inner.embed_query(text)

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        self.budget.charge_embed(texts)
        return await self.inner.aembed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        self.budget.charge_embed([text])
        return await self.inner.aembed_query(text)


class HashEmbeddings(Embeddings):
    """Deterministic offline embeddings: hashed lowercase words and word pairs, unit length."""

    model = "hash-eval"

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim

    def _one(self, text: str) -> list[float]:
        words = [w.lower() for w in _WORD.findall(text)]
        vec = [0.0] * self.dim
        for feature in (*words, *(f"{a} {b}" for a, b in zip(words, words[1:]))):
            digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
            slot = int.from_bytes(digest[:4], "little") % self.dim
            vec[slot] += 1.0 if digest[4] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._one(text)

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        return self.embed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        return self.embed_query(text)


def _required(env: dict[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def real_embeddings(env: dict[str, str] | None = None) -> Embeddings:
    """The production ``openAICompatible`` embeddings client (``get_embedding_model``) from ``EVAL_EMBED_*``."""
    from app.utils.aimodels import get_embedding_model

    env = dict(os.environ) if env is None else env
    configuration: dict[str, Any] = {
        "endpoint": _required(env, EMBED_ENDPOINT_ENV),
        "model": _required(env, EMBED_MODEL_ENV),
        "apiKey": env.get(EMBED_KEY_ENV, ""),
    }
    if env.get(EMBED_DIMENSIONS_ENV):
        configuration["dimensions"] = int(env[EMBED_DIMENSIONS_ENV])
    return get_embedding_model("openAICompatible", {"configuration": configuration, "isDefault": True})


QUESTION_PROMPT = (
    "Write one question a colleague might type into a search box to find the passage below. "
    "Use your own words: do not copy more than three consecutive words from the passage. "
    "Answer with the question only.\n\nPassage:\n{passage}"
)


@dataclass
class QuestionWriter:
    """Asks a chat model for one question per passage, charged to ``budget``."""

    ask: Callable[[str], Any]
    budget: Budget
    failures: list[str] = field(default_factory=list)

    async def question(self, passage: str) -> str | None:
        self.budget.charge_llm()
        try:
            reply = await self.ask(QUESTION_PROMPT.format(passage=passage[:4000]))
        except Exception as e:  # one failed question must not end the run
            self.failures.append(type(e).__name__)
            return None
        text = getattr(reply, "content", reply)
        text = text if isinstance(text, str) else str(text)
        line = text.strip().splitlines()[0].strip() if text.strip() else ""
        return line or None


def real_question_writer(budget: Budget, env: dict[str, str] | None = None) -> QuestionWriter:
    """The production ``openAICompatible`` chat model (``get_generator_model``) from ``EVAL_LLM_*``."""
    from app.utils.aimodels import get_generator_model

    env = dict(os.environ) if env is None else env
    model = get_generator_model("openAICompatible", {
        "configuration": {
            "endpoint": _required(env, LLM_ENDPOINT_ENV),
            "model": _required(env, LLM_MODEL_ENV),
            "apiKey": env.get(LLM_KEY_ENV, ""),
        },
        "isDefault": True,
    })
    return QuestionWriter(ask=model.ainvoke, budget=budget)
