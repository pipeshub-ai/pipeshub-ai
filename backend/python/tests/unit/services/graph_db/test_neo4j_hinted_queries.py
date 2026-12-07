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
from unittest.mock import AsyncMock, MagicMock

import pytest
from neo4j.exceptions import ClientError, Neo4jError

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
