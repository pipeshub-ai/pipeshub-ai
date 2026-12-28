"""A record made again under its key starts with the access its source gives it now, on PostgreSQL. The scenario is
``record_made_again_support``; the Neo4j and ArangoDB twin is ``test_record_made_again_real_backends.py``."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.core.org_context import current_org_id, for_org
from tests.integration.graph_db import record_made_again_support as scenario

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import Tx

pytestmark = pytest.mark.integration


def _drop(pg_db: Any) -> Callable[[list[str]], Awaitable[object]]:  # noqa: ANN401
    async def drop(keys: list[str]) -> None:      # the records only: their edges stay behind
        async def go(tx: Tx) -> None:
            await tx.execute("DELETE FROM graph.nodes WHERE org_id = $1 AND coll = 'records' AND id = ANY($2::text[])", current_org_id(), keys)
        await pg_db.run(go, write=True)
    return drop


@pytest.mark.parametrize("path", scenario.PATHS)
@pytest.mark.parametrize("source", scenario.SOURCES)
@pytest.mark.parametrize("kind", scenario.KINDS)
async def test_only_the_listed_person_opens_it(pg_provider: Any, pg_db: Any, kind: str, source: str, path: str) -> None:  # noqa: ANN401
    await scenario.only_the_listed_person_opens_it(pg_provider, _drop(pg_db), kind, source, path)


async def test_deleted_after_the_slice_was_read(pg_provider: Any, pg_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    await scenario.deleted_after_the_slice_was_read(pg_provider, _drop(pg_db), monkeypatch)


async def test_a_delete_at_the_records_turn_waits_for_the_save(pg_provider: Any, pg_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    await scenario.a_delete_at_its_turn_waits(pg_provider, _drop(pg_db), monkeypatch)


@pytest.mark.parametrize("path", scenario.FAILS)
async def test_a_failed_clear_writes_nothing(pg_provider: Any, pg_db: Any, monkeypatch: pytest.MonkeyPatch, path: str) -> None:  # noqa: ANN401
    await scenario.a_failed_clear_writes_nothing(pg_provider, _drop(pg_db), monkeypatch, path)


@pytest.mark.parametrize("back", scenario.BACKS)
async def test_a_parent_made_again_lends_nothing_yet(pg_provider: Any, pg_db: Any, back: str) -> None:  # noqa: ANN401
    await scenario.a_parent_made_again_lends_nothing_yet(pg_provider, _drop(pg_db), back)


@pytest.mark.parametrize("first", ["parent", "child"])
async def test_a_child_and_its_parent_made_again(pg_provider: Any, pg_db: Any, first: str) -> None:  # noqa: ANN401
    await scenario.both_made_again(pg_provider, _drop(pg_db), first)


@pytest.mark.parametrize("commits", ["before_the_clear", "while_the_clear_waits"])
async def test_a_grant_written_meanwhile_stays(pg_provider: Any, pg_db: Any, commits: str) -> None:  # noqa: ANN401
    async def session(transaction: str) -> int:
        return await pg_provider.run_in_transaction(transaction, lambda tx: tx.fetchval("SELECT pg_backend_pid()"))

    async def waits(pid: int) -> bool:
        return await pg_db.run(lambda tx: tx.fetchval("SELECT cardinality(pg_blocking_pids($1)) > 0", pid))
    await scenario.a_grant_written_meanwhile_stays(pg_provider, _drop(pg_db), (session, waits) if commits == "while_the_clear_waits" else None)


async def test_rightful_access_stays(pg_provider: Any) -> None:  # noqa: ANN401
    await scenario.rightful_access_stays(pg_provider)


@pytest.mark.parametrize("hold", scenario.HOLDS)
async def test_two_syncs_create_them_at_once(pg_provider: Any, monkeypatch: pytest.MonkeyPatch, hold: str) -> None:  # noqa: ANN401
    await scenario.two_syncs_create_them_at_once(pg_provider, monkeypatch, hold)


async def test_another_orgs_edges_of_the_same_key_stay(pg_provider: Any) -> None:  # noqa: ANN401
    org, other = uuid.uuid4().hex[:24], uuid.uuid4().hex[:24]
    grant = {"from_id": "someone", "from_collection": scenario.U, "to_id": "gone", "to_collection": scenario.R, "type": "USER", "role": "READER",
             "createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    try:
        for each in (org, other):
            with for_org(each, job=scenario.JOB):
                await pg_provider.batch_create_edges([grant], scenario.P)
        with for_org(org, job=scenario.JOB):
            assert await pg_provider.delete_access_edges_of_missing_records(["gone"]) == 1
        with for_org(other, job=scenario.JOB):
            assert await pg_provider.get_edge("someone", scenario.U, "gone", scenario.R, scenario.P) is not None
    finally:
        with for_org(other, job=scenario.JOB):
            await pg_provider.delete_edges_to("gone", scenario.R, scenario.P)
