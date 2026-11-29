"""A run a chat follow-up marks ``earlierResults`` reaches the worker without the mark.

Node marks a follow-up given what earlier turns' tools returned (in a chat nobody else reads) so the answer it writes is
marked too; Node's conversation writer reads the mark from the stored run. The worker's run model is strict, so Node
takes the mark off before a claim (``workerRun``): the run as sent validates, and one still carrying the mark would
fail every claim of the run.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from app.harness.contracts.state import HarnessRun


def _run_as_sent() -> dict[str, Any]:
    """A claimed follow-up as Node sends it to the worker (the shape of Node's golden run spec subject)."""
    return {
        "runId": "run-1",
        "orgId": "org-1",
        "sessionId": "session-1",
        "actorId": "user-1",
        "agentKey": "agent-1",
        "userMessageKey": "message-1",
        "idempotencyKey": "idem-1",
        "payloadHash": "hash",
        "harnessMajor": 2,
        "profile": "dispatched",
        "status": "running",
        "outcome": None,
        "revision": 1,
        "fence": 1,
        "attemptId": "attempt-1",
        "workerId": "worker-1",
        "leaseExpiresAt": 1_790_000_060_000,
        "absoluteDeadlineAt": 1_790_003_600_000,
        "checkpoint": None,
        "attempts": 1,
        "input": {
            "query": "and the next one?",
            "recordIds": [],
            "filters": {"apps": ["app-drive"]},
            "attachments": [],
            "tools": ["web_search"],
            "model": {"chatMode": "react", "modelKey": "model-2"},
        },
        "createdAt": 1_790_000_000_000,
        "updatedAt": 1_790_000_000_000,
    }


def test_a_marked_follow_up_as_node_sends_it_validates() -> None:
    run = HarnessRun.model_validate(_run_as_sent())
    assert run.run_id == "run-1"
    assert run.attempt_id == "attempt-1"


def test_the_mark_itself_is_refused_so_node_must_not_send_it() -> None:
    with pytest.raises(ValidationError, match="earlierResults"):
        HarnessRun.model_validate({**_run_as_sent(), "earlierResults": True})
