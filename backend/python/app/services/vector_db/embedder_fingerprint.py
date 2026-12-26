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

# What an admin runs to restore a collection's lost model label (named in the admin log lines, never to a reader).
REPAIR_COMMAND = "python -m app.services.vector_db.manifest_repair"


class EmbedderMismatchError(Exception):
    """The collection holds vectors of another embedding model than the one in use."""

    _WHAT = "holds vectors of another embedding model"

    def __init__(self, collection: str) -> None:
        super().__init__(f"collection '{collection}' {self._WHAT}")
        self.collection = collection


class EmbedderLabelMissingError(EmbedderMismatchError):
    """The collection holds vectors and its manifest entry names no model, so a Private floor refuses it.

    Its vectors are usually the configured model's (the label was lost), but an index adopted from before models were
    recorded can be another model's. The start-up heal restores the label when the vectors prove the configured model
    built them, and ``python -m app.services.vector_db.manifest_repair`` otherwise; when they are another model's, an
    admin switches back to that model or reindexes.
    """

    _WHAT = "names no embedding model"


def same_embedder(stored: str | None, current: str | None) -> bool:
    if not current:
        return True
    if not stored:
        if env_deployment_floor() is None:
            return True
        stored = DEFAULT_EMBEDDING_MODEL
    return normalize_embedding_model_name(stored) == normalize_embedding_model_name(current)
