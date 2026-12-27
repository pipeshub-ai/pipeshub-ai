"""An extension point for scopes that decide by what lies above a row: a ``RowScope`` that sets ``needs_ancestors``
gets ``row["ancestorIds"]`` (looked up once for the whole batch through ``edition_services.row_ancestors``). A scope
that does not ask costs nothing: the lookup is never called and the rows are the rows the store returned."""

import importlib.util
import random
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import edition_services
from app.services.graph_db.interface import graph_db_provider as gdp
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

IS_OSS = importlib.util.find_spec("ee") is None
ORIGINAL_LOOKUP = edition_services.row_ancestors
SEED = int.from_bytes(random.randbytes(4), "big")


def _provider(rows) -> Neo4jProvider:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    provider._kh_v3_accessible_rows = AsyncMock(side_effect=lambda *a, **k: [dict(r) for r in rows])
    return provider


def _row(i: str, vrid: str | None = None, groups=()) -> dict:
    return {"id": i, "vrid": vrid, "indexingStatus": "COMPLETED", "connectorId": "app-1", "groupIds": list(groups)}


class Plain:
    """A scope that does not look above the row."""

    def __init__(self, group: str | None = None) -> None:
        self.group, self.seen = group, []

    def admits(self, row) -> bool:
        self.seen.append(dict(row))
        return self.group is None or self.group in row.get("groupIds", ())


class Above:
    """A scope that admits a row when one of the ids above it is ``target``."""
    needs_ancestors = True

    def __init__(self, target: str) -> None:
        self.target, self.seen = target, []

    def admits(self, row) -> bool:
        self.seen.append(dict(row))
        return self.target in row.get("ancestorIds", ())


@pytest.fixture(autouse=True)
def _no_edition_lookup() -> "Iterator[None]":
    """No ancestors from the edition, whichever build runs this; a test that wants a lookup injects its own."""
    with patch.object(edition_services, "row_ancestors", AsyncMock(return_value={})):
        yield


@pytest.fixture
def lookup() -> "Iterator[AsyncMock]":
    async def run(graph, org_id, rows) -> dict[str, list[str]]:
        return {"n1": ["g-top", "folder"], "n2": ["g-other"], "r1": ["folder"]}

    spy = AsyncMock(side_effect=run)
    with patch.object(edition_services, "row_ancestors", spy):
        yield spy


class TestDefault:
    @pytest.mark.skipif(not IS_OSS, reason="a build that looks above rows fills the hook")
    async def test_the_oss_default_lookup_finds_no_ancestors(self) -> None:
        assert await ORIGINAL_LOOKUP(MagicMock(), "o", [_row("n1")]) == {}

    async def test_a_scope_that_does_not_ask_never_calls_the_lookup(self, lookup) -> None:
        scope = Plain("g-1")
        result = await _provider([_row("n1", groups=["g-1"]), _row("n2")]).check_access(
            "k", "o", node_ids=["n1", "n2"], scopes=[scope],
        )
        assert result.node_ids_in_scope == {"n1"}
        assert lookup.await_count == 0
        assert all("ancestorIds" not in row for row in scope.seen)

    async def test_no_scope_never_calls_the_lookup(self, lookup) -> None:
        await _provider([_row("n1")]).check_access("k", "o", node_ids=["n1"])
        assert lookup.await_count == 0

    async def test_no_rows_never_calls_the_lookup(self, lookup) -> None:
        await _provider([]).check_access("k", "o", node_ids=["n1"], scopes=[Above("g-top")])
        assert lookup.await_count == 0

    async def test_a_scope_that_asks_without_an_edition_lookup_admits_nothing(self) -> None:
        scope = Above("g-top")
        result = await _provider([_row("n1")]).check_access("k", "o", node_ids=["n1"], scopes=[scope])
        assert result.node_ids == {"n1"} and result.node_ids_in_scope == frozenset()
        assert scope.seen[0]["ancestorIds"] == []


class TestScopeThatAsks:
    async def test_the_lookup_is_called_once_for_the_whole_batch(self, lookup) -> None:
        rows = [_row("n1"), _row("n2"), _row("r1", "v1")]
        await _provider(rows).check_access(
            "k", "o", node_ids=["n1", "n2"], virtual_record_ids=["v1"], scopes=[Above("g-top"), Above("folder")],
        )
        assert lookup.await_count == 1
        graph, org_id, asked = lookup.await_args.args
        assert org_id == "o" and [r["id"] for r in asked] == ["n1", "n2", "r1"]

    async def test_rows_carry_their_ancestors_and_the_scope_decides(self, lookup) -> None:
        rows = [_row("n1"), _row("n2"), _row("r1", "v1"), _row("r2", "v1")]
        result = await _provider(rows).check_access(
            "k", "o", node_ids=["n1", "n2"], virtual_record_ids=["v1"], scopes=[Above("folder")],
        )
        assert result.node_ids_in_scope == {"n1"}
        assert result.records_by_vrid == {"v1": "r1"}   # r2 has no entry: no ancestors, so outside
        assert result.node_ids == {"n1", "n2"}

    async def test_a_scope_that_does_not_ask_still_sees_the_ancestors_when_another_does(self, lookup) -> None:
        plain = Plain()
        await _provider([_row("n1")]).check_access("k", "o", node_ids=["n1"], scopes=[plain, Above("folder")])
        assert plain.seen[0]["ancestorIds"] == ["g-top", "folder"]

    async def test_the_store_rows_are_not_changed(self, lookup) -> None:
        rows = [_row("n1")]
        provider = _provider(rows)
        await provider.check_access("k", "o", node_ids=["n1"], scopes=[Above("folder")])
        assert "ancestorIds" not in rows[0]


@pytest.mark.parametrize("world_no", range(40))
async def test_check_access_matches_the_brute_force_answer_and_never_looks_up_ancestors(world_no: int) -> None:
    """Fresh worlds each run: rows, groups and scopes drawn at random; the answer is what ``all(admits)`` over the
    store's rows gives, and with scopes that do not ask the lookup counter stays 0."""
    rng = random.Random(f"{SEED}-{world_no}")
    ids = [f"n{i}" for i in range(rng.randint(1, 12))]
    rows = [_row(i, f"v{rng.randint(0, 4)}", rng.sample(["g1", "g2", "g3"], rng.randint(0, 3))) for i in ids]
    scopes = [Plain(rng.choice(["g1", "g2", "g3", None])) for _ in range(rng.randint(0, 3))]
    asked = rng.sample(ids, rng.randint(1, len(ids)))
    counter = AsyncMock(return_value={})
    with patch.object(edition_services, "row_ancestors", counter):
        got = await _provider(rows).check_access("k", "o", node_ids=asked, scopes=scopes)
    where = f"seed={SEED} world={world_no}"
    want = {r["id"] for r in rows if r["id"] in asked and all(s.group is None or s.group in r["groupIds"] for s in scopes)}
    assert got.node_ids_in_scope == want, where
    assert got.node_ids == set(asked), where
    assert counter.await_count == 0, where
    # With the helper bypassed altogether the answer is the same.
    with patch.object(gdp, "with_ancestors", AsyncMock(side_effect=lambda g, o, rs, sc: rs)):
        bypass = await _provider(rows).check_access("k", "o", node_ids=asked, scopes=scopes)
    assert bypass == got, where
