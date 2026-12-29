"""Every place the application sends text or images to an embedding model, and what each one does about the provider's rate limit.

* ``ADMIT``: the indexing record path. It waits for an admission before it sends (``embed_rate``), because only that path runs
  where waits and hand-backs make sense.
* ``DEBIT``: a caller outside the fleet's queue (a query, an entity write, a health probe). It is never delayed; what it sends is
  charged to the provider's bucket so the indexing path leaves room for it (the "wire floor", ``RateLimitedEmbeddings``).
* ``EXEMPT``: nothing remote is asked for: a local sparse model, or the client implementations themselves.

``CALL_SITES`` is checked against the source by ``tests/unit/services/llm_gateway/test_embed_call_sites.py``: a new call to an
embeddings method that is not listed here fails that test. Keys are ``<path under app/>::<qualified function name>``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

# What the wire floor charges a call as, by the embeddings method it makes: texts that are stored are index load, a query is query load. A
# DEBIT site's ``debit_kind`` must equal this for every method it calls (checked by test_embed_call_sites.py), so the table and the
# wrapper cannot disagree.
DEBIT_KIND_BY_METHOD: Final[dict[str, Literal["index", "query"]]] = {
    "embed_documents": "index",
    "aembed_documents": "index",
    "embed_query": "query",
    "aembed_query": "query",
}

ADMIT: Final = "admit"
DEBIT: Final = "debit"
EXEMPT: Final = "exempt"


@dataclass(frozen=True)
class Site:
    kind: Literal["admit", "debit", "exempt"]
    reason: str
    debit_kind: Literal["index", "query"] | None = None  # for a DEBIT site: which load it is counted as


def admit(reason: str) -> Site:
    return Site(ADMIT, reason)


def debit(kind: Literal["index", "query"], reason: str) -> Site:
    return Site(DEBIT, reason, kind)


def exempt(reason: str) -> Site:
    """A site that sends nothing to a remote provider. The reason is required."""
    if not reason.strip():
        raise ValueError("an exempt call site needs a reason")
    return Site(EXEMPT, reason)


_SPARSE = "BM25 sparse vectors are computed in this process; no provider is called"

CALL_SITES: Final[dict[str, Site]] = {
    # indexing record path
    "modules/transformers/vectorstore.py::VectorStore._embed_once": admit("text batches of an indexing record, and a batch resent one text at a time"),
    "modules/transformers/vectorstore.py::VectorStore._process_image_embeddings": admit("images of an indexing record, in sequential chunks"),
    "modules/transformers/embed_admission.py::embed_images_admitted": admit("images of an indexing record, sent in chunks under an admission"),
    "modules/transformers/vectorstore.py::VectorStore._build_embedding_model": debit("query", "one probe request to learn the vector size"),
    "modules/transformers/vectorstore.py::VectorStore.ask_embedding_model": debit("query", "one probe request to see that the model still answers"),
    "modules/transformers/vectorstore.py::VectorStore._compute_sparse_embeddings": exempt(_SPARSE),
    # entity store: writes and queries
    "modules/transformers/entity_vectorstore.py::EntityVectorStore._embed": debit("index", "entity writes, from a worker thread"),
    "modules/transformers/entity_vectorstore.py::EntityVectorStore._embedding_dimension": debit("query", "one probe request to learn the vector size"),
    "modules/transformers/entity_vectorstore.py::EntityVectorStore._query_vectors": debit("query", "entity queries"),
    "modules/transformers/entity_vectorstore.py::EntityVectorStore._embed_sparse": exempt(_SPARSE),
    # search
    "modules/retrieval/retrieval_service.py::RetrievalService._execute_parallel_searches.embed": debit("query", "the query's dense vector"),
    "modules/retrieval/retrieval_service.py::RetrievalService._execute_parallel_searches": exempt(_SPARSE),
    "modules/retrieval/retrieval_service.py::RetrievalService._lexical_legs": exempt(_SPARSE),
    "modules/retrieval/retrieval_service.py::_embed_within.all_sparse": exempt(_SPARSE),
    # other callers of the key
    "agents/agent_loop/skills/semantic_index.py::SemanticSkillIndex._embed_one": debit("query", "a skill lookup"),
    "agents/agent_loop/skills/semantic_index.py::SemanticSkillIndex._embed_query": debit("query", "a skill lookup"),
    "agents/agent_loop/skills/semantic_index.py::SemanticSkillIndex.rebuild": debit("index", "the skill catalog's embeddings"),
    "modules/memory_index/host.py::ConfiguredMemoryEmbedder.embed": debit("index", "the memory passages the projector stores"),
    "modules/memory_index/host.py::ConfiguredMemoryEmbedder.embed_query": debit("query", "a memory search's question"),
    "modules/memory_index/host.py::MemoryIndexHost._build": debit("index", "the memory index's vector-size probe"),
    "modules/memory_index/projector.py::MemoryProjector._write": exempt(_SPARSE),
    "modules/memory_index/search.py::MemorySearch._lexical_query": exempt(_SPARSE),
    "modules/memory_index/search.py::MemorySearch._dense_query": exempt(
        "the memory embedder's embed_query (ConfiguredMemoryEmbedder.embed_query, listed above) makes and charges the call"
    ),
    "api/routes/health.py::_embed_with_timeout": debit("index", "an admin's health check"),
    "api/routes/health.py::verify_embedding_health": debit("query", "an admin's health check"),
    "api/routes/health.py::_probe_image_embedding": exempt(
        "image providers build their own SDK clients, which the embeddings wrapper does not wrap: nothing is charged to the key"
    ),
    "utils/aimodels.py::_bedrock_embeddings_class._DocumentTypedBedrockEmbeddings.aembed_documents": exempt(
        "the Bedrock client beneath the embeddings wrapper: the wrapper charges the key once for the whole call, "
        "so the client's own per-text sends are not charged again"
    ),
    "services/llm_gateway/embedding_gateway.py::EmbeddingGateway._query": debit("query", "the vector-size probe"),
    # a collection whose manifest entry lost its model: its stored chunks re-embedded to tell which model built them
    "services/vector_db/embed_probe.py::probe_collection": debit(
        "index", "up to 128 stored chunks, once per query-service start or admin repair run, for an entry that names no model"
    ),
    "services/vector_db/manifest_repair.py::_apply": debit("index", "one text, to learn the vector size an admin's repair writes"),
}

def _build_extra() -> dict[str, Site]:
    """The sites this build adds (``app.edition.extra_embed_call_sites``)."""
    from app.edition import extra_embed_call_sites

    extra: dict[str, Site] = {}
    for name, kind, reason, debit_kind in extra_embed_call_sites():
        if kind == DEBIT:
            if debit_kind not in ("index", "query"):
                raise ValueError(f"{name}: a debit site names its load")
            extra[name] = debit(debit_kind, reason)
        elif kind == ADMIT:
            extra[name] = admit(reason)
        else:
            extra[name] = exempt(reason)
    return extra


CALL_SITES.update(_build_extra())

# Files that hold the embedding clients themselves: their own method names are not call sites.
IMPLEMENTATION_FILES: Final = frozenset({
    "utils/custom_embeddings.py",
    "utils/embedding_server_client.py",
    "utils/embedding_response_adapter.py",
    "utils/model_call_events.py",
    "services/llm_gateway/embed_rate.py",
    "services/vector_db/sparse_embeddings.py",
})
IMPLEMENTATION_PREFIXES: Final = ("services/embeddings/",)
