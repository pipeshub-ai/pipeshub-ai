"""Operator settings for the layout autotuner, read from the environment on each pass."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from app.services.vector_db.qdrant.memory_sizing import parse_memory_size
from app.services.vector_db.storage_layout import (
    BINARY_ENCODING_ENV,
    BINARY_QUERY_ENCODING_ENV,
    PRESET_DEFAULT,
    PRESET_ENV,
    QUANTIZATION_ENV,
    TIER_ENVS,
    TURBO_BITS_ENV,
)
from app.utils.env_flags import parse_env_flag
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Mapping

MODE_ENV = "VECTOR_STORAGE_AUTOTUNE"
ALLOW_LOSSY_ENV = "VECTOR_STORAGE_AUTOTUNE_ALLOW_LOSSY"
MIN_INTERVAL_ENV = "VECTOR_STORAGE_AUTOTUNE_MIN_INTERVAL_S"
MEMORY_LIMIT_ENV = "QDRANT_MEMORY_LIMIT"

# Long enough for a rebuild of a few-million-point collection on a network disk to finish and be measured.
DEFAULT_MIN_INTERVAL_S = 6 * 3600
# Below this a second rebuild could start while the first is still queued behind ingestion.
MIN_INTERVAL_FLOOR_S = 600

# Settings that mean the operator chose where structures live; the autotuner then only reports. A preset names
# tiers too.
_OPERATOR_LAYOUT_ENVS = (PRESET_ENV, *TIER_ENVS.values())
# Settings that choose only the quantization: the autotuner keeps it and still places the structures, since a
# quantization alone says nothing about memory (it left the copy and graph cold before this split).
_QUANTIZATION_ENVS = (QUANTIZATION_ENV, BINARY_ENCODING_ENV, BINARY_QUERY_ENCODING_ENV, TURBO_BITS_ENV)


class Mode(Enum):
    AUTO = "auto"
    PLAN = "plan"
    OFF = "off"


@dataclass(frozen=True)
class AutotuneSettings:
    mode: Mode = Mode.AUTO
    allow_lossy: bool = False
    min_interval_s: float = DEFAULT_MIN_INTERVAL_S
    operator_owned: bool = False
    quantization_owned: bool = False
    # QDRANT_MEMORY_LIMIT is set. Without it there is no budget: Qdrant 1.20 reports the host's RAM when it runs
    # without a container limit, and PipesHub cannot tell that from a container limit.
    memory_limit_set: bool = True

    @classmethod
    def from_env(cls, logger: logging.Logger, env: Mapping[str, str] | None = None) -> AutotuneSettings:
        env = os.environ if env is None else env
        return cls(
            mode=_mode(env.get(MODE_ENV), logger),
            allow_lossy=parse_env_flag(ALLOW_LOSSY_ENV, env.get(ALLOW_LOSSY_ENV), default=False),
            min_interval_s=_interval(env.get(MIN_INTERVAL_ENV), logger),
            operator_owned=_operator_owned(env),
            quantization_owned=any((env.get(name) or "").strip() for name in _QUANTIZATION_ENVS),
            memory_limit_set=parse_memory_size(env.get(MEMORY_LIMIT_ENV)) is not None,
        )


def _operator_owned(env: Mapping[str, str]) -> bool:
    # The default preset asks for the store's own layout, which is the autotuner's to change.
    return any(
        (value := (env.get(name) or "").strip()) and not (name == PRESET_ENV and value.lower() == PRESET_DEFAULT)
        for name in _OPERATOR_LAYOUT_ENVS
    )


def _mode(raw: str | None, logger: logging.Logger) -> Mode:
    text = (raw or "").strip().lower()
    if not text:
        return Mode.AUTO
    try:
        return Mode(text)
    except ValueError:
        # Unrecognised means the operator meant something else: planning only is the safe reading.
        log_event(logger, "vector_storage.autotune.bad_setting", level=logging.WARNING,
                  setting=MODE_ENV, fallback=Mode.PLAN.value)
        return Mode.PLAN


def _interval(raw: str | None, logger: logging.Logger) -> float:
    text = (raw or "").strip()
    if not text:
        return float(DEFAULT_MIN_INTERVAL_S)
    try:
        value = float(text)
    except ValueError:
        log_event(logger, "vector_storage.autotune.bad_setting", level=logging.WARNING,
                  setting=MIN_INTERVAL_ENV, fallback=DEFAULT_MIN_INTERVAL_S)
        return float(DEFAULT_MIN_INTERVAL_S)
    return max(float(MIN_INTERVAL_FLOOR_S), value)
