"""``settle_owed_copy`` writes caller-supplied fields of a record, so a field that moves the record's status carries the flag or marker that status needs.

Today's callers pass the enrichment outcome (``extractionStatus``, ``reason``) and never ``indexingStatus``. The writer does not rely on that: it
applies the park flag rule on Neo4j (``with_parked_flag``) and the waiting marker on ArangoDB (``waiting_marked``), like every other record write.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.core.org_context import OrgContext, bind
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import WAITING_MARKER_FIELD
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.user_errors import CONNECTOR_OFF

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

_logger = logging.getLogger("settle-owed-copy")
PARKED = "parkedWhileOff"


def _org() -> AbstractContextManager[object]:
    return bind(OrgContext("org-1", None, "job", "job:test", "t"))


async def _neo4j_fields(fields: dict) -> dict:
    provider = Neo4jProvider(_logger, AsyncMock())
    provider._stage_cypher = AsyncMock(return_value=[{"id": "r"}])
    with _org():
        assert await provider.settle_owed_copy("r", "rev", "classify", fields) is True
    return provider._stage_cypher.await_args.args[1]["fields"]


async def _arango_fields(fields: dict) -> dict:
    provider = ArangoHTTPProvider(_logger, AsyncMock())
    provider._owed_aql = AsyncMock(return_value=[1])
    with _org():
        assert await provider.settle_owed_copy("r", "rev", "classify", fields) is True
    return provider._owed_aql.await_args.args[1]["fields"]


async def test_neo4j_a_status_other_than_the_park_clears_the_flag() -> None:
    fields = await _neo4j_fields({"indexingStatus": ProgressStatus.QUEUED.value})
    assert fields[PARKED] is None


async def test_neo4j_a_park_sets_the_flag() -> None:
    fields = await _neo4j_fields({"indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value, "reason": CONNECTOR_OFF})
    assert fields[PARKED] is True


async def test_neo4j_the_enrichment_outcome_is_written_as_given() -> None:
    fields = await _neo4j_fields({"extractionStatus": "COMPLETED"})
    assert fields["extractionStatus"] == "COMPLETED"


async def test_neo4j_the_turn_off_reason_without_its_status_is_refused() -> None:
    with pytest.raises(ValueError):
        await _neo4j_fields({"reason": CONNECTOR_OFF})


async def test_arango_a_waiting_status_sets_the_marker() -> None:
    fields = await _arango_fields({"indexingStatus": ProgressStatus.QUEUED.value})
    assert fields[WAITING_MARKER_FIELD] is True


async def test_arango_any_other_status_clears_the_marker() -> None:
    fields = await _arango_fields({"indexingStatus": ProgressStatus.COMPLETED.value})
    assert fields[WAITING_MARKER_FIELD] is None


async def test_arango_the_enrichment_outcome_is_written_as_given() -> None:
    fields = await _arango_fields({"extractionStatus": "COMPLETED"})
    assert fields == {"extractionStatus": "COMPLETED"}
