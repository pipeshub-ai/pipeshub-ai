"""Waits for the indexing of what was pushed, as the public status call reports it."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from answers import INDEX_SECONDS

if TYPE_CHECKING:
    from client import PushClient

UNDER_WAY = ("NOT_STARTED", "QUEUED", "IN_PROGRESS")


def indexed(client: PushClient, *ids: str, seconds: float = INDEX_SECONDS, step: float = 0.2) -> dict[str, str]:
    """The final indexing state of each item. The description lists the names but not which are final: these three are a guess."""
    end = time.monotonic() + seconds
    while True:
        found = {r["id"]: r.get("indexing", r["state"]) for r in client.status(list(ids))}
        if not set(UNDER_WAY) & set(found.values()):
            return found
        if time.monotonic() > end:
            raise AssertionError(f"not indexed after {seconds:.0f} s: { {k: v for k, v in found.items() if v in UNDER_WAY} }")
        time.sleep(step)
