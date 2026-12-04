"""GET /api/v1/connectors/{id}/deletion: how far a connector's removal has got, under the delete route's gate."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import get_connector_deletion_status
from app.core.org_context import OrgContext, bind

pytestmark = pytest.mark.asyncio

ORG = "o1"


def _request(instance: dict[str, Any] | None, *, user: str = "u1", admin: bool = True) -> Any:  # noqa: ANN401
    req = MagicMock()
    req.state.user = {"userId": user, "orgId": ORG, "role": "admin" if admin else "member"}
    req.app.container.logger.return_value = logging.getLogger("test")
    req.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(return_value=instance)
    return req


async def _status(req: Any, graph: Any = None, intent: dict | None = None) -> dict:  # noqa: ANN401
    graph = graph or MagicMock(count_nodes_by_filters=AsyncMock(return_value=0))
    with patch("app.connectors.api.router.read_pending_storage_release", AsyncMock(return_value=intent)) as read, \
            bind(OrgContext(ORG, "u1", "user", "test", "req-1")):
        response = await get_connector_deletion_status("c1", req, graph_provider=graph)
    read_args = read.await_args.args[1:] if read.await_args else None
    return {**json.loads(response.body), "_read": read_args}


async def test_a_deleting_connector_answers_records_left_start_and_retry() -> None:
    graph = MagicMock(count_nodes_by_filters=AsyncMock(return_value=1234))
    instance = {"_key": "c1", "status": "DELETING", "createdBy": "u2", "updatedAtTimestamp": 5}
    intent = {"requestedAt": 7, "attempts": 2, "nextAttemptAt": 99}

    body = await _status(_request(instance), graph, intent)

    assert body["status"] == "DELETING" and body["recordsLeft"] == 1234 and body["startedAt"] == 7
    assert body["retry"] == {"attempts": 2, "nextAttemptAt": 99}
    # Counted and read in the caller's own org, never one the request names.
    graph.count_nodes_by_filters.assert_awaited_once_with("records", filters={"connectorId": "c1", "orgId": ORG})
    assert body["_read"] == (ORG, "c1")


async def test_before_the_delete_runs_it_started_when_it_was_marked() -> None:
    body = await _status(_request({"_key": "c1", "status": "DELETING", "createdBy": "u1", "updatedAtTimestamp": 5}))
    assert (body["startedAt"], body["retry"]) == (5, None)


async def test_a_delete_that_was_put_back_shows_its_status_and_nothing_else() -> None:
    graph = MagicMock(count_nodes_by_filters=AsyncMock())
    body = await _status(_request({"_key": "c1", "status": None, "createdBy": "u1"}), graph)
    assert (body["status"], body["recordsLeft"], body["startedAt"], body["retry"]) == (None, None, None, None)
    graph.count_nodes_by_filters.assert_not_awaited()


async def test_a_gone_connector_or_one_the_gate_refuses_is_404() -> None:
    with pytest.raises(HTTPException) as raised:
        await _status(_request(None))
    assert raised.value.status_code == 404


async def test_a_member_who_did_not_create_it_is_refused() -> None:
    with pytest.raises(HTTPException) as raised:
        await _status(_request({"_key": "c1", "status": "DELETING", "createdBy": "u2", "scope": "team"}, admin=False))
    assert raised.value.status_code in (403, 404)


async def test_a_store_that_cannot_answer_is_a_503_not_an_empty_progress() -> None:
    graph = MagicMock(count_nodes_by_filters=AsyncMock(side_effect=ConnectionError("graph down")))
    with pytest.raises(HTTPException) as raised:
        await _status(_request({"_key": "c1", "status": "DELETING", "createdBy": "u1"}), graph)
    assert raised.value.status_code == 503
