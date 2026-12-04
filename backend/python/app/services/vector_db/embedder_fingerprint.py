"""Which embedder an index holds vectors of, checked on every write and every search.

The collection manifest already records the model and dimension each collection was written with, and the precision
pin (``collection_pin``) the weight precision. A collection that holds points takes vectors of that model only: a
write of another model is refused, and a search with another model answers an explicit error, never an empty result
(vectors of two models are not comparable, whatever their dimension: bge-m3 and bge-large-en-v1.5 are both 1024).
An entry that names no model (written before models were recorded) is named by the next write.
"""

from __future__ import annotations

from app.utils.embedding_model_name import normalize_embedding_model_name


class EmbedderMismatchError(Exception):
    """The collection holds vectors of another embedding model than the one in use."""

    def __init__(self, collection: str) -> None:
        super().__init__(f"collection '{collection}' holds vectors of another embedding model")
        self.collection = collection


def same_embedder(stored: str | None, current: str | None) -> bool:
    if not stored or not current:
        return True
    return normalize_embedding_model_name(stored) == normalize_embedding_model_name(current)
