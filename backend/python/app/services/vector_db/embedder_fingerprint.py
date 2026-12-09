"""Which embedder an index holds vectors of, checked on every write and every search.

The collection manifest already records the model and dimension each collection was written with, and the precision
pin (``collection_pin``) the weight precision. A collection that holds points takes vectors of that model only: a
write of another model is refused, and a search with another model answers an explicit error, never an empty result
(vectors of two models are not comparable, whatever their dimension: bge-m3 and bge-large-en-v1.5 are both 1024).
An index that names no model (written before models were recorded, or never entered in the manifest) is named by its
next write, except on an install held to a Private mode: there it counts as built by ``DEFAULT_EMBEDDING_MODEL``, the
fallback every install embedded with before Private modes, so the Private fallback (bge-m3) is refused, not relabelled.
"""

from __future__ import annotations

from app.ai_mode.contract import env_deployment_floor
from app.config.constants.ai_models import DEFAULT_EMBEDDING_MODEL
from app.utils.embedding_model_name import normalize_embedding_model_name


class EmbedderMismatchError(Exception):
    """The collection holds vectors of another embedding model than the one in use."""

    def __init__(self, collection: str) -> None:
        super().__init__(f"collection '{collection}' holds vectors of another embedding model")
        self.collection = collection


def same_embedder(stored: str | None, current: str | None) -> bool:
    if not current:
        return True
    if not stored:
        if env_deployment_floor() is None:
            return True
        stored = DEFAULT_EMBEDDING_MODEL
    return normalize_embedding_model_name(stored) == normalize_embedding_model_name(current)
