"""The storage layout new vector collections are created with, as the operator sets it.

Every knob is optional. Unset, nothing counts as chosen: a new collection gets
the store's own default layout, and ``reconcile_storage_layout`` leaves an
existing collection's quantization and memory tiers alone. A value that is not one of the listed
choices is ignored with a warning, as the other vector-store knobs are; a
combination no store can build (an encoding without its quantization, a pinned
tier where none is allowed) raises ``ValueError``.

The knobs are store-neutral: each store maps what it supports and refuses the
rest when it creates a collection. Full table: docs/deployment/qdrant-search-tuning.md.
"""

from __future__ import annotations

import os
from dataclasses import replace
from enum import Enum
from typing import TYPE_CHECKING, TypeVar

from app.services.vector_db.errors import UnsupportedStorageLayout
from app.services.vector_db.layout_autotune.model import (
    BALANCED_HNSW_MEMORY,
    BALANCED_QUANTIZATION,
)
from app.services.vector_db.models import (
    BinaryEncoding,
    BinaryQueryEncoding,
    CollectionConfig,
    MemoryTier,
    QuantizationType,
    StorageTiers,
    TurboBits,
)
from app.utils.logger import create_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

logger = create_logger("vector_storage_layout")

PRESET_ENV = "VECTOR_STORAGE_PRESET"
QUANTIZATION_ENV = "VECTOR_QUANTIZATION"
BINARY_ENCODING_ENV = "VECTOR_BINARY_ENCODING"
BINARY_QUERY_ENCODING_ENV = "VECTOR_BINARY_QUERY_ENCODING"
TURBO_BITS_ENV = "VECTOR_TURBO_BITS"
TIER_ENVS = {
    "originals": "VECTOR_MEMORY_ORIGINALS",
    "quantized": "VECTOR_MEMORY_QUANTIZED",
    "hnsw": "VECTOR_MEMORY_HNSW",
    "payload": "VECTOR_MEMORY_PAYLOAD",
    "payload_indexes": "VECTOR_MEMORY_PAYLOAD_INDEXES",
    "sparse_index": "VECTOR_MEMORY_SPARSE_INDEX",
}

PRESET_DEFAULT = "default"
# The layout staging ran by hand on Qdrant 1.20 before TurboQuant: a 1-bit copy pinned in RAM and
# scored with an 8-bit query, the graph primed into the page cache, and the
# originals, sparse index and payload left on disk (the legacy on_disk flags,
# which stay at their defaults).
PRESET_LOW_MEMORY = "low_memory"
# The recommended layout for a collection that has outgrown RAM, the same one the layout autotuner moves to
# (docs/deployment/vector-storage-autotune.md).
PRESET_BALANCED = "balanced"
_PRESETS: dict[str, dict] = {
    PRESET_DEFAULT: {},
    PRESET_BALANCED: {
        "quantization": BALANCED_QUANTIZATION.kind,
        "quantization_configured": True,
        "turbo_bits": BALANCED_QUANTIZATION.turbo_bits,
        "tiers": StorageTiers(quantized=BALANCED_QUANTIZATION.memory, hnsw=BALANCED_HNSW_MEMORY),
    },
    PRESET_LOW_MEMORY: {
        "quantization": QuantizationType.BINARY,
        "quantization_configured": True,
        "binary_encoding": BinaryEncoding.ONE_BIT,
        "binary_query_encoding": BinaryQueryEncoding.SCALAR8BITS,
        "tiers": StorageTiers(quantized=MemoryTier.PINNED, hnsw=MemoryTier.CACHED),
    },
}

_E = TypeVar("_E", bound=Enum)


def _env_choice(name: str, enum: type[_E], aliases: dict[str, _E] | None = None) -> _E | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    text = raw.strip().lower().replace("-", "_")
    if aliases and text in aliases:
        return aliases[text]
    try:
        return enum(text)
    except ValueError:
        logger.warning(
            "%s=%r is not one of %s; ignoring it", name, raw, ", ".join(e.value for e in enum)
        )
        return None


_TURBO_ALIASES = {"1": TurboBits.BITS1, "1.5": TurboBits.BITS1_5, "2": TurboBits.BITS2,
                  "4": TurboBits.BITS4, "8": TurboBits.BITS8}


def _preset() -> dict:
    raw = os.getenv(PRESET_ENV)
    if raw is None or not raw.strip():
        return {}
    name = raw.strip().lower().replace("-", "_")
    if name not in _PRESETS:
        logger.warning("%s=%r is not one of %s; ignoring it", PRESET_ENV, raw, ", ".join(_PRESETS))
        return {}
    return dict(_PRESETS[name])


def configured_collection_config(base: CollectionConfig) -> CollectionConfig:
    """``base`` with the operator's storage layout applied: the preset, then each knob over it."""
    chosen = _preset()
    tiers = chosen.pop("tiers", StorageTiers())

    quantization = _env_choice(QUANTIZATION_ENV, QuantizationType)
    if quantization is not None and quantization != chosen.get("quantization"):
        # A different quantization drops the preset's encodings, which belong to its own type.
        chosen = {k: v for k, v in chosen.items() if k not in ("binary_encoding", "binary_query_encoding", "turbo_bits")}
        chosen.update(quantization=quantization, quantization_configured=True)
    for key, env, enum, aliases in (
        ("binary_encoding", BINARY_ENCODING_ENV, BinaryEncoding, None),
        ("binary_query_encoding", BINARY_QUERY_ENCODING_ENV, BinaryQueryEncoding, None),
        ("turbo_bits", TURBO_BITS_ENV, TurboBits, _TURBO_ALIASES),
    ):
        value = _env_choice(env, enum, aliases)
        if value is not None:
            chosen[key] = value
            chosen["quantization_configured"] = True

    tier_values = {}
    for name, env in TIER_ENVS.items():
        value = _env_choice(env, MemoryTier)
        if value is not None:
            tier_values[name] = value
    if tier_values:
        tiers = replace(tiers, **tier_values)
    if tiers.configured():
        chosen["tiers"] = tiers

    if not chosen:
        return base
    # CollectionConfig validates the combination and raises ValueError for one no store builds.
    return replace(base, **chosen)


def new_collection_config(embedding_size: int, *, enable_sparse: bool) -> CollectionConfig:
    return configured_collection_config(
        CollectionConfig(embedding_size=embedding_size, enable_sparse=enable_sparse)
    )


def refuse_unsupported(
    store: str,
    collection_name: str,
    config: CollectionConfig,
    *,
    quantization_ok: Callable[[CollectionConfig], bool],
    allowed_tiers: Mapping[str, frozenset[MemoryTier]],
) -> None:
    """Raise ``UnsupportedStorageLayout`` when ``config`` chose something ``store`` cannot build.

    Only what was chosen is checked: the default quantization is the store's own
    business, as it always was, and an unset tier asks for nothing.
    """
    if config.quantization_configured and not quantization_ok(config):
        raise UnsupportedStorageLayout(
            f"{store} cannot build quantization={config.quantization.value}"
            f"{_encoding_text(config)} for '{collection_name}'"
        )
    for name, tier in config.tiers.configured().items():
        if tier not in allowed_tiers.get(name, frozenset()):
            raise UnsupportedStorageLayout(
                f"{store} cannot place {name} in memory tier '{tier.value}' for '{collection_name}'"
            )


def _encoding_text(config: CollectionConfig) -> str:
    parts = [
        f"{label}={value.value}"
        for label, value in (
            ("binary_encoding", config.binary_encoding),
            ("binary_query_encoding", config.binary_query_encoding),
            ("turbo_bits", config.turbo_bits),
        )
        if value is not None
    ]
    return f" ({', '.join(parts)})" if parts else ""
