"""The decision plane: the record's plan, computed in core and signed into the grant as ``caps``.

Parsing only executes the plan. It never reads the org's AI models or AI mode, and a grant without ``caps`` is
refused (fail closed). Core recomputes the plan on every call and refuses when its own plan is stricter than the
grant's (an org that turned Private after the grant was minted).
"""

from __future__ import annotations

import enum
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harness_core.contracts.canonical_json import canonical_digest

CAPS_CLAIM = "caps"


class AiMode(enum.StrEnum):
    CLOUD = "cloud"
    PRIVATE = "private"


class OcrRoute(enum.StrEnum):
    VLM = "vlm"
    AZURE_DI = "azure_di"
    GPU_LOCAL = "gpu_local"
    CPU_LOCAL = "cpu_local"
    REFUSED = "refused"
    NONE = "none"


#: Routes whose pages go through the endpoint (a paid or a core-run model call). The others stay in the pod or stop.
CORE_OCR_ROUTES = frozenset({OcrRoute.VLM, OcrRoute.AZURE_DI, OcrRoute.GPU_LOCAL})


class TablesPlan(enum.StrEnum):
    ALLOWED = "allowed"
    PLAIN = "plain"


class CapsInvalid(ValueError):
    """The ``caps`` claim is absent or malformed. A grant that carries one is refused."""


@dataclass(frozen=True)
class OcrPlan:
    route: OcrRoute
    reason: str = ""


@dataclass(frozen=True)
class Caps:
    mode: AiMode
    ocr: OcrPlan
    tables: TablesPlan
    digest: str = ""

    def to_claim(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "ocr": {"route": self.ocr.route.value, "reason": self.ocr.reason},
            "tables": self.tables.value,
            "digest": self.digest,
        }

    @classmethod
    def from_claim(cls, raw: object) -> Caps:
        """Strict: an unknown value or a missing field is ``CapsInvalid`` (never a default that allows more)."""
        if not isinstance(raw, Mapping):
            raise CapsInvalid("caps is not an object")
        ocr = raw.get("ocr")
        if not isinstance(ocr, Mapping):
            raise CapsInvalid("caps.ocr is not an object")
        try:
            return cls(
                mode=AiMode(raw.get("mode")),
                ocr=OcrPlan(OcrRoute(ocr.get("route")), str(ocr.get("reason") or "")),
                tables=TablesPlan(raw.get("tables")),
                digest=str(raw.get("digest") or ""),
            )
        except ValueError as exc:
            raise CapsInvalid("caps holds an unknown value") from exc


def caps_digest(*parts: object) -> str:
    """A short digest of the configuration versions a plan was computed from (logs and the cache key)."""
    return canonical_digest(list(parts)).removeprefix("sha256:")[:16]


def route_from_selection(
    kind: str, *, azure_di_first: bool = False, has_vlm: bool = True, refused: bool = False,
) -> OcrRoute:
    """The ``caps.ocr.route`` for ``modules/ocr/selection.select_route``'s kind (the route map).

    ``refused`` is an ``OcrModelNotLocalError`` (or a private org with no usable route). For ``legacy`` (not Private)
    ``azure_di_first`` says the first OCR entry is Azure DI, and ``has_vlm`` that a VLM OCR entry or a multimodal
    model exists; with neither, the org has no OCR.
    """
    if refused or kind == "refused":
        return OcrRoute.REFUSED
    if kind == "api":
        return OcrRoute.AZURE_DI
    if kind == "gpu_local":
        return OcrRoute.GPU_LOCAL
    if kind == "cpu_local":
        return OcrRoute.CPU_LOCAL
    if kind == "legacy":
        if azure_di_first:
            return OcrRoute.AZURE_DI
        return OcrRoute.VLM if has_vlm else OcrRoute.NONE
    return OcrRoute.REFUSED  # an unknown kind never allows a call


def violation(grant: Caps, core: Caps) -> str | None:
    """Why ``core``'s own plan is stricter than the ``grant``'s (None when the grant asks for nothing core forbids).

    A grant may carry a plan that allows less than core's; it may never allow more.
    """
    if grant.mode is AiMode.CLOUD and core.mode is AiMode.PRIVATE:
        return "mode"
    if grant.ocr.route in CORE_OCR_ROUTES and core.ocr.route != grant.ocr.route:
        return "ocr_route"
    if grant.tables is TablesPlan.ALLOWED and core.tables is TablesPlan.PLAIN:
        return "tables"
    return None
