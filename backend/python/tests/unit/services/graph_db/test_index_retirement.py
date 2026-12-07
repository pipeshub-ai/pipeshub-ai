"""The guard on dropping an index (R-1): never while the fleet verdict shows an older member, or no verdict, or the replacement is not online."""
from __future__ import annotations

import logging
from typing import Any

import pytest

from app.services.graph_db.neo4j import index_retirement as ir
from app.services.graph_db.neo4j.index_retirement import (
    RETIRED_INDEXES,
    SCHEMA_GENERATION,
    UnknownFleet,
    allowed_by_fleet,
    drop_retired,
    without_retired,
)

log = logging.getLogger("t")


class Fleet:
    def __init__(self, generation: int | None = None, error: bool = False) -> None:
        self.generation, self.error = generation, error

    async def oldest_schema_generation(self) -> int | None:
        if self.error:
            raise RuntimeError("members unreadable")
        return self.generation


class Client:
    def __init__(self, online: set[str]) -> None:
        self.online, self.statements = online, []

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None) -> list[dict]:
        self.statements.append(query)
        if query.startswith("SHOW INDEXES"):
            return [{"state": "ONLINE"}] if parameters["name"] in self.online else [{"state": "POPULATING"}]
        return []


@pytest.mark.parametrize("fleet", [UnknownFleet(), Fleet(None), Fleet(SCHEMA_GENERATION - 1), Fleet(error=True)])
async def test_nothing_is_retired_while_the_fleet_is_unknown_older_or_unreadable(fleet: Any) -> None:  # noqa: ANN401
    assert await allowed_by_fleet(fleet, log) == []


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
        "block_org_connector_name_folded", "record_message_channel", "record_parked_while_off",
    }
    assert "block_connector_id" not in ir.RETIRED_NAMES and "block_org_group_id" not in ir.RETIRED_NAMES, "1c and 1d are not built (one-way doors)"


class Flipping:
    def __init__(self, clean: int) -> None:
        self.clean, self.calls = clean, 0

    async def oldest_schema_generation(self) -> int | None:
        self.calls += 1
        return SCHEMA_GENERATION if self.calls <= self.clean else 0


async def test_a_verdict_that_turns_older_before_the_drops_retires_nothing() -> None:
    allowed = list(RETIRED_INDEXES)
    client = Client(online={r.replaced_by for r in allowed if r.replaced_by})
    assert await drop_retired(client, allowed, log, Flipping(clean=3)) == []
    assert not [s for s in client.statements if s.startswith("DROP")]


async def test_the_verdict_is_read_again_before_each_drop_and_the_pass_stops_at_the_first_refusal() -> None:
    allowed = list(RETIRED_INDEXES)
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
