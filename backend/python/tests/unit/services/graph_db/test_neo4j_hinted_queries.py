"""Neo4j index hints go through ``_execute_hinted``.

A ``USING INDEX`` on an index that is missing or still populating is an error
where the server sets ``dbms.cypher.hints_error``. Each hint is therefore a
named ``*_HINT`` constant whose query has an unhinted twin, run when the hinted
one is refused.
"""

from __future__ import annotations

import ast
import inspect
import logging
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j import ResultSummary
from neo4j.exceptions import ClientError, Neo4jError

from app.exceptions.graph_db_exceptions import GraphIndexNotReady
from app.services.graph_db.neo4j import neo4j_provider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import failure_line


def test_every_index_hint_is_a_named_constant() -> None:
    """An inline ``USING INDEX`` has no unhinted twin to fall back on."""
    tree = ast.parse(inspect.getsource(neo4j_provider))
    named = {
        id(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and all(isinstance(t, ast.Name) and t.id.endswith("_HINT") for t in node.targets)
    }
    inline = sorted(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and "USING INDEX" in node.value and id(node) not in named
    )
    assert not inline, f"USING INDEX outside a *_HINT constant at lines {inline}"


def _provider(execute: AsyncMock) -> Neo4jProvider:
    provider = Neo4jProvider(logger=logging.getLogger("tests.neo4j_hinted_queries"), config_service=MagicMock())
    provider.client = MagicMock()
    provider.client.execute_query = execute
    return provider


def _error(code: str) -> Neo4jError:
    return Neo4jError._hydrate_neo4j(code=code, message="refused")


class TestPageRecordIdsByType:
    async def test_a_missing_index_falls_back_to_the_unhinted_page(self, caplog: pytest.LogCaptureFixture) -> None:
        execute = AsyncMock(side_effect=[_error("Neo.ClientError.Schema.IndexNotFound"), [{"id": "r1"}, {"id": "r2"}]])
        provider = _provider(execute)
        assert await provider.page_record_ids_by_type("org-1", ["MAIL"], after_key="r0", limit=2) == ["r1", "r2"]
        hinted, unhinted = (call.args[0] for call in execute.await_args_list)
        assert "USING INDEX" in hinted
        assert "USING INDEX" not in unhinted
        assert execute.await_args_list[1].kwargs["parameters"] == execute.await_args_list[0].kwargs["parameters"]
        fields = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.WARNING, "refused")
        assert (fields["op"], fields["step"], fields["index"]) == ("_execute_hinted", "unhinted_fallback", "record_org_id_key")

    async def test_the_hint_is_used_when_the_index_is_there(self) -> None:
        execute = AsyncMock(return_value=[{"id": "r1"}])
        assert await _provider(execute).page_record_ids_by_type("org-1", ["MAIL"]) == ["r1"]
        assert execute.await_count == 1
        assert "USING INDEX record:Record(orgId, id)" in execute.await_args.args[0]

    async def test_any_other_refusal_is_raised(self) -> None:
        with pytest.raises(ClientError):
            await _provider(AsyncMock(side_effect=_error("Neo.ClientError.Statement.SyntaxError"))).page_record_ids_by_type(
                "org-1", ["MAIL"],
            )


def test_the_mapping_hint_names_the_mapping_label_and_every_page_hint_seeks() -> None:
    """The hint is a literal (the check above), so the label in it is pinned here; and the keyset reads hint a SEEK: right after a bulk load the planner
    has no statistics and takes an ordered scan with a filter, which reads the index from its start."""
    from app.config.constants.arangodb import CollectionNames
    from app.config.constants.neo4j import collection_to_label

    label = collection_to_label(CollectionNames.VIRTUAL_RECORD_TO_DOC_ID_MAPPING.value)
    assert neo4j_provider._MAPPING_PAGE_HINT == f"USING INDEX SEEK n:{label}(orgId, id)"
    for hint in (neo4j_provider._MAPPING_PAGE_HINT, neo4j_provider._WAITING_PAGE_HINT, neo4j_provider._STAGE_STATE_STALE_HINT):
        assert hint.startswith("USING INDEX SEEK "), hint


class TestAHintTheServerIgnoresIsNotSilent:
    """Without ``dbms.cypher.hints_error`` the server answers a hinted index that is missing or still populating with a notification and runs another plan."""

    async def test_the_notification_runs_the_unhinted_twin_and_says_so_once(self, caplog: pytest.LogCaptureFixture) -> None:
        async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, notices: list[str] | None = None) -> list[dict]:
            if "USING INDEX" in query:
                assert notices is not None, "the hinted statement must be run with a place for the server's notifications"
                notices.append("Neo.ClientNotification.Schema.HintedIndexNotFound")
                return [{"which": "hinted-but-ignored"}]
            return [{"which": "unhinted"}]

        provider = _provider(AsyncMock(side_effect=execute))
        for _ in range(2):
            rows = await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "MATCH (n) RETURN 1", {}, None, index="ix")
            assert rows == [{"which": "unhinted"}]
        said = [r for r in caplog.records if getattr(r, "step", None) == "unhinted_fallback"]
        assert len(said) == 1 and said[0].index == "ix"

    async def test_without_the_notification_the_hinted_rows_stand_and_a_working_index_clears_the_warning(self) -> None:
        async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, notices: list[str] | None = None) -> list[dict]:
            return [{"which": "hinted"}]

        provider = _provider(AsyncMock(side_effect=execute))
        provider._hint_indexes_missing.add("ix")
        assert await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "RETURN 1", {}, None, index="ix") == [{"which": "hinted"}]
        assert "ix" not in provider._hint_indexes_missing

    @staticmethod
    def _summary(statuses: list[dict]) -> ResultSummary:
        from neo4j.addressing import Address
        from neo4j.api import ServerInfo

        address = Address(("localhost", 7687))
        return ResultSummary(address, True, True, {"server": ServerInfo(address, (5, 8)), "statuses": statuses})

    async def test_a_server_before_5_23_reports_its_hint_notification_as_the_same_code(self) -> None:
        """Before 5.23 the server sends ``notifications`` only, and the driver turns each into a status of its own (``01N42``, the
        unknown warning), keeping the notification's category. A hint notification must still read as the missing hinted index."""
        from neo4j.addressing import Address
        from neo4j.api import ServerInfo

        from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

        address = Address(("localhost", 7687))
        summary = ResultSummary(address, True, True, {"server": ServerInfo(address, (5, 20)), "notifications": [
            {"code": "Neo.ClientNotification.Schema.HintedIndexNotFound", "title": "hint", "description": "the index does not exist",
             "severity": "WARNING", "category": "HINT"},
            {"code": "Neo.ClientNotification.Statement.UnknownLabelWarning", "title": "label", "description": "no such label",
             "severity": "WARNING", "category": "UNRECOGNIZED"},
        ]})
        result = MagicMock()
        result.data = AsyncMock(return_value=[{"a": 1}])
        result.consume = AsyncMock(return_value=summary)
        notices: list[str] = []
        await Neo4jClient._rows(result, plain=False, notices=notices)
        assert notices == ["Neo.ClientNotification.Schema.HintedIndexNotFound", "01N42"]

    async def test_the_client_reports_the_codes_of_the_summary_without_reading_a_deprecated_property(self) -> None:
        import warnings

        from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

        summary = self._summary([
            {"gql_status": "02000", "status_description": "note: no data"},
            {"gql_status": "01N31", "status_description": "warn: hinted index does not exist", "neo4j_code": "Neo.ClientNotification.Schema.HintedIndexNotFound",
             "diagnostic_record": {"_severity": "WARNING", "_classification": "HINT"}},
            {"gql_status": "01N50", "status_description": "warn: label does not exist", "neo4j_code": "Neo.ClientNotification.Statement.UnknownLabelWarning", "diagnostic_record": {"_severity": "WARNING"}},
        ])
        result = MagicMock()
        result.data = AsyncMock(return_value=[{"a": 1}])
        result.consume = AsyncMock(return_value=summary)
        notices: list[str] = []
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)      # the driver warns once per read of summary_notifications
            assert await Neo4jClient._rows(result, plain=False, notices=notices) == [{"a": 1}]
        assert notices == ["Neo.ClientNotification.Schema.HintedIndexNotFound", "01N50"]      # the no-data status is not a notification
        result.consume.reset_mock()
        assert await Neo4jClient._rows(result, plain=False) == [{"a": 1}]
        assert result.consume.await_count == 1      # a statement nobody asked about is read once (for its server time), never twice


class TestABackgroundScanSkipsAnIndexThatIsNotOnline:
    """The unhinted twin of a scan is the planner's own plan, a scan of the label. A request-path read needs its answer and runs it; a job of the
    recovery pass skips the scan for the pass instead (``GraphIndexNotReady``), and says so once."""

    @staticmethod
    def _client(states: list[str], statements: list[str], notices: list[str] | None = None) -> AsyncMock:
        async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, notices_out: list[str] | None = None, **kw: object) -> list[dict]:
            statements.append(query.split("\n")[0].strip()[:40])
            if query.startswith("SHOW INDEXES"):
                return [{"state": states.pop(0)}] if states else []
            if kw.get("notices") is not None and notices:
                kw["notices"].extend(notices)  # type: ignore[union-attr]
            return [{"which": "hinted"}]

        return AsyncMock(side_effect=execute)

    async def test_an_index_that_is_populating_is_not_scanned_and_not_run_unhinted(self, caplog: pytest.LogCaptureFixture) -> None:
        statements: list[str] = []
        provider = _provider(self._client(["POPULATING", "POPULATING"], statements))
        for _ in range(2):
            with pytest.raises(GraphIndexNotReady):
                await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "MATCH (n) RETURN 'twin'", {}, None, index="ix", background=True)
        assert [s[:12] for s in statements] == ["SHOW INDEXES", "SHOW INDEXES"], "neither the hinted statement nor its twin ran"
        assert sum(getattr(r, "step", None) == "index_not_ready" for r in caplog.records) == 1, "said once, under its own step name (nothing falls back)"

    async def test_a_missing_index_is_not_online_either(self) -> None:
        provider = _provider(self._client([], []))
        with pytest.raises(GraphIndexNotReady):
            await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "RETURN 'twin'", {}, None, index="ix", background=True)

    async def test_an_online_index_is_asked_about_once_and_the_hinted_rows_stand(self) -> None:
        statements: list[str] = []
        provider = _provider(self._client(["ONLINE"], statements))
        for _ in range(3):
            assert await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "RETURN 'twin'", {}, None, index="ix", background=True) == [{"which": "hinted"}]
        assert sum(s.startswith("SHOW INDEXES") for s in statements) == 1

    async def test_a_notification_that_comes_anyway_skips_the_scan_and_runs_no_twin(self) -> None:
        """The index went away after the check: the hinted statement ran once on another plan; its twin must not run on top of it."""
        statements: list[str] = []
        provider = _provider(self._client(["ONLINE"], statements, ["Neo.ClientNotification.Schema.HintedIndexNotFound"]))
        with pytest.raises(GraphIndexNotReady):
            await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "RETURN 'twin'", {}, None, index="ix", background=True)
        assert not any(s.startswith("RETURN 'twin'") for s in statements)
        assert "ix" not in provider._index_online, "the index is asked about again on the next scan"

    async def test_a_read_that_must_answer_still_runs_the_twin(self) -> None:
        statements: list[str] = []
        provider = _provider(self._client([], statements, ["Neo.ClientNotification.Schema.HintedIndexNotFound"]))
        assert await provider._execute_hinted("MATCH (n) USING INDEX n:X(a) RETURN 1", "RETURN 'twin'", {}, None, index="ix") == [{"which": "hinted"}]
        assert any(s.startswith("RETURN 'twin'") for s in statements)

    async def test_an_equivalent_index_under_another_name_is_online(self) -> None:
        """``CREATE INDEX ... IF NOT EXISTS`` creates nothing when the same index exists under another name: readiness is asked by definition."""
        from app.services.graph_db.neo4j import neo4j_provider as module

        asked: list[dict] = []

        async def execute(query: str, parameters: dict | None = None, **kw: object) -> list[dict]:
            if query.startswith("SHOW INDEXES"):
                asked.append({"query": query, **(parameters or {})})
                by_name = "$name" in query
                return [] if by_name else [{"state": "ONLINE"}]
            return [{"which": "hinted"}]

        provider = _provider(AsyncMock(side_effect=execute))
        assert await provider._execute_hinted(
            "MATCH (n) USING INDEX n:Record(a) RETURN 1", "RETURN 'twin'", {}, None, index=module._UNSUPPORTED_PAGE_INDEX, background=True,
        ) == [{"which": "hinted"}]
        assert asked[0]["label"] == "Record" and asked[0]["properties"] == ["connectorId", "indexingStatus", "id"]

    def test_the_definitions_of_the_background_indexes_are_those_of_their_hints(self) -> None:
        from app.services.graph_db.neo4j import neo4j_provider as module

        for index, hint in ((module._UNSUPPORTED_PAGE_INDEX, module._WAITING_PAGE_HINT), (module._STAGE_STATE_STALE_INDEX, module._STAGE_STATE_STALE_HINT),
                            (module._MAPPING_PAGE_INDEX, module._MAPPING_PAGE_HINT)):
            _, label, props = re.search(r"USING INDEX(?: SEEK)? (\w+):(\w+)\(([^)]*)\)", hint).groups()
            assert module._HINTED_INDEX_DEFINITIONS[index] == (label, tuple(p.strip() for p in props.split(",")))

    async def test_the_parked_walk_page_skips_the_pass_while_its_index_is_populating(self) -> None:
        """A keyset page of the parked-records walk is a recovery scan: it raises (the broad handler of the page read lets it through) and reads nothing."""
        statements: list[str] = []
        provider = _provider(self._client(["POPULATING"], statements))
        with pytest.raises(GraphIndexNotReady):
            await provider.get_documents_paginated(
                "records", limit=5, filters={"connectorId": "c", "indexingStatus": "AUTO_INDEX_OFF", "reason": "r"}, sort_field="_key",
                after_key="", raise_on_error=False)
        assert all(s.startswith("SHOW INDEXES") for s in statements), statements

    async def test_the_scans_of_the_providers_are_background(self) -> None:
        for name, call in (
            ("get_waiting_record_page", lambda p: p.get_waiting_record_page("o", "c", "QUEUED", None, 5)),
            ("get_virtual_record_mappings_page", lambda p: p.get_virtual_record_mappings_page("o", None, 5)),
            ("stage_states_stale", lambda p: p.stage_states_stale(["QUEUED"], 10, 5)),
        ):
            provider = _provider(self._client(["POPULATING"], []))
            with pytest.raises(GraphIndexNotReady):
                await call(provider)
            assert name


_HINT = re.compile(r"USING INDEX(?: SEEK)? (\w+):(\w+)\(([^)]*)\)")


def hinted_properties_without_a_seekable_predicate(query: str) -> list[str]:
    """The hinted properties of ``query`` that its WHERE does not compare by equality, range, IN or STARTS WITH. A SEEK hint over an existence test
    (``IS NOT NULL``) fails with "Failed to fulfil the hints of the query" instead of falling back."""
    found = _HINT.search(query)
    assert found, "the statement has no hint"
    var, _label, props = found.groups()
    where = query.split("WHERE", 1)[1]
    return [
        prop for prop in (p.strip() for p in props.split(","))
        if not re.search(rf"{var}\.{prop}\s*(=|<=|>=|<|>|IN\b|STARTS WITH)", where) or re.search(rf"{var}\.{prop}\s+IS\s+NOT\s+NULL", where)
    ]


def test_every_hinted_scan_compares_each_hinted_property_by_equality_or_range() -> None:
    builders = {
        "waiting page": neo4j_provider.waiting_record_page_query(neo4j_provider._WAITING_PAGE_HINT),
        "org mapping page": neo4j_provider.org_mapping_page_query("Virtualrecordtodocidmapping", neo4j_provider._MAPPING_PAGE_HINT),
        "stale stage states": neo4j_provider.stale_stage_states_query(neo4j_provider._STAGE_STATE_STALE_HINT),
    }
    for name, query in builders.items():
        assert hinted_properties_without_a_seekable_predicate(query) == [], name


def test_the_check_catches_an_existence_test_and_a_missing_property() -> None:
    bad = "MATCH (n:Record) USING INDEX SEEK n:Record(restoredAtTimestamp) WHERE n.restoredAtTimestamp IS NOT NULL RETURN n"
    assert hinted_properties_without_a_seekable_predicate(bad) == ["restoredAtTimestamp"]
    assert hinted_properties_without_a_seekable_predicate(bad.replace("IS NOT NULL", "> 0")) == []
    assert hinted_properties_without_a_seekable_predicate("MATCH (n:R) USING INDEX n:R(a, b) WHERE n.a = 1 RETURN n") == ["b"]


class TestEverySeekIndexIsReadyByItsDefinition:
    """Readiness is asked of whichever index has the seek's label and properties, so an equivalent index under another name serves it."""

    def test_the_three_waiting_seek_indexes_are_registered_by_definition(self) -> None:
        from app.services.graph_db.neo4j import neo4j_provider as m

        for kind, (label, props, index, *_rest) in m._SPLIT_SEEKS.items():
            assert m._HINTED_INDEX_DEFINITIONS.get(index) == (label, tuple(p.strip() for p in props.split(","))), f"{kind}: {index} is asked by name"


class TestKeysetPagesOnAnIndexThatHoldsSomeOfTheFilters:
    """A keyset page whose filters no index holds in full seeks the index that holds some of them and orders by that index's properties,
    so the page stops at its limit: nothing is sorted, and the other filters are checked on the rows read."""

    PAGES = (
        ("indexingStatus", "USING INDEX SEEK n:Record(connectorId, indexingStatus, id)", "ORDER BY n.connectorId, n.indexingStatus, n.id ASC"),
        ("parsingStatus", "USING INDEX SEEK n:Record(connectorId, id)", "ORDER BY n.connectorId, n.id ASC"),
        ("extractionStatus", "USING INDEX SEEK n:Record(connectorId, id)", "ORDER BY n.connectorId, n.id ASC"),
    )

    @staticmethod
    def _store(states: list[str], pages: list[tuple[str, dict]], refuse_hint: bool = False) -> AsyncMock:
        """A store whose ``SHOW INDEXES`` answers the next of *states* (none left: no such index) and whose page reads are kept in *pages*."""
        async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, **kw: object) -> list[dict]:
            if query.startswith("SHOW INDEXES"):
                return [{"state": states.pop(0)}] if states else []
            pages.append((query, dict(parameters or {})))
            if refuse_hint and "USING INDEX" in query:
                raise _error("Neo.ClientError.Schema.IndexNotFound")
            return [{"id": "r2"}]

        return AsyncMock(side_effect=execute)

    @staticmethod
    async def _page(provider: Neo4jProvider, field: str, after_key: str = "r1") -> list[str]:
        rows = await provider.get_documents_paginated(
            "records", limit=5, filters={"connectorId": "c", field: "IN_PROGRESS", "orgId": "o"}, sort_field="_key", after_key=after_key,
            return_fields=["id"], raise_on_error=True)
        return [row["id"] for row in rows]

    @pytest.mark.parametrize(("field", "hint", "order"), PAGES)
    async def test_the_page_seeks_the_index_and_orders_by_its_properties(self, field: str, hint: str, order: str) -> None:
        pages: list[tuple[str, dict]] = []
        provider = _provider(self._store(["ONLINE"], pages))
        assert await self._page(provider, field) == ["r2"] and await self._page(provider, field) == ["r2"]
        assert len(pages) == 2, "one read a page; the index is asked about once, then remembered"
        query, parameters = pages[0]
        assert hint in query and order in query
        # Every filter and the cursor are still predicates, and each value is a parameter.
        for predicate in ("n.connectorId = $fv_connectorId", f"n.{field} = $fv_{field}", "n.orgId = $fv_orgId", "n.id > $after_key"):
            assert predicate in query, predicate
        assert parameters == {"skip": 0, "limit": 5, "fv_connectorId": "c", f"fv_{field}": "IN_PROGRESS", "fv_orgId": "o", "after_key": "r1"}
        assert hinted_properties_without_a_seekable_predicate(query) == []

    @pytest.mark.parametrize("states", [["POPULATING"], []], ids=["populating", "missing"])
    @pytest.mark.parametrize(("field", "hint", "order"), PAGES)
    async def test_while_its_index_is_not_online_the_page_is_one_unhinted_read_in_the_same_order(
        self, field: str, hint: str, order: str, states: list[str],
    ) -> None:
        pages: list[tuple[str, dict]] = []
        assert await self._page(_provider(self._store(list(states), pages)), field, after_key="") == ["r2"]
        assert len(pages) == 1, "the hinted statement is not sent, so nothing is read twice or refused in a transaction"
        assert "USING INDEX" not in pages[0][0] and order in pages[0][0]

    @pytest.mark.parametrize(("field", "hint", "order"), PAGES)
    async def test_an_index_lost_after_it_was_online_falls_back_and_is_asked_about_again(self, field: str, hint: str, order: str) -> None:
        pages: list[tuple[str, dict]] = []
        provider = _provider(self._store(["ONLINE"], pages, refuse_hint=True))
        assert await self._page(provider, field) == ["r2"]
        (hinted, _), (unhinted, _) = pages
        assert hint in hinted and "USING INDEX" not in unhinted and order in unhinted
        # The refusal forgot the ONLINE answer: the next page asks again (no such index now) and is one unhinted read.
        assert await self._page(provider, field) == ["r2"]
        assert len(pages) == 3 and "USING INDEX" not in pages[2][0]

    async def test_a_store_that_will_not_say_whether_the_index_is_online_gets_no_hint(self) -> None:
        pages: list[tuple[str, dict]] = []

        async def execute(query: str, parameters: dict | None = None, txn_id: str | None = None, **kw: object) -> list[dict]:
            if query.startswith("SHOW INDEXES"):
                raise _error("Neo.ClientError.Security.Forbidden")
            pages.append((query, dict(parameters or {})))
            return [{"id": "r2"}]

        assert await self._page(_provider(AsyncMock(side_effect=execute)), "parsingStatus") == ["r2"]
        assert len(pages) == 1 and "USING INDEX" not in pages[0][0]

    async def test_an_offset_page_and_other_filters_are_read_as_before(self) -> None:
        for kwargs in (
            {"filters": {"connectorId": "c", "parsingStatus": "IN_PROGRESS", "orgId": "o"}, "skip": 5},          # no cursor
            {"filters": {"connectorId": "c", "parsingStatus": "IN_PROGRESS"}, "sort_field": "_key", "after_key": "r1"},      # not a listed set
        ):
            execute = AsyncMock(return_value=[])
            await _provider(execute).get_documents_paginated("records", limit=5, raise_on_error=True, **kwargs)
            assert execute.await_count == 1 and "USING INDEX" not in execute.await_args.args[0]

    def test_each_entry_orders_by_the_properties_of_its_hinted_index_and_filters_on_them(self) -> None:
        for (label, fields), (index, hint, order) in neo4j_provider._KEYSET_PARTIAL_SEEKS.items():
            var, hinted_label, props = _HINT.search(hint).groups()
            assert hint.startswith("USING INDEX SEEK ") and (var, hinted_label) == ("n", label), index
            assert tuple(p.strip() for p in props.split(",")) == (*order, "id"), index
            assert set(order) <= set(fields), index
            # Readiness is asked of the index by its definition, so the same index under another name serves the hint.
            assert neo4j_provider._HINTED_INDEX_DEFINITIONS[index] == (label, (*order, "id")), index


class TestCodePathScopePending:
    async def test_the_per_org_check_names_the_code_file_index_and_falls_back_without_it(self) -> None:
        execute = AsyncMock(side_effect=[_error("Neo.ClientError.Schema.IndexNotFound"), [{"pending": False}]])
        assert await _provider(execute).code_path_scope_pending(org_id="org-1") is False
        hinted, unhinted = (call.args[0] for call in execute.await_args_list)
        assert "USING INDEX SEEK c:Codefiles(orgId, id)" in hinted
        assert "USING INDEX" not in unhinted

    async def test_the_store_wide_check_takes_no_hint(self) -> None:
        execute = AsyncMock(return_value=[{"pending": True}])
        assert await _provider(execute).code_path_scope_pending() is True
        assert execute.await_count == 1 and "USING INDEX" not in execute.await_args.args[0]


class TestCodePathScopeFill:
    async def test_the_page_fill_names_the_id_indexes_and_has_an_unhinted_twin(self) -> None:
        from app.services.graph_db.neo4j.neo4j_provider import cypher_scope_fill
        hinted, unhinted = cypher_scope_fill("Codefiles", "Record"), cypher_scope_fill("Codefiles", "Record", hinted=False)
        assert "USING INDEX SEEK c:Codefiles(id)" in hinted and "USING INDEX SEEK r:Record(id)" in hinted
        assert "UNWIND $ids AS id" in hinted and "USING INDEX" not in unhinted


class TestTheFourScopeHintsReachTheServer:
    """The exact hint strings, in the Cypher the provider sends: a plan test only sees a hint when the planner would otherwise choose differently, so a
    hint dropped from the text must fail here, where nothing depends on the statistics."""

    async def test_the_per_org_pending_check_sends_both_hints(self) -> None:
        execute = AsyncMock(return_value=[{"pending": False}])
        await _provider(execute).code_path_scope_pending(org_id="org-1")
        sent = execute.await_args.args[0]
        assert "USING INDEX SEEK c:Codefiles(orgId, id)" in sent
        assert "USING INDEX SEEK r:Record(id)" in sent
        assert "c.orgId = $org AND c.id > ''" in sent

    async def test_the_page_fill_sends_both_hints_and_starts_from_the_ids(self) -> None:
        execute = AsyncMock(side_effect=[[{"id": "a"}, {"id": "b"}], [{"updated": 2}]])
        from app.services.graph_db.interface.graph_db_provider import ScopeCursor
        assert await _provider(execute).backfill_code_path_scope(10, org_id="org-1", cursor=ScopeCursor()) == 2
        sent = execute.await_args_list[1].args[0]
        assert "USING INDEX SEEK c:Codefiles(id)" in sent
        assert "USING INDEX SEEK r:Record(id)" in sent
        assert "UNWIND $ids AS id" in sent and "c.id IN $ids" not in sent


class TestRecordQueryUndecidedSeed:
    """A topic seed also reads the org's records not classified yet, on the
    (orgId, extractionStatus) index: hinted, so the plan does not hang on the
    planner's statistics, with the unhinted query when the index is not ready."""

    _PUSHED = {"entities": [{"type": "topic", "id": "t1"}]}

    async def test_a_missing_index_falls_back_with_the_same_parameters_and_timeout(self) -> None:
        execute = AsyncMock(side_effect=[_error("Neo.ClientError.Schema.IndexNotFound"), [{"id": "r1", "sort_ts": 5}]])
        provider = _provider(execute)
        found = await provider.get_record_query_candidates(
            "org-1", connector_ids=["c1"], pushdown=self._PUSHED, timeout_seconds=7.0,
        )
        assert [k.id for k in found.keys] == ["r1"]
        hinted, unhinted = execute.await_args_list
        assert "USING INDEX SEEK rec:Record(orgId, extractionStatus)" in hinted.args[0]
        assert "USING INDEX" not in unhinted.args[0]
        assert hinted.kwargs["parameters"] == unhinted.kwargs["parameters"]
        assert hinted.kwargs["timeout"] == unhinted.kwargs["timeout"] == 7.0

    async def test_a_query_without_the_seed_carries_no_hint(self) -> None:
        execute = AsyncMock(return_value=[])
        await _provider(execute).get_record_query_candidates(
            "org-1", connector_ids=["c1"], pushdown={"sources": ["JIRA"]},
        )
        assert execute.await_count == 1 and "USING INDEX" not in execute.await_args.args[0]


class TestCodeFilePrefixScope:
    """A scoped code-file prefix read seeks the scope's index, path last (CG05); a None filter is IS NULL and is never hinted."""

    @staticmethod
    async def _sent(filters: dict) -> str:
        execute = AsyncMock(return_value=[])
        await _provider(execute).get_nodes_by_field_prefix("codeFiles", "filePath", "src/", filters=filters, return_fields=["_key", "filePath"])
        return execute.await_args.args[0]

    async def test_the_connector_and_the_group_seek_their_own_index(self) -> None:
        assert "USING INDEX SEEK n:Codefiles(orgId, connectorId, filePath)" in await self._sent({"orgId": "o", "connectorId": "c"})
        assert "USING INDEX SEEK n:Codefiles(orgId, connectorId, recordGroupId, filePath)" in await self._sent(
            {"orgId": "o", "connectorId": "c", "recordGroupId": "g"})

    async def test_a_none_filter_is_is_null_and_an_org_wide_read_is_not_hinted(self) -> None:
        query = await self._sent({"orgId": "o", "connectorId": None})
        assert "n.connectorId IS NULL" in query and "USING INDEX" not in query
        assert "USING INDEX" not in await self._sent({"orgId": "o"})

    def test_both_scope_indexes_are_built_with_the_path_last(self) -> None:
        statements = " ".join(_provider(AsyncMock())._generate_performance_indexes())
        assert "ON (n.orgId, n.connectorId, n.filePath)" in statements
        assert "ON (n.orgId, n.connectorId, n.recordGroupId, n.filePath)" in statements
