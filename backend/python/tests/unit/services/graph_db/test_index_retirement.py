"""The guard on dropping an index (R-1): never while the replacement is not online, nor, for an index a member of an older release may need,
while the fleet verdict shows such a member or there is no verdict."""
from __future__ import annotations

import inspect
import logging
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.neo4j import index_retirement as ir
from app.services.graph_db.neo4j.index_retirement import (
    RETIRED_INDEXES,
    SCHEMA_GENERATION,
    UnknownFleet,
    allowed_by_fleet,
    drop_retired,
    still_there,
    without_retired,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

log = logging.getLogger("t")
ANY_FLEET = [r for r in RETIRED_INDEXES if r.any_fleet]


class Fleet:
    def __init__(self, generation: int | None = None, error: bool = False) -> None:
        self.generation, self.error = generation, error

    async def oldest_schema_generation(self) -> int | None:
        if self.error:
            raise RuntimeError("members unreadable")
        return self.generation


class Client:
    """``online``: the replacements that are ready. ``left``: the retired indexes the store still has."""
    def __init__(self, online: set[str], left: set[str] = frozenset()) -> None:
        self.online, self.left, self.statements = online, left, []

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None) -> list[dict]:
        self.statements.append(query)
        if query.startswith("SHOW INDEXES YIELD name WHERE"):
            return [{"name": n} for n in parameters["names"] if n in self.left]
        if query.startswith("SHOW INDEXES"):
            return [{"state": "ONLINE"}] if parameters["name"] in self.online else [{"state": "POPULATING"}]
        return []


@pytest.mark.parametrize("fleet", [UnknownFleet(), Fleet(None), Fleet(SCHEMA_GENERATION - 1), Fleet(error=True)])
async def test_only_what_no_release_needs_is_retired_while_the_fleet_is_unknown_older_or_unreadable(fleet: Any) -> None:  # noqa: ANN401
    assert await allowed_by_fleet(fleet, log) == ANY_FLEET
    assert "record_parked_while_off" not in {r.name for r in ANY_FLEET}, "an older member parks records without the flag: they would be missed"


async def test_an_index_no_release_needs_is_dropped_with_no_verdict_once_its_replacement_is_online() -> None:
    populating = Client(online=set())
    assert set(await drop_retired(populating, ANY_FLEET, log, UnknownFleet())) == {r.name for r in ANY_FLEET if not r.replaced_by}
    ready = Client(online={r.replaced_by for r in ANY_FLEET if r.replaced_by})
    assert await drop_retired(ready, ANY_FLEET, log, UnknownFleet()) == [r.name for r in ANY_FLEET]


def test_a_start_with_no_verdict_creates_no_index_that_no_release_needs() -> None:
    """A new store never builds them, and one that dropped them does not get them back."""
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    created = set(ir.statement_names(without_retired(provider._generate_performance_indexes(), ANY_FLEET)))
    assert not created & {r.name for r in ANY_FLEET}
    kept = created | set(ir.statement_names(provider._generate_replacement_indexes()))
    assert {r.replaced_by for r in RETIRED_INDEXES if r.replaced_by} <= kept


def test_the_index_the_messages_of_a_channel_are_read_by_is_kept() -> None:
    """It was on the list as read by nothing, while `get_slack_message_records_in_span` filters on both its properties."""
    source = inspect.getsource(Neo4jProvider.get_slack_message_records_in_span)
    assert "externalGroupId: $group_id, recordType: $message_type" in source
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    assert "record_message_channel" not in ir.RETIRED_NAMES
    assert "record_message_channel" in ir.statement_names(provider._generate_performance_indexes())


async def test_every_retirement_is_allowed_when_every_member_runs_the_generation() -> None:
    assert await allowed_by_fleet(Fleet(SCHEMA_GENERATION), log) == list(RETIRED_INDEXES)


async def test_a_dropped_index_is_not_created_again_by_the_same_start_and_the_others_are() -> None:
    statements = [f"CREATE INDEX {r.name} IF NOT EXISTS FOR (n:X) ON (n.a)" for r in RETIRED_INDEXES] + ["CREATE INDEX keep_me IF NOT EXISTS FOR (n:X) ON (n.b)"]
    assert without_retired(statements, []) == statements
    assert without_retired(statements, list(RETIRED_INDEXES)) == [statements[-1]]


async def test_a_retirement_waits_for_its_replacement_to_be_online_and_drops_when_it_is() -> None:
    allowed = list(RETIRED_INDEXES)
    replaced = {r.name: r.replaced_by for r in allowed if r.replaced_by}
    waiting = Client(online=set())
    dropped = await drop_retired(waiting, allowed, log)
    assert set(dropped) == {r.name for r in allowed if not r.replaced_by}, "only the indexes with no replacement go while the replacements populate"
    ready = Client(online=set(replaced.values()))
    assert set(await drop_retired(ready, allowed, log)) == {r.name for r in allowed}
    assert all(f"DROP INDEX {r.name} IF EXISTS" in ready.statements for r in allowed)


async def test_no_drop_statement_is_sent_when_nothing_is_allowed() -> None:
    client = Client(online=set())
    assert await drop_retired(client, [], log) == [] and client.statements == []


def test_the_retired_list_is_what_the_review_decided() -> None:
    assert {r.name for r in RETIRED_INDEXES} == {
        "block_org_record_qualified_name", "block_org_qualified_name", "block_org_group_name",
        "block_org_connector_name_folded", "record_duplicate_reconcile_pending", "record_parked_while_off",
    }
    assert "block_connector_id" not in ir.RETIRED_NAMES and "block_org_group_id" not in ir.RETIRED_NAMES, "1c and 1d are not built (one-way doors)"


class Flipping:
    def __init__(self, clean: int) -> None:
        self.clean, self.calls = clean, 0

    async def oldest_schema_generation(self) -> int | None:
        self.calls += 1
        return SCHEMA_GENERATION if self.calls <= self.clean else 0


@pytest.fixture
def asks_the_fleet(monkeypatch: pytest.MonkeyPatch) -> list[ir.Retirement]:
    """The same retirements, each needing the verdict."""
    gated = tuple(replace(r, any_fleet=False) for r in RETIRED_INDEXES)
    monkeypatch.setattr(ir, "RETIRED_INDEXES", gated)
    return list(gated)


async def test_a_verdict_that_turns_older_before_the_drops_retires_nothing(asks_the_fleet: list[ir.Retirement]) -> None:
    allowed = asks_the_fleet
    client = Client(online={r.replaced_by for r in allowed if r.replaced_by})
    assert await drop_retired(client, allowed, log, Flipping(clean=3)) == []
    assert not [s for s in client.statements if s.startswith("DROP")]


async def test_the_verdict_is_read_again_before_each_drop_and_the_pass_stops_at_the_first_refusal(asks_the_fleet: list[ir.Retirement]) -> None:
    allowed = asks_the_fleet
    client = Client(online={r.replaced_by for r in allowed if r.replaced_by})
    dropped = await drop_retired(client, allowed, log, Flipping(clean=len(allowed) + 2))
    assert dropped == [r.name for r in allowed[:2]]


async def test_a_drop_that_fails_is_logged_and_the_next_one_still_runs() -> None:
    allowed = list(RETIRED_INDEXES)

    class Failing(Client):
        async def execute_query(self, query: str, parameters: dict[str, Any] | None = None) -> list[dict]:
            if query == f"DROP INDEX {allowed[1].name} IF EXISTS":
                raise RuntimeError("lock timeout")
            return await super().execute_query(query, parameters)

    client = Failing(online={r.replaced_by for r in allowed if r.replaced_by})
    dropped = await drop_retired(client, allowed, log)
    assert allowed[1].name not in dropped and len(dropped) == len(allowed) - 1


RETIRED_DROPS = {f"DROP INDEX {r.name} IF EXISTS" for r in RETIRED_INDEXES}      # the full-text step drops an index of its own


def _provider(fleet: Any, client: Client) -> Neo4jProvider:  # noqa: ANN401
    provider = Neo4jProvider(logger=log, config_service=MagicMock())
    provider.client = client  # type: ignore[assignment]
    provider.fleet_verdict = fleet
    provider._remove_duplicate_sync_points = AsyncMock()  # type: ignore[method-assign]
    provider._count_duplicate_sync_point_keys = AsyncMock(return_value=0)  # type: ignore[method-assign]
    provider.heal_taxonomy_alias_nodes = AsyncMock()  # type: ignore[method-assign]
    provider._initialize_departments = AsyncMock()  # type: ignore[method-assign]
    return provider


@pytest.mark.parametrize("fleet", [UnknownFleet(), Fleet(SCHEMA_GENERATION - 1), Fleet(error=True), Fleet(SCHEMA_GENERATION)])
async def test_a_start_with_nothing_to_retire_does_not_wait_for_the_indexes(fleet: Any) -> None:  # noqa: ANN401
    """The retired indexes are gone from the second start on: allowed as before, but nothing to wait for."""
    client = Client(online=set())
    provider = _provider(fleet, client)
    assert await provider.ensure_schema()
    assert not [s for s in client.statements if "db.awaitIndexes" in s or s in RETIRED_DROPS]
    created = [s for s in client.statements if s.startswith("CREATE INDEX")]
    allowed = await allowed_by_fleet(fleet, log)
    wanted = {*without_retired(provider._generate_performance_indexes(), allowed), *provider._generate_replacement_indexes()}
    assert wanted <= set(created), "every other index is still asked for"


async def test_one_retired_index_left_in_the_store_is_waited_for_and_dropped() -> None:
    client = Client(online={r.replaced_by for r in ANY_FLEET if r.replaced_by}, left={"block_org_group_name"})
    assert await _provider(UnknownFleet(), client).ensure_schema()
    assert sum("db.awaitIndexes" in s for s in client.statements) == 1
    assert "DROP INDEX block_org_group_name IF EXISTS" in client.statements


async def test_when_the_indexes_left_cannot_be_read_the_drop_is_still_tried() -> None:
    class Unreadable(Client):
        async def execute_query(self, query: str, parameters: dict[str, Any] | None = None) -> list[dict]:
            if query.startswith("SHOW INDEXES YIELD name WHERE"):
                raise RuntimeError("no answer")
            return await super().execute_query(query, parameters)

    assert await still_there(Unreadable(online=set()), ANY_FLEET, log) == ANY_FLEET


async def test_a_start_that_retires_waits_once_after_the_replacements_and_before_the_first_drop() -> None:
    client = Client(online={r.replaced_by for r in RETIRED_INDEXES if r.replaced_by}, left={r.name for r in RETIRED_INDEXES})
    provider = _provider(Fleet(SCHEMA_GENERATION), client)
    assert await provider.ensure_schema()
    waits = [i for i, s in enumerate(client.statements) if "db.awaitIndexes" in s]
    drops = [i for i, s in enumerate(client.statements) if s in RETIRED_DROPS]
    replacements = [client.statements.index(s) for s in provider._generate_replacement_indexes()]
    assert len(waits) == 1 and len(drops) == len(RETIRED_INDEXES)
    assert max(replacements) < waits[0] < min(drops)
