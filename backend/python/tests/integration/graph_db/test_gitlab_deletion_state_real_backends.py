"""On Neo4j and ArangoDB: the GitLab deleted-item check's state document is written, read back and compare-and-set.

DS-1 the three-scalar document reads back as written, a missing key reads as its default, a stale ``rev`` loses, one of many
     writers wins, and a loser merges (``deletion_state_contract.py``).
DS-3 of eight writers expecting one ``rev`` at once, exactly one applies.
DS-2 an older build's document is taken over in place.
DS-4 a document removed while a run held it is not created again.
DS-5 two runs taking over one older document at once keep both writes.

The PostgreSQL case is ``postgres/test_gitlab_deletion_state.py``. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD,
ARANGO_IT_URL, ARANGO_IT_PASSWORD (backend-matrix sets them; a backend it names that is unreachable fails the test).
"""

from __future__ import annotations

import contextlib
import logging
import os
import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import for_org
from tests.integration.graph_db.deletion_state_contract import (
    assert_a_full_sync_keeps_the_state,
    assert_a_missing_document_is_never_created_again,
    assert_an_old_build_document_is_upgraded_in_place,
    assert_one_of_many_writers_from_one_rev_wins,
    assert_the_state_round_trips_and_compare_and_set_holds,
    assert_two_runs_taking_over_one_old_document_keep_both_writes,
    remove_state,
)
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

logger = logging.getLogger("gitlab-deletion-state-it")


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[IGraphDBProvider, str]]:
    async with contextlib.AsyncExitStack() as cleanup:
        try:
            provider = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j"
                              else connect_arango(logger, "gitlab_deletion_state_it"))
        except Exception as exc:
            backend_unavailable(request.param, exc)
        disconnect = getattr(provider, "disconnect", None)
        if disconnect is not None:
            cleanup.push_async_callback(disconnect)
        yield provider, f"org-{uuid.uuid4().hex[:10]}"


async def test_ds1_the_state_round_trips_and_compare_and_set_holds(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    with for_org(org, job="test"):
        try:
            await assert_the_state_round_trips_and_compare_and_set_holds(provider, org, "conn-ds1")
        finally:
            await remove_state(provider, org, "conn-ds1")


async def test_ds3_one_of_many_writers_from_one_rev_wins(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    with for_org(org, job="test"):
        try:
            await assert_one_of_many_writers_from_one_rev_wins(provider, org, "conn-ds3")
        finally:
            await remove_state(provider, org, "conn-ds3")


async def test_ds2_an_older_builds_document_is_upgraded_in_place(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    with for_org(org, job="test"):
        try:
            await assert_an_old_build_document_is_upgraded_in_place(provider, org, "conn-ds2")
        finally:
            await remove_state(provider, org, "conn-ds2")


async def test_ds4_a_missing_document_is_never_created_again(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    with for_org(org, job="test"):
        try:
            await assert_a_missing_document_is_never_created_again(provider, org, "conn-ds4")
        finally:
            await remove_state(provider, org, "conn-ds4")


async def test_ds5_two_runs_taking_over_one_old_document_keep_both_writes(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    with for_org(org, job="test"):
        await assert_two_runs_taking_over_one_old_document_keep_both_writes(provider, org, "conn-ds5")


async def test_ds6_a_full_sync_keeps_the_state(graph: tuple[IGraphDBProvider, str]) -> None:
    provider, org = graph
    connector = f"conn-ds6-{uuid.uuid4().hex[:8]}"          # the prep deletes by connector id across orgs
    with for_org(org, job="test"):
        try:
            await assert_a_full_sync_keeps_the_state(provider, org, connector)
        finally:
            await remove_state(provider, org, connector)
