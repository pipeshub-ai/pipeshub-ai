"""`check_access` — the one batch access check behind every
permission decision: node ids, virtual record ids, or both in one call.

The rules themselves (which nodes the user may access) live in each backend's
``_kh_v3_accessible_rows`` and are tested against a real graph, on both, in
`tests/integration/graph_permissions/test_provider_v3_access_check.py`. These
tests hold what `check_access` adds around that query: which rows answer which
question, the citation filters, the choice of one record per virtual record id,
and failure that raises instead of denying.
"""

from unittest.mock import MagicMock

import pytest

from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import (
    AccessCheck,
    IGraphDBProvider,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _provider(rows=(), *, fail=False) -> tuple[Neo4jProvider, dict]:
    provider = Neo4jProvider.__new__(Neo4jProvider)
    provider.logger = MagicMock()
    calls: dict = {}

    async def _rows(user_key, org_id, node_ids, vrids, *, access, transaction) -> list:
        calls.update(user_key=user_key, org_id=org_id, node_ids=set(node_ids), vrids=set(vrids), access=access)
        if fail:
            raise RuntimeError("graph down")
        return list(rows)

    provider._kh_v3_accessible_rows = _rows
    return provider, calls


def _row(record_id, vrid=None, *, status="COMPLETED", connector="app-1") -> dict:
    return {"id": record_id, "vrid": vrid, "indexingStatus": status, "connectorId": connector}


class TestNodeIds:
    @pytest.mark.asyncio
    async def test_only_the_asked_nodes_that_came_back_are_accessible(self) -> None:
        provider, calls = _provider([_row("n1")])
        result = await provider.check_access("user-key", "org-1", node_ids=["n1", "n2", "n1"])
        assert result == AccessCheck(
            node_ids=frozenset({"n1"}), node_ids_in_scope=frozenset({"n1"}), names={"n1": ""},
        )
        assert calls["node_ids"] == {"n1", "n2"} and calls["vrids"] == set()

    @pytest.mark.asyncio
    async def test_each_accessible_asked_node_comes_with_its_current_name(self) -> None:
        # A shared chat names its sources from this one query, never one read per source.
        folder, group = _row("n1"), _row("n2")
        folder["name"], group["name"] = "Plans 2026", "Design"
        cited = _row("r9", "v9")
        cited["name"] = "Not asked"
        provider, calls = _provider([folder, group, cited])
        result = await provider.check_access("user-key", "org-1", node_ids=["n1", "n2", "n3"], virtual_record_ids=["v9"])
        assert result.names == {"n1": "Plans 2026", "n2": "Design"}
        assert calls["node_ids"] == {"n1", "n2", "n3"}

    @pytest.mark.asyncio
    async def test_a_placeholder_is_openable_and_is_not_a_citation(self) -> None:
        stub = _row("stub", "v-stub")
        stub["isPlaceholder"] = True
        real = _row("real", "v-stub")
        provider, _ = _provider([stub, real])
        result = await provider.check_access(
            "user-key", "org-1", node_ids=["stub"], virtual_record_ids=["v-stub"],
        )
        assert result.node_ids == frozenset({"stub"})
        assert result.placeholder_ids == frozenset({"stub"})
        assert result.records_by_vrid == {"v-stub": "real"}

    @pytest.mark.asyncio
    async def test_a_placeholder_reached_only_by_vrid_is_not_cited(self) -> None:
        stub = _row("stub", "v-stub")
        stub["isPlaceholder"] = True
        provider, _ = _provider([stub])
        result = await provider.check_access("user-key", "org-1", virtual_record_ids=["v-stub"])
        assert result.node_ids == frozenset()
        assert result.placeholder_ids == frozenset()
        assert result.records_by_vrid == {}

    @pytest.mark.asyncio
    async def test_the_citation_filters_never_narrow_node_ids(self) -> None:
        provider, _ = _provider([_row("n1", "v1", status="QUEUED", connector="app-out")])
        result = await provider.check_access(
            "user-key", "org-1", node_ids=["n1"], indexed_only=True, connector_ids=frozenset({"app-in"}),
        )
        assert result.node_ids == frozenset({"n1"})


class TestVirtualRecordIds:
    @pytest.mark.asyncio
    async def test_one_record_per_vrid_is_the_smallest_id_whatever_the_row_order(self) -> None:
        rows = [_row("r-b", "v1"), _row("r-a", "v1")]
        forward = (await _provider(rows)[0].check_access("k", "o", virtual_record_ids=["v1"])).records_by_vrid
        backward = (await _provider(rows[::-1])[0].check_access("k", "o", virtual_record_ids=["v1"])).records_by_vrid
        assert forward == backward == {"v1": "r-a"}

    @pytest.mark.asyncio
    async def test_indexed_only_cites_only_finished_records(self) -> None:
        provider, _ = _provider([_row("r1", "v1", status="QUEUED"), _row("r2", "v2")])
        result = await provider.check_access("k", "o", virtual_record_ids=["v1", "v2"], indexed_only=True)
        assert result.records_by_vrid == {"v2": "r2"}

    @pytest.mark.asyncio
    async def test_without_indexed_only_an_unfinished_record_is_cited(self) -> None:
        """Chat attachments: the user may open what is still indexing."""
        provider, _ = _provider([_row("r1", "v1", status="QUEUED")])
        assert (await provider.check_access("k", "o", virtual_record_ids=["v1"])).records_by_vrid == {"v1": "r1"}

    @pytest.mark.asyncio
    async def test_the_cited_record_must_be_in_scope(self) -> None:
        provider, _ = _provider([_row("r1", "v1", connector="app-out"), _row("r2", "v1", connector="app-in")])
        result = await provider.check_access(
            "k", "o", virtual_record_ids=["v1"], connector_ids=frozenset({"app-in"}),
        )
        assert result.records_by_vrid == {"v1": "r2"}

    @pytest.mark.asyncio
    async def test_an_empty_scope_cites_nothing_without_querying(self) -> None:
        provider, calls = _provider([_row("r1", "v1")])
        result = await provider.check_access("k", "o", virtual_record_ids=["v1"], connector_ids=frozenset())
        assert result == AccessCheck() and not calls


class _Inside:
    """A scope that admits the rows of one record group."""

    def __init__(self, group_id: str) -> None:
        self.group_id = group_id

    def admits(self, row) -> bool:
        return self.group_id in (row.get("groupIds") or ())


class TestScopes:
    @pytest.mark.asyncio
    async def test_only_a_copy_every_scope_admits_is_cited(self) -> None:
        rows = [
            {**_row("r1-outside", "v1"), "groupIds": ["g-other"]},
            {**_row("r2-inside", "v1"), "groupIds": ["g-sel", "g-allowed"]},
            {**_row("r3-half", "v1"), "groupIds": ["g-sel"]},
        ]
        provider, _ = _provider(rows)
        result = await provider.check_access(
            "user-key", "org-1", virtual_record_ids=["v1"],
            scopes=[_Inside("g-sel"), _Inside("g-allowed")],
        )
        assert result.records_by_vrid == {"v1": "r2-inside"}

    @pytest.mark.asyncio
    async def test_no_copy_inside_the_scope_cites_nothing(self) -> None:
        provider, _ = _provider([{**_row("r1", "v1"), "groupIds": ["g-other"]}])
        result = await provider.check_access(
            "user-key", "org-1", virtual_record_ids=["v1"], scopes=[_Inside("g-sel")],
        )
        assert result.records_by_vrid == {}

    @pytest.mark.asyncio
    async def test_a_scope_never_narrows_node_ids(self) -> None:
        """The same check tells whether the selected nodes are readable at all."""
        provider, _ = _provider([{**_row("n1"), "groupIds": []}])
        result = await provider.check_access(
            "user-key", "org-1", node_ids=["n1"], scopes=[_Inside("g-sel")],
        )
        assert result.node_ids == frozenset({"n1"})
        assert result.node_ids_in_scope == frozenset()

    @pytest.mark.asyncio
    async def test_the_asked_nodes_inside_every_scope_are_reported_apart(self) -> None:
        rows = [{**_row("in"), "groupIds": ["g-sel"]}, {**_row("out"), "groupIds": ["g-other"]}]
        provider, _ = _provider(rows)
        result = await provider.check_access(
            "user-key", "org-1", node_ids=["in", "out"], scopes=[_Inside("g-sel")],
        )
        assert result.node_ids == frozenset({"in", "out"})
        assert result.node_ids_in_scope == frozenset({"in"})


class TestBothInOneCall:
    @pytest.mark.asyncio
    async def test_each_row_answers_only_the_question_it_was_asked_for(self) -> None:
        """A node asked by id may carry a vrid nobody asked about, and a record
        found through a vrid is not an asked node."""
        rows = [_row("n1", "v-unasked"), _row("r1", "v1")]
        provider, calls = _provider(rows)
        result = await provider.check_access("k", "o", node_ids=["n1"], virtual_record_ids=["v1"])
        assert result == AccessCheck(
            node_ids=frozenset({"n1"}), records_by_vrid={"v1": "r1"}, all_records_by_vrid={"v1": ("r1",)},
            node_ids_in_scope=frozenset({"n1"}),
            names={"n1": ""},
        )
        assert calls["node_ids"] == {"n1"} and calls["vrids"] == {"v1"}


class TestIdentityAndFailure:
    @pytest.mark.asyncio
    async def test_no_identity_is_nothing_accessible_without_querying(self) -> None:
        provider, calls = _provider([_row("n1")])
        assert await provider.check_access("", "o", node_ids=["n1"]) == AccessCheck()
        assert not calls

    @pytest.mark.asyncio
    async def test_a_given_access_context_stands_in_for_the_user(self) -> None:
        """Browse admission passes the request's access context and no key."""
        access = {"grantee_ids": ["u"], "gated_app_ids": ["app-1"], "by_connector": {}}
        provider, calls = _provider([_row("n1")])
        result = await provider.check_access("", "o", node_ids=["n1"], access=access)
        assert result.node_ids == frozenset({"n1"}) and calls["access"] is access

    @pytest.mark.asyncio
    async def test_nothing_asked_is_nothing_accessible_without_querying(self) -> None:
        provider, calls = _provider([_row("n1")])
        assert await provider.check_access("k", "o") == AccessCheck()
        assert not calls

    @pytest.mark.asyncio
    async def test_a_graph_failure_raises_instead_of_denying(self) -> None:
        provider, _ = _provider(fail=True)
        with pytest.raises(PermissionVerificationUnavailableError):
            await provider.check_access("k", "o", node_ids=["n1"])


class TestInterface:
    @pytest.mark.asyncio
    async def test_a_backend_without_the_batch_check_fails_loudly(self) -> None:
        """Callers fall back to their old behaviour on NotImplementedError, so a
        backend without rows must raise it, never answer empty or report an
        outage."""
        provider = MagicMock(spec=IGraphDBProvider)
        provider.logger = MagicMock()
        provider._kh_v3_accessible_rows = lambda *a, **k: IGraphDBProvider._kh_v3_accessible_rows(None, *a, **k)
        with pytest.raises(NotImplementedError):
            await IGraphDBProvider.check_access(provider, "k", "o", node_ids=["n1"])

    def test_neither_provider_is_left_abstract(self) -> None:
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        for cls in (ArangoHTTPProvider, Neo4jProvider):
            assert not getattr(cls, "__abstractmethods__", frozenset()), f"{cls.__name__} is abstract"

    def test_one_check_serves_both_backends(self) -> None:
        """The wrapper is shared; each backend supplies only its rows."""
        from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

        for provider in (Neo4jProvider, ArangoHTTPProvider):
            assert "check_access" not in vars(provider), provider
            assert "_kh_v3_accessible_rows" in vars(provider), provider

    def test_the_old_entry_points_are_gone(self) -> None:
        for name in ("filter_accessible_nodes", "resolve_accessible_virtual_record_ids"):
            assert not hasattr(IGraphDBProvider, name) and not hasattr(Neo4jProvider, name), name


class TestReadableContentExcludesStubs:
    @pytest.mark.asyncio
    async def test_a_placeholder_asked_by_id_is_not_readable_content(self) -> None:
        provider, _ = _provider([
            {"id": "stub", "isPlaceholder": True, "isInternal": False},
            {"id": "real", "isPlaceholder": False, "isInternal": False},
        ])

        async def _user(user_id: str, raise_on_error: bool = False, org_id: str | None = None) -> dict[str, str]:
            return {"id": "user-key"}

        provider.get_user_by_user_id = _user
        granted = await provider.filter_accessible_record_ids(["stub", "real"], "user-1", "org-1")
        assert granted == {"real"}


def _failing(backend: str) -> "IGraphDBProvider":
    """A provider of ``backend`` whose check cannot run, and whose linked-records
    query finds one link."""
    from unittest.mock import AsyncMock

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    cls = Neo4jProvider if backend == "neo4j" else ArangoHTTPProvider
    provider = cls.__new__(cls)
    provider.logger = MagicMock()
    provider.client, provider.http_client = MagicMock(), MagicMock()
    provider.client.execute_query = AsyncMock(return_value=[{"item": {"id": "r2"}}])
    provider.http_client.execute_aql = AsyncMock(return_value=[{"id": "r2"}])
    provider.check_access = AsyncMock(side_effect=PermissionVerificationUnavailableError("graph down"))
    return provider


@pytest.mark.parametrize("backend", ["neo4j", "arango"])
class TestAFailedCheckIsNotReportedAsAbsence:
    """Node access and linked records answer "not found" and "no links" for
    what the check refuses; a check that could not run must not read as that."""

    async def test_node_access(self, backend) -> None:
        with pytest.raises(PermissionVerificationUnavailableError):
            await _failing(backend).get_knowledge_hub_node_access("r1", "u", "org-1", folder_mime_types=[])

    async def test_linked_records(self, backend) -> None:
        with pytest.raises(PermissionVerificationUnavailableError):
            await _failing(backend).get_linked_records("r1", "org-1", "u", ["BLOCKS"])


class TestNeo4jDecidesSiblingsByParent:
    """Neo4j first admits what the walks above each asked node's parent admit (one statement), and asks the full statement only about
    the rest; the real-store proof that the two together equal the full statement alone is
    `tests/integration/graph_db/test_kh_split_numbered_pages_real_neo4j.py`."""

    ACCESS = {"grantee_ids": ["u"], "gated_app_ids": ["a"], "by_connector": {"a": ["g1"]}}

    @staticmethod
    def _provider(by_parent: set[str]) -> tuple[Neo4jProvider, list]:
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        sent: list = []

        async def kh_query(query, parameters=None, txn_id=None) -> list:
            pre = "kh_kids" in query
            sent.append(("by_parent" if pre else "full", list(parameters["kh_ids"]), list(parameters.get("kh_vrids") or [])))
            ids = [i for i in parameters["kh_ids"] if (i in by_parent) == pre]
            return [{"items": [{"id": i} for i in ids]}]

        provider._kh_query = kh_query
        return provider, sent

    @pytest.mark.asyncio
    async def test_only_the_nodes_no_parent_admits_are_asked_of_the_full_statement(self) -> None:
        provider, sent = self._provider({"a1", "a2"})
        rows = await provider._kh_v3_accessible_rows("u", "o", ["a1", "b1", "a2"], ["v1"], access=self.ACCESS, transaction=None)
        assert sent == [("by_parent", ["a1", "b1", "a2"], []), ("full", ["b1"], ["v1"])]
        assert sorted(r["id"] for r in rows) == ["a1", "a2", "b1"]

    @pytest.mark.asyncio
    async def test_the_full_statement_is_skipped_when_every_node_is_admitted_and_no_vrid_is_asked(self) -> None:
        provider, sent = self._provider({"a1", "a2"})
        rows = await provider._kh_v3_accessible_rows("u", "o", ["a1", "a2"], [], access=self.ACCESS, transaction=None)
        assert [s[0] for s in sent] == ["by_parent"] and sorted(r["id"] for r in rows) == ["a1", "a2"]

    @pytest.mark.asyncio
    async def test_one_node_is_asked_of_the_full_statement_alone(self) -> None:
        provider, sent = self._provider({"a1"})
        await provider._kh_v3_accessible_rows("u", "o", ["a1"], [], access=self.ACCESS, transaction=None)
        assert sent == [("full", ["a1"], [])]

    @pytest.mark.asyncio
    async def test_the_by_parent_statement_walks_at_most_49_hops_from_the_parent(self) -> None:
        """Both walks start at the parent (0 hops: the parent itself) and go at most 49, so with the node's own hop a route stays within
        the full statement's 50; in the probe form no grant is read from a list."""
        provider, _ = self._provider(set())
        texts: list[str] = []

        async def kh_query(query, parameters=None, txn_id=None) -> list:
            texts.append(query)
            return [{"items": []}]

        provider._kh_query = kh_query
        for access in (self.ACCESS, {**self.ACCESS, "probe": {"connector_id": "a", "grantees": ["u"]}}):
            texts.clear()
            await provider._kh_v3_accessible_rows("u", "o", ["n1", "n2"], [], access=access, transaction=None)
            by_parent, full = texts
            # Each walk reads the parent itself and 1 to 49 levels above it.
            assert "kh_kids" in by_parent and by_parent.count("range(1, 49)") == 2
            assert "kh_q = app OR app IN reduce(" in by_parent and "UNWIND [kh_q] + reduce(" in by_parent
            assert "range(1, 49)" not in full
            assert ("$grantedIds" in by_parent) is not bool(access.get("probe"))


class TestNeo4jWalksStartWhereTheyAreBound:
    """A walk whose end the statement tests (the App, a seed, a declared group) can be planned from that end: for each target, from
    every node of the App. A plan chosen while an App is small stays cached for every App until the statistics change several-fold
    (`dbms.cypher.min_replan_interval`, `dbms.cypher.statistics_divergence_threshold`), so the batch check must leave the planner no
    such choice. A walk whose hop reads an edge between its two nodes (inheritance) is read a level at a time, with no path match at
    all: as a path match it enumerates every route, exponential where nodes have two parents at many levels. A path match is left only
    where the hop reads one step's own properties (a pruning BFS), and it ends in an unlabelled node nothing tests before its ends are
    collected. The same holds for the split browse's hop admission, which reads the check's walk from the App above the start, and for the
    check's by-parent statement."""

    @staticmethod
    async def _statements() -> list[tuple[str, int, int]]:
        """Each statement with the number of walks read a level at a time and of path matches it holds."""
        provider = Neo4jProvider.__new__(Neo4jProvider)
        provider.logger = MagicMock()
        texts: list[str] = []

        async def kh_query(query, parameters=None, txn_id=None) -> list:
            texts.append(query)
            return [{"items": []}]

        provider._kh_query = kh_query
        access = {"grantee_ids": ["u"], "gated_app_ids": ["a"], "by_connector": {"a": ["g1"]}}
        out: list[tuple[str, int, int]] = []
        for form in (access, {**access, "probe": {"connector_id": "a", "grantees": ["u"]}}):
            await provider._kh_v3_accessible_rows("u", "o", ["n1"], ["v1"], access=form, transaction=None)
            # The walks from the App (the target's, a declared group's, a seed's and that seed's declared group's) and below a seed;
            # the declared walks are path matches.
            out.append((texts[-1], 5, 2))
            await provider._kh_split_admitted_by_hop("s", ["n1"], app_id="a", org_id="o", access=form, transaction=None)
            out.append((texts[-1], 1, 0))
            texts.clear()
            await provider._kh_v3_accessible_rows("u", "o", ["n1", "n2"], [], access=form, transaction=None)
            # The by-parent statement: the walks from the parent to the App and below a seed, and the seed's own walk from the App and
            # declared walk (with its declared group's walk from the App).
            out.append((next(t for t in texts if "kh_kids" in t), 4, 1))
        return out

    @pytest.mark.asyncio
    async def test_every_walk_starts_where_it_is_bound_and_none_enumerates_routes(self) -> None:
        import re

        for text, levelled, matched in await self._statements():
            assert text.count("reduce(kh_w") == levelled, text.count("reduce(kh_w")
            walks = list(re.finditer(r"MATCH \((\w+)\) (\(\(.*?\)\)\{\d+,\d+\}) \(([^)]*)\)", text, re.S))
            assert len(walks) == matched, len(walks)
            for walk in walks:
                assert "EXISTS" not in walk.group(2), "a path match whose hop reads an edge enumerates every route"
                end = walk.group(3)
                assert re.fullmatch(r"\w+", end), f"the walk's end carries a label or property: ({end})"
                rest = text[walk.end():]
                collected = re.search(rf"WITH (?:\w+, )*collect\((?:DISTINCT )?{end}\) AS \w+", rest)
                assert collected, f"the ends of the walk to ({end}) are not collected"
                assert not re.search(rf"\b{end}\b", rest[:collected.start()]), f"({end}) is tested before its walk's ends are collected"
