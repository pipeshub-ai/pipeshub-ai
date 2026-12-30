"""A question someone is waiting on is embedded as a query, never as a document batch.

The local embedding server encodes a request marked ``X-Embedding-Priority: query`` ahead of indexing batches (``EncodeGate``), and
the capacity governor counts it as ``QUERY_EMBED``, which is always critical. The client marks only ``embed_query`` and
``aembed_query``; a search that embeds its question through a document method waits behind every indexing batch queued before it.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import logging
from pathlib import Path

import httpx
import pytest

from app.capacity.budget_policy import HUGE, LARGE, SMALL, Family, is_critical
from app.config.constants.ai_models import (
    EMBEDDING_PRIORITY_HEADER,
    EMBEDDING_PRIORITY_QUERY,
)
from app.embedding_main import EncodeGate, EncodePriority, embed_demand

APP = Path(__file__).resolve().parents[4] / "app"

# Code that embeds only what a person is waiting on: a search's question. Every embed here is a query.
QUERY_PATHS = (
    "modules/retrieval/",
    "modules/memory_index/search.py",
    "agents/actions/knowledge_graph/",
)
# Methods that embed texts as documents (stored passages), or hand texts to something that does.
DOCUMENT_METHODS = frozenset({"embed", "embed_documents", "aembed_documents", "embed_documents_witnessed"})
QUERY_METHODS = frozenset({"embed_query", "aembed_query"})


def _on_query_path(rel: str) -> bool:
    return any(rel == p or (p.endswith("/") and rel.startswith(p)) for p in QUERY_PATHS)


def document_embeds(root: Path) -> list[str]:
    """``<path>:<line> <receiver>.<method>`` for every document-method call on a query path, sparse (in-process) receivers left out."""
    found: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if not _on_query_path(rel):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if not any(m in text for m in DOCUMENT_METHODS):
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in DOCUMENT_METHODS:
                receiver = ast.unparse(node.func.value)
                if "sparse" not in receiver.lower():
                    found.append(f"{rel}:{node.lineno} {receiver}.{node.func.attr}")
    return found


@functools.cache
def _query_method_bodies() -> list[tuple[str, set[str]]]:
    out: list[tuple[str, set[str]]] = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "embed_query" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in QUERY_METHODS:
                called = {n.attr for n in ast.walk(node) if isinstance(n, ast.Attribute)}
                out.append((f"{path.relative_to(APP).as_posix()}:{node.lineno} {node.name}", called))
    return out


@pytest.mark.timeout(300)
def test_no_question_on_a_query_path_is_embedded_as_a_document() -> None:
    assert document_embeds(APP) == []


def test_the_guard_finds_a_question_embedded_as_a_document(tmp_path: Path) -> None:
    (tmp_path / "modules" / "memory_index").mkdir(parents=True)
    (tmp_path / "modules" / "memory_index" / "search.py").write_text(
        "async def dense(embedder, sparse_embedder, q):\n"
        "    await sparse_embedder.embed_documents([q])\n"
        "    return await embedder.embed([q])\n"
    )
    assert document_embeds(tmp_path) == ["modules/memory_index/search.py:3 embedder.embed"]


@pytest.mark.timeout(300)
def test_no_query_method_hands_its_text_to_a_document_method() -> None:
    """A wrapper (rate limit, call events, a provider adapter) keeps the query lane: its query methods call query methods."""
    wrong = [site for site, called in _query_method_bodies() if called & (DOCUMENT_METHODS | {"_documents_inner"})]
    assert wrong == []


# ---- the client marks queries, end to end over HTTP ----

def _server_client(seen: list[httpx.Request], monkeypatch: pytest.MonkeyPatch):  # noqa: ANN202
    from app.utils.embedding_server_client import EmbeddingServerEmbeddings

    # A proxy in the environment gets its own transport, which the mock below does not replace.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        size = len(__import__("json").loads(request.content)["input"])
        return httpx.Response(200, json={"object": "list", "model": "m", "usage": {"prompt_tokens": 1, "total_tokens": 1},
                                         "data": [{"object": "embedding", "index": i, "embedding": [0.5, 0.5]} for i in range(size)]})

    client = EmbeddingServerEmbeddings(model="m")
    client._http_async._transport = httpx.MockTransport(answer)
    client._http._transport = httpx.MockTransport(answer)
    return client


def _priority(request: httpx.Request) -> str | None:
    return request.headers.get(EMBEDDING_PRIORITY_HEADER)


async def test_the_local_server_client_marks_a_query_and_not_a_document_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []
    client = _server_client(seen, monkeypatch)
    await client.aembed_query("checkout latency")
    await client.aembed_documents(["a passage"])
    await asyncio.to_thread(client.embed_query, "checkout latency")
    assert [_priority(r) for r in seen] == [EMBEDDING_PRIORITY_QUERY, None, EMBEDDING_PRIORITY_QUERY]


async def test_a_memory_search_question_reaches_the_server_marked_as_a_query(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.memory_index.host import ConfiguredMemoryEmbedder
    from app.modules.memory_index.search import MemorySearch
    from tests.support.memory_index_contract import PERSON

    seen: list[httpx.Request] = []
    embedder = ConfiguredMemoryEmbedder(_server_client(seen, monkeypatch), "m", 2)
    search = MemorySearch(index=object(), embedder=embedder, logger=logging.getLogger("t"))  # type: ignore[arg-type]
    assert await search._dense_query("what did I say about refunds", "org-1", PERSON) == [0.5, 0.5]
    assert [_priority(r) for r in seen] == [EMBEDDING_PRIORITY_QUERY]


# ---- the query lane on the server and in the governor (on main; pinned) ----

@pytest.mark.parametrize("cls", [None, SMALL, LARGE, HUGE])
def test_a_query_embed_is_always_critical_to_the_governor(cls: str | None) -> None:
    assert is_critical(Family.QUERY_EMBED, cls)
    assert embed_demand(EncodePriority.QUERY, cls).family is Family.QUERY_EMBED


async def test_the_encode_gate_serves_a_marked_query_before_bulk_already_waiting() -> None:
    gate = EncodeGate(capacity=2, reserved_for_queries=0)
    await gate.acquire(EncodePriority.BULK)
    await gate.acquire(EncodePriority.BULK)
    order: list[str] = []

    async def take(priority: EncodePriority, name: str) -> None:
        await gate.acquire(priority)
        order.append(name)
        gate.release(priority)

    bulk = asyncio.ensure_future(take(EncodePriority.BULK, "bulk"))
    await asyncio.sleep(0)
    query = asyncio.ensure_future(take(EncodePriority.from_header(EMBEDDING_PRIORITY_QUERY), "query"))
    await asyncio.sleep(0)
    gate.release(EncodePriority.BULK)
    await asyncio.gather(bulk, query)
    assert order == ["query", "bulk"]
