"""What the deployment's local model endpoints can serve, as far as the mode resolver needs to know.

The probes that fill it in are not built yet; until they are, every answer is "unknown", which clamps nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from app.ai_mode.contract import AiMode

CardState = Literal["unknown", "available", "blocked"]


class EndpointCapsReader(Protocol):
    async def max_private_mode(self) -> AiMode | None:
        """The most demanding Private mode the local endpoints can serve; ``None``: unknown, so no clamp."""
        ...

    async def card_availability(self) -> dict[AiMode, CardState]:
        ...


class NullCapsReader:
    """Nothing probed: no clamp, and every card's capacity is unknown."""

    async def max_private_mode(self) -> AiMode | None:
        return None

    async def card_availability(self) -> dict[AiMode, CardState]:
        return {"cloud": "unknown", "cpu": "unknown", "gpu_small": "unknown", "gpu_large": "unknown"}
