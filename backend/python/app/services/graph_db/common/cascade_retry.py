"""Retry of a delete cascade step that lost to a concurrent writer.

A push to a knowledge base that is being deleted writes the same records the cascade is
removing. The store aborts one of the two (an Arango write-write conflict, a Neo4j deadlock);
the cascade is idempotent, so it runs the step again instead of leaving the KB half deleted.
"""

from __future__ import annotations

import asyncio
import random

from app.utils.error_class import classify_error

CASCADE_ATTEMPTS = 5
_BASE_SECONDS = 0.05
# Indexing and stage jobs already in flight keep writing a deleted connector's records,
# blocks and stage states for seconds after its sync stops: 50 ms rounds (0.75 s in all)
# lost every attempt to them, so a connector delete backs off from 0.5 s (about 7.5 s).
CONNECTOR_DELETE_BASE_SECONDS = 0.5
# The longest one statement of a connector delete may take. On Neo4j a lock wait has no limit of its own; past this the
# try fails and the delete is tried again. Far above what a step needs, and as long as the ArangoDB client waits for any answer.
CONNECTOR_DELETE_STATEMENT_SECONDS = 300.0


async def backoff(attempt: int, *, base: float = _BASE_SECONDS) -> None:
    """Sleep *base* (50 ms by default) * 2^attempt with jitter before attempt ``attempt + 1``."""
    await asyncio.sleep(base * (2 ** attempt) * (0.5 + random.random()))


def ended_by_lock_or_limit(error: BaseException) -> bool:
    """Whether the store ended the statement for a lock or its time limit: a step that answers only "failed" raises this one, so
    the delete is reported with its cause."""
    return classify_error(error) in ("timeout", "conflict")
