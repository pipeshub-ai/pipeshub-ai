"""Neo4j lookups memoized for one chat turn (`app.utils.turn_memo`)."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils import turn_memo
from harness_core.deadline import bounded_read, call_deadline
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import AccessibleContainers


def _provider() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    return provider


async def _in_turn[T](coro_fn: Callable[[], Awaitable[T]]) -> T:
    async def run() -> T:
        turn_memo.begin_turn()
        return await coro_fn()

    return await asyncio.create_task(run())


class TestUserByUserId:
    @pytest.mark.asyncio
    async def test_one_query_per_turn_and_each_caller_gets_a_copy(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1", "userId": "uid1"}}])

        async def turn() -> tuple[dict | None, dict | None]:
            first = await provider.get_user_by_user_id("uid1")
            first["email"] = "edited"
            second = await provider.get_user_by_user_id("uid1")
            return first, second

        first, second = await _in_turn(turn)
        assert provider.client.execute_query.await_count == 1
        assert "email" not in second
        assert second["_key"] == "u1"

    @pytest.mark.asyncio
    async def test_nothing_survives_into_the_next_turn(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1", "userId": "uid1"}}])
        await _in_turn(lambda: provider.get_user_by_user_id("uid1"))
        await _in_turn(lambda: provider.get_user_by_user_id("uid1"))
        assert provider.client.execute_query.await_count == 2

    @pytest.mark.asyncio
    async def test_a_failure_is_not_cached_and_honours_raise_on_error(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(
            side_effect=[RuntimeError("graph down"), RuntimeError("graph down"),
                         [{"u": {"id": "u1", "userId": "uid1"}}]],
        )

        async def turn() -> dict | None:
            assert await provider.get_user_by_user_id("uid1") is None
            with pytest.raises(RuntimeError):
                await provider.get_user_by_user_id("uid1", raise_on_error=True)
            return await provider.get_user_by_user_id("uid1")

        assert (await _in_turn(turn))["_key"] == "u1"
        assert provider.client.execute_query.await_count == 3

    @pytest.mark.asyncio
    async def test_other_users_are_asked_separately(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[])

        async def turn() -> None:
            await provider.get_user_by_user_id("uid1")
            await provider.get_user_by_user_id("uid2")

        await _in_turn(turn)
        assert provider.client.execute_query.await_count == 2


class TestAccessibleContainers:
    def _provider(self) -> Neo4jProvider:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[{"id": "a", "ready": True}])
        provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key"})
        provider.get_knowledge_hub_access_context_v2 = AsyncMock(
            return_value={"gated_app_ids": ["a"], "grantee_ids": [], "by_connector": {}},
        )
        return provider

    @pytest.mark.asyncio
    async def test_one_lookup_per_turn_for_the_same_arguments(self) -> None:
        provider = self._provider()

        async def turn() -> list[AccessibleContainers]:
            return await asyncio.gather(
                provider.get_accessible_containers(user_id="uid1", org_id="o1"),
                provider.get_accessible_containers(user_id="uid1", org_id="o1"),
            )

        first, second = await _in_turn(turn)
        assert first == second and first.app_ids == frozenset({"a"})
        assert provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_different_filters_and_turns_are_asked_again(self) -> None:
        provider = self._provider()

        async def turn() -> None:
            await provider.get_accessible_containers(user_id="uid1", org_id="o1")
            await provider.get_accessible_containers(user_id="uid1", org_id="o1", filters={"apps": ["a"]})

        await _in_turn(turn)
        await _in_turn(lambda: provider.get_accessible_containers(user_id="uid1", org_id="o1"))
        assert provider.client.execute_query.await_count == 3

    @pytest.mark.asyncio
    async def test_a_failed_query_is_asked_again_in_the_same_turn(self) -> None:
        """query_failed is returned, not raised; keeping it would put the whole
        turn on the slow unscoped path after one transient error."""
        provider = self._provider()
        provider.client.execute_query = AsyncMock(side_effect=[RuntimeError("graph down"), [{"id": "a", "ready": True}]])

        async def turn() -> tuple[AccessibleContainers, AccessibleContainers]:
            first = await provider.get_accessible_containers(user_id="uid1", org_id="o1")
            second = await provider.get_accessible_containers(user_id="uid1", org_id="o1")
            return first, second

        first, second = await _in_turn(turn)
        assert first.fallback_reason == "query_failed"
        assert second.app_ids == frozenset({"a"})
        assert provider.client.execute_query.await_count == 2


class TestGrants:
    async def test_checks_at_the_same_time_share_one_read_and_the_next_check_reads_again(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[])
        access = {"grantee_ids": ["u1"], "gated_app_ids": [], "by_connector": {}}
        reading, release = asyncio.Event(), asyncio.Event()

        async def read(**_: object) -> dict:
            reading.set()
            await release.wait()
            return access

        provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=read)

        def check(user: str = "u1", org: str = "org1", **more: object) -> Awaitable[object]:
            return provider.check_access(user, org, node_ids=["r1"], **more)

        async def turn() -> None:
            with turn_memo.one_call():
                checks = asyncio.gather(check(), check(), check())
                await settle(reading.wait())  # the read starts after each of the three has asked for it
                release.set()
                await settle(checks)
                assert provider.get_knowledge_hub_access_v3.await_count == 1
                await check()
                assert provider.get_knowledge_hub_access_v3.await_count == 2
                # Another person, another organization, a transaction and a time limit each read their own.
                await asyncio.gather(check(), check("u2"), check(org="org2"), check(transaction="t1"), check(timeout=5.0))
                assert provider.get_knowledge_hub_access_v3.await_count == 7

        await _in_turn(turn)

    async def test_a_check_outside_a_tool_call_never_joins_a_read_that_began_before_it(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[])
        reading, release = asyncio.Event(), asyncio.Event()

        async def read(**_: object) -> dict:
            if not reading.is_set():
                reading.set()
                await release.wait()
            return {"grantee_ids": ["u1"], "gated_app_ids": [], "by_connector": {}}

        provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=read)

        def check() -> Awaitable[object]:
            return provider.check_access("u1", "org1", node_ids=["r1"])

        async def turn() -> None:
            first = asyncio.create_task(check())
            await settle(reading.wait())
            await settle(asyncio.create_task(check()))  # access may have changed since the first began to read
            assert not first.done() and provider.get_knowledge_hub_access_v3.await_count == 2
            release.set()
            await settle(first)

        await _in_turn(turn)

    async def test_a_check_with_time_left_does_not_end_at_the_deadline_of_another_tool_call(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[])
        release = asyncio.Event()

        async def answer() -> dict:
            await release.wait()
            return {"grantee_ids": ["u1"], "gated_app_ids": [], "by_connector": {}}

        async def read(**_: object) -> dict:
            return await bounded_read("graph", answer())

        provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=read)

        async def tool_call(seconds: float) -> None:
            with call_deadline(seconds), turn_memo.one_call():
                await asyncio.gather(*(provider.check_access("u1", "org1", node_ids=["r1"]) for _ in range(2)))

        async def turn() -> None:
            ended, other = asyncio.create_task(tool_call(0)), asyncio.create_task(tool_call(60))
            with pytest.raises(PermissionVerificationUnavailableError):
                await settle(ended)
            release.set()
            await settle(other)

        await _in_turn(turn)
        # The two checks of one tool call still share a read.
        assert provider.get_knowledge_hub_access_v3.await_count == 2

    async def test_another_request_never_waits_on_a_read_that_began_before_a_revocation(self) -> None:
        provider = _provider()
        provider.client.execute_query = AsyncMock(return_value=[])
        reading, release = asyncio.Event(), asyncio.Event()

        async def read(**_: object) -> dict:
            if not reading.is_set():
                reading.set()
                await release.wait()
            return {"grantee_ids": ["u1"], "gated_app_ids": [], "by_connector": {}}

        provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=read)

        def check() -> Awaitable[object]:
            return provider.check_access("u1", "org1", node_ids=["r1"])

        first = asyncio.create_task(check())
        await settle(reading.wait())
        await settle(asyncio.create_task(check()))      # outside a turn: an HTTP search
        await settle(_in_turn(check))                   # a chat turn beside it
        assert not first.done() and provider.get_knowledge_hub_access_v3.call_count == 3
        release.set()
        await settle(first)

    async def test_the_last_check_to_leave_ends_the_read_and_an_earlier_one_does_not(self) -> None:
        provider = _provider()
        reading, ended = asyncio.Event(), asyncio.Event()

        async def read(**_: object) -> dict:
            reading.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()
            return {}

        provider.get_knowledge_hub_access_v3 = AsyncMock(side_effect=read)

        async def turn() -> None:
            with turn_memo.one_call():
                checks = [asyncio.create_task(provider.check_access("u1", "org1", node_ids=["r1"])) for _ in range(2)]
                await settle(reading.wait())
                await asyncio.sleep(0)
                checks[0].cancel()
                await asyncio.gather(checks[0], return_exceptions=True)
                await asyncio.sleep(0)
                assert not ended.is_set()
                checks[1].cancel()
                await settle(ended.wait())
                await asyncio.gather(*checks, return_exceptions=True)
            assert provider.get_knowledge_hub_access_v3.call_count == 1 and not turn_memo._running

        await _in_turn(turn)

    async def test_the_users_grants_are_read_each_time_they_are_asked_in_one_turn(self) -> None:
        provider = _provider()
        rows = [
            [{"grantees": ["u1"], "gatedApps": ["kb-1"], "grantSets": [{"connectorId": "kb-1", "ids": ["rg-1"]}]}],
            [{"grantees": ["u1"], "gatedApps": [], "grantSets": []}],
        ]
        answers = iter(rows)

        async def execute(query: str, **_: object) -> list[dict]:
            # The first of a statement is planned before it is read: planning answers no grants.
            return [] if "EXPLAIN" in query else next(answers)

        provider.client.execute_query = AsyncMock(side_effect=execute)

        async def turn() -> tuple[dict, dict]:
            return (await provider.get_knowledge_hub_access_v3("u1", "org1"),
                    await provider.get_knowledge_hub_access_v3("u1", "org1"))

        before, after = await _in_turn(turn)
        assert ["EXPLAIN" in call.args[0] for call in provider.client.execute_query.await_args_list] == [True, False, False]
        assert "kb-1" in str(before) and "rg-1" in str(before)
        assert "kb-1" not in str(after) and "rg-1" not in str(after)
