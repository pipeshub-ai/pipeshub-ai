"""Unit tests for ``app.modules.retrieval.entity_permissions``.

The invariant under test: stored entity membership only affects which
entities the vector search returns; every access decision comes from graph
calls, and any failure raises ``EntityAccessError`` instead of looking like
"no access".
"""
import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.entity_resolution.normalizer import display_form
from app.modules.retrieval import entity_permissions as ep
from app.modules.retrieval.entity_permissions import (
    EntityAccessContext,
    EntityAccessError,
    EntitySearchTimedOut,
    get_entity_access_context,
    list_accessible_entity_records,
    search_entities_for_user,
    with_more_records,
)
from app.services.graph_db.common.utils import PermittedEntityRows
from app.utils.turn_memo import one_call
from harness_core.testing.virtual_time import run_on_virtual_time
from tests.unit.modules.retrieval.entity_access_fakes import (
    RESOLVED_ACCESS,
    entity_graph,
)


def _on_virtual_time(monkeypatch: pytest.MonkeyPatch, main: Callable[[], Coroutine[Any, Any, float]]) -> float:
    """The module's deadlines read ``time.monotonic()``: point them at the virtual loop's clock."""
    monkeypatch.setattr(ep, "time", SimpleNamespace(monotonic=lambda: asyncio.get_running_loop().time()))
    return run_on_virtual_time(main)


ORG = "org-1"
USER = "user-1"


def _context(
    *,
    app_level=("kb-1",),
    record_level=("conf-1",),
    record_groups=("space-a",),
) -> EntityAccessContext:
    return EntityAccessContext(
        org_id=ORG,
        user_key="ukey",
        app_level_app_ids=frozenset(app_level),
        record_level_app_ids=frozenset(record_level),
        record_group_ids=frozenset(record_groups),
        app_names={"kb-1": "Team KB", "conf-1": "Confluence", "s3-1": "S3"},
    )


def _context_with_grants(**kwargs) -> EntityAccessContext:
    """A context whose grants an earlier search of the request already read: the cases that jump a fake clock
    past the deadline inside a round are about the round, and a round that still has to wait for the grants
    after its time is spent ends undecided."""
    context = _context(**kwargs)
    context._resolved_access["access"] = RESOLVED_ACCESS
    return context


def _running_read(context: EntityAccessContext) -> bool:
    read = context._resolved_access.get("read")
    return read is not None and not read.done()


def _row(key: str, connector_id: str, **extra) -> dict:
    return {"_key": key, "connectorId": connector_id, "recordName": f"doc {key}", **extra}


def _hit(entity_id: str, entity_type: str, score: float, **extra) -> dict:
    return {"entityId": entity_id, "entityType": entity_type, "name": entity_id, "score": score, **extra}


def _graph(candidates=None, permitted=None, denied=()) -> MagicMock:
    """``candidates`` builds the candidate fixture (keyed by entity id). The
    access check reads a ``kb-1`` row on app access and a record-level row
    only when it is in ``permitted``; it refuses the ids in ``denied``."""
    return entity_graph(
        candidates or (lambda *a, **k: {}), app_level=("kb-1",), permitted=permitted or (), denied=denied,
    )


# ---------------------------------------------------------------------------
# get_entity_access_context
# ---------------------------------------------------------------------------


class TestGetEntityAccessContext:
    @pytest.mark.asyncio
    async def test_missing_org_fails_closed(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock()
        with pytest.raises(EntityAccessError):
            await get_entity_access_context(graph, org_id="", user_id=USER)
        graph.get_entity_access_context.assert_not_called()

    @pytest.mark.asyncio
    async def test_unknown_user_raises(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock(return_value=None)
        with pytest.raises(EntityAccessError):
            await get_entity_access_context(graph, org_id=ORG, user_id=USER)

    @pytest.mark.asyncio
    async def test_provider_error_raises_access_error(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock(side_effect=RuntimeError("db down"))
        with pytest.raises(EntityAccessError):
            await get_entity_access_context(graph, org_id=ORG, user_id=USER)

    @pytest.mark.asyncio
    async def test_classifies_apps_and_reads_once_per_scope_in_a_tool_call(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock(return_value={
            "user_key": "ukey",
            "apps": [
                {"id": "kb-1", "name": "Team KB", "type": "KB", "permissionModel": None},
                {"id": "s3-1", "name": "S3", "type": "S3", "permissionModel": "APP_LEVEL"},
                # limited to its creator: the stored model is not honoured
                {"id": "conf-1", "name": "Confluence", "type": "CONFLUENCE", "permissionModel": "APP_LEVEL", "accessLimit": "CREATOR"},
                {"id": "drive-1", "name": "Drive", "type": "DRIVE"},
            ],
            "record_group_ids": ["space-a", ""],
        })

        with one_call():
            context = await get_entity_access_context(
                graph, org_id=ORG, user_id=USER, source_ids=["conf-1", "kb-1", "s3-1", "drive-1"],
            )
            again = await get_entity_access_context(
                graph, org_id=ORG, user_id=USER, source_ids=["drive-1", "s3-1", "kb-1", "conf-1"],
            )

        assert context.app_level_app_ids == {"kb-1", "s3-1"}
        assert context.record_level_app_ids == {"conf-1", "drive-1"}
        assert context.record_group_ids == {"space-a"}
        assert again is context
        graph.get_entity_access_context.assert_awaited_once_with(
            USER, ORG, ["conf-1", "drive-1", "kb-1", "s3-1"], exclude_app_ids=frozenset(),
        )

    @pytest.mark.asyncio
    async def test_strict_empty_scope_reaches_nothing_without_a_query(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock()

        context = await get_entity_access_context(
            graph, org_id=ORG, user_id=USER, source_ids=[], strict=True,
        )

        assert context.app_ids == frozenset()
        assert context.record_group_ids == frozenset()
        graph.get_entity_access_context.assert_not_called()

    @pytest.mark.asyncio
    async def test_strict_with_sources_queries_normally(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock(return_value={
            "user_key": "ukey", "apps": [{"id": "conf-1"}], "record_group_ids": [],
        })

        context = await get_entity_access_context(
            graph, org_id=ORG, user_id=USER, source_ids=["conf-1"], strict=True,
        )

        assert context.app_ids == {"conf-1"}
        graph.get_entity_access_context.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exclusions_and_the_user_are_never_shared_in_a_tool_call(self) -> None:
        graph = MagicMock()
        graph.get_entity_access_context = AsyncMock(return_value={
            "user_key": "ukey", "apps": [], "record_group_ids": [],
        })

        with one_call():
            await get_entity_access_context(graph, org_id=ORG, user_id=USER)
            await get_entity_access_context(graph, org_id=ORG, user_id="someone-else")
            await get_entity_access_context(graph, org_id="another-org", user_id=USER)
            await get_entity_access_context(
                graph, org_id=ORG, user_id=USER, exclude_app_ids={"demo-1", ""},
            )

        assert graph.get_entity_access_context.await_count == 4
        assert graph.get_entity_access_context.call_args.kwargs == {
            "exclude_app_ids": frozenset({"demo-1"}),
        }

    @pytest.mark.asyncio
    async def test_empty_context_searches_no_vectors(self) -> None:
        store = MagicMock()
        store.search_entities_passes = AsyncMock()
        context = await get_entity_access_context(
            MagicMock(), org_id=ORG, user_id=USER, strict=True,
        )

        hits = await search_entities_for_user(store, MagicMock(), context, "legal")

        assert hits == []
        store.search_entities_passes.assert_not_called()


# ---------------------------------------------------------------------------
# list_accessible_entity_records
# ---------------------------------------------------------------------------


class TestListAccessibleEntityRecords:
    @pytest.mark.asyncio
    async def test_app_level_rows_are_readable_on_app_access(self) -> None:
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "kb-1"), _row("r2", "kb-1")]})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["r1", "r2"]
        assert page.next_offset is None

    @pytest.mark.asyncio
    async def test_the_query_only_pages_and_the_access_check_decides(self) -> None:
        """Every connector of the ref is passed as granted and the limit is the
        window, so the query returns the whole window for one access check."""
        rows = [_row("r1", "kb-1"), _row("r2", "conf-1"), _row("r3", "conf-1")]
        graph = _graph(candidates=lambda refs, org, **k: {"t1": rows}, permitted={"r3"})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["r1", "r3"]
        asked = graph.get_permitted_entity_records.call_args.kwargs
        assert asked["app_level_connector_ids"] == ["conf-1", "kb-1"]
        assert asked["limit_per_entity"] == asked["window"] == ep.LISTING_WINDOW_MIN
        graph.check_access.assert_awaited_once_with(
            "ukey", ORG, node_ids=["r1", "r2", "r3"], access=RESOLVED_ACCESS, scopes=(),
        )

    @pytest.mark.asyncio
    async def test_a_row_no_role_path_offers_is_returned_when_the_access_check_admits_it(self) -> None:
        """Reached through the connector gate and inheritance alone: no grant
        the query's role test could find, and the access check admits it."""
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": [_row("inherited", "conf-1")]},
            permitted={"inherited"},
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["inherited"]

    @pytest.mark.asyncio
    async def test_record_level_rows_are_checked_for_the_user(self) -> None:
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": [_row("r1", "conf-1"), _row("r2", "conf-1")]},
            permitted={"r2"},
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["r2"]
        args = graph.get_permitted_entity_records.call_args.args
        assert args[1:] == (ORG, "ukey")

    @pytest.mark.asyncio
    async def test_a_row_the_access_check_refuses_is_dropped(self) -> None:
        """A role path can reach a record its access rule closes (a restricted
        page under an open space): the access check has the last word."""
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": [_row("open", "conf-1"), _row("restricted", "conf-1")]},
            permitted={"open", "restricted"},
            denied={"restricted"},
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["open"]
        asked = graph.check_access.call_args
        assert asked.args == ("ukey", ORG) and asked.kwargs["node_ids"] == ["open", "restricted"]

    @pytest.mark.asyncio
    async def test_a_failed_access_check_shows_nothing(self) -> None:
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": [_row("r1", "conf-1")]}, permitted={"r1"},
        )
        graph.check_access = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(EntityAccessError):
            await list_accessible_entity_records(
                graph, _context(), entity_id="t1", entity_type="topic",
            )

    @pytest.mark.asyncio
    async def test_a_query_that_returns_part_of_its_window_fails_the_call(self) -> None:
        """A missing row leaves the position of the others unknown: no cursor is guessed."""
        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(return_value={
            ("topic", "t1"): PermittedEntityRows([_row("r1", "kb-1")], window_size=3, examined=3),
        })

        with pytest.raises(EntityAccessError, match="1 of 3"):
            await list_accessible_entity_records(
                graph, _context(), entity_id="t1", entity_type="topic",
            )
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_refused_row_does_not_end_the_paging_early(self) -> None:
        rows = [_row(f"r{i}", "conf-1") for i in range(6)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
            denied={"r1"},
        )

        async def _page(offset: int) -> ep.EntityRecordPage:
            return await list_accessible_entity_records(
                graph, _context(), entity_id="t1", entity_type="topic", limit=2, offset=offset,
            )

        first = await _page(0)
        assert [r["_key"] for r in first.records] == ["r0", "r2"]
        assert first.next_offset == 3
        second = await _page(first.next_offset)
        assert [r["_key"] for r in second.records] == ["r3", "r4"]
        assert second.next_offset == 5
        last = await _page(second.next_offset)
        assert [r["_key"] for r in last.records] == ["r5"]
        assert last.next_offset is None

    @pytest.mark.asyncio
    async def test_the_users_grants_are_resolved_once_for_the_request(self) -> None:
        rows = [_row(f"r{i}", "conf-1") for i in range(6)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
        )
        context = _context()

        first = await list_accessible_entity_records(graph, context, entity_id="t1", entity_type="topic", limit=2)
        await list_accessible_entity_records(
            graph, context, entity_id="t1", entity_type="topic", limit=2, offset=first.next_offset,
        )

        assert graph.check_access.await_count == 2
        graph.get_knowledge_hub_access_v3.assert_awaited_once_with("ukey", ORG)
        assert all(call.kwargs["access"] is RESOLVED_ACCESS for call in graph.check_access.await_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limit", [5, 6])
    async def test_a_refused_row_leaves_no_cursor_once_the_candidates_ran_out(self, limit: int) -> None:
        rows = [_row(f"r{i}", "conf-1") for i in range(6)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
            denied={"r1"},
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=limit,
        )

        assert [r["_key"] for r in page.records] == ["r0", "r2", "r3", "r4", "r5"]
        assert page.next_offset is None

    @pytest.mark.asyncio
    async def test_rows_from_connectors_outside_scope_are_dropped(self) -> None:
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "other-app")]})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic",
        )

        assert page.records == []

    @pytest.mark.asyncio
    async def test_cursor_points_after_last_row_when_limit_hit_mid_batch(self) -> None:
        rows = [_row(f"r{i}", "kb-1") for i in range(40)]
        graph = _graph(candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=3, offset=5,
        )

        assert [r["_key"] for r in page.records] == ["r5", "r6", "r7"]
        assert page.next_offset == 8

    @pytest.mark.asyncio
    async def test_scan_cap_returns_scan_offset_cursor(self) -> None:
        denied = [_row(f"r{i}", "conf-1") for i in range(500)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": denied[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted=set(),
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5, max_scan=80,
        )

        assert page.records == []
        assert page.next_offset == 80

    @pytest.mark.asyncio
    async def test_unreachable_record_group_only_queries_app_level_connectors(self) -> None:
        graph = _graph(candidates=lambda refs, org, **k: {"rg-x": []})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="rg-x", entity_type="record_group",
        )

        assert page.records == []
        refs = graph.get_permitted_entity_records.call_args.args[0]
        assert refs == [{"id": "rg-x", "type": "record_group", "connectorIds": ["kb-1"]}]

    @pytest.mark.asyncio
    async def test_reachable_record_group_queries_all_connectors(self) -> None:
        graph = _graph(candidates=lambda refs, org, **k: {"space-a": []})

        await list_accessible_entity_records(
            graph, _context(), entity_id="space-a", entity_type="record_group",
        )

        refs = graph.get_permitted_entity_records.call_args.args[0]
        assert refs[0]["connectorIds"] == ["conf-1", "kb-1"]

    @pytest.mark.asyncio
    async def test_candidate_failure_raises(self) -> None:
        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(side_effect=RuntimeError("db down"))

        with pytest.raises(EntityAccessError):
            await list_accessible_entity_records(
                graph, _context(), entity_id="t1", entity_type="topic",
            )


# ---------------------------------------------------------------------------
# search_entities_for_user
# ---------------------------------------------------------------------------


def _store(*pass_results) -> MagicMock:
    """All passes go to the store in one call; it answers per pass."""
    store = MagicMock()

    async def _passes(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
        return [list(pass_results[i]) if i < len(pass_results) else [] for i in range(len(passes))]

    store.search_entities_passes = AsyncMock(side_effect=_passes)
    return store


def _passes(store: MagicMock) -> list:
    return store.search_entities_passes.call_args.args[2]


class TestSearchEntitiesForUser:
    @pytest.mark.asyncio
    async def test_first_pass_uses_record_groups_and_app_level_connectors(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "kb-1")]})

        hits = await search_entities_for_user(store, graph, _context(), "roadmap", top_k=1)

        assert [h.entity_id for h in hits] == ["t1"]
        first = _passes(store)[0]
        assert first.record_group_ids == {"space-a"}
        assert first.connector_ids == {"kb-1"}
        assert first.org_wide is False
        store.search_entities_passes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_widens_to_record_level_then_org_wide_when_short(self) -> None:
        store = _store([], [], [_hit("t-empty", "topic", 0.8, connectorIds=[])])
        graph = _graph(candidates=lambda refs, org, **k: {"t-empty": [_row("r1", "conf-1")]}, permitted={"r1"})

        hits = await search_entities_for_user(store, graph, _context(), "roadmap", top_k=5)

        assert [h.entity_id for h in hits] == ["t-empty"]
        passes = _passes(store)
        assert passes[1].record_group_ids == set() and passes[1].connector_ids == {"conf-1"}
        assert passes[2].org_wide is True

    @pytest.mark.asyncio
    async def test_a_person_is_kept_only_through_a_record_the_user_can_read(self) -> None:
        """KG-13: a member is found by the records naming them, never by
        being a member; a member named only in unreadable records is hidden."""
        store = _store([_hit("u-ann", "person", 0.9), _hit("u-bob", "person", 0.8)])
        graph = _graph(
            candidates=lambda refs, org, **k: {"u-ann": [_row("r1", "conf-1")], "u-bob": [_row("r2", "conf-1")]},
            permitted={"r1"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=5)

        assert [(h.entity_id, h.entity_type) for h in hits] == [("u-ann", "person")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("lookup", ["answers", "fails"])
    async def test_a_non_member_whose_stored_point_is_named_by_address_is_not_listed(self, lookup: str) -> None:
        """Points written before a person without a name stopped being listed by address."""
        named = {"p-zed": "zed@else.com", "p-jane": "Jane <jane@else.com>", "u-bob": "bob@x.io", "p-amy": "Amy"}
        store = _store([{**_hit(i, "person", 0.9), "name": n, "canonicalName": n} for i, n in named.items()])
        graph = _graph(
            candidates=lambda refs, org, **k: {i: [_row("r1", "conf-1")] for i in named}, permitted={"r1"},
        )
        nodes = [{"id": i, "collection": "users" if i == "u-bob" else "person", "name": "", "email": f"{i}@x.io"}
                 for i in named]
        graph.get_person_nodes = AsyncMock(
            return_value=nodes, side_effect=RuntimeError("down") if lookup == "fails" else None)

        hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=10)

        assert {h.entity_id for h in hits} == ({"u-bob", "p-amy"} if lookup == "answers" else {"p-amy"})

    @pytest.mark.parametrize("other_hit", [True, False])
    def test_a_slow_membership_read_ends_with_the_search_and_says_so(self, monkeypatch, other_hit: bool) -> None:
        """The person stays unlisted, and the answer isn't a complete one: it says incomplete, or timed out when no hit is left."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        monkeypatch.setattr(ep, "NAME_LOOKUP_MIN_SECONDS", 0.1)
        named = {"p-zed": "zed@else.com"} | ({"p-amy": "Amy"} if other_hit else {})
        store = _store([{**_hit(i, "person", 0.9), "name": n, "canonicalName": n} for i, n in named.items()])
        graph = _graph(candidates=lambda refs, org, **k: {i: [_row("r1", "conf-1")] for i in named}, permitted={"r1"})

        async def _slow(*args: object, **kwargs: object) -> list:
            await asyncio.sleep(60)
            return []

        graph.get_person_nodes = AsyncMock(side_effect=_slow)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            if other_hit:
                hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=10)
                assert ([h.entity_id for h in hits], hits.incomplete) == (["p-amy"], True)
            else:
                with pytest.raises(EntitySearchTimedOut):
                    await search_entities_for_user(store, graph, _context(), "ann", top_k=10)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) <= 0.4

    @pytest.mark.asyncio
    async def test_person_hits_of_one_email_are_one_hit_carrying_every_id(self) -> None:
        store = _store([_hit("u-ann", "person", 0.9), _hit("t1", "topic", 0.85), _hit("u-ann-zd", "person", 0.8),
                        _hit("u-bob", "person", 0.7)])
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "u-ann": [_row("r1", "conf-1")], "u-ann-zd": [_row("r2", "conf-1"), _row("r1", "conf-1")],
                "u-bob": [_row("r3", "conf-1")], "t1": [_row("r3", "conf-1")],
            },
            permitted={"r1", "r2", "r3"},
        )
        graph.get_person_nodes = AsyncMock(return_value=[
            {"id": "u-ann", "collection": "users", "name": "Ann", "email": "ann@x.io"},
            {"id": "u-ann-zd", "collection": "users", "name": "", "email": "ANN@x.io"},
            {"id": "u-bob", "collection": "users", "name": "Bob", "email": "bob@x.io"},
        ])

        hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=5)

        assert [(h.entity_id, h.ids) for h in hits] == [
            ("u-ann", ("u-ann", "u-ann-zd")), ("t1", ("t1",)), ("u-bob", ("u-bob",)),
        ]
        assert sorted(r["_key"] for r in hits[0].records) == ["r1", "r2"]
        graph.get_person_nodes.assert_awaited_once()
        assert graph.get_person_nodes.await_args.args[0] == ORG

    @pytest.mark.asyncio
    async def test_a_person_found_as_a_node_per_system_is_listed_once(self) -> None:
        # A member synced by two connectors is two users nodes of one email: one person, so one hit, in the best one's place.
        store = _store([_hit("u-ann", "person", 0.9), _hit("t1", "topic", 0.85), _hit("u-ann-zd", "person", 0.8)])
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "u-ann": [_row("r1", "conf-1")], "u-ann-zd": [_row("r2", "conf-1")], "t1": [_row("r3", "conf-1")],
            },
            permitted={"r1", "r2", "r3"},
        )
        graph.get_person_nodes = AsyncMock(return_value=[
            {"id": "u-ann", "collection": "users", "name": "Ann", "email": "ann@x.io"},
            {"id": "u-ann-zd", "collection": "users", "name": "", "email": "ann@x.io"},
        ])

        hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=5)

        assert [h.entity_id for h in hits] == ["u-ann", "t1"]

    @pytest.mark.asyncio
    async def test_people_stay_separate_when_their_lookup_fails(self) -> None:
        store = _store([_hit("u-ann", "person", 0.9), _hit("u-ann-zd", "person", 0.8)])
        graph = _graph(
            candidates=lambda refs, org, **k: {"u-ann": [_row("r1", "conf-1")], "u-ann-zd": [_row("r2", "conf-1")]},
            permitted={"r1", "r2"},
        )
        graph.get_person_nodes = AsyncMock(side_effect=RuntimeError("graph down"))

        hits = await search_entities_for_user(store, graph, _context(), "ann", top_k=5)

        assert [h.ids for h in hits] == [("u-ann",), ("u-ann-zd",)]

    @pytest.mark.asyncio
    async def test_an_organization_is_kept_only_through_a_record_the_user_can_read(self) -> None:
        store = _store([_hit("acme", "organization", 0.9), _hit("globex", "organization", 0.8)])
        graph = _graph(
            candidates=lambda refs, org, **k: {"acme": [_row("r1", "conf-1")], "globex": [_row("r2", "conf-1")]},
            permitted={"r1"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "acme", top_k=5)

        assert [(h.entity_id, h.entity_type) for h in hits] == [("acme", "organization")]

    @pytest.mark.asyncio
    async def test_stale_app_level_membership_does_not_keep_an_entity(self) -> None:
        stale = _hit("t1", "topic", 0.9, connectorIds=["kb-1"])
        store = _store([stale], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": []})

        hits = await search_entities_for_user(store, graph, _context(), "roadmap", top_k=5)

        assert hits == []

    @pytest.mark.asyncio
    async def test_seen_entities_are_not_re_evaluated_in_later_passes(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)], [_hit("t1", "topic", 0.9)], [])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": []})

        await search_entities_for_user(store, graph, _context(), "roadmap", top_k=5)

        assert graph.get_permitted_entity_records.await_count == 1

    @pytest.mark.asyncio
    async def test_one_query_per_round(self) -> None:
        store = _store([
            _hit("t1", "topic", 0.9),
            _hit("rec-1", "record", 0.8),
            _hit("rg-x", "record_group", 0.7),
        ], [], [])
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "t1": [_row("r1", "conf-1")],
                "rec-1": [_row("rec-1", "conf-1")],
                "rg-x": [],
            },
            permitted={"r1", "rec-1"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=10)

        assert {h.entity_id for h in hits} == {"t1", "rec-1"}
        assert graph.get_permitted_entity_records.await_count == 1
        refs = graph.get_permitted_entity_records.call_args.args[0]
        assert {"id": "rg-x", "type": "record_group", "connectorIds": ["kb-1"]} in refs

    @pytest.mark.asyncio
    async def test_reachable_record_group_kept_without_permitted_rows(self) -> None:
        store = _store([_hit("space-a", "record_group", 0.9)], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"space-a": []})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["space-a"]

    @pytest.mark.asyncio
    async def test_only_the_reachable_record_group_hits_are_asked_of_the_access_check(self) -> None:
        store = _store([
            _hit("space-a", "record_group", 0.9), _hit("rg-x", "record_group", 0.8), _hit("t1", "topic", 0.7),
        ], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {})

        await search_entities_for_user(
            store, graph, _context(record_groups=("space-a", "space-b", "space-c")), "q", top_k=5,
        )

        graph.check_access.assert_awaited_once_with(
            "ukey", ORG, node_ids=["space-a"], access=RESOLVED_ACCESS, scopes=(),
        )

    @pytest.mark.asyncio
    async def test_no_access_check_without_rows_or_reachable_record_group_hits(self) -> None:
        store = _store([_hit("t1", "topic", 0.9), _hit("rg-x", "record_group", 0.8)], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [], "rg-x": []})

        assert await search_entities_for_user(store, graph, _context(), "q", top_k=5) == []
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reachable_record_group_the_access_check_refuses_is_dropped(self) -> None:
        store = _store([_hit("space-a", "record_group", 0.9)], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"space-a": []}, denied={"space-a"})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert hits == []

    @pytest.mark.asyncio
    async def test_refused_record_group_is_kept_for_a_permitted_record_of_its_own(self) -> None:
        store = _store([_hit("space-a", "record_group", 0.9)], [], [])
        graph = _graph(
            candidates=lambda refs, org, **k: {"space-a": [_row("r1", "conf-1")]},
            permitted={"r1"},
            denied={"space-a"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["space-a"]
        assert [r["_key"] for r in hits[0].records] == ["r1"]

    @pytest.mark.asyncio
    async def test_refused_record_group_is_probed_past_the_first_window(self) -> None:
        first = [_row(f"d{i}", "conf-1") for i in range(ep.PROBE_WINDOWS[0])]
        store = _store([_hit("space-a", "record_group", 0.9)], [], [])
        graph = _graph(
            candidates=lambda refs, org, **k: {"space-a": first if k["offset"] == 0 else [_row("ok", "conf-1")]},
            permitted={"ok"},
            denied={"space-a"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["space-a"]
        assert [r["_key"] for r in hits[0].records] == ["ok"]

    @pytest.mark.asyncio
    async def test_a_failed_record_group_access_check_fails_the_whole_search(self) -> None:
        store = _store([_hit("space-a", "record_group", 0.9)], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"space-a": []})
        graph.check_access = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, graph, _context(), "q", top_k=5)

    @pytest.mark.asyncio
    async def test_a_failed_row_access_check_fails_the_whole_search(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)], [], [])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "kb-1")]})
        graph.check_access = AsyncMock(side_effect=RuntimeError("graph down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, graph, _context(), "q", top_k=5)

    @pytest.mark.asyncio
    async def test_a_refused_row_does_not_keep_its_entity(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)], [], [])
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": [_row("r1", "conf-1")]}, permitted={"r1"}, denied={"r1"},
        )

        assert await search_entities_for_user(store, graph, _context(), "q", top_k=5) == []

    @pytest.mark.asyncio
    async def test_undecided_probe_continues_into_next_round(self) -> None:
        first = [_row(f"d{i}", "conf-1") for i in range(ep.PROBE_WINDOWS[0])]
        store = _store([_hit("t1", "topic", 0.9)], [], [])
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": first if k["offset"] == 0 else [_row("ok", "conf-1")]},
            permitted={"ok"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        assert graph.get_permitted_entity_records.await_count == 2

    @pytest.mark.asyncio
    async def test_permission_failure_fails_the_whole_search(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(side_effect=RuntimeError("down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, graph, _context(), "q", top_k=5)

    @pytest.mark.asyncio
    async def test_vector_failure_raises_access_error(self) -> None:
        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=RuntimeError("qdrant down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, _graph(), _context(), "q", top_k=5)

    @pytest.mark.asyncio
    async def test_too_many_record_groups_drops_group_clause(self, monkeypatch) -> None:
        monkeypatch.setattr(ep, "MAX_RG_FILTER_IDS", 1)
        store = _store([], [], [])
        context = _context(record_groups=("a", "b"))

        await search_entities_for_user(store, _graph(), context, "q", top_k=5)

        assert _passes(store)[0].record_group_ids == set()

    @pytest.mark.asyncio
    async def test_deadline_stops_further_passes(self, monkeypatch) -> None:
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", -1.0)
        store = _store([], [], [])

        hits = await search_entities_for_user(store, _graph(), _context(), "q", top_k=5)

        assert hits == []
        store.search_entities_passes.assert_not_called()

    @pytest.mark.asyncio
    async def test_results_sorted_by_score_with_bounded_preview(self) -> None:
        store = _store([
            _hit("low", "topic", 0.2),
            _hit("high", "topic", 0.9),
        ], [], [])
        rows = [_row(f"r{i}", "kb-1") for i in range(5)]
        graph = _graph(candidates=lambda refs, org, **k: {"low": rows, "high": rows})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["high", "low"]
        assert len(hits[0].records) == ep.PREVIEW_RECORD_COUNT
        assert hits[0].more_records is True

    @pytest.mark.asyncio
    async def test_user_without_apps_runs_no_search(self) -> None:
        store = _store()
        context = _context(app_level=(), record_level=(), record_groups=())

        hits = await search_entities_for_user(store, _graph(), context, "q", top_k=5)

        assert hits == []
        store.search_entities_passes.assert_not_called()


class TestReadableMatchesCutAtTheLimit:
    """#6827: confirmed hits past ``top_k`` come back as ``cut``, so a caller can say
    more matched; refused and unchecked matches are never among them."""

    @staticmethod
    def _search() -> tuple[MagicMock, MagicMock]:
        hits = [_hit(f"o{i}", "organization", 0.99 - i / 100) for i in range(9)]
        hits += [_hit("u-ann", "person", 0.5), _hit("rec-1", "record", 0.4), _hit("rec-2", "record", 0.3)]
        # Refused: they rank above the cut and must neither take a slot nor be counted.
        hits += [_hit("o-hidden", "organization", 0.995), _hit("rec-hidden", "record", 0.35)]
        readable = {h["entityId"]: [_row(f"r-{h['entityId']}", "conf-1")] for h in hits}
        readable["rec-1"] = [_row("rec-1", "conf-1")]
        readable["rec-2"] = [_row("rec-2", "conf-1")]
        readable["rec-hidden"] = [_row("rec-hidden", "conf-1")]
        graph = _graph(
            candidates=lambda refs, org, **k: readable,
            permitted={r[0]["_key"] for e, r in readable.items() if "hidden" not in e},
        )
        return _store(hits), graph

    @pytest.mark.asyncio
    async def test_readable_hits_past_the_limit_are_counted_by_type(self) -> None:
        store, graph = self._search()

        hits = await search_entities_for_user(store, graph, _context(), "acme", top_k=10)

        assert [h.entity_id for h in hits] == [*(f"o{i}" for i in range(9)), "u-ann"]
        assert [h.entity_id for h in hits.cut] == ["rec-1", "rec-2"]

    @pytest.mark.asyncio
    async def test_a_search_that_returned_every_readable_hit_says_nothing_was_cut(self) -> None:
        store, graph = self._search()

        hits = await search_entities_for_user(store, graph, _context(), "acme", top_k=12)

        assert len(hits) == 12 and hits.cut == []

    @pytest.mark.asyncio
    async def test_only_readable_hits_count_whatever_was_refused(self) -> None:
        store, graph = self._search()
        cut = (await search_entities_for_user(store, graph, _context(), "acme", top_k=3)).cut
        assert [h.entity_id for h in cut] == [*(f"o{i}" for i in range(3, 9)), "u-ann", "rec-1", "rec-2"]

    @pytest.mark.asyncio
    async def test_a_small_limit_still_checks_enough_matches_to_see_one_cut(self) -> None:
        """At a limit of 1 the store is asked for more than three matches, so a readable
        match ranked below refused ones is still confirmed and reported as cut."""
        ranked = [_hit("t1", "topic", 0.9), *(_hit(f"hidden-{i}", "topic", 0.8 - i / 100) for i in range(3))]
        ranked.append(_hit("u-ann", "person", 0.5))
        candidates = {h["entityId"]: [_row(f"r-{h['entityId']}", "conf-1")] for h in ranked}
        graph = _graph(candidates=lambda refs, org, **k: candidates, permitted={"r-t1", "r-u-ann"})
        store = MagicMock()

        async def _passes(query: str, org_id: str, passes: list, *, top_k: int, **kwargs: object) -> list[list[dict]]:
            return [ranked[:top_k] if i == 0 else [] for i in range(len(passes))]

        store.search_entities_passes = AsyncMock(side_effect=_passes)

        hits = await search_entities_for_user(store, graph, _context(), "watcher", top_k=1)

        assert [h.entity_id for h in hits] == ["t1"]
        assert [h.entity_id for h in hits.cut] == ["u-ann"]

    @pytest.mark.asyncio
    async def test_matches_left_unchecked_by_the_deadline_are_never_cut_hits(self, monkeypatch) -> None:
        """Three reachable record groups pass their own access check; the probe round for
        the topic then misses the deadline, so the topic is undecided and must not count."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        store = _store([
            _hit("space-a", "record_group", 0.9), _hit("space-b", "record_group", 0.85),
            _hit("space-c", "record_group", 0.8), _hit("t1", "topic", 0.95),
        ])

        async def _slow(*args: object, **kwargs: object) -> dict:
            await asyncio.sleep(5)
            return {}

        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(side_effect=_slow)
        context = _context(record_groups=("space-a", "space-b", "space-c"))

        hits = await search_entities_for_user(store, graph, context, "q", top_k=2)

        assert hits.incomplete is True
        assert [h.entity_id for h in hits] == ["space-a", "space-b"]
        assert [h.entity_id for h in hits.cut] == ["space-c"]


class TestReadPathRoundTrips:
    """KG-08 and KG-38: one vector request for every pass, the union of their
    hits probed together, and one deadline over the whole call."""

    @pytest.mark.asyncio
    async def test_all_passes_are_one_vector_request(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)], [_hit("t2", "topic", 0.8)], [_hit("t3", "topic", 0.7)])
        graph = _graph(candidates=lambda refs, org, **k: {r["id"]: [_row("r", "kb-1")] for r in refs})

        await search_entities_for_user(store, graph, _context(), "q", top_k=10)

        store.search_entities_passes.assert_awaited_once()
        assert len(_passes(store)) == 3

    @pytest.mark.asyncio
    async def test_hits_of_every_pass_are_probed_in_one_round(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)], [_hit("t2", "topic", 0.8)], [_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {r["id"]: [_row("r", "kb-1")] for r in refs})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=10)

        assert sorted(h.entity_id for h in hits) == ["t1", "t2"]
        assert graph.get_permitted_entity_records.await_count == 1
        refs = graph.get_permitted_entity_records.call_args.args[0]
        assert sorted(r["id"] for r in refs) == ["t1", "t2"]

    def test_a_first_round_cut_at_the_deadline_is_a_timeout_not_no_matches(self, monkeypatch) -> None:
        """Nothing was checked, so "no accessible entities" would be a guess: the
        live failure of 2026-11-17, where a cold plan cache made the first round
        miss the deadline and the agent was told nothing matched."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        store = _store([_hit("t1", "topic", 0.9)])

        async def _slow(*args: object, **kwargs: object) -> dict:
            await asyncio.sleep(5)
            return {}

        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(side_effect=_slow)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(EntitySearchTimedOut):
                await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(0.2)  # the deadline, not the 5 s probe

    def test_the_grants_are_read_while_the_vector_search_runs(self, monkeypatch) -> None:
        """The vector request answers only once the grants read has started: read one after the other, it never would."""
        started = asyncio.Event()
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        async def _grants(*args: object, **kwargs: object) -> object:
            started.set()
            return RESOLVED_ACCESS

        async def _passes_after_grants(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
            await asyncio.wait_for(started.wait(), 1)
            return [[_hit("t1", "topic", 0.9)], *([] for _ in passes[1:])]

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_grants)
        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=_passes_after_grants)

        async def main() -> list[str]:
            return [h.entity_id for h in await search_entities_for_user(store, graph, _context(), "q", top_k=5)]

        assert _on_virtual_time(monkeypatch, main) == ["t1"]
        graph.get_knowledge_hub_access_v3.assert_awaited_once()

    def test_a_cold_read_of_the_grants_is_not_charged_to_the_search(self, monkeypatch) -> None:
        """A first read of the grants that takes 3 s (a cold plan) still leaves the checks the 1 s deadline: charged
        to the search, the 0.5 s candidate query would get only the 0.2 s floor."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 1.0)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})
        candidates = graph.get_permitted_entity_records.side_effect

        async def _cold(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(3)
            return RESOLVED_ACCESS

        async def _half_second(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(0.5)
            return await candidates(*args, **kwargs)

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_cold)
        graph.get_permitted_entity_records = AsyncMock(side_effect=_half_second)

        async def main() -> list[str]:
            return [h.entity_id for h in await search_entities_for_user(store, graph, _context(), "q", top_k=5)]

        assert _on_virtual_time(monkeypatch, main) == ["t1"]

    def test_the_checks_keep_the_deadline_after_a_cold_read_of_the_grants(self, monkeypatch) -> None:
        """Only the wait for the grants is exempt: an access check that never answers still times the search out."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        async def _cold(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(3)
            return RESOLVED_ACCESS

        async def _slow(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(60)

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_cold)
        graph.check_access = AsyncMock(side_effect=_slow)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(EntitySearchTimedOut):
                await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(3.2)  # the 3 s read, then the 0.2 s deadline

    def test_a_read_that_fails_before_the_hits_arrive_fails_the_search_that_started_it(self, monkeypatch) -> None:
        """The failure is reported, not hidden by a second read."""
        store = MagicMock()

        async def _late(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
            await asyncio.sleep(1)
            return [[_hit("t1", "topic", 0.9)], *([] for _ in passes[1:])]

        store.search_entities_passes = AsyncMock(side_effect=_late)
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})
        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=[RuntimeError("graph down"), RESOLVED_ACCESS])

        async def main() -> None:
            with pytest.raises(EntityAccessError) as raised:
                await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            assert not isinstance(raised.value, EntitySearchTimedOut)

        _on_virtual_time(monkeypatch, main)
        assert graph.get_knowledge_hub_access_v3.await_count == 1

    def test_matches_with_no_candidate_records_do_not_wait_for_the_grants(self, monkeypatch) -> None:
        """Nothing to decide, so neither a slow nor a failed grants read changes the answer: no matches."""
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": []})

        async def _never(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(600)
            raise RuntimeError("graph down")

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_never)

        async def main() -> tuple[list, float]:
            started = asyncio.get_running_loop().time()
            hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            return list(hits), asyncio.get_running_loop().time() - started

        hits, took = _on_virtual_time(monkeypatch, main)
        assert hits == [] and took < 1
        graph.check_access.assert_not_awaited()

    def test_grants_past_their_cap_time_the_search_out_without_a_match(self, monkeypatch) -> None:
        monkeypatch.setattr(ep, "ACCESS_RESOLVE_CAP_SECONDS", 1.0)
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        async def _never(*args: object, **kwargs: object) -> object:
            await asyncio.sleep(600)
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_never)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(EntitySearchTimedOut):
                await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(1.0)
        graph.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_read_of_the_grants_fails_the_search_and_is_read_again(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})
        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=[RuntimeError("graph down"), RESOLVED_ACCESS])
        context = _context()

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, graph, context, "q", top_k=5)
        hits = await search_entities_for_user(store, graph, context, "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        graph.check_access.assert_awaited()

    @pytest.mark.asyncio
    async def test_the_grants_read_a_search_starts_is_bounded_in_the_store(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        graph.get_knowledge_hub_access_v3.assert_awaited_once_with("ukey", ORG, timeout=ep.ACCESS_RESOLVE_CAP_SECONDS)

    @pytest.mark.parametrize("exit_path", ["vector search fails", "no hits", "grants past their cap", "caller cancels"])
    def test_a_grants_read_still_running_when_the_search_ends_is_stopped(self, monkeypatch, exit_path: str) -> None:
        """Whichever way the search ends, it cancels the grants read it started (the provider coroutine), and
        nothing is left for the loop to report as destroyed while pending."""
        import gc

        monkeypatch.setattr(ep, "ACCESS_RESOLVE_CAP_SECONDS", 1.0)
        reads: list[str] = []
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        async def _never(*args: object, **kwargs: object) -> object:
            reads.append("started")
            try:
                await asyncio.sleep(600)
            except asyncio.CancelledError:
                reads.append("cancelled")
                raise
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_never)

        async def _vector(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
            await asyncio.sleep(0.1)
            if exit_path == "vector search fails":
                raise RuntimeError("vector store down")
            if exit_path == "caller cancels":
                await asyncio.sleep(600)
            hits = [] if exit_path == "no hits" else [_hit("t1", "topic", 0.9)]
            return [hits, *([] for _ in passes[1:])]

        store = MagicMock()
        store.search_entities_passes = AsyncMock(side_effect=_vector)
        context = _context()
        reported: list[dict] = []
        expected = {
            "vector search fails": pytest.raises(EntityAccessError, match="vector search failed"),
            "no hits": contextlib.nullcontext(),
            "grants past their cap": pytest.raises(EntitySearchTimedOut),
            "caller cancels": pytest.raises(asyncio.CancelledError),
        }[exit_path]

        async def main() -> list[str]:
            asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: reported.append(ctx))
            search = asyncio.ensure_future(search_entities_for_user(store, graph, context, "q", top_k=5))
            if exit_path == "caller cancels":
                await asyncio.sleep(0.5)      # the grants read has started; the vector request is still out
                search.cancel()
            started = asyncio.get_running_loop().time()
            with expected:
                await search
            if exit_path == "grants past their cap":
                # the 1 s cap on the wait, which began when the candidates came back at 0.1, ended it
                assert asyncio.get_running_loop().time() - started == pytest.approx(1.1)
            for _ in range(3):
                await asyncio.sleep(0)
            gc.collect()
            return reads

        assert _on_virtual_time(monkeypatch, main) == ["started", "cancelled"]
        assert not _running_read(context) and not ep._ACCESS_READS
        assert reported == []

    def test_a_read_that_fails_after_a_search_without_matches_is_read_again(self, monkeypatch) -> None:
        """The failed read is dropped from the context, not replayed to the next search."""
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})
        reads = {"n": 0}

        async def _fails_late_then_works(*args: object, **kwargs: object) -> object:
            reads["n"] += 1
            if reads["n"] == 1:
                await asyncio.sleep(0)
                raise RuntimeError("graph down")
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_fails_late_then_works)
        context = _context()
        # stop the first search's exit from cancelling the read, so it fails with nobody waiting
        monkeypatch.setattr(ep, "_leave_grants_read", lambda _context, _read: None)

        async def main() -> list[str]:
            assert await search_entities_for_user(_store([]), graph, context, "q", top_k=5) == []
            await asyncio.sleep(1)
            assert not _running_read(context)
            hits = await search_entities_for_user(_store([_hit("t1", "topic", 0.9)]), graph, context, "q", top_k=5)
            return [h.entity_id for h in hits]

        assert _on_virtual_time(monkeypatch, main) == ["t1"]
        assert reads["n"] == 2

    def test_a_read_after_a_failed_one_keeps_the_cap(self, monkeypatch) -> None:
        """A check that finds the search's read failed and reads again is bounded by the same cap."""
        monkeypatch.setattr(ep, "ACCESS_RESOLVE_CAP_SECONDS", 1.0)
        graph = _graph()
        calls: list[object] = []

        async def _stalls(*args: object, **kwargs: object) -> object:
            calls.append(kwargs.get("timeout"))
            await asyncio.sleep(600)
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_stalls)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(TimeoutError):
                await ep._user_access(graph, _context(), ep.ACCESS_RESOLVE_CAP_SECONDS)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(1.0)
        assert calls == [1.0]

    @pytest.mark.parametrize("other", ["no hits", "vector search fails"])
    def test_searches_sharing_a_context_share_one_grants_read(self, monkeypatch, other: str) -> None:
        """Entity linking searches each mention on one context at once: a search that ends early must not stop the
        read another search still waits for."""
        reads: list[str] = []
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        async def _slow(*args: object, **kwargs: object) -> object:
            reads.append("started")
            await asyncio.sleep(1)
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_slow)
        context = _context()

        async def _other(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
            if other == "vector search fails":
                raise RuntimeError("vector store down")
            return [[] for _ in passes]

        quiet = MagicMock()
        quiet.search_entities_passes = AsyncMock(side_effect=_other)

        async def main() -> list:
            return await asyncio.gather(
                search_entities_for_user(_store([_hit("t1", "topic", 0.9)]), graph, context, "acme", top_k=5),
                search_entities_for_user(quiet, graph, context, "zzz", top_k=5),
                return_exceptions=True,
            )

        found, ended = _on_virtual_time(monkeypatch, main)
        assert [h.entity_id for h in found] == ["t1"]
        assert ended == [] if other == "no hits" else isinstance(ended, EntityAccessError)
        assert reads == ["started"]
        assert context._resolved_access.get("access") is RESOLVED_ACCESS and not _running_read(context)

    def test_the_read_is_stopped_once_the_last_search_sharing_it_ends(self, monkeypatch) -> None:
        reads: list[str] = []
        graph = _graph()

        async def _never(*args: object, **kwargs: object) -> object:
            reads.append("started")
            try:
                await asyncio.sleep(600)
            except asyncio.CancelledError:
                reads.append("cancelled")
                raise
            return RESOLVED_ACCESS

        async def _hangs(query: str, org_id: str, passes: list, **kwargs: object) -> list[list[dict]]:
            await asyncio.sleep(600)
            return [[] for _ in passes]

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_never)
        hanging = MagicMock()
        hanging.search_entities_passes = AsyncMock(side_effect=_hangs)
        context = _context()

        async def main() -> list[str]:
            other = asyncio.ensure_future(search_entities_for_user(hanging, graph, context, "a", top_k=5))
            assert await search_entities_for_user(_store([]), graph, context, "b", top_k=5) == []
            await asyncio.sleep(1)
            seen = list(reads)          # the first search left; the second still needs the read
            other.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await other
            await asyncio.sleep(0)
            return [*seen, "|", *reads]

        assert _on_virtual_time(monkeypatch, main) == ["started", "|", "started", "cancelled"]
        assert not _running_read(context)

    @pytest.mark.asyncio
    async def test_a_search_never_joins_a_read_that_already_failed(self) -> None:
        """A read that failed (its done callbacks not yet run) is replaced when the next search joins, not reused."""
        context = _context()
        failed = asyncio.get_running_loop().create_future()
        failed.set_exception(RuntimeError("graph down"))
        failed.exception()
        context._resolved_access["read"], context._resolved_access["users"] = failed, 0
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        hits = await search_entities_for_user(_store([_hit("t1", "topic", 0.9)]), graph, context, "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        graph.get_knowledge_hub_access_v3.assert_awaited_once()

    def test_a_search_right_after_the_last_one_left_gets_a_read_of_its_own(self, monkeypatch) -> None:
        """The last search to leave detaches the read before stopping it, so the next search never joins a read
        that is being cancelled."""
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})
        reads = {"n": 0}

        async def _first_hangs(*args: object, **kwargs: object) -> object:
            reads["n"] += 1
            if reads["n"] == 1:
                await asyncio.sleep(600)
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_first_hangs)
        context = _context()

        async def main() -> list[str]:
            assert await search_entities_for_user(_store([]), graph, context, "a", top_k=5) == []
            hits = await search_entities_for_user(_store([_hit("t1", "topic", 0.9)]), graph, context, "b", top_k=5)
            return [h.entity_id for h in hits]

        assert _on_virtual_time(monkeypatch, main) == ["t1"]
        assert reads["n"] == 2

    @pytest.mark.asyncio
    async def test_a_round_whose_time_is_spent_does_not_wait_for_the_grants(self, monkeypatch) -> None:
        """The candidates come back after the round's deadline: the round ends undecided at once instead of
        waiting up to the grants cap first."""
        import time as real_time

        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])

        def _late_round(refs: list, org: str, **kwargs: object) -> dict:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + 1
            return {"t1": [_row("r", "kb-1")]}

        graph = _graph(candidates=_late_round)
        never = asyncio.Event()

        async def _never(*args: object, **kwargs: object) -> object:
            await never.wait()
            return RESOLVED_ACCESS

        graph.get_knowledge_hub_access_v3 = AsyncMock(side_effect=_never)
        started = real_time.perf_counter()

        with pytest.raises(EntitySearchTimedOut):
            await search_entities_for_user(_store([_hit("t1", "topic", 0.9)]), graph, _context(), "q", top_k=5)

        assert real_time.perf_counter() - started < 2
        graph.check_access.assert_not_awaited()

    def test_a_slow_record_group_access_check_is_cut_at_the_deadline(self, monkeypatch) -> None:
        """An undecided record group is a timeout, not "no matches", and no probe round starts."""
        import asyncio

        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        store = _store([_hit("space-a", "record_group", 0.9)])

        async def _slow(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(5)

        graph = _graph(candidates=lambda refs, org, **k: {"space-a": []})
        graph.check_access = AsyncMock(side_effect=_slow)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(ep.EntitySearchTimedOut):
                await search_entities_for_user(store, graph, _context(), "q", top_k=5)
            return asyncio.get_running_loop().time() - started

        # The access check runs in the probe round, which keeps its floor past the 0.2 s deadline.
        assert _on_virtual_time(monkeypatch, main) == pytest.approx(ep.PROBE_MIN_SECONDS)
        graph.get_permitted_entity_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rounds_stop_once_the_deadline_has_passed(self, monkeypatch) -> None:
        """The first round's candidate query takes the call past its deadline:
        no further round follows."""
        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
        first = [_row(f"d{i}", "conf-1") for i in range(ep.PROBE_WINDOWS[0])]

        def _slow_round(refs: list, org: str, **kwargs: object) -> dict:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + 1
            return {"t1": first}

        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=_slow_round)

        hits = await search_entities_for_user(store, graph, _context_with_grants(), "q", top_k=5)
        assert hits == []
        assert graph.get_permitted_entity_records.await_count == 1
        # Its newest records were checked and refused: flagging the answer would
        # tell the user that an entity they cannot read matched.
        assert hits.incomplete is False

    @pytest.mark.asyncio
    async def test_a_vector_search_that_uses_the_deadline_still_leaves_time_to_probe(self, monkeypatch) -> None:
        clock = {"t": 0.0}
        monkeypatch.setattr(ep, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
        store = _store([_hit("t1", "topic", 0.9)])

        async def _slow_vectors(*args: object, **kwargs: object) -> list:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + 0.5
            return [[_hit("t1", "topic", 0.9)]]

        store.search_entities_passes = AsyncMock(side_effect=_slow_vectors)
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]


class TestDeadlineNeverAdmitsAnUncheckedEntity:
    """Running out of time may cost results, never correctness: every entity
    returned passed the access check, an undecided one is left out, and the
    caller is told when the deadline left matches undecided."""

    @pytest.mark.asyncio
    async def test_a_finished_search_is_complete(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        assert hits.incomplete is False

    @pytest.mark.asyncio
    async def test_a_match_refused_before_the_deadline_reads_as_no_match(self, monkeypatch) -> None:
        """t1 is confirmed in the first round; every row of t2's first window is
        refused and the deadline passes before its next window. t2 is left out
        and leaves no trace: not even the ``incomplete`` flag."""
        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
        refused = [_row(f"d{i}", "conf-1") for i in range(ep.PROBE_WINDOWS[0])]

        def _round(refs: list, org: str, **kwargs: object) -> dict:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + 1
            return {"t1": [_row("ok", "kb-1")], "t2": refused}

        store = _store([_hit("t2", "topic", 0.95), _hit("t1", "topic", 0.9)])
        graph = _graph(candidates=_round)

        hits = await search_entities_for_user(store, graph, _context_with_grants(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        assert hits.incomplete is False

    @pytest.mark.asyncio
    async def test_a_confirmed_match_beside_unchecked_ones_is_returned_not_failed(self, monkeypatch) -> None:
        """The reachable record group is confirmed by its own access check; the
        first probe round then misses the deadline. Partial results beat an error."""
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        store = _store([_hit("space-a", "record_group", 0.9), _hit("t1", "topic", 0.8)])

        async def _slow(*args: object, **kwargs: object) -> dict:
            await asyncio.sleep(5)
            return {}

        graph = _graph()
        graph.get_permitted_entity_records = AsyncMock(side_effect=_slow)

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["space-a"]
        assert hits.incomplete is True

    @pytest.mark.asyncio
    async def test_a_deadline_already_spent_by_the_vector_search_checks_before_it_answers(self, monkeypatch) -> None:
        """The probes still get their minimum time, and a match they confirm is returned."""
        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
        store = _store([_hit("t1", "topic", 0.9)])

        async def _slow_vectors(*args: object, **kwargs: object) -> list:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS * 2
            return [[_hit("t1", "topic", 0.9)]]

        store.search_entities_passes = AsyncMock(side_effect=_slow_vectors)
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r", "kb-1")]})

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"] and hits.incomplete is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("admitted", [set(), {"t1"}, {"t2"}, {"t1", "t2"}, {"t1", "t2", "t3"}])
    async def test_whatever_the_timing_only_admitted_entities_are_returned(self, monkeypatch, admitted) -> None:
        """Every combination of admitted entities, with the deadline passing
        after the first round: nothing outside ``admitted`` is returned, and
        the answer does not show that refused ones matched."""
        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
        full_window = ep.PROBE_WINDOWS[0]

        def _round(refs: list, org: str, **kwargs: object) -> dict:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + 1
            return {
                r["id"]: [_row(f"{r['id']}-{i}", "conf-1") for i in range(full_window)] for r in refs
            }

        store = _store([_hit(t, "topic", 0.9 - i / 10) for i, t in enumerate(("t1", "t2", "t3"))])
        readable = {f"{t}-{i}" for t in admitted for i in range(full_window)}
        graph = _graph(candidates=_round, permitted=readable)

        hits = await search_entities_for_user(store, graph, _context_with_grants(), "q", top_k=5)

        assert {h.entity_id for h in hits} == admitted
        assert hits.incomplete is False


class TestListingDeadline:
    @pytest.mark.asyncio
    async def test_a_listing_past_its_deadline_returns_what_it_has_with_a_cursor(self, monkeypatch) -> None:
        clock = {"t": 0.0}
        monkeypatch.setattr(ep.time, "monotonic", lambda: clock["t"])
        batch = [_row(f"d{i}", "conf-1") for i in range(ep.LISTING_WINDOW_MIN)]

        def _slow_batch(refs: list, org: str, **kwargs: object) -> dict:
            clock["t"] += ep.LISTING_DEADLINE_SECONDS + 1
            return {"t1": batch}

        graph = _graph(candidates=_slow_batch, permitted={"d0"})

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["d0"]
        assert page.next_offset == ep.LISTING_WINDOW_MIN
        assert graph.get_permitted_entity_records.await_count == 1


class TestPermissionOverWideningWindows:
    """KG-11 and KG-38: each round decides a wider window of the newest
    candidates, so a user whose readable records are older than the first few
    dozen still sees the entity."""

    @pytest.mark.asyncio
    async def test_a_readable_record_past_the_old_60_window_keeps_its_entity(self) -> None:
        rows = [_row(f"d{i}", "conf-1") for i in range(200)]
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={"d150"},
        )

        hits = await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert [h.entity_id for h in hits] == ["t1"]
        assert [r["_key"] for r in hits[0].records] == ["d150"]
        assert graph.get_permitted_entity_records.await_count == 2
        second = graph.get_permitted_entity_records.call_args.kwargs
        assert second["offset"] == ep.PROBE_WINDOWS[0]
        assert second["window"] == ep.PROBE_WINDOWS[1]

    @pytest.mark.asyncio
    async def test_a_round_window_shrinks_to_the_budget_across_probes(self, monkeypatch) -> None:
        monkeypatch.setattr(ep, "PROBE_ROUND_BUDGET", 30)
        store = _store([_hit(f"t{i}", "topic", 0.9 - i / 100) for i in range(3)])
        graph = _graph(candidates=lambda refs, org, **k: {})

        await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        assert graph.get_permitted_entity_records.call_args_list[0].kwargs["window"] == 10

    @pytest.mark.asyncio
    async def test_the_server_is_given_the_time_left_plus_a_grace(self) -> None:
        store = _store([_hit("t1", "topic", 0.9)])
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "kb-1")]})

        await search_entities_for_user(store, graph, _context(), "q", top_k=5)

        timeout = graph.get_permitted_entity_records.call_args.kwargs["timeout_seconds"]
        assert ep.SERVER_TIMEOUT_GRACE_SECONDS < timeout <= ep.SEARCH_DEADLINE_SECONDS + ep.SERVER_TIMEOUT_GRACE_SECONDS

    @pytest.mark.asyncio
    async def test_a_sparse_listing_takes_a_few_widening_queries(self) -> None:
        rows = [_row(f"d{i}", "conf-1") for i in range(1000)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={"d10", "d700"},
        )

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=2,
        )

        assert [r["_key"] for r in page.records] == ["d10", "d700"]
        assert page.next_offset == 701
        # Windows widen while access is sparse; the last is cut to the scan limit.
        assert [c.kwargs["window"] for c in graph.get_permitted_entity_records.call_args_list] == [100, 200, 400, 300]


class TestListingWindowPastTheDeadline:
    @pytest.mark.asyncio
    async def test_a_slow_later_window_returns_what_was_found_with_a_cursor(self, monkeypatch) -> None:
        """The server limit must not turn a late window into a failed call
        that throws away the records already found."""
        import asyncio

        monkeypatch.setattr(ep, "LISTING_DEADLINE_SECONDS", 0.3)
        rows = [_row(f"d{i}", "conf-1") for i in range(1000)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={"d5"},
        )
        query = graph.get_permitted_entity_records.side_effect
        calls = 0

        async def _permitted(*args: object, **kwargs: object) -> dict:
            nonlocal calls
            calls += 1
            if calls > 1:
                await asyncio.sleep(5)
            return await query(*args, **kwargs)

        graph.get_permitted_entity_records = AsyncMock(side_effect=_permitted)

        page = await list_accessible_entity_records(
            graph, _context(), entity_id="t1", entity_type="topic", limit=5,
        )

        assert [r["_key"] for r in page.records] == ["d5"]
        assert page.next_offset == ep.LISTING_WINDOW_MIN


class TestListingFirstWindowPastTheDeadline:
    def test_a_stalled_first_window_fails_the_call_near_its_deadline(self, monkeypatch) -> None:
        """Nothing is found yet, so it is an access failure, not an empty page;
        and a stalled connection must not hold the call past the deadline."""
        import asyncio

        monkeypatch.setattr(ep, "LISTING_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "SERVER_TIMEOUT_GRACE_SECONDS", 0.1)

        async def _stalled(*args: object, **kwargs: object) -> dict:
            await asyncio.sleep(30)
            return {}

        graph = MagicMock()
        graph.get_permitted_entity_records = AsyncMock(side_effect=_stalled)

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(EntityAccessError):
                await list_accessible_entity_records(graph, _context(), entity_id="t1", entity_type="topic", limit=5)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(0.2 + 0.1)  # the deadline plus the server grace


@pytest.mark.asyncio
async def test_a_hits_aliases_are_not_carried_to_the_tools() -> None:
    """KG-17: stored aliases help matching only; a spelling from a record
    the user cannot read must not reach the entity tools' output."""
    store = _store([_hit("t1", "topic", 0.9, aliases=["Project Falcon"])])
    graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "kb-1")]})
    (hit,) = await search_entities_for_user(store, graph, _context(), "q", top_k=5)
    assert not hasattr(hit, "aliases")


class TestNamesShownComeFromReadableRecords:
    """A category, subcategory, topic or language node is named by the record
    that created it; the user sees a spelling from a record they can read."""

    def _graph(self, links: list[dict]) -> MagicMock:
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "t1": [_row("r-open", "conf-1")], "t2": [_row("r-open", "conf-1")],
            },
            permitted={"r-open"},
        )
        graph.get_record_taxonomy_links = AsyncMock(return_value=links)
        return graph

    @staticmethod
    def _link(entity_id: str, name: str, extracted: str | None, *, canonical: bool = True) -> dict:
        return {
            "recordId": "r-open", "collection": "topics", "entityId": entity_id, "name": name,
            "canonical": canonical, "extractedName": extracted, "migrated": False,
        }

    @pytest.mark.asyncio
    async def test_a_readable_records_spelling_is_shown_and_the_stored_name_filters(self) -> None:
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])
        graph = self._graph([self._link("t1", "Project Falcon", "Launch plan")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert hit.name == "Launch plan"
        assert hit.graph_filter_name == "Project Falcon"
        assert hit.named_by == ("r-open",)
        assert graph.get_record_taxonomy_links.await_args.args[0] == ["r-open"]

    @pytest.mark.asyncio
    async def test_the_stored_name_is_shown_when_a_readable_record_spells_it_exactly(self) -> None:
        store = _store([_hit("t1", "topic", 0.9, name="Launch plan")])
        graph = self._graph([self._link("t1", "Launch plan", "Launch plan")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert hit.name == "Launch plan"

    @pytest.mark.asyncio
    async def test_a_stored_casing_no_readable_record_uses_is_not_shown(self) -> None:
        """The stored name came from records this user cannot read; equal after
        folding case is not their spelling."""
        store = _store([_hit("t1", "topic", 0.9, name="NORTHWIND LOGISTICS INC")])
        graph = self._graph([self._link("t1", "NORTHWIND LOGISTICS INC", "Northwind Logistics Inc.")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "northwind", top_k=5)

        assert hit.name == display_form("Northwind Logistics Inc.")
        assert hit.graph_filter_name == "NORTHWIND LOGISTICS INC"

    @pytest.mark.asyncio
    async def test_a_node_no_readable_record_spells_is_left_out(self) -> None:
        store = _store([
            _hit("t1", "topic", 0.9, name="Project Falcon"),
            _hit("t2", "topic", 0.8, name="Legacy name"),
        ])
        graph = self._graph([
            self._link("t1", "Project Falcon", None),
            self._link("t2", "Legacy name", None, canonical=False),
        ])

        hits = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert [(h.entity_id, h.name) for h in hits] == [("t2", "Legacy name")]

    @pytest.mark.asyncio
    async def test_a_failed_name_lookup_is_an_access_error(self) -> None:
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])
        graph = self._graph([])
        graph.get_record_taxonomy_links = AsyncMock(side_effect=RuntimeError("db down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(store, graph, _context(), "launch", top_k=5)


class TestNamedEntityNamesComeFromReadableRecords:
    """A named entity is named by the record that created it; the user sees its
    most frequent spelling in the records they can read."""

    @staticmethod
    def _graph(mentions: list[dict] | Exception) -> MagicMock:
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "e1": [_row("r-open", "conf-1"), _row("r-open-2", "conf-1")], "e2": [_row("r-open", "conf-1")],
            },
            permitted={"r-open", "r-open-2"},
        )
        graph.get_record_taxonomy_links = AsyncMock(return_value=[])
        graph.get_named_entity_mentions_in_records = AsyncMock(
            side_effect=mentions if isinstance(mentions, Exception) else None,
            return_value=None if isinstance(mentions, Exception) else mentions,
        )
        return graph

    @staticmethod
    def _store() -> MagicMock:
        return _store([
            _hit("e1", "named_entity", 0.9, name="Halcyon Ledger Ltd (HR)"),
            _hit("e2", "named_entity", 0.8, name="Quillfeather"),
        ])

    @pytest.mark.asyncio
    async def test_the_most_frequent_readable_spelling_is_shown_and_a_tie_goes_to_the_fuller_one(self) -> None:
        graph = self._graph([
            {"recordId": "r-open", "entityId": "e1", "extractedNames": ["Halcyon Ledger", "Halcyon"]},
            {"recordId": "r-open-2", "entityId": "e1", "extractedNames": ["Halcyon Ledger"]},
            {"recordId": "r-open", "entityId": "e2", "extractedNames": ["Quillfeather plc", "Quillfeather Holdings"]},
            {"recordId": "r-open-2", "entityId": "e2", "extractedNames": ["Quillfeather"]},
        ])

        hits = await search_entities_for_user(self._store(), graph, _context(), "halcyon", top_k=5)

        assert [(h.entity_id, h.name) for h in hits] == [("e1", "Halcyon Ledger"), ("e2", "Quillfeather Holdings")]
        assert hits[0].graph_filter_name == "Halcyon Ledger Ltd (HR)"
        org, entity_ids, record_ids = graph.get_named_entity_mentions_in_records.await_args.args
        assert (org, sorted(entity_ids), record_ids) == ("org-1", ["e1", "e2"], ["r-open", "r-open-2"])
        graph.get_named_entity_mentions_in_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_named_entity_no_readable_record_spells_is_left_out(self) -> None:
        graph = self._graph([{"recordId": "r-open", "entityId": "e2", "extractedNames": ["Quillfeather"]}])

        hits = await search_entities_for_user(self._store(), graph, _context(), "halcyon", top_k=5)

        assert [(h.entity_id, h.name) for h in hits] == [("e2", "Quillfeather")]

    @pytest.mark.asyncio
    async def test_a_failed_spelling_lookup_is_an_access_error(self) -> None:
        graph = self._graph(RuntimeError("db down"))

        with pytest.raises(EntityAccessError):
            await search_entities_for_user(self._store(), graph, _context(), "halcyon", top_k=5)

    @pytest.mark.asyncio
    async def test_a_stalled_spelling_lookup_is_a_timeout_when_nothing_is_kept(self, monkeypatch) -> None:
        monkeypatch.setattr(ep, "NAME_LOOKUP_MIN_SECONDS", 0.01)
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.01)
        graph = self._graph([])

        async def _stall(*_: object) -> list[dict]:
            await asyncio.sleep(5)
            return []

        graph.get_named_entity_mentions_in_records = AsyncMock(side_effect=_stall)

        with pytest.raises(EntitySearchTimedOut):
            await search_entities_for_user(self._store(), graph, _context(), "halcyon", top_k=5)

    @pytest.mark.asyncio
    async def test_an_unspelled_named_hit_is_an_empty_result_not_a_timeout(self, monkeypatch) -> None:
        """The named lookup finished and found no spelling; a slow taxonomy walk
        elsewhere does not turn that into a timeout."""
        monkeypatch.setattr(ep, "NAME_LOOKUP_MIN_SECONDS", 0.05)
        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.05)
        graph = self._graph([])
        store = _store([_hit("e1", "named_entity", 0.9, name="Halcyon Ledger Ltd (HR)"), _hit("t1", "topic", 0.5)])

        async def _slow_links(*_: object, **__: object) -> list[dict]:
            await asyncio.sleep(5)
            return []

        graph.get_record_taxonomy_links = AsyncMock(side_effect=_slow_links)

        assert await search_entities_for_user(store, graph, _context(), "halcyon", top_k=5) == []


class TestMoreRecordsOfAHit:
    """A caller that chooses among a hit's records gets more than the few a hit carries."""

    @staticmethod
    def _of(entity_type: str, count: int, **links: AsyncMock) -> MagicMock:
        rows = [_row(f"r{n}", "conf-1") for n in range(count)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"e1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={f"r{n}" for n in range(count) if n % 2 == 0},
        )
        graph.get_person_nodes = AsyncMock(return_value=[{"id": "e1", "collection": "users", "name": "Ann", "email": "ann@x.io"}])
        for name, call in links.items():
            setattr(graph, name, call)
        return graph

    async def _hit_of(self, graph: MagicMock, entity_type: str) -> ep.EntityHit:
        (hit,) = await search_entities_for_user(_store([_hit("e1", entity_type, 0.9, name="Ann")]), graph, _context(), "ann", top_k=5)
        return hit

    @pytest.mark.asyncio
    async def test_the_newest_twenty_the_user_can_read(self) -> None:
        graph = self._of("person", 90)
        hit = await self._hit_of(graph, "person")
        assert [r["_key"] for r in hit.records] == ["r0", "r2", "r4"]
        wide = await with_more_records(graph, _context(), hit)
        assert [r["_key"] for r in wide.records] == [f"r{n}" for n in range(0, 40, 2)]
        assert (wide.name, wide.named_by, wide.more_records) == ("Ann", (), True)

    @pytest.mark.asyncio
    async def test_and_every_one_of_them_that_spells_the_name(self) -> None:
        # Half of the readable ones spell it so, the others in another way.
        mentions = AsyncMock(side_effect=lambda _org, ids, records: [
            {"entityId": "e1", "recordId": r, "extractedNames": ["Ann" if int(r[1:]) % 4 == 0 else "A."]} for r in records
        ])
        graph = self._of("named_entity", 90, get_named_entity_mentions_in_records=mentions)
        hit = await self._hit_of(graph, "named_entity")
        assert (hit.name, hit.named_by) == ("Ann", ("r0", "r4"))
        wide = await with_more_records(graph, _context(), hit)
        assert set(wide.named_by) == {f"r{n}" for n in range(0, 40, 4)}

    @pytest.mark.asyncio
    async def test_another_spelling_found_on_the_way_is_not_the_one_shown(self) -> None:
        mentions = AsyncMock(side_effect=lambda _org, ids, records: [
            {"entityId": "e1", "recordId": r, "extractedNames": ["Ann" if r in ("r0", "r2", "r4", "r6", "r20") else "Annette"]} for r in records
        ])
        graph = self._of("named_entity", 90, get_named_entity_mentions_in_records=mentions)
        hit = await self._hit_of(graph, "named_entity")
        assert hit.named_by == ("r0", "r2", "r4", "r6")
        wide = await with_more_records(graph, _context(), hit)
        # r20 spells it as shown too, though most of the others make "Annette" the name.
        assert (wide.name, wide.named_by) == ("Ann", ("r0", "r2", "r4", "r6", "r20"))
        assert len(wide.records) == 20

    @pytest.mark.asyncio
    async def test_the_same_for_a_topic(self) -> None:
        links = AsyncMock(side_effect=lambda records: [
            {"recordId": r, "collection": "topics", "entityId": "e1", "name": "Ann", "canonical": True,
             "extractedName": "Ann" if r == "r6" else "Annette", "migrated": False} for r in records
        ])
        graph = self._of("topic", 90, get_record_taxonomy_links=links)
        hit = ep.EntityHit(
            "e1", "topic", "Ann", 0.9, [_row("r0", "conf-1")], more_records=True, filter_name="Annette", named_by=("r0",),
        )
        wide = await with_more_records(graph, _context(), hit)
        assert (wide.name, wide.named_by) == ("Ann", ("r0", "r6"))

    @pytest.mark.asyncio
    async def test_a_hit_with_all_its_records_or_a_record_itself_asks_nothing(self) -> None:
        graph = self._of("person", 3)
        hit = await self._hit_of(graph, "person")
        assert not hit.more_records
        graph.get_permitted_entity_records.reset_mock()
        assert await with_more_records(graph, _context(), hit) is hit
        for kind in ("record", "record_group"):
            other = ep.EntityHit("x", kind, "X", 1.0, [], more_records=True)
            assert await with_more_records(graph, _context(), other) is other
        graph.get_permitted_entity_records.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [RuntimeError("down"), TimeoutError()])
    async def test_the_hit_stays_as_it_was_when_they_cannot_be_read(self, failure: Exception) -> None:
        graph = self._of("person", 90)
        hit = await self._hit_of(graph, "person")
        graph.get_permitted_entity_records = AsyncMock(side_effect=failure)
        assert await with_more_records(graph, _context(), hit) is hit


class TestNamesWalkPastRecordsWithoutASpelling:
    @pytest.mark.asyncio
    async def test_an_older_readable_record_names_the_entity(self) -> None:
        """The newest readable records are copies whose edges carry no
        spelling; an older readable record does spell the node."""
        copies = [_row(f"copy-{i}", "conf-1", sourceLastModifiedTimestamp=100 - i) for i in range(6)]
        original = _row("original", "conf-1", sourceLastModifiedTimestamp=1)
        rows = [*copies, original]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
        )

        async def _links(record_keys: list[str], transaction: str | None = None) -> list[dict]:
            return [
                {
                    "recordId": key, "collection": "topics", "entityId": "t1", "name": "Project Falcon",
                    "canonical": True, "migrated": False,
                    "extractedName": "Launch plan" if key == "original" else None,
                }
                for key in record_keys
            ]

        graph.get_record_taxonomy_links = AsyncMock(side_effect=_links)
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert hit.name == "Launch plan"
        assert [r["_key"] for r in hit.records] == ["copy-0", "copy-1", "copy-2"]
        assert hit.named_by == ("original",)

    @pytest.mark.asyncio
    async def test_it_is_left_out_once_every_readable_record_is_walked(self) -> None:
        rows = [_row(f"copy-{i}", "conf-1") for i in range(6)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
        )
        graph.get_record_taxonomy_links = AsyncMock(side_effect=lambda keys, transaction=None: [
            {"recordId": key, "collection": "topics", "entityId": "t1", "name": "Project Falcon",
             "canonical": True, "migrated": False, "extractedName": None}
            for key in keys
        ])
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        assert await search_entities_for_user(store, graph, _context(), "launch", top_k=5) == []
        walked = {k for call in graph.get_record_taxonomy_links.await_args_list for k in call.args[0]}
        assert walked == {r["_key"] for r in rows}

    @pytest.mark.asyncio
    async def test_a_naming_walk_stopped_by_the_deadline_is_a_timeout(self, monkeypatch) -> None:
        """The probes confirm access in time, but the walk for a spelling
        does not finish: that is not an empty result."""
        clock = {"t": 0.0}
        monkeypatch.setattr(ep, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
        rows = [_row(f"copy-{i:04d}", "conf-1") for i in range(1100)]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
        )

        async def _slow_links(keys: list[str], transaction: str | None = None) -> list[dict]:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + ep.PROBE_MIN_SECONDS
            return [
                {"recordId": key, "collection": "topics", "entityId": "t1", "name": "Project Falcon",
                 "canonical": True, "migrated": False, "extractedName": None}
                for key in keys
            ]

        graph.get_record_taxonomy_links = AsyncMock(side_effect=_slow_links)
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        with pytest.raises(ep.EntitySearchTimedOut):
            await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

    def test_a_stalled_name_lookup_is_a_timeout(self, monkeypatch) -> None:
        import asyncio

        monkeypatch.setattr(ep, "SEARCH_DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(ep, "PROBE_MIN_SECONDS", 0.2)
        monkeypatch.setattr(ep, "NAME_LOOKUP_MIN_SECONDS", 0.2)
        graph = _graph(candidates=lambda refs, org, **k: {"t1": [_row("r1", "conf-1")]}, permitted={"r1"})

        async def _stalled(keys: list[str], transaction: str | None = None) -> list[dict]:
            await asyncio.sleep(3)
            return []

        graph.get_record_taxonomy_links = AsyncMock(side_effect=_stalled)
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        async def main() -> float:
            started = asyncio.get_running_loop().time()
            with pytest.raises(ep.EntitySearchTimedOut):
                await search_entities_for_user(store, graph, _context(), "launch", top_k=5)
            return asyncio.get_running_loop().time() - started

        assert _on_virtual_time(monkeypatch, main) == pytest.approx(0.2)

    @pytest.mark.asyncio
    async def test_probes_that_use_the_deadline_still_leave_time_to_name(self, monkeypatch) -> None:
        clock = {"t": 0.0}
        monkeypatch.setattr(ep, "time", SimpleNamespace(monotonic=lambda: clock["t"]))
        rows = [_row("r1", "conf-1")]

        def _slow_probe(refs: list, org: str, **k: object) -> dict:
            clock["t"] += ep.SEARCH_DEADLINE_SECONDS + ep.PROBE_MIN_SECONDS
            return {"t1": rows}

        graph = _graph(candidates=_slow_probe, permitted={"r1"})
        graph.get_record_taxonomy_links = AsyncMock(return_value=[
            {"recordId": "r1", "collection": "topics", "entityId": "t1", "name": "Project Falcon",
             "canonical": True, "migrated": False, "extractedName": "Launch plan"},
        ])
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert hit.name == "Launch plan"

    @pytest.mark.asyncio
    async def test_the_walk_goes_on_past_the_probe_windows(self) -> None:
        """1,100 newer readable records without a spelling, then one with it."""
        copies = [_row(f"copy-{i:04d}", "conf-1") for i in range(1100)]
        rows = [*copies, _row("original", "conf-1")]
        graph = _graph(
            candidates=lambda refs, org, **k: {"t1": rows[k["offset"]:k["offset"] + k["limit_per_entity"]]},
            permitted={r["_key"] for r in rows},
        )
        graph.get_record_taxonomy_links = AsyncMock(side_effect=lambda keys, transaction=None: [
            {"recordId": key, "collection": "topics", "entityId": "t1", "name": "Project Falcon",
             "canonical": True, "migrated": False,
             "extractedName": "Launch plan" if key == "original" else None}
            for key in keys
        ])
        store = _store([_hit("t1", "topic", 0.9, name="Project Falcon")])

        (hit,) = await search_entities_for_user(store, graph, _context(), "launch", top_k=5)

        assert hit.name == "Launch plan"


class TestProbePermittedEntities:
    @pytest.mark.asyncio
    async def test_only_entities_with_a_readable_record_are_kept(self) -> None:
        graph = _graph(
            candidates=lambda refs, org, **k: {
                "ne-open": [_row("r1", "kb-1")],
                "ne-closed": [_row("r2", "conf-1")],
                "ne-none": [],
            },
        )

        probe = await ep.probe_permitted_entities(
            graph, _context(), [("ne-open", "named_entity"), ("ne-closed", "named_entity"), ("ne-none", "named_entity")],
        )

        assert set(probe.permitted) == {"ne-open"}
        assert [row["_key"] for row in probe.permitted["ne-open"].records] == ["r1"]
        assert probe.permitted["ne-open"].more_records is False
        assert probe.timed_out is False

    @pytest.mark.asyncio
    async def test_a_check_cut_short_keeps_nothing_it_did_not_confirm(self) -> None:
        graph = _graph(candidates=lambda refs, org, **k: {"ne-1": [_row("r1", "kb-1")]})

        probe = await ep.probe_permitted_entities(graph, _context(), [("ne-1", "named_entity")], deadline_seconds=0)

        assert probe.permitted == {}
        assert probe.timed_out is True

    @pytest.mark.asyncio
    async def test_unknown_types_and_empty_input_query_nothing(self) -> None:
        graph = _graph()

        probe = await ep.probe_permitted_entities(graph, _context(), [("x", "not_a_type"), ("", "named_entity")])

        assert probe.permitted == {} and probe.timed_out is False
        graph.get_permitted_entity_records.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_lookup_failure_is_an_error_not_no_access(self) -> None:
        graph = MagicMock()
        graph.get_permitted_entity_records = AsyncMock(side_effect=RuntimeError("down"))

        with pytest.raises(EntityAccessError):
            await ep.probe_permitted_entities(graph, _context(), [("ne-1", "named_entity")])


@pytest.mark.asyncio
async def test_a_person_listing_reads_every_node_of_the_person() -> None:
    graph = _graph(candidates=lambda refs, org, **k: {"u-ann": [_row("r1", "conf-1")]}, permitted={"r1"})
    graph.get_person_nodes = AsyncMock(return_value=[
        {"id": "u-ann", "collection": "users", "name": "Ann", "email": "ann@x.io"},
        {"id": "u-ann-zd", "collection": "users", "name": "", "email": "ann@x.io"},
        {"id": "p-ann", "collection": "person", "name": "Ann", "email": "ANN@x.io"},
    ])

    await list_accessible_entity_records(graph, _context(), entity_id="u-ann", entity_type="person")

    assert graph.get_person_nodes.await_args.args[:2] == (ORG, ["u-ann"])
    ref = graph.get_permitted_entity_records.await_args.args[0][0]
    # Each node in the list of its own collection: a member and an outsider may share an id.
    assert (ref["userIds"], ref["personIds"]) == (["u-ann", "u-ann-zd"], ["p-ann"])


@pytest.mark.asyncio
async def test_a_person_listing_keeps_a_member_and_an_outsider_of_one_id_apart() -> None:
    graph = _graph(candidates=lambda refs, org, **k: {"same": [_row("r1", "conf-1")]}, permitted={"r1"})
    graph.get_person_nodes = AsyncMock(return_value=[
        {"id": "same", "collection": "person", "name": "Ola", "email": "ola@ext.io"},
        {"id": "same", "collection": "users", "name": "Ann", "email": "ann@x.io"},
        {"id": "u-ann-zd", "collection": "users", "name": "", "email": "ann@x.io"},
    ])

    await list_accessible_entity_records(graph, _context(), entity_id="same", entity_type="person")

    ref = graph.get_permitted_entity_records.await_args.args[0][0]
    assert (ref["userIds"], ref["personIds"]) == (["same", "u-ann-zd"], ["same"])


def test_every_graph_provider_takes_the_grants_read_timeout() -> None:
    """A search reads the grants with ``timeout=``: a provider that refused it would fail every entity search."""
    import inspect

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    for provider in (IGraphDBProvider, Neo4jProvider, ArangoHTTPProvider, PostgresGraphProvider):
        assert "timeout" in inspect.signature(provider.get_knowledge_hub_access_v3).parameters, provider.__name__
