"""A record's points under a point policy, built by the indexer's own code.

``documents_for`` runs ``VectorStore.index_documents`` (block classification, ``_process_text_blocks``,
table rows, ``_group_table_row_documents`` under C, titles) and keeps the documents it hands to
``_create_embeddings``, the step that would embed and write them. Everything around that step (the
collection, the graph, membership, leases, precision fences) is stubbed: it decides nothing about which
points exist or what they say. The record summary point is not built (``record=None``); it is one point
per record under every policy.

``vector_points`` turns embedded documents into ``VectorPoint``s as ``_embed_and_upsert_documents`` does:
the same id (``deterministic_point_id``), payload (``vector_point_payload``) and sparse text. The
precision and revision stamps it adds are left out; nothing in search reads them.
"""
from __future__ import annotations

import contextlib
import logging
import os
from typing import TYPE_CHECKING, Any

from app.modules.transformers import vectorstore as vs
from app.services.vector_db.membership import (
    reset_membership_context,
    set_membership_context,
    vector_point_payload,
)
from app.services.vector_db.models import VectorPoint

if TYPE_CHECKING:
    from collections.abc import Iterator

    from langchain_core.documents import Document

    from app.models.blocks import BlocksContainer
    from app.services.vector_db.models import SparseVector

POLICIES = ("A", "B", "C", "W")
EVAL_CONNECTOR_ID = "point-policy-eval"
_logger = logging.getLogger("point_policy_eval")


@contextlib.contextmanager
def point_policy(policy: str) -> Iterator[None]:
    """``EMBED_POINT_POLICY`` set to ``policy`` for the block; the indexer reads it on every call."""
    if policy not in POLICIES:
        raise ValueError(f"unknown point policy {policy!r}")
    before = os.environ.get(vs._POINT_POLICY_ENV)
    os.environ[vs._POINT_POLICY_ENV] = policy
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(vs._POINT_POLICY_ENV, None)
        else:
            os.environ[vs._POINT_POLICY_ENV] = before


class _DocumentCapture(vs.VectorStore):
    """A VectorStore whose only effect is to keep the documents a fresh index would embed."""

    def __init__(self, window: vs._Window | None) -> None:
        self.logger = _logger
        self.model_window = window
        self.embedding_size = None
        self.captured: list[Any] = []

    async def get_embedding_model_instance(self) -> bool:
        return False  # not a multimodal model: images embed as their description, as on a text model

    async def _ensure_collection(self, org_id: str, record: object, embedding_size: int | None) -> str:
        return "capture"

    async def _bind_membership(self, virtual_record_id: str, record: object = None, org_id: str | None = None):  # noqa: ANN202
        return set_membership_context([EVAL_CONNECTOR_ID], [], [], None)

    async def _create_embeddings(self, documents: list, *args: object, **kwargs: object) -> None:
        self.captured.extend(documents)

    async def _cleanup_orphaned_embeddings_if_needed(self, *args: object, **kwargs: object) -> None:
        return None

    async def _resync_membership_after_write(self, *args: object, **kwargs: object) -> None:
        return None

    async def _check_for_leaks(self, *args: object, **kwargs: object) -> None:
        return None

    async def delete_blocks_by_ids(self, *args: object, **kwargs: object) -> None:
        return None


async def documents_for(
    blocks: BlocksContainer, virtual_record_id: str, org_id: str, policy: str, window: vs._Window | None = None,
) -> list[Document]:
    """The text documents a fresh index of ``blocks`` embeds under ``policy``. Image points of a multimodal
    model (dicts, not documents) are dropped: they are the same under every policy."""
    from langchain_core.documents import Document

    capture = _DocumentCapture(window if policy in vs._BLOCK_POLICIES else None)
    with point_policy(policy):
        await capture.index_documents(blocks, org_id, virtual_record_id, virtual_record_id)
    return [d for d in capture.captured if isinstance(d, Document)]


async def model_window(embeddings: object, policy: str) -> vs._Window | None:
    """The input window the indexer would cut B and C points to for ``embeddings`` (None: the cl100k ceiling)."""
    with point_policy(policy):
        return await vs._model_window(embeddings)


def sparse_text(document: Document) -> str:
    extra = document.metadata.get(vs._SPARSE_EXTRA)
    return f"{document.page_content}\n{extra}" if extra else document.page_content


def vector_points(
    documents: list[Document], dense: list[list[float]], sparse: list[SparseVector | None],
) -> list[VectorPoint]:
    tokens = set_membership_context([EVAL_CONNECTOR_ID], [], [], None)
    try:
        return [
            VectorPoint(
                id=vs.deterministic_point_id(doc.metadata, doc.page_content),
                dense_vector=d,
                sparse_vector=s,
                payload=vector_point_payload(
                    {k: v for k, v in doc.metadata.items() if k != vs._SPARSE_EXTRA}, doc.page_content,
                ),
            )
            for doc, d, s in zip(documents, dense, sparse, strict=True)
        ]
    finally:
        reset_membership_context(tokens)


def embedding_batches(documents: list[Document]) -> list[list[Document]]:
    """How the indexer splits one record's documents into embedding requests for an OpenAI-compatible
    endpoint (``_batch_documents_by_size``: 50 documents or 100k characters)."""
    return [batch for _, batch in vs._batch_documents_by_size(
        documents, vs._DEFAULT_DOCUMENT_BATCH_SIZE, vs._DEFAULT_DOCUMENT_BATCH_CHARS)]


def token_count(text: str) -> int:
    return vs._token_len(text)
