"""Work that must wait although nothing is wrong with it: a plug-in may say so for an organisation or one connector.

Asked where such work starts: a record event, a pipeline stage job and a batch of record titles. What the
recovery sweeps can send again leaves its queue until the hold ends; any other held message goes back to its queue with
no attempt counted and is asked about again later. Without a plug-in under
:data:`WORK_HOLD` nothing is ever held.
"""
from __future__ import annotations

import random
from typing import Protocol

from app.plugins import get_capability

WORK_HOLD = "work_hold"


class WorkHold(Protocol):
    async def held(self, org_id: str, connector_id: str | None, *, fresh: bool, models: bool) -> bool: ...

    async def embedding_held(self) -> bool: ...


async def work_held(org_id: object, connector_id: object = None, *, fresh: bool = False, models: bool = False) -> bool:
    """``fresh``: ask the store itself, for a decision that is made once rather than for each message.
    ``models``: the work calls the organisation's AI models, so it also waits for those."""
    gate: WorkHold | None = get_capability(WORK_HOLD)  # type: ignore[assignment]
    if gate is None or not org_id:
        return False
    return await gate.held(str(org_id), str(connector_id) if connector_id else None, fresh=fresh, models=models)


async def embedding_held() -> bool:
    """Whether work that only embeds must wait: the whole install shares one embedding model."""
    gate: WorkHold | None = get_capability(WORK_HOLD)  # type: ignore[assignment]
    return gate is not None and await gate.embedding_held()


def held_delay_s() -> float:
    """Long and spread out: a hold can last days, and everything it holds comes back to be asked about again."""
    return random.uniform(300.0, 600.0)
