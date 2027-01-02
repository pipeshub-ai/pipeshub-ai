"""`AccessCheck.all_records_by_vrid`: every record ``check_access`` admits for a virtual record id, under the
same filters as ``records_by_vrid`` (which stays the smallest of them).

A reference model of the filters, written apart from the provider, is compared over generated worlds: rows of
several connectors and record groups, placeholders, unfinished and failed records, ids nobody asked for. A
negative control (a model that forgets the connector filter) must disagree on the same worlds, so the
comparison can fail.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

SEEDS = range(200)
CONNECTORS = ("c-1", "c-2", "c-3")
GROUPS = ("g-1", "g-2", "g-3")
VRIDS = tuple(f"v{i}" for i in range(6))


def _provider(rows: list[dict[str, Any]]) -> Neo4jProvider:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()

    async def _rows(user_key, org_id, node_ids, vrids, *, access, transaction) -> list:
        return list(rows)

    provider._kh_v3_accessible_rows = _rows
    return provider


@dataclass(frozen=True)
class _InGroup:
    group_id: str

    def admits(self, row: dict[str, Any]) -> bool:
        return self.group_id in (row.get("groupIds") or [])


@dataclass(frozen=True)
class _Ask:
    vrids: frozenset[str]
    indexed_only: bool
    connector_ids: frozenset[str] | None
    scopes: tuple[_InGroup, ...]


def _world(seed: int) -> tuple[list[dict[str, Any]], _Ask]:
    rng = random.Random(seed)
    rows = [
        {
            "id": f"r{n:02d}",
            "vrid": rng.choice((*VRIDS, None)),
            "connectorId": rng.choice(CONNECTORS),
            "groupIds": rng.sample(GROUPS, rng.randint(0, 2)),
            "indexingStatus": rng.choice(("COMPLETED", "COMPLETED", "QUEUED", "FAILED")),
            **({"isPlaceholder": True} if rng.random() < 0.15 else {}),
            **({"hasIndexedCopy": True} if rng.random() < 0.1 else {}),
        }
        for n in range(rng.randint(0, 14))
    ]
    rng.shuffle(rows)
    ask = _Ask(
        vrids=frozenset(rng.sample(VRIDS, rng.randint(1, len(VRIDS)))),
        indexed_only=rng.random() < 0.6,
        connector_ids=rng.choice((None, frozenset(rng.sample(CONNECTORS, rng.randint(1, 2))))),
        scopes=tuple(_InGroup(g) for g in rng.sample(GROUPS, rng.randint(0, 1))),
    )
    return rows, ask


def _reference(rows: list[dict[str, Any]], ask: _Ask, *, check_connector: bool = True) -> dict[str, tuple[str, ...]]:
    """Every copy a search may cite: asked, a real record, indexed when asked, in scope."""
    out: dict[str, set[str]] = {}
    for row in rows:
        if row["vrid"] not in ask.vrids or row.get("isPlaceholder"):
            continue
        if ask.indexed_only and row["indexingStatus"] != "COMPLETED" and row.get("hasIndexedCopy") is not True:
            continue
        if check_connector and ask.connector_ids is not None and row["connectorId"] not in ask.connector_ids:
            continue
        if any(g.group_id not in row["groupIds"] for g in ask.scopes):
            continue
        out.setdefault(row["vrid"], set()).add(row["id"])
    return {vrid: tuple(sorted(ids)) for vrid, ids in out.items()}


async def _check(rows: list[dict[str, Any]], ask: _Ask):  # noqa: ANN202
    return await _provider(rows).check_access(
        "user-key", "org-1", virtual_record_ids=sorted(ask.vrids), indexed_only=ask.indexed_only,
        connector_ids=ask.connector_ids, scopes=ask.scopes,
    )


class TestEveryAdmittedCopy:
    @pytest.mark.asyncio
    async def test_lists_every_copy_and_cites_the_first(self) -> None:
        rows = [
            {"id": "r-b", "vrid": "v1", "connectorId": "c-1", "indexingStatus": "COMPLETED"},
            {"id": "r-a", "vrid": "v1", "connectorId": "c-2", "indexingStatus": "COMPLETED"},
            {"id": "r-c", "vrid": "v2", "connectorId": "c-1", "indexingStatus": "COMPLETED"},
        ]
        check = await _check(rows, _Ask(frozenset({"v1", "v2"}), True, None, ()))
        assert check.all_records_by_vrid == {"v1": ("r-a", "r-b"), "v2": ("r-c",)}
        assert check.records_by_vrid == {"v1": "r-a", "v2": "r-c"}

    @pytest.mark.asyncio
    async def test_row_order_does_not_change_the_list(self) -> None:
        rows, ask = _world(7)
        forward = (await _check(rows, ask)).all_records_by_vrid
        backward = (await _check(rows[::-1], ask)).all_records_by_vrid
        assert forward == backward

    @pytest.mark.asyncio
    async def test_nothing_asked_lists_nothing(self) -> None:
        rows = [{"id": "r1", "vrid": "v1", "connectorId": "c-1", "indexingStatus": "COMPLETED"}]
        check = await _provider(rows).check_access("user-key", "org-1", node_ids=["r1"])
        assert check.all_records_by_vrid == {}

    @pytest.mark.asyncio
    async def test_an_empty_connector_scope_lists_nothing(self) -> None:
        rows = [{"id": "r1", "vrid": "v1", "connectorId": "c-1", "indexingStatus": "COMPLETED"}]
        check = await _check(rows, _Ask(frozenset({"v1"}), False, frozenset(), ()))
        assert check.all_records_by_vrid == {}


class TestFiltersOverGeneratedWorlds:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("seed", SEEDS)
    async def test_matches_the_reference_model(self, seed: int) -> None:
        rows, ask = _world(seed)
        check = await _check(rows, ask)
        assert check.all_records_by_vrid == _reference(rows, ask)
        assert check.records_by_vrid == {vrid: ids[0] for vrid, ids in check.all_records_by_vrid.items()}

    @pytest.mark.asyncio
    async def test_never_lists_a_copy_the_filters_exclude(self) -> None:
        excluded: dict[str, int] = {"other_connector": 0, "outside_scope": 0, "placeholder": 0, "not_indexed": 0}
        for seed in SEEDS:
            rows, ask = _world(seed)
            listed = {rid for ids in (await _check(rows, ask)).all_records_by_vrid.values() for rid in ids}
            by_id = {row["id"]: row for row in rows}
            for rid in listed:
                row = by_id[rid]
                assert not row.get("isPlaceholder")
                assert ask.connector_ids is None or row["connectorId"] in ask.connector_ids
                assert all(g.group_id in row["groupIds"] for g in ask.scopes)
                assert not ask.indexed_only or row["indexingStatus"] == "COMPLETED" or row.get("hasIndexedCopy")
            for row in rows:
                if row["vrid"] in ask.vrids and row["id"] not in listed:
                    excluded["placeholder"] += bool(row.get("isPlaceholder"))
                    excluded["other_connector"] += bool(
                        ask.connector_ids is not None and row["connectorId"] not in ask.connector_ids
                    )
                    excluded["outside_scope"] += any(g.group_id not in row["groupIds"] for g in ask.scopes)
                    excluded["not_indexed"] += bool(ask.indexed_only and row["indexingStatus"] != "COMPLETED")
        assert all(count > 0 for count in excluded.values()), excluded

    @pytest.mark.asyncio
    async def test_a_model_without_the_connector_filter_disagrees(self) -> None:
        """Negative control: the comparison above can fail."""
        disagreements = 0
        for seed in SEEDS:
            rows, ask = _world(seed)
            check = await _check(rows, ask)
            disagreements += check.all_records_by_vrid != _reference(rows, ask, check_connector=False)
        assert disagreements > 0


class TestOneReaderOneReadSite:
    """The list is an output of one reader's check, read in one place: a second reader, or a check asked for someone
    other than the person searching, would let one reader's copies reach another."""

    def test_only_the_search_admission_reads_it(self) -> None:
        import pathlib

        app_root = pathlib.Path(__file__).resolve().parents[4] / "app"
        allowed = {
            app_root / "services/graph_db/interface/graph_db_provider.py",
            app_root / "modules/retrieval/search_admission.py",
        }
        readers = sorted(
            str(path.relative_to(app_root))
            for path in app_root.rglob("*.py")
            if path not in allowed and "all_records_by_vrid" in path.read_text(encoding="utf-8")
        )
        assert readers == [], f"a new reader of all_records_by_vrid needs review: {readers}"

    def test_the_check_is_for_one_user(self) -> None:
        import inspect

        from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

        params = inspect.signature(IGraphDBProvider.check_access).parameters
        assert params["user_key"].annotation in (str, "str")
        assert not [n for n in params if n != "user_key" and "user" in n.lower()], list(params)

    async def test_the_admission_asks_for_the_person_searching_never_the_caller(self) -> None:
        from app.modules.retrieval.search_admission import SearchAdmission
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        asked: list[str] = []

        class _Graph:
            async def check_access(self, user_key: str, org_id: str, **_kwargs: object) -> AccessCheck:
                asked.append(user_key)
                return AccessCheck(records_by_vrid={"v1": "r1"}, all_records_by_vrid={"v1": ("r1", "r2")})

        service = MagicMock()
        service.graph_provider = _Graph()
        admission = SearchAdmission(
            org_id="o1", user_id="u-1", user_key="key-u", caller_user_id="someone-else", _service=service,
        ).on_containers(None)
        admitted = await admission.admit(["v1"])
        assert asked == ["key-u"]
        assert admitted.copies == {"v1": ("r1", "r2")}
