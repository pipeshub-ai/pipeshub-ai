"""Tests for app.utils.fetch_full_record — record fetching tools."""

from collections.abc import Iterator
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError

from app.models.entities import TicketRecord
from app.services.graph_db.common.record_visibility import (
    RecordVisibility,
    matches_visibility,
)
from harness_core.knowledge.publications import ReadGrant
from tests.support.record_access import InMemoryRecordAccess


def _r1_owned(graph: Any, *, access: bool = True) -> Any:  # noqa: ANN401
    """The graph answers record access from the shared fake: user ``u1`` of ``org-1`` owns ``r1`` (or not)."""
    graph.access = InMemoryRecordAccess().user("u1", "org-1")
    if access:
        graph.access.readable("u1", "org-1", "r1")
    return graph.access.serve(graph)


class _Readable:
    """A read gate that admits every record: these cases are about what a served record carries (H1 FR covers
    the decision itself, ``test_fetch_full_record_access.py``)."""

    async def decide(self, record_id: str) -> str:
        return "own"

    async def decide_grants(self, record_ids: list[str]) -> dict[str, ReadGrant]:
        return dict.fromkeys(record_ids, ReadGrant("own"))


ALLOW = _Readable()


class TestFetchFullRecordArgs:
    def test_valid_args(self):
        from app.utils.fetch_full_record import FetchFullRecordArgs

        args = FetchFullRecordArgs(record_ids=["r1", "r2"])
        assert args.record_ids == ["r1", "r2"]
        assert "Fetching full record" in args.reason

    def test_custom_reason(self):
        from app.utils.fetch_full_record import FetchFullRecordArgs

        args = FetchFullRecordArgs(record_ids=["r1"], reason="Need full context")
        assert args.reason == "Need full context"

    def test_missing_record_ids_fails(self):
        from app.utils.fetch_full_record import FetchFullRecordArgs

        with pytest.raises(ValidationError):
            FetchFullRecordArgs()

    def test_empty_record_ids(self):
        from app.utils.fetch_full_record import FetchFullRecordArgs

        args = FetchFullRecordArgs(record_ids=[])
        assert args.record_ids == []




# ===========================================================================
# _enrich_sql_table_with_fk_relations
# ===========================================================================


class _FkGraph:
    """Foreign keys and record documents, answered the way both graph providers answer.

    The edge reads return every neighbour as a dict, trashed or not: the trash
    keeps a dropped table's node and edges until the purge. The batched record
    read filters by org and visibility, as its query does.
    """

    def __init__(self, org_id: str = "org-1") -> None:
        self.org_id = org_id
        self.records: dict[str, dict] = {}
        self.fks: list[tuple[str, str]] = []
        self.lookups: list[tuple[list[str], str, RecordVisibility]] = []
        self.config_service = MagicMock()

    def table(self, record_id: str, *, trashed: bool = False, org_id: str | None = None) -> None:
        doc = {"_key": record_id, "id": record_id, "orgId": org_id or self.org_id, "recordName": record_id}
        if trashed:
            doc["isDeleted"] = True
        self.records[record_id] = doc

    def fk(self, child: str, parent: str) -> None:
        self.fks.append((child, parent))

    async def get_child_record_ids_by_relation_type(
        self, record_id: str, relation_type: str, transaction: str | None = None
    ) -> list[dict]:
        assert relation_type == "FOREIGN_KEY"
        return [
            {"record_id": c, "childTable": f"public.{c}", "sourceColumn": f"{p}_id", "targetColumn": "id"}
            for c, p in self.fks if p == record_id
        ]

    async def get_parent_record_ids_by_relation_type(
        self, record_id: str, relation_type: str, transaction: str | None = None
    ) -> list[dict]:
        assert relation_type == "FOREIGN_KEY"
        return [
            {"record_id": p, "parentTable": f"public.{p}", "sourceColumn": f"{p}_id", "targetColumn": "id"}
            for c, p in self.fks if c == record_id
        ]

    async def get_records_by_record_ids(
        self, record_ids: list[str], org_id: str, visibility: RecordVisibility = RecordVisibility.LIVE
    ) -> list[dict]:
        self.lookups.append((list(record_ids), org_id, visibility))
        return [
            dict(doc) for rid in record_ids
            if (doc := self.records.get(rid)) and doc["orgId"] == org_id and matches_visibility(doc, visibility)
        ]


def _shop(*, trashed: tuple[str, ...] = ()) -> _FkGraph:
    """orders -> customers, orders -> products, products -> suppliers, reviews -> orders."""
    graph = _FkGraph()
    for name in ("orders", "customers", "products", "suppliers", "reviews"):
        graph.table(name, trashed=name in trashed)
    graph.fk("orders", "customers")
    graph.fk("orders", "products")
    graph.fk("products", "suppliers")
    graph.fk("reviews", "orders")
    return graph


def _ids(relations: list[dict]) -> set[str]:
    return {rel["record_id"] for rel in relations}


class TestEnrichSqlTableWithFkRelations:
    @pytest.fixture(autouse=True)
    def _caller_may_open_every_table(self) -> Iterator[None]:
        """The access check passes every table for a caller with an identity, as for an admin.
        A test about the access check patches its own."""
        def check(_provider, ids, user_id, org_id, **_) -> set[str]:
            """Check."""
            return set(ids) if user_id and org_id else set()

        with patch("app.utils.fetch_full_record.accessible_node_ids", AsyncMock(side_effect=check)):
            yield

    @pytest.mark.asyncio
    async def test_enriches_with_fk_relations(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        result = await _enrich_sql_table_with_fk_relations(
            {"id": "orders", "record_name": "orders"}, graph, "user-1", "org-1"
        )

        assert _ids(result["fk_parent_record_ids"]) == {"customers", "products"}
        assert _ids(result["fk_child_record_ids"]) == {"reviews"}
        parent = next(r for r in result["fk_parent_record_ids"] if r["record_id"] == "customers")
        assert parent == {
            "record_id": "customers", "parentTable": "public.customers",
            "sourceColumn": "customers_id", "targetColumn": "id",
        }

    @pytest.mark.asyncio
    async def test_leaves_out_tables_in_the_trash(self) -> None:
        """The edges outlive the drop; the trashed table's name and columns must not reach the agent."""
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop(trashed=("customers", "reviews"))
        result = await _enrich_sql_table_with_fk_relations(
            {"id": "orders", "record_name": "orders"}, graph, "user-1", "org-1"
        )

        assert _ids(result["fk_parent_record_ids"]) == {"products"}
        assert result["fk_child_record_ids"] == []
        said = repr(result)
        assert "customers" not in said
        assert "reviews" not in said

    @pytest.mark.asyncio
    async def test_a_related_table_outside_the_turns_people_is_not_named(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        admit = AsyncMock(side_effect=lambda ids: set(ids) & {"products"})
        result = await _enrich_sql_table_with_fk_relations(
            {"id": "orders", "record_name": "orders"}, _shop(), "user-1", "org-1", admit_ids=admit,
        )

        assert set(admit.await_args.args[0]) == {"customers", "products", "reviews"}
        said = repr(result)
        assert "products" in said
        assert "customers" not in said
        assert "reviews" not in said

    @pytest.mark.asyncio
    async def test_related_tables_are_unchanged_without_a_people_scope(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        plain = await _enrich_sql_table_with_fk_relations({"id": "orders"}, _shop(), "user-1", "org-1")
        scoped = await _enrich_sql_table_with_fk_relations(
            {"id": "orders"}, _shop(), "user-1", "org-1", admit_ids=AsyncMock(return_value=None),
        )

        assert scoped == plain
        assert "customers" in repr(plain)

    @pytest.mark.asyncio
    async def test_no_related_table_is_named_when_the_people_scope_fails(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        result = await _enrich_sql_table_with_fk_relations(
            {"id": "orders", "record_name": "orders"}, _shop(), "user-1", "org-1",
            admit_ids=AsyncMock(side_effect=RuntimeError("scope down")),
        )

        said = repr(result)
        assert "customers" not in said and "products" not in said and "reviews" not in said

    @pytest.mark.asyncio
    async def test_checks_every_neighbour_in_one_live_lookup(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", "org-1")

        assert len(graph.lookups) == 1
        ids, org_id, visibility = graph.lookups[0]
        assert set(ids) == {"customers", "products", "reviews"}
        assert org_id == "org-1"
        assert visibility is RecordVisibility.LIVE

    @pytest.mark.asyncio
    async def test_no_neighbours_needs_no_lookup(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        graph.table("audit_log")
        result = await _enrich_sql_table_with_fk_relations({"id": "audit_log"}, graph, "user-1", "org-1")

        assert graph.lookups == []
        assert result["fk_parent_record_ids"] == []
        assert result["fk_child_record_ids"] == []

    @pytest.mark.asyncio
    async def test_a_neighbour_in_another_org_is_left_out(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        graph.table("customers", org_id="org-2")
        result = await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", "org-1")

        assert _ids(result["fk_parent_record_ids"]) == {"products"}

    @pytest.mark.asyncio
    async def test_a_failed_live_lookup_lists_no_neighbours(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        graph.get_records_by_record_ids = AsyncMock(side_effect=RuntimeError("graph down"))
        result = await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", "org-1")

        assert result["fk_parent_record_ids"] == []
        assert result["fk_child_record_ids"] == []

    @pytest.mark.asyncio
    async def test_without_an_org_no_neighbour_is_listed(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        result = await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", None)

        assert graph.lookups == []
        assert result["fk_parent_record_ids"] == []
        assert result["fk_child_record_ids"] == []

    @pytest.mark.asyncio
    async def test_only_tables_the_user_may_open_are_named(self) -> None:
        """C4: a related table's id is an existence leak unless the user may open it."""
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        record = {"id": "rec-1", "record_name": "users"}
        graph_provider = AsyncMock()
        graph_provider.get_child_record_ids_by_relation_type = AsyncMock(
            return_value=[{"record_id": "child-1"}, {"record_id": "child-2"}],
        )
        graph_provider.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[{"record_id": "parent-1"}])
        check = AsyncMock(return_value={"child-2"})

        live = AsyncMock(side_effect=lambda _provider, ids, _org: set(ids))
        with patch("app.utils.fetch_full_record.accessible_node_ids", check),              patch("app.utils.fetch_full_record.live_record_ids", live):
            result = await _enrich_sql_table_with_fk_relations(record, graph_provider, "user-1", "org-1")

        assert result["fk_child_record_ids"] == [{"record_id": "child-2"}]
        assert result["fk_parent_record_ids"] == []
        assert check.await_args.args[1:] == ({"child-1", "child-2", "parent-1"}, "user-1", "org-1")

    @pytest.mark.asyncio
    async def test_without_a_user_no_table_is_named(self) -> None:
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph_provider = AsyncMock()
        graph_provider.get_child_record_ids_by_relation_type = AsyncMock(return_value=[{"record_id": "c1"}])
        graph_provider.get_parent_record_ids_by_relation_type = AsyncMock(return_value=[])

        result = await _enrich_sql_table_with_fk_relations({"id": "rec-1"}, graph_provider)

        assert result["fk_child_record_ids"] == []

    @pytest.mark.asyncio
    async def test_returns_copy_not_original(self):
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        record = {"id": "orders", "record_name": "orders"}
        result = await _enrich_sql_table_with_fk_relations(record, _shop(), "user-1", "org-1")

        assert "fk_parent_record_ids" not in record
        assert "fk_parent_record_ids" in result

    @pytest.mark.asyncio
    async def test_skips_when_no_record_id(self):
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        record = {"record_name": "no_id_table"}
        result = await _enrich_sql_table_with_fk_relations(record, _shop(), "user-1", "org-1")
        assert result is record

    @pytest.mark.asyncio
    async def test_uses_record_id_field(self):
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        result = await _enrich_sql_table_with_fk_relations({"record_id": "products"}, _shop(), "user-1", "org-1")

        assert _ids(result["fk_parent_record_ids"]) == {"suppliers"}
        assert _ids(result["fk_child_record_ids"]) == {"orders"}

    @pytest.mark.asyncio
    async def test_child_fetch_exception_handled(self):
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        graph.get_child_record_ids_by_relation_type = AsyncMock(side_effect=RuntimeError("graph down"))
        result = await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", "org-1")

        assert result["fk_child_record_ids"] == []
        assert _ids(result["fk_parent_record_ids"]) == {"customers", "products"}

    @pytest.mark.asyncio
    async def test_parent_fetch_exception_handled(self):
        from app.utils.fetch_full_record import _enrich_sql_table_with_fk_relations

        graph = _shop()
        graph.get_parent_record_ids_by_relation_type = AsyncMock(side_effect=RuntimeError("graph down"))
        result = await _enrich_sql_table_with_fk_relations({"id": "orders"}, graph, "user-1", "org-1")

        assert _ids(result["fk_child_record_ids"]) == {"reviews"}
        assert result["fk_parent_record_ids"] == []


# ===========================================================================
# _apply_live_ticket_context_metadata
# ===========================================================================


class TestApplyLiveTicketContextMetadata:
    @pytest.mark.asyncio
    async def test_skips_non_ticket(self):
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        record = {"id": "r1", "record_type": "FILE", "context_metadata": "original"}
        config_service = MagicMock()
        graph_provider = AsyncMock()

        with patch.object(
            TicketRecord,
            "to_llm_context_with_live_fields",
            new=AsyncMock(),
        ) as mock_live:
            await _apply_live_ticket_context_metadata(
                record,
                config_service=config_service,
                graph_provider=graph_provider,
                frontend_url=None,
            )

        mock_live.assert_not_called()
        assert record["context_metadata"] == "original"

    @pytest.mark.asyncio
    async def test_skips_without_config_service(self):
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        record = {"id": "r1", "record_type": "TICKET", "context_metadata": "original"}

        with patch.object(
            TicketRecord,
            "to_llm_context_with_live_fields",
            new=AsyncMock(),
        ) as mock_live:
            await _apply_live_ticket_context_metadata(
                record,
                config_service=None,
                graph_provider=AsyncMock(),
                frontend_url=None,
            )

        mock_live.assert_not_called()
        assert record["context_metadata"] == "original"

    @pytest.mark.asyncio
    async def test_upgrades_ticket_with_live_fields(self):
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        record = {"id": "ticket-1", "record_type": "TICKET"}
        config_service = MagicMock()
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"status": "OPEN"})

        ticket = MagicMock(spec=TicketRecord)
        ticket.to_llm_context_with_live_fields = AsyncMock(return_value="live context")

        with patch(
            "app.utils.fetch_full_record.create_record_instance_from_dict",
            return_value=ticket,
        ):
            await _apply_live_ticket_context_metadata(
                record,
                config_service=config_service,
                graph_provider=graph_provider,
                frontend_url="http://frontend",
            )

        assert record["context_metadata"] == "live context"
        ticket.to_llm_context_with_live_fields.assert_awaited_once_with(
            frontend_url="http://frontend",
            config_service=config_service,
            readable_issue_ids=ANY,
            public_only_for=ANY,
        )

    @pytest.mark.asyncio
    async def test_the_scope_of_the_saved_connector_is_asked_from_the_graph(self) -> None:
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        ticket = MagicMock(spec=TicketRecord)
        ticket.to_llm_context_with_live_fields = AsyncMock(return_value="live context")
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={"scope": "personal"})
        with patch("app.utils.fetch_full_record.create_record_instance_from_dict", return_value=ticket):
            await _apply_live_ticket_context_metadata(
                {"id": "ticket-1", "record_type": "TICKET"},
                config_service=MagicMock(),
                graph_provider=graph_provider,
                frontend_url="http://frontend",
            )
        ask = ticket.to_llm_context_with_live_fields.await_args.kwargs["public_only_for"]
        assert await ask("conn-1") is True
        graph_provider.get_document.return_value = {"scope": "team"}
        assert await ask("conn-1") is False

    @pytest.mark.asyncio
    async def test_readable_issue_ids_checks_the_viewer_in_one_batch(self) -> None:
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        record = {"id": "ticket-1", "record_type": "TICKET"}
        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={})
        graph_provider.get_record_key_by_external_id = AsyncMock(
            side_effect=lambda ext, conn: {"1": "k1", "2": "k2"}.get(ext)
        )
        ticket = MagicMock(spec=TicketRecord)
        ticket.to_llm_context_with_live_fields = AsyncMock(return_value="x")

        with patch(
            "app.utils.fetch_full_record.create_record_instance_from_dict", return_value=ticket,
        ), patch(
            "app.utils.fetch_full_record.accessible_node_ids_for_enrichment",
            new=AsyncMock(return_value={"k1"}),
        ) as check:
            await _apply_live_ticket_context_metadata(
                record, config_service=MagicMock(), graph_provider=graph_provider,
                frontend_url=None, org_id="org", user_id="u1",
            )
            fn = ticket.to_llm_context_with_live_fields.await_args.kwargs["readable_issue_ids"]
            assert await fn("conn", {"1", "2", "3"}) == {"1"}

        check.assert_awaited_once_with(graph_provider, {"k1", "k2"}, "u1", "org")


    @pytest.mark.asyncio
    @pytest.mark.parametrize(("limit", "named"), [(None, ["k1"]), ({"apps": [], "kb": []}, [])])
    async def test_the_issues_a_live_ticket_names_are_among_what_the_answer_read(self, limit, named) -> None:
        """k2 is a placeholder and k3 is not the reader's: neither is named, nor counted. Under a limit the lines go."""
        from app.services.graph_db.interface.graph_db_provider import AccessCheck
        from app.utils.chat_helpers import note_read_neighbours
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        async def live_fields(**kwargs) -> str:
            shown = await kwargs["readable_issue_ids"]("conn", {"1", "2", "3"})
            return "\n".join(["Record ID: ticket-1", *(f"* Parent: {i}" for i in sorted(shown))])

        ticket = MagicMock(spec=TicketRecord)
        ticket.to_llm_context_with_live_fields = AsyncMock(side_effect=live_fields)
        graph = AsyncMock()
        graph.get_record_key_by_external_id = AsyncMock(side_effect=lambda ext, _conn: f"k{ext}")
        graph.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset({"k1", "k2"}), placeholder_ids=frozenset({"k2"}))
        )
        record = {"id": "ticket-1", "record_type": "TICKET", "connector_id": "conn"}
        with patch("app.utils.fetch_full_record.create_record_instance_from_dict", return_value=ticket), \
                patch("app.utils.chat_helpers.get_caller_user", AsyncMock(return_value={"id": "uk"})):
            await _apply_live_ticket_context_metadata(
                record, config_service=MagicMock(), graph_provider=graph, frontend_url=None,
                org_id="org", user_id="u1", connection_sources=limit,
            )

        state: dict = {}
        with patch("app.utils.chat_helpers.note_named") as noted:
            note_read_neighbours(state, record)
        noted.assert_called_once_with(state, records=named)
        assert ("* Parent: 1" in record["context_metadata"]) is bool(named)
        assert "* Parent: 2" not in record["context_metadata"]


class TestReadableIssueIdsFailClosed:
    async def _fn(self, lookup, *, user_id: str = "u1", org_id: str = "org") -> tuple:
        from app.utils.fetch_full_record import _apply_live_ticket_context_metadata

        graph_provider = AsyncMock()
        graph_provider.get_document = AsyncMock(return_value={})
        graph_provider.get_record_key_by_external_id = AsyncMock(side_effect=lookup)
        graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk"})
        graph_provider.check_access = AsyncMock(
            side_effect=lambda user_key, org, node_ids: MagicMock(node_ids=set(node_ids), placeholder_ids=frozenset())
        )
        ticket = MagicMock(spec=TicketRecord)
        ticket.to_llm_context_with_live_fields = AsyncMock(return_value="x")
        with patch("app.utils.fetch_full_record.create_record_instance_from_dict", return_value=ticket):
            await _apply_live_ticket_context_metadata(
                {"id": "ticket-1", "record_type": "TICKET"}, config_service=MagicMock(),
                graph_provider=graph_provider, frontend_url=None, org_id=org_id, user_id=user_id,
            )
        return ticket.to_llm_context_with_live_fields.await_args.kwargs["readable_issue_ids"], graph_provider

    @pytest.mark.asyncio
    async def test_graph_lookups_for_referenced_issues_run_at_most_16_at_a_time(self) -> None:
        import asyncio

        running = peak = 0

        async def lookup(ext: str, _conn: str) -> str:
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.005)
            running -= 1
            return f"k{ext}"

        fn, graph_provider = await self._fn(lookup)
        assert await fn("conn", {str(i) for i in range(100)}) == {str(i) for i in range(100)}
        assert 1 < peak <= 16
        graph_provider.check_access.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_graph_lookup_admits_no_issue(self) -> None:
        async def lookup(ext: str, _conn: str) -> str:
            if ext == "2":
                raise RuntimeError("graph down")
            return f"k{ext}"

        fn, graph_provider = await self._fn(lookup)
        with pytest.raises(RuntimeError):  # the live-context caller catches this and names nothing
            await fn("conn", {"1", "2"})
        graph_provider.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("user_id, org_id", [("", "org"), ("u1", ""), ("", "")])
    async def test_missing_user_or_org_admits_no_issue(self, user_id: str, org_id: str) -> None:
        fn, graph_provider = await self._fn(lambda ext, _conn: f"k{ext}", user_id=user_id, org_id=org_id)
        assert await fn("conn", {"1", "2"}) == set()
        graph_provider.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_issue_that_was_never_synced_is_not_admitted(self) -> None:
        fn, graph_provider = await self._fn(lambda ext, _conn: None if ext == "9" else f"k{ext}")
        assert await fn("conn", {"1", "9"}) == {"1"}
        assert graph_provider.check_access.await_args.kwargs["node_ids"] == {"k1"}


class TestResolverPassesViewerToLiveTicketCheck:
    @pytest.mark.asyncio
    async def test_resolver_enrich_passes_org_and_user(self) -> None:
        from app.utils.fetch_full_record import _RecordResolver

        resolver = _RecordResolver.__new__(_RecordResolver)
        resolver._config_service = MagicMock()
        resolver._graph_provider = AsyncMock()
        resolver._frontend_url = "http://f"
        resolver._org_id = "org-9"
        resolver._user_id = "user-9"
        resolver._connection_sources = None
        resolver._admit_ids = resolver._admit_links = None
        record = {"id": "r", "record_type": "FILE"}
        with patch("app.utils.fetch_full_record._apply_live_ticket_context_metadata", new=AsyncMock()) as apply:
            await resolver._enrich(record)
        assert apply.await_args.kwargs["org_id"] == "org-9"
        assert apply.await_args.kwargs["user_id"] == "user-9"

    @pytest.mark.asyncio
    async def test_resolver_enrich_hands_the_turns_people_to_the_ticket_and_the_table(self) -> None:
        from app.utils.fetch_full_record import _RecordResolver

        admit = AsyncMock(return_value=None)
        resolver = _RecordResolver.__new__(_RecordResolver)
        resolver._config_service = MagicMock()
        resolver._graph_provider = AsyncMock()
        resolver._frontend_url = "http://f"
        resolver._org_id = "org-9"
        resolver._user_id = "user-9"
        resolver._connection_sources = None
        resolver._admit_ids = admit
        resolver._admit_links = links = AsyncMock(return_value=None)
        resolver._ensure_blob_store = MagicMock()
        record = {"id": "r", "record_type": "SQL_TABLE"}
        extension = MagicMock(enrich_sql_table=AsyncMock(return_value=record))
        with patch("app.utils.fetch_full_record._apply_live_ticket_context_metadata", new=AsyncMock()) as apply, \
                patch("app.modules.agents.sql_extension.get_sql_extension", return_value=extension):
            await resolver._enrich(record)

        assert apply.await_args.kwargs["admit_ids"] is admit
        assert apply.await_args.kwargs["admit_links"] is links
        assert extension.enrich_sql_table.await_args.kwargs["admit_ids"] is admit


# ===========================================================================
# _fetch_multiple_records_impl
# ===========================================================================


class TestFetchMultipleRecordsImpl:
    @pytest.fixture(autouse=True)
    def _batch_check_admits_every_id(self) -> Iterator[None]:
        """These cases are about enrichment and resolution, not access."""
        with patch(
            "app.utils.fetch_full_record.accessible_node_ids",
            new=AsyncMock(side_effect=lambda _gp, ids, _user, _org, **_: set(ids)),
        ):
            yield

    @pytest.mark.asyncio
    async def test_a_ticket_gets_what_may_be_named_beside_it_and_as_a_link(self) -> None:
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        beside, links = AsyncMock(return_value=None), AsyncMock(return_value=None)
        with patch("app.utils.fetch_full_record._apply_live_ticket_context_metadata", new=AsyncMock()) as apply:
            await _fetch_multiple_records_impl(
                ["t"], {"v": {"id": "t", "record_name": "T"}}, gate=ALLOW, admit_ids=beside, admit_links=links,
            )
        assert [apply.await_args.kwargs[held] for held in ("admit_ids", "admit_links")] == [beside, links]

    @pytest.mark.asyncio
    async def test_found_records(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "r1", "record_name": "test1", "content": "Record 1 data"},
            "vr2": {"id": "r2", "record_name": "test2", "content": "Record 2 data"},
        }
        result = await _fetch_multiple_records_impl(["r1", "r2"], records_map, gate=ALLOW)
        assert result["ok"] is True
        assert len(result["records"]) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("admit", [None, AsyncMock(return_value={"x"})])
    async def test_the_turns_people_reach_the_links_named_beside_a_record(self, admit) -> None:
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {"vr1": {"id": "r1", "record_name": "test1"}}
        with patch("app.utils.fetch_full_record.enrich_read_records_with_address_links", new=AsyncMock()) as links, \
                patch("app.utils.fetch_full_record.keep_record_text_inside_connection", new=AsyncMock()) as text:
            result = await _fetch_multiple_records_impl(
                ["r1"], records_map, graph_provider=AsyncMock(), org_id="org-1", user_id="u1", admit_ids=admit, gate=ALLOW,
            )
            assert result["ok"] is True
            assert links.await_args.kwargs["admit_ids"] is admit
            assert text.await_args.kwargs["admit_ids"] is admit

            # Records that only link to it can be held to more than what belongs to it.
            await _fetch_multiple_records_impl(
                ["r1"], records_map, graph_provider=AsyncMock(), org_id="org-1", user_id="u1", admit_ids=admit,
                admit_links=(stricter := AsyncMock(return_value=set())), gate=ALLOW,
            )
            assert links.await_args.kwargs["admit_ids"] is stricter
            assert text.await_args.kwargs["admit_ids"] is admit

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("admit", "named"), [
        (AsyncMock(side_effect=lambda ids: set(ids) & {"in-chip"}), False),
        (AsyncMock(side_effect=RuntimeError("scope down")), False),
        (AsyncMock(return_value=None), True),
        (None, True),
    ])
    async def test_a_not_indexed_records_header_names_only_what_the_people_admit(self, admit, named) -> None:
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        class _Resolver:
            def __init__(self, **_kwargs: object) -> None:
                self.waiting = []
                self.not_indexed = {"r1": {"status": "queued", "context": "Record ID: r1\n* Linked Record ID: out-chip"}}

            async def decide(self, record_ids: list[str]) -> None:
                return None

            async def resolve(self, record_id: str) -> tuple[str, None, str]:
                return record_id, None, "not indexed yet"

        with patch("app.utils.fetch_full_record._RecordResolver", _Resolver):
            result = await _fetch_multiple_records_impl(
                ["r1"], {}, graph_provider=AsyncMock(), org_id="org-1", user_id="u1", admit_ids=admit,
            )

        assert ("out-chip" in result["not_indexed_records"]["r1"]["context"]) is named

    @pytest.mark.asyncio
    async def test_the_read_hands_the_turns_people_to_its_resolver(self) -> None:
        from app.utils.fetch_full_record import (
            _fetch_multiple_records_impl,
            _RecordResolver,
        )

        admit = AsyncMock(return_value=None)
        spy = MagicMock(wraps=_RecordResolver)
        with patch("app.utils.fetch_full_record._RecordResolver", spy), \
                patch("app.utils.fetch_full_record.enrich_read_records_with_address_links", new=AsyncMock()):
            await _fetch_multiple_records_impl(
                ["r1"], {"vr1": {"id": "r1", "record_name": "test1"}},
                graph_provider=AsyncMock(), org_id="org-1", user_id="u1", admit_ids=admit,
            )

        assert spy.call_args.kwargs["admit_ids"] is admit

    @pytest.mark.asyncio
    async def test_the_fetch_tool_hands_the_turns_people_to_the_read(self) -> None:
        from app.utils.fetch_full_record import create_fetch_full_record_tool

        admit = AsyncMock(return_value=None)
        links = AsyncMock(return_value=None)
        tool = create_fetch_full_record_tool(
            {}, org_id="org-1", graph_provider=AsyncMock(), user_id="u1", admit_ids=admit, admit_links=links,
        )
        with patch("app.utils.fetch_full_record._fetch_multiple_records_impl", new=AsyncMock(return_value={"ok": True})) as read:
            await tool.coroutine(record_ids=["r1"])

        assert read.await_args.kwargs["admit_ids"] is admit
        assert read.await_args.kwargs["admit_links"] is links

    @pytest.mark.asyncio
    async def test_map_hit_ticket_upgrades_live_context_metadata(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {
                "id": "r1",
                "record_name": "test",
                "record_type": "TICKET",
                "context_metadata": "graph-only",
            },
        }
        graph_provider = AsyncMock()
        graph_provider.config_service = MagicMock()

        with patch(
            "app.utils.fetch_full_record._apply_live_ticket_context_metadata",
            new=AsyncMock(),
        ) as mock_upgrade:
            result = await _fetch_multiple_records_impl(
                ["r1"],
                records_map,
                graph_provider=graph_provider,
                gate=ALLOW,
            )

        assert result["ok"] is True
        mock_upgrade.assert_awaited_once()
        assert mock_upgrade.call_args[0][0]["id"] == "r1"

    @pytest.mark.asyncio
    async def test_graph_fallback_ticket_upgrades_live_context_metadata(self):
        from app.config.constants.arangodb import ProgressStatus
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {}
        graph_provider = AsyncMock()
        _r1_owned(graph_provider)
        graph_provider.get_document = AsyncMock(return_value={
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "virtualRecordId": "vrid-1",
            "recordType": "TICKET",
        })
        graph_provider.config_service = MagicMock()

        async def fake_get_record(vrid, map_, *args, **kwargs):
            map_[vrid] = {
                "id": "r1",
                "record_type": "TICKET",
                "context_metadata": "graph-only",
            }

        mock_blob_instance = MagicMock()
        mock_blob_instance.config_service = MagicMock()
        mock_blob_instance.config_service.get_config = AsyncMock(return_value={})

        with patch(
            "app.utils.fetch_full_record.BlobStorage",
            return_value=mock_blob_instance,
        ), patch(
            "app.utils.fetch_full_record.get_record",
            side_effect=fake_get_record,
        ), patch(
            "app.utils.fetch_full_record._apply_live_ticket_context_metadata",
            new=AsyncMock(),
        ) as mock_upgrade:
            result = await _fetch_multiple_records_impl(
                ["r1"],
                records_map,
                graph_provider=graph_provider,
                org_id="org-1",
                user_id="u1",
            )

        assert result["ok"] is True
        mock_upgrade.assert_awaited_once()
        assert mock_upgrade.call_args[0][0]["id"] == "r1"

    @pytest.mark.asyncio
    async def test_an_unindexed_record_whose_typed_record_cannot_load_gives_its_page_not_a_folder_link(self) -> None:
        """The bare-document header of a not-indexed OneDrive file answers the record's page: its stored link spells
        the folders above it, which the reader may not open."""
        from app.config.constants.arangodb import ProgressStatus
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        graph_provider = AsyncMock()
        _r1_owned(graph_provider)
        graph_provider.get_document = AsyncMock(return_value={
            "indexingStatus": ProgressStatus.NOT_STARTED.value, "recordName": "a.docx", "recordType": "FILE",
            "connectorName": "ONEDRIVE", "webUrl": "https://contoso-my.sharepoint.com/Secret%20Folder/a.docx",
        })
        graph_provider.get_record_by_id = AsyncMock(return_value=None)
        blob = MagicMock()
        blob.config_service.get_config = AsyncMock(return_value={})

        with patch("app.utils.fetch_full_record.BlobStorage", return_value=blob):
            result = await _fetch_multiple_records_impl(
                ["r1"], {}, graph_provider=graph_provider, org_id="org-1", user_id="u1",
            )

        context = result["not_indexed_records"]["r1"]["context"]
        assert "Web URL: /record/r1" in context
        assert "Secret" not in context and "sharepoint.com" not in context

    @pytest.mark.asyncio
    async def test_partial_found(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "r1", "record_name": "test", "content": "data"},
        }
        result = await _fetch_multiple_records_impl(["r1", "r_missing"], records_map, gate=ALLOW)
        assert result["ok"] is True
        assert len(result["records"]) == 1
        assert "r_missing" in result["not_available_ids"]

    @pytest.mark.asyncio
    async def test_none_found(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "r1", "content": "data"},
        }
        result = await _fetch_multiple_records_impl(["r_missing"], records_map)
        assert result["ok"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_empty_record_ids(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        result = await _fetch_multiple_records_impl([], {"vr1": {"id": "r1"}})
        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_empty_virtual_record_map(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        result = await _fetch_multiple_records_impl(["r1"], {})
        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_none_values_in_map_skipped(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": None,
            "vr2": {"id": "r2", "record_name": "test", "content": "data"},
        }
        result = await _fetch_multiple_records_impl(["r2"], records_map, gate=ALLOW)
        assert result["ok"] is True
        assert len(result["records"]) == 1

    @pytest.mark.asyncio
    async def test_sql_table_enriched_with_fk_when_graph_provider(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "products", "record_name": "products", "record_type": "SQL_TABLE"},
        }
        result = await _fetch_multiple_records_impl(
            ["products"], records_map, graph_provider=_shop(), org_id="org-1", gate=ALLOW
        )

        assert result["ok"] is True
        rec = result["records"][0]
        assert _ids(rec["fk_child_record_ids"]) == {"orders"}
        assert _ids(rec["fk_parent_record_ids"]) == {"suppliers"}

    @pytest.mark.asyncio
    async def test_sql_table_lists_only_live_neighbours(self) -> None:
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "orders", "record_name": "orders", "record_type": "SQL_TABLE"},
            "vr2": {"id": "products", "record_name": "products", "record_type": "SQL_TABLE"},
        }
        result = await _fetch_multiple_records_impl(
            ["orders", "products"], records_map,
            graph_provider=_shop(trashed=("customers", "suppliers")), org_id="org-1", gate=ALLOW,
        )

        by_id = {rec["id"]: rec for rec in result["records"]}
        assert _ids(by_id["orders"]["fk_parent_record_ids"]) == {"products"}
        assert _ids(by_id["orders"]["fk_child_record_ids"]) == {"reviews"}
        assert by_id["products"]["fk_parent_record_ids"] == []
        assert _ids(by_id["products"]["fk_child_record_ids"]) == {"orders"}
        said = repr(result)
        assert "customers" not in said
        assert "suppliers" not in said

    @pytest.mark.asyncio
    async def test_sql_table_not_enriched_without_graph_provider(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "r1", "record_name": "test", "record_type": "SQL_TABLE"},
        }
        result = await _fetch_multiple_records_impl(["r1"], records_map, gate=ALLOW)

        assert result["ok"] is True
        rec = result["records"][0]
        assert "fk_child_record_ids" not in rec

    @pytest.mark.asyncio
    async def test_non_sql_table_not_enriched(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "r1", "record_name": "test", "record_type": "DOCUMENT"},
        }
        graph_provider = AsyncMock()

        result = await _fetch_multiple_records_impl(
            ["r1"], records_map, graph_provider=graph_provider, gate=ALLOW
        )

        assert result["ok"] is True
        rec = result["records"][0]
        assert "fk_child_record_ids" not in rec

    @pytest.mark.asyncio
    async def test_missing_record_fetched_from_blob(self):
        from app.config.constants.arangodb import ProgressStatus
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {}
        graph_provider = AsyncMock()
        _r1_owned(graph_provider)
        graph_provider.get_document = AsyncMock(return_value={
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "virtualRecordId": "vrid-1",
            "recordType": "DOCUMENT",
        })
        graph_provider.config_service = MagicMock()

        async def fake_get_record(vrid, map_, *args, **kwargs):
            map_[vrid] = {"id": "r1", "content": "fetched from blob"}

        mock_blob_instance = MagicMock()
        mock_blob_instance.config_service = MagicMock()
        mock_blob_instance.config_service.get_config = AsyncMock(return_value={})

        with patch(
            "app.utils.fetch_full_record.BlobStorage",
            return_value=mock_blob_instance,
        ), patch(
            "app.utils.fetch_full_record.get_record",
            side_effect=fake_get_record,
        ):
            result = await _fetch_multiple_records_impl(
                ["r1"], records_map,
                graph_provider=graph_provider,
                org_id="org-1",
                user_id="u1",
            )

        assert result["ok"] is True
        assert result["record_count"] == 1

    @pytest.mark.asyncio
    async def test_fetched_sql_table_enriched_with_fk(self):
        from app.config.constants.arangodb import ProgressStatus
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {}
        graph_provider = _shop(trashed=("customers",))
        InMemoryRecordAccess().user("u1", "org-1").readable("u1", "org-1", "orders").serve(graph_provider)
        graph_provider.get_document = AsyncMock(return_value={
            "indexingStatus": ProgressStatus.COMPLETED.value,
            "virtualRecordId": "vrid-1",
            "recordType": "SQL_TABLE",
        })

        async def fake_get_record(vrid, map_, *args, **kwargs):
            map_[vrid] = {"id": "orders", "record_type": "SQL_TABLE", "content": "data"}

        mock_blob_instance = MagicMock()
        mock_blob_instance.config_service = MagicMock()
        mock_blob_instance.config_service.get_config = AsyncMock(return_value={})

        with patch(
            "app.utils.fetch_full_record.BlobStorage",
            return_value=mock_blob_instance,
        ), patch(
            "app.utils.fetch_full_record.get_record",
            side_effect=fake_get_record,
        ):
            result = await _fetch_multiple_records_impl(
                ["orders"], records_map,
                graph_provider=graph_provider,
                org_id="org-1",
                user_id="u1",
            )

        assert result["ok"] is True
        rec = result["records"][0]
        assert _ids(rec["fk_child_record_ids"]) == {"reviews"}
        assert _ids(rec["fk_parent_record_ids"]) == {"products"}

    @pytest.mark.asyncio
    async def test_recordType_key_also_triggers_fk_enrichment(self):
        from app.utils.fetch_full_record import _fetch_multiple_records_impl

        records_map = {
            "vr1": {"id": "suppliers", "record_name": "suppliers", "recordType": "SQL_TABLE"},
        }
        result = await _fetch_multiple_records_impl(
            ["suppliers"], records_map, graph_provider=_shop(), org_id="org-1", gate=ALLOW
        )

        assert result["ok"] is True
        rec = result["records"][0]
        assert _ids(rec["fk_child_record_ids"]) == {"products"}


# ===========================================================================
# create_fetch_full_record_tool
# ===========================================================================


class TestFetchMultipleRecordsImplGraphFallback:
    """Covers the org_id + graph_provider fallback branch (lines 97-125 in source).

    Every case here resolves an ID that is NOT in the map, so each one needs
    `user_id` — that path re-checks access itself and is skipped without it.
    """

    def _make_graph_provider(self, *, document=None, raises=None, endpoints=None, access=True):
        gp = MagicMock()
        gp.config_service = MagicMock()
        if raises is not None:
            gp.get_document = AsyncMock(side_effect=raises)
        else:
            gp.get_document = AsyncMock(return_value=document)
        gp.config_service.get_config = AsyncMock(
            return_value=endpoints if endpoints is not None else {},
        )
        _r1_owned(gp, access=access)
        return gp

    @pytest.mark.asyncio
    async def test_graph_fallback_returns_blob_record(self):
        """graphDb lookup hits, indexing COMPLETED, BlobStorage populates the map."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(
            document={"indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1"},
            endpoints={"frontend": {"publicEndpoint": "https://app.example"}},
        )

        async def _fake_get_record(vrid, results_map, *args, **kwargs):
            results_map[vrid] = {"id": "r1", "content": "blob-content"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ) as mock_get_record:
            blob_cls.return_value = MagicMock(
                config_service=graph_provider.config_service,
            )

            result = await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is True
        assert len(result["records"]) == 1
        assert result["records"][0]["virtual_record_id"] == "vrid-1"
        assert result["records"][0]["content"] == "blob-content"
        mock_get_record.assert_awaited_once()

    @pytest.mark.parametrize("connector", ["GMAIL", "GMAIL WORKSPACE"])
    @pytest.mark.asyncio
    async def test_graph_fallback_opens_gmail_link_as_the_viewer(self, connector) -> None:
        """A record read by id comes straight from the graph; its Gmail link must
        carry the viewer's email, not the ``{user.email}`` placeholder."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(document={
            "indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1", "connectorName": connector,
            "webUrl": "https://mail.google.com/mail?authuser={user.email}#all/m1",
        })
        graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key", "email": "viewer@acme.com"},
        )
        seen: list[str | None] = []

        async def _fake_get_record(vrid, results_map, _blob, _org, graph_map, *args, **kwargs) -> None:
            seen.append(graph_map[vrid].get("webUrl"))
            results_map[vrid] = {"id": "r1", "weburl": graph_map[vrid].get("webUrl")}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(config_service=graph_provider.config_service)
            result = await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is True
        assert seen == ["https://mail.google.com/mail?authuser=viewer@acme.com#all/m1"]

    @pytest.mark.asyncio
    async def test_pattern_match_map_entry_opens_gmail_link_as_the_viewer(self) -> None:
        """Pattern match leaves raw graph documents in the map; fetching one
        resolves its link too."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider()
        graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key", "email": "viewer@acme.com"},
        )
        results_map = {"vrid-1": {
            "id": "r1", "virtualRecordId": "vrid-1", "connectorName": "GMAIL WORKSPACE",
            "webUrl": "https://mail.google.com/mail?authuser={user.email}#all/m1",
        }}
        seen: list[str | None] = []

        async def _fake_get_record(vrid, results_map, _blob, _org, graph_map, *args, **kwargs) -> None:
            seen.append(graph_map[vrid].get("webUrl"))
            results_map[vrid] = {"id": "r1", "record_name": "Hi"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(config_service=graph_provider.config_service)
            result = await ffr._fetch_multiple_records_impl(
                ["r1"], results_map, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is True
        assert seen == ["https://mail.google.com/mail?authuser=viewer@acme.com#all/m1"]

    @pytest.mark.asyncio
    async def test_graph_fallback_leaves_other_connectors_links_alone(self) -> None:
        from app.utils import fetch_full_record as ffr

        url = "https://drive.google.com/file/d/{user.email}/view"
        graph_provider = self._make_graph_provider(document={
            "indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1", "connectorName": "DRIVE",
            "webUrl": url,
        })
        seen: list[str | None] = []

        async def _fake_get_record(vrid, results_map, _blob, _org, graph_map, *args, **kwargs) -> None:
            seen.append(graph_map[vrid].get("webUrl"))
            results_map[vrid] = {"id": "r1"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(config_service=graph_provider.config_service)
            await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert seen == [url]

    @pytest.mark.parametrize(("limit", "named"), [
        (None, "Board finance"),
        ({"apps": ["app-1"], "recordGroups": [], "records": []}, "Board finance"),
        ({"apps": [], "recordGroups": [], "records": ["r1"]}, None),
    ])
    @pytest.mark.parametrize("in_map", [False, True])
    @pytest.mark.asyncio
    async def test_a_record_read_by_id_names_its_connector_inside_the_limit(self, in_map, limit, named) -> None:
        """A record read here was never named by search; its citation showed no source name."""
        from app.utils import fetch_full_record as ffr

        doc = {"indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1", "connectorId": "app-1"}
        graph_provider = self._make_graph_provider()
        graph_provider.get_document = AsyncMock(side_effect=lambda *a, **kw: (
            {"_key": "app-1", "name": "Board finance"} if "apps" in (*a, *kw.values()) else dict(doc)
        ))
        results_map = {"vrid-1": {"id": "r1", **doc}} if in_map else {}
        seen: list[str | None] = []

        async def _fake_get_record(vrid, results_map, _blob, _org, graph_map, *args, **kwargs) -> None:
            seen.append(graph_map[vrid].get("connectorInstanceName"))
            results_map[vrid] = {"id": "r1", "record_name": "budget.xlsx"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(config_service=graph_provider.config_service)
            result = await ffr._fetch_multiple_records_impl(
                ["r1"], results_map, org_id="org-1", graph_provider=graph_provider, user_id="u1",
                connection_sources=limit,
            )

        assert result["ok"] is True
        assert seen == [named]

    @pytest.mark.asyncio
    async def test_graph_fallback_endpoint_config_exception(self):
        """If fetching endpoints config raises, we still proceed with frontend_url=None."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(
            document={"indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1"},
        )
        graph_provider.config_service.get_config = AsyncMock(
            side_effect=RuntimeError("etcd down"),
        )

        async def _fake_get_record(vrid, results_map, *args, **kwargs):
            results_map[vrid] = {"id": "r1", "content": "blob-content"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(
                config_service=graph_provider.config_service,
            )

            result = await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is True
        assert len(result["records"]) == 1

    @pytest.mark.asyncio
    async def test_graph_fallback_indexing_not_completed(self):
        """If indexingStatus is not COMPLETED, record is marked not available."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(
            document={"indexingStatus": "IN_PROGRESS", "virtualRecordId": "vrid-1"},
        )

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
        )

        assert result["ok"] is False
        assert "error" in result

    @pytest.mark.asyncio
    async def test_graph_fallback_document_not_found(self):
        """graph_provider.get_document returns None → record not available."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(document=None)

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
        )

        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_graph_fallback_exception_swallowed(self):
        """Exceptions inside the fallback block are swallowed; record marked not available."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(raises=RuntimeError("arango down"))

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
        )

        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_graph_fallback_blob_record_missing(self):
        """get_record does not populate the map → record marked not available."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(
            document={"indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1"},
        )

        async def _fake_get_record(vrid, results_map, *args, **kwargs):
            pass

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(
                config_service=graph_provider.config_service,
            )

            result = await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_graph_fallback_endpoints_not_dict(self):
        """If endpoints_config is not a dict, we skip it cleanly and continue."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._make_graph_provider(
            document={"indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1"},
            endpoints="not-a-dict",  # pyright: ignore [reportArgumentType]
        )

        async def _fake_get_record(vrid, results_map, *args, **kwargs):
            results_map[vrid] = {"id": "r1"}

        with patch.object(ffr, "BlobStorage") as blob_cls, patch.object(
            ffr, "get_record", new=AsyncMock(side_effect=_fake_get_record),
        ):
            blob_cls.return_value = MagicMock(
                config_service=graph_provider.config_service,
            )

            result = await ffr._fetch_multiple_records_impl(
                ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
            )

        assert result["ok"] is True


class TestColdPathAccessControl:
    """The map is built from ACL-filtered retrieval results, but an arbitrary
    Record ID is not — the model can now get one from navigate/lookup_record.
    So resolving an ID that is not in the map has to re-check access itself."""

    def _graph_provider(self, *, access):
        gp = MagicMock()
        gp.config_service = MagicMock()
        gp.config_service.get_config = AsyncMock(return_value={})
        _r1_owned(gp, access=access)
        gp.get_document = AsyncMock(return_value={
            "indexingStatus": "COMPLETED", "virtualRecordId": "vrid-1",
        })
        return gp

    @pytest.mark.asyncio
    async def test_denied_record_is_never_read(self):
        from app.utils import fetch_full_record as ffr

        graph_provider = self._graph_provider(access=False)

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {}, org_id="org-1", graph_provider=graph_provider, user_id="u1",
        )

        assert result["ok"] is False
        graph_provider.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_denied_looks_the_same_as_missing(self):
        """A denial must not be distinguishable from a non-existent record."""
        from app.utils import fetch_full_record as ffr

        denied = await ffr._fetch_multiple_records_impl(
            ["r1"], {"vr0": {"id": "other"}},
            org_id="org-1", graph_provider=self._graph_provider(access=False), user_id="u1",
        )
        missing = await ffr._fetch_multiple_records_impl(
            ["r1"], {"vr0": {"id": "other"}},
            org_id="org-1", graph_provider=None, user_id="u1",
        )

        assert denied == missing

    @pytest.mark.asyncio
    async def test_without_user_id_the_path_is_skipped_not_served_unchecked(self):
        from app.utils import fetch_full_record as ffr

        graph_provider = self._graph_provider(access=True)

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {}, org_id="org-1", graph_provider=graph_provider,
        )

        assert result["ok"] is False
        graph_provider.get_document.assert_not_awaited()

    @pytest.mark.parametrize("access", [True, False])
    @pytest.mark.asyncio
    async def test_records_already_in_the_map_are_re_checked(self, access) -> None:
        """H1 (P2.13 FW-4): more than an ACL-filtered search writes the map, and an
        entry outlives a revocation, so a map hit is checked as a miss is."""
        from app.utils import fetch_full_record as ffr

        graph_provider = self._graph_provider(access=access)

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {"vr1": {"id": "r1", "record_name": "test", "content": "data"}},
            org_id="org-1", graph_provider=graph_provider, user_id="u1",
        )

        assert result["ok"] is access
        assert graph_provider.access.asked_about == [("u1", "org-1", "r1")]
        graph_provider.get_document.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_denied_record_in_the_map_is_not_served(self) -> None:
        from app.utils import fetch_full_record as ffr

        result = await ffr._fetch_multiple_records_impl(
            ["r1"], {"vr1": {"id": "r1", "content": "data"}},
            org_id="org-1", graph_provider=self._graph_provider(access=False), user_id="u1",
        )

        assert result["ok"] is False


class TestCreateFetchFullRecordTool:
    def test_creates_tool(self):
        from app.utils.fetch_full_record import create_fetch_full_record_tool

        records_map = {"vr1": {"id": "r1", "content": "data"}}
        tool = create_fetch_full_record_tool(records_map)
        assert tool.name == "fetch_full_record"

    def test_creates_tool_with_optional_deps(self):
        from app.utils.fetch_full_record import create_fetch_full_record_tool

        tool = create_fetch_full_record_tool(
            virtual_record_id_to_result={},
            graph_provider=AsyncMock(),
            blob_store=AsyncMock(),
            org_id="org-1",
        )
        assert tool.name == "fetch_full_record"

    @pytest.mark.asyncio
    async def test_tool_invocation_success(self):
        from app.utils.fetch_full_record import create_fetch_full_record_tool

        records_map = {"vr1": {"id": "r1", "record_name": "test", "content": "data"}}
        graph_provider = AsyncMock()
        graph_provider.config_service = MagicMock()
        graph_provider.config_service.get_config = AsyncMock(return_value={})
        _r1_owned(graph_provider)
        tool = create_fetch_full_record_tool(records_map, org_id="org-1", graph_provider=graph_provider, user_id="u1")
        result = await tool.ainvoke({"record_ids": ["r1"], "reason": "test"})
        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_tool_invocation_not_found(self):
        from app.utils.fetch_full_record import create_fetch_full_record_tool

        records_map = {}
        tool = create_fetch_full_record_tool(records_map)
        result = await tool.ainvoke({"record_ids": ["missing"], "reason": "test"})
        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_tool_invocation_exception_returns_error_dict(self):
        """When _fetch_multiple_records_impl raises, the tool catches and returns error dict."""
        from unittest.mock import patch as _patch

        from app.utils.fetch_full_record import create_fetch_full_record_tool

        records_map = {"vr1": {"id": "r1", "content": "data"}}
        tool = create_fetch_full_record_tool(records_map)

        with _patch(
            "app.utils.fetch_full_record._fetch_multiple_records_impl",
            side_effect=RuntimeError("unexpected failure"),
        ):
            result = await tool.ainvoke({"record_ids": ["r1"], "reason": "test"})

        assert result["ok"] is False
        assert "Failed to fetch records" in result["error"]
        assert "unexpected failure" in result["error"]

    @pytest.mark.asyncio
    async def test_tool_invocation_generic_exception(self):
        """Cover the except branch with a different exception type."""
        from unittest.mock import patch as _patch

        from app.utils.fetch_full_record import create_fetch_full_record_tool

        records_map = {}
        tool = create_fetch_full_record_tool(records_map)

        with _patch(
            "app.utils.fetch_full_record._fetch_multiple_records_impl",
            side_effect=ValueError("bad value"),
        ):
            result = await tool.ainvoke({"record_ids": ["x"], "reason": "test"})

        assert result["ok"] is False
        assert "bad value" in result["error"]

    @pytest.mark.asyncio
    async def test_tool_passes_graph_provider_and_blob_store(self):
        """Verify that optional deps are forwarded to _fetch_multiple_records_impl."""
        from unittest.mock import patch as _patch

        from app.utils.fetch_full_record import create_fetch_full_record_tool

        mock_gp = AsyncMock()
        mock_bs = AsyncMock()
        records_map = {"vr1": {"id": "r1"}}

        tool = create_fetch_full_record_tool(
            records_map,
            graph_provider=mock_gp,
            blob_store=mock_bs,
            org_id="org-1",
        )

        with _patch(
            "app.utils.fetch_full_record._fetch_multiple_records_impl",
            new_callable=AsyncMock,
            return_value={"ok": True, "records": [], "record_count": 0},
        ) as mock_impl:
            await tool.ainvoke({"record_ids": ["r1"], "reason": "test"})

        mock_impl.assert_awaited_once()
        call_args = mock_impl.call_args
        assert call_args.kwargs["graph_provider"] is mock_gp
        assert call_args.kwargs["blob_store"] is mock_bs
        assert call_args.kwargs["org_id"] == "org-1"



