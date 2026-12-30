"""The AI-mode contract: ``profiles.json`` beside this module, a byte-identical copy of ``contracts/ai-mode/profiles.json``.

Node keeps the same copy (``backend/nodejs/apps/src/modules/ai_mode/profiles.json``); the cohesion tests fail when
either differs from the source. The contract says what each mode allows, never a token, slot or thread budget.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from app.utils.env_flags import parse_env_flag

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.ai_mode.policy import ModePolicy

AiMode = Literal["cloud", "cpu", "gpu_small", "gpu_large"]
CLOUD: Final[AiMode] = "cloud"
CONTRACT_PATH: Final = Path(__file__).with_name("profiles.json")
# Deployment settings: the mode a deployment may not go below (unset: none) and the release switch for Private modes.
AI_MODE_ENV: Final = "PIPESHUB_AI_MODE"
PRIVATE_MODES_ENV: Final = "PIPESHUB_PRIVATE_AI_MODES"
Liveness = Literal["live", "live_per_record", "restart", "reindex"]


class ContractError(ValueError):
    """The contract file does not have the shape this code reads."""


class InvalidAiModeEnv(ValueError):
    """``PIPESHUB_AI_MODE`` names no mode. Refused rather than read as unset: a mistyped Private mode must not run
    the deployment as cloud."""

    reason_code = "invalid_ai_mode_env"

    def __init__(self, value: str) -> None:
        super().__init__(f"{AI_MODE_ENV}={value!r} is not a mode: use cloud, cpu, gpu_small or gpu_large, or leave it empty")


@dataclass(frozen=True)
class OverrideSpec:
    """One key an admin may set on top of a mode (closed list; unknown keys are refused by Node, dropped here)."""

    key: str
    type: Literal["bool", "int", "enum"]
    liveness: Liveness
    modes: Literal["*", "private"]
    policy: str
    values: tuple[str, ...] = ()
    minimum: int | None = None
    maximum: int | None = None
    consumer: str | None = None

    def accepts(self, value: object) -> bool:
        if self.type == "bool":
            return isinstance(value, bool)
        if self.type == "int":
            return (
                isinstance(value, int)
                and not isinstance(value, bool)
                and (self.minimum is None or value >= self.minimum)
                and (self.maximum is None or value <= self.maximum)
            )
        return isinstance(value, str) and value in self.values

    def applies_to(self, *, private: bool) -> bool:
        return self.modes == "*" or private


@dataclass(frozen=True)
class Contract:
    version: int
    modes: Mapping[str, Mapping[str, Any]]
    order: tuple[AiMode, ...]
    overrides: Mapping[str, OverrideSpec]
    deployment_only: Mapping[str, Mapping[str, Any]]
    raw: Mapping[str, Any]

    def knows(self, mode: object) -> bool:
        return isinstance(mode, str) and mode in self.modes

    def is_private(self, mode: str) -> bool:
        return bool(self.modes[mode]["private"])

    def policy(self, mode: AiMode) -> ModePolicy:
        from app.ai_mode.policy import policy_from_json

        return policy_from_json(mode, self.modes[mode]["policy"])

    def strictness(self, mode: AiMode) -> int:
        """The index of a Private mode in ``order`` (the strictest first); cloud is not ordered."""
        return self.order.index(mode)

    @property
    def strictest(self) -> AiMode:
        return self.order[0]

    def private_modes_default(self) -> bool:
        return bool(self.deployment_only[PRIVATE_MODES_ENV]["default"])


def _override(key: str, spec: Mapping[str, Any]) -> OverrideSpec:
    kind = spec.get("type")
    if kind not in ("bool", "int", "enum"):
        raise ContractError(f"override {key}: unknown type")
    return OverrideSpec(
        key=key,
        type=kind,
        liveness=spec["liveness"],
        modes=spec["modes"],
        policy=spec["policy"],
        values=tuple(spec.get("values") or ()),
        minimum=spec.get("min"),
        maximum=spec.get("max"),
        consumer=spec.get("consumer"),
    )


def parse_contract(raw: Mapping[str, Any]) -> Contract:
    modes = cast("Mapping[str, Mapping[str, Any]]", raw["modes"])
    if CLOUD not in modes or modes[CLOUD]["private"]:
        raise ContractError("the contract must define a cloud mode that is not private")
    order = tuple(cast("list[AiMode]", raw["order"]))
    if set(order) != {mode for mode, spec in modes.items() if spec["private"]}:
        raise ContractError("order must list every Private mode, and only those")
    return Contract(
        version=int(raw["contractVersion"]),
        modes=modes,
        order=order,
        overrides={key: _override(key, spec) for key, spec in raw["overrides"].items()},
        deployment_only=raw["deploymentOnly"],
        raw=raw,
    )


@cache
def load_contract() -> Contract:
    """The contract this process runs on, read once."""
    with CONTRACT_PATH.open(encoding="utf-8") as handle:
        return parse_contract(json.load(handle))


def deployment_floor(raw: str | None, contract: Contract | None = None) -> AiMode | None:
    """The Private mode ``PIPESHUB_AI_MODE`` holds the deployment to; ``None`` when unset, blank or ``cloud``."""
    value = (raw or "").strip()
    if not value or value == CLOUD:
        return None
    known = contract or load_contract()
    if not known.knows(value):
        raise InvalidAiModeEnv(value)
    return cast("AiMode", value)


def env_deployment_floor() -> AiMode | None:
    return deployment_floor(os.getenv(AI_MODE_ENV))


def private_modes_available(raw: str | None = None, contract: Contract | None = None) -> bool:
    """The release switch ``PIPESHUB_PRIVATE_AI_MODES``: whether an admin may choose a Private mode. It gates the
    settings only; a Private mode already stored keeps its locality whatever the switch says."""
    known = contract or load_contract()
    value = os.getenv(PRIVATE_MODES_ENV) if raw is None else raw
    return parse_env_flag(PRIVATE_MODES_ENV, value, default=known.private_modes_default())
