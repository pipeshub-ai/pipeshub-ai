"""Container-scoped permission filtering in `search_with_filters`.

The filter this builds *widens*: it admits records the user cannot read, and
the batch access check (`check_access`) narrows the result back. So the tests
that matter most are the ones proving the narrowing actually happens, and the
ones proving the widening cannot become unbounded.

Two failure modes here disclose the entire corpus rather than raising, which is
why they get dedicated tests: an empty `must` makes OpenSearch treat the should
clauses as score-only, and an empty `should` list is silently dropped, leaving
`orgId` alone. Both would pass a naive "did it return results" check.

The flag is forced by patching the module constant, not the environment — it is
read once at import.
"""

import contextlib
import math
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.modules.retrieval.retrieval_service as mod
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.interface.graph_db_provider import (
    AccessCheck,
    AccessibleContainers,
)
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.models import SearchFailureKind
from app.services.vector_db.search_retry import VectorSearchUnavailableError

# These tests describe the container path, which a deployment turns on.
pytestmark = pytest.mark.usefixtures("container_filter_on")


@pytest.fixture(autouse=True)
def _clear_user_cache():
    mod._user_cache.clear()
    yield
    mod._user_cache.clear()


@pytest.fixture(autouse=True)
def _a_user_with_a_graph_key(mock_graph_provider):
    """The shared provider's default user has no key, and no hit is checked without one."""
    mock_graph_provider.get_user_by_user_id.return_value = {"_key": "user-key", "email": "test@example.com"}


@pytest.fixture
def _patch_sparse():
    """Patch SparseEmbedder so no model is loaded."""
    with patch("app.modules.retrieval.retrieval_service.SparseEmbedder") as mock_cls:
        instance = AsyncMock()
        instance.embed_query = AsyncMock(
            return_value=MagicMock(indices=[0], values=[1.0])
        )
        mock_cls.return_value = instance
        yield instance


@pytest.fixture
def retrieval_service(
    logger, mock_config_service, mock_vector_db_service, mock_graph_provider,
    mock_blob_store, _patch_sparse,
):
    from app.modules.retrieval.retrieval_service import RetrievalService

    registry = MagicMock()
    registry.strategy_name = "single"
    registry.resolve_for_query = AsyncMock(return_value=["test_collection"])

    return RetrievalService(
        logger=logger,
        config_service=mock_config_service,
        collection_registry=registry,
        vector_db_service=mock_vector_db_service,
        graph_provider=mock_graph_provider,
        blob_store=mock_blob_store,
    )


def _hit(vrid: str, score: float = 0.9) -> dict:
    return {
        "score": score,
        "content": "chunk text",
        "citationType": "vectordb|document",
        "metadata": {"virtualRecordId": vrid, "orgId": "o1"},
    }


def _containers(**kwargs) -> AccessibleContainers:
    return AccessibleContainers(**kwargs)


# ---------------------------------------------------------------------------
# Filter construction
# ---------------------------------------------------------------------------


class TestFilterConstruction:
    def test_all_buckets_become_one_should_clause_each(self, retrieval_service) -> None:
        must, should = retrieval_service._build_container_clauses(
            "o1",
            _containers(
                app_ids=frozenset({"kb-1"}),
                record_group_ids_trusted=frozenset({"rg-t"}),
                record_group_ids_verify=frozenset({"rg-v"}),
                direct_records={"v1": "r1"},
            ),
            None,
        )
        assert must == {"orgId": "o1"}
        assert should[CONNECTOR_IDS_FIELD] == ["kb-1"]
        assert set(should[RECORD_GROUP_IDS_FIELD]) == {"rg-t", "rg-v"}
        assert should["virtualRecordId"] == ["v1"]

    def test_trusted_and_verify_share_one_clause(self, retrieval_service) -> None:
        """The vector DB cannot tell them apart; a separate clause would only
        cost a term."""
        _, should = retrieval_service._build_container_clauses(
            "o1",
            _containers(
                record_group_ids_trusted=frozenset({"a"}),
                record_group_ids_verify=frozenset({"b"}),
            ),
            None,
        )
        assert len([k for k in should if k == RECORD_GROUP_IDS_FIELD]) == 1
        assert set(should[RECORD_GROUP_IDS_FIELD]) == {"a", "b"}

    def test_empty_buckets_yield_no_clause_not_an_empty_list(self, retrieval_service) -> None:
        """`build_conditions` drops empty lists, which would leave `orgId` alone
        and match the whole org."""
        _, should = retrieval_service._build_container_clauses(
            "o1", _containers(app_ids=frozenset({"a"})), None
        )
        assert RECORD_GROUP_IDS_FIELD not in should
        assert "virtualRecordId" not in should

    def test_nothing_reachable_returns_none(self, retrieval_service) -> None:
        assert retrieval_service._build_container_clauses("o1", _containers(), None) is None

    def test_must_always_carries_org_id(self, retrieval_service) -> None:
        """An empty `must` makes OpenSearch treat every should clause as
        score-only, matching the entire index."""
        must, _ = retrieval_service._build_container_clauses(
            "o1", _containers(app_ids=frozenset({"a"})), None
        )
        assert must["orgId"] == "o1"

    def test_tool_ids_narrow_via_must_containers_still_authorise(self, retrieval_service) -> None:
        must, should = retrieval_service._build_container_clauses(
            "o1", _containers(app_ids=frozenset({"a"})), ["v-tool"]
        )
        assert must["virtualRecordId"] == ["v-tool"]
        assert should[CONNECTOR_IDS_FIELD] == ["a"]


class TestRootScopedGroups:
    """Slack matches on a record's root group instead of its own, so a channel
    grant covers every thread under it without listing them."""

    def test_root_groups_get_their_own_clause(self, retrieval_service) -> None:
        must, should = retrieval_service._build_container_clauses(
            "o1", _containers(root_group_ids=frozenset({"channel-1"})), None
        )
        assert should[mod.ROOT_RECORD_GROUP_IDS_FIELD] == ["channel-1"]

    def test_no_clause_when_no_connector_is_root_scoped(self, retrieval_service) -> None:
        """Every other connector must keep matching on its own group ids."""
        must, should = retrieval_service._build_container_clauses(
            "o1", _containers(record_group_ids_verify=frozenset({"rg"})), None
        )
        assert mod.ROOT_RECORD_GROUP_IDS_FIELD not in should
        assert should[mod.RECORD_GROUP_IDS_FIELD] == ["rg"]

    def test_root_groups_alone_are_enough_to_search(self, retrieval_service) -> None:
        """A user reaching only Slack still gets a filter; returning None here
        would 404 them instead."""
        clauses = retrieval_service._build_container_clauses(
            "o1", _containers(root_group_ids=frozenset({"channel-1"})), None
        )
        assert clauses is not None

    def test_root_clause_does_not_displace_the_others(self, retrieval_service) -> None:
        must, should = retrieval_service._build_container_clauses(
            "o1",
            _containers(
                app_ids=frozenset({"kb"}),
                record_group_ids_verify=frozenset({"rg"}),
                root_group_ids=frozenset({"channel-1"}),
            ),
            None,
        )
        assert set(should) == {
            mod.CONNECTOR_IDS_FIELD,
            mod.RECORD_GROUP_IDS_FIELD,
            mod.ROOT_RECORD_GROUP_IDS_FIELD,
        }
        assert must == {"orgId": "o1"}


class TestFilterIsPassedToTheVectorDb:
    @pytest.mark.asyncio
    async def test_min_should_match_is_never_passed(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        """Redis raises NotImplementedError on it even with no should clauses,
        and all three providers already mean "at least one" when must is set."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        kwargs = mock_vector_db_service.filter_collection.await_args.kwargs
        assert "min_should_match" not in kwargs
        assert set(kwargs) == {"must", "should"}

    @pytest.mark.asyncio
    async def test_no_filter_is_built_when_nothing_is_reachable(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        """The leak guard: an unbounded query must never be issued."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers()
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
        mock_vector_db_service.filter_collection.assert_not_awaited()
        retrieval_service._execute_parallel_searches.assert_not_awaited()


# ---------------------------------------------------------------------------
# Adjudication
# ---------------------------------------------------------------------------


class TestAdjudication:
    @pytest.mark.asyncio
    async def test_denied_records_never_reach_the_response(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v-allowed"), _hit("v-denied")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(
            return_value=[{
                "_key": "r-allowed", "virtualRecordId": "v-allowed",
                "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
                "connectorName": "X", "webUrl": "http://x",
            }]
        )

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        returned = {
            r["metadata"].get("virtualRecordId") for r in result.get("searchResults", [])
        }
        assert "v-denied" not in returned

    @pytest.mark.asyncio
    async def test_a_denied_hit_with_complete_metadata_is_still_dropped(
        self, retrieval_service, mock_graph_provider
    ):
        """The enrichment-loop guard, isolated from the completeness filter.

        Runs on the legacy path deliberately: the container path filters denied
        vids in _search_and_adjudicate before the loop is reached, so only here
        can a chunk arrive whose vid is absent from the accessible map — the
        stale-vector-index case. The chunk carries every required_fields entry
        pre-populated, so the metadata check downstream cannot mask the result.
        Drop the guard and this chunk is served to a user denied access to it.
        """
        denied = _hit("v-denied")
        denied["metadata"].update({
            "origin": "CONNECTOR",
            "recordName": "secret.txt",
            "recordId": "r-denied",
            "mimeType": "text/plain",
        })

        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v-allowed": "r-allowed"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v-allowed"), denied]
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(
            return_value=[{
                "_key": "r-allowed", "virtualRecordId": "v-allowed",
                "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
                "connectorName": "X", "webUrl": "http://x",
            }]
        )

        # Location resolution walks a MagicMock adjacency graph and dominates
        # the runtime; stub it so a regression here fails on the assertion
        # rather than timing out.
        with patch(
            "app.agents.actions.knowledge_graph.location.resolve_ancestor_locations",
            AsyncMock(return_value={}),
        ):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1"
            )

        returned = {
            r["metadata"].get("virtualRecordId") for r in result.get("searchResults", [])
        }
        assert "v-denied" not in returned

    @pytest.mark.asyncio
    async def test_the_adjudicated_map_is_what_gates_records(
        self, retrieval_service, mock_graph_provider
    ):
        """The verifier decides which record id a vid resolves to — the
        cross-connector disambiguation the precomputed map used to do."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "the-permitted-copy"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        fetched = mock_graph_provider.get_records_by_record_ids.await_args.args[0]
        assert list(fetched) == ["the-permitted-copy"]

    @pytest.mark.asyncio
    async def test_verifier_is_asked_only_about_returned_vids(
        self, retrieval_service, mock_graph_provider
    ):
        """Bounded by the result set, not the corpus — the whole point."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1"), _hit("v1"), _hit("v2")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={})
        )

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        asked = mock_graph_provider.check_access.await_args.kwargs["virtual_record_ids"]
        assert sorted(asked) == ["v1", "v2"]

# ---------------------------------------------------------------------------
# Over-fetch sizing and the retry
# ---------------------------------------------------------------------------


class TestTheBatchCheckVerifiesHits:
    """Hits are verified by `check_access`: the user's graph key, finished
    records only, and the request's scope."""

    @pytest.mark.asyncio
    async def test_hits_are_verified_by_check_access(self, retrieval_service, mock_graph_provider) -> None:
        mock_graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key", "email": "u@x.com"})
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v-allowed"), _hit("v-denied")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(
            return_value=[{
                "_key": "r-allowed", "virtualRecordId": "v-allowed",
                "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
                "connectorName": "X", "webUrl": "http://x",
            }]
        )

        result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")

        returned = {r["metadata"].get("virtualRecordId") for r in result.get("searchResults", [])}
        assert "v-denied" not in returned
        call = mock_graph_provider.check_access.await_args
        assert call.args == ("user-key", "o1")
        assert set(call.kwargs["virtual_record_ids"]) == {"v-allowed", "v-denied"}
        assert call.kwargs["indexed_only"] is True
        assert call.kwargs["connector_ids"] is None       # an unscoped request


class TestTheLocationKeepsToTheLimit:
    """A connected app's limit reaches the Location trail of every hit, so a
    file the limit names does not name the folder above it."""

    @staticmethod
    async def _location_limit(retrieval_service, mock_graph_provider, filter_groups) -> object:
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"v1": "r1"})
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[_hit("v1")])
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "r1"}, node_ids_in_scope=frozenset({"r1"}))
        )
        mock_graph_provider.get_selection_nodes = AsyncMock(return_value={
            "groups": [], "records": [{"id": "r1", "vrid": "v1", "connectorId": "a"}],
        })
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[{
            "_key": "r1", "virtualRecordId": "v1", "origin": "CONNECTOR", "recordName": "n",
            "mimeType": "text/plain", "connectorName": "X", "connectorId": "a", "webUrl": "http://x",
        }])
        locations = AsyncMock(return_value={})
        with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", locations):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups=filter_groups,
            )
        assert result.get("searchResults"), result
        locations.assert_awaited_once()
        return locations.await_args.kwargs["connection_limit"]

    @pytest.mark.asyncio
    async def test_without_a_limit_the_trail_is_untouched(self, retrieval_service, mock_graph_provider) -> None:
        assert await self._location_limit(retrieval_service, mock_graph_provider, {"apps": ["a"]}) is None

    @pytest.mark.asyncio
    async def test_a_file_limit_reaches_the_trail(self, retrieval_service, mock_graph_provider) -> None:
        limit = await self._location_limit(retrieval_service, mock_graph_provider, {
            "apps": ["a"], "records": ["r1"], "strictScope": True,
            "connectionApps": [], "connectionRecordGroups": [], "connectionRecords": ["r1"],
        })

        assert limit is not None and set(limit.records) == {"r1"} and not limit.app_ids

    @pytest.mark.asyncio
    async def test_a_whole_app_limit_reaches_the_trail_as_its_app(self, retrieval_service, mock_graph_provider) -> None:
        limit = await self._location_limit(
            retrieval_service, mock_graph_provider, {"apps": ["a"], "connectionApps": ["a"]},
        )

        assert limit.app_ids == frozenset({"a"})


class TestTheAppNameKeepsToTheLimit:
    """A hit's ``connectorInstanceName`` is its source's or collection's own
    name: a connected app sees it only when its limit covers that app whole."""

    @staticmethod
    async def _search(retrieval_service, mock_graph_provider, filter_groups) -> dict:
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(return_value={"v1": "r1"})
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[_hit("v1")])
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "r1"}, node_ids_in_scope=frozenset({"r1"}))
        )
        mock_graph_provider.get_selection_nodes = AsyncMock(return_value={
            "groups": [], "records": [{"id": "r1", "vrid": "v1", "connectorId": "a"}],
        })
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[{
            "_key": "r1", "virtualRecordId": "v1", "origin": "UPLOAD", "recordName": "budget.xlsx",
            "mimeType": "text/plain", "connectorName": "KB", "connectorId": "a", "webUrl": "http://x",
        }])
        mock_graph_provider.get_document = AsyncMock(return_value={"_key": "a", "name": "Board finance"})
        with patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations",
                   AsyncMock(return_value={})):
            result = await retrieval_service.search_with_filters(
                queries=["q"], user_id="u1", org_id="o1", filter_groups=filter_groups,
            )
        assert result.get("searchResults"), result
        return result

    @pytest.mark.asyncio
    async def test_a_file_limit_is_not_told_the_collections_name(self, retrieval_service, mock_graph_provider) -> None:
        result = await self._search(retrieval_service, mock_graph_provider, {
            "apps": ["a"], "records": ["r1"], "strictScope": True,
            "connectionApps": [], "connectionRecordGroups": [], "connectionRecords": ["r1"],
        })

        assert "Board finance" not in str(result)
        assert result["searchResults"][0]["metadata"].get("connectorInstanceName") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filter_groups", [{"apps": ["a"]}, {"apps": ["a"], "connectionApps": ["a"]}])
    async def test_without_a_limit_or_under_a_whole_app_one_the_name_stays(
        self, retrieval_service, mock_graph_provider, filter_groups,
    ) -> None:
        result = await self._search(retrieval_service, mock_graph_provider, filter_groups)

        assert result["searchResults"][0]["metadata"]["connectorInstanceName"] == "Board finance"
        assert result["records"][0]["connectorInstanceName"] == "Board finance"


class TestOverfetchSizing:
    def test_no_verify_groups_costs_nothing(self, retrieval_service) -> None:
        """An all-app-level tenant must not pay for a change it cannot benefit
        from. `app_ids_trusted` has to cover `app_ids` for that to hold."""
        c = _containers(
            app_ids=frozenset({"a"}),
            app_ids_trusted=frozenset({"a"}),
            record_group_ids_trusted=frozenset({"t"}),
        )
        assert retrieval_service._overfetch_limit(20, c) == 20

    def test_undeclared_apps_are_sized_as_checked_not_trusted(self, retrieval_service) -> None:
        """An app reachable but not declared APP_LEVEL has no verify groups and
        is still adjudicated per record. Sizing it as trusted hands the tenant
        zero headroom and buys a second vector fan-out on every search the
        moment anything is denied."""
        c = _containers(
            app_ids=frozenset({"not-declared-1"}), app_ids_trusted=frozenset()
        )
        assert retrieval_service._overfetch_limit(20, c) > 20

    def test_mixed_buckets_overfetch_within_the_cap(self, retrieval_service) -> None:
        c = _containers(
            app_ids=frozenset({"a"}), record_group_ids_verify=frozenset({"v"})
        )
        got = retrieval_service._overfetch_limit(20, c)
        assert 20 < got <= 20 * mod._OVERFETCH_MAX_MULTIPLIER

    def test_all_verify_hits_the_multiplier_ceiling(self, retrieval_service) -> None:
        """Pinned to the derived value, not bounded by it: an upper bound is
        also satisfied by a multiplier that silently collapsed to 1.0, which is
        the failure that makes every all-verify tenant under-fetch and retry.
        """
        c = _containers(record_group_ids_verify=frozenset({"v"}))
        # p_verify == 1.0 with no trusted containers
        expected = math.ceil(20 / (1.0 - mod._ASSUMED_DENY_RATE))
        assert retrieval_service._overfetch_limit(20, c) == expected == 40

    def test_absolute_cap_bounds_the_overfetch(self, retrieval_service) -> None:
        c = _containers(record_group_ids_verify=frozenset({"v"}))
        got = retrieval_service._overfetch_limit(200, c)
        assert got == mod._OVERFETCH_ABSOLUTE_CAP

    def test_never_returns_less_than_the_caller_asked_for(self, retrieval_service) -> None:
        """The cap bounds the *over*-fetch. Returning below `limit` would
        under-fetch a large search while claiming to have widened it — and
        `_should_requery`'s cap guard would then block any recovery."""
        c = _containers(record_group_ids_verify=frozenset({"v"}))
        assert retrieval_service._overfetch_limit(10_000, c) >= 10_000

    def test_never_returns_less_than_limit_with_no_verify_groups(self, retrieval_service) -> None:
        c = _containers(app_ids=frozenset({"a"}), app_ids_trusted=frozenset({"a"}))
        assert retrieval_service._overfetch_limit(10_000, c) == 10_000


class TestRequeryGuards:
    def _args(self, **over):
        base = dict(
            attempt=0, surviving=1, limit=20, raw=60, fetch_limit=60,
            max_batch=60, denied=5, allow_requery=True,
        )
        base.update(over)
        return base

    def test_requeries_on_a_permission_shortfall(self, retrieval_service) -> None:
        assert retrieval_service._should_requery(**self._args())

    def test_no_requery_when_the_corpus_is_exhausted(self, retrieval_service) -> None:
        """The decisive guard. Without it every small tenant re-queries on
        every single search, forever."""
        assert not retrieval_service._should_requery(**self._args(max_batch=12))

    def test_no_requery_when_the_limit_is_already_met(self, retrieval_service) -> None:
        assert not retrieval_service._should_requery(**self._args(surviving=20))

    def test_no_requery_when_nothing_was_denied(self, retrieval_service) -> None:
        """A shortfall of unattributed vids is a stale index, not a sizing
        problem; more results only amplify it."""
        assert not retrieval_service._should_requery(**self._args(denied=0))

    def test_a_total_denial_still_requeries(self, retrieval_service) -> None:
        """Nothing granted is a denial now that the verifier raises on failure,
        and a narrow scope whose top hits are all restricted is exactly the
        case a larger fetch recovers."""
        assert retrieval_service._should_requery(**self._args(surviving=0))

    def test_no_requery_past_the_attempt_cap(self, retrieval_service) -> None:
        assert not retrieval_service._should_requery(
            **self._args(attempt=mod.MAX_SEARCH_ATTEMPTS - 1)
        )

    def test_the_absolute_cap_is_judged_per_query_not_across_the_fan_out(
        self, retrieval_service
    ):
        """The cap bounds `_overfetch_limit`'s per-query ask. Comparing a
        fan-out total against it would stop retrying on any multi-query search
        long before a single query reached the ceiling."""
        assert retrieval_service._should_requery(
            **self._args(fetch_limit=101, max_batch=101, raw=303)
        )

    def test_no_requery_when_disallowed(self, retrieval_service) -> None:
        assert not retrieval_service._should_requery(**self._args(allow_requery=False))


@pytest.mark.usefixtures("narrow_fallback_off")
class TestRequeryBehaviour:
    @pytest.mark.asyncio
    async def test_second_attempt_uses_a_larger_limit(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        # Full page both times, one survivor -> a genuine permission shortfall.
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v0": "r0"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20
        )

        limits = [
            call.args[2]
            for call in retrieval_service._execute_parallel_searches.await_args_list
        ]
        assert len(limits) == 2, "expected exactly one retry"
        assert limits[1] > limits[0]

    @pytest.mark.asyncio
    async def test_embeddings_are_reused_across_attempts(
        self, retrieval_service, mock_graph_provider
    ):
        """A retry re-runs the search, not the embedding — the only expensive
        uncached step."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v0": "r0"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20
        )

        plans = {
            id(call.kwargs["plan"])
            for call in retrieval_service._execute_parallel_searches.await_args_list
        }
        assert len(plans) == 1, "both attempts must share one _QueryPlan"

    @pytest.mark.asyncio
    async def test_tool_scoped_search_never_requeries(
        self, retrieval_service, mock_graph_provider
    ):
        """That path is scoped to one document; more results do not exist."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v0": "r0"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20,
            virtual_record_ids_from_tool=["v0"],
        )

        assert retrieval_service._execute_parallel_searches.await_count == 1


# ---------------------------------------------------------------------------
# Routing between the two paths
# ---------------------------------------------------------------------------


class TestDegradedVerification:
    @pytest.mark.asyncio
    async def test_verification_failure_is_not_reported_as_an_empty_corpus(
        self, retrieval_service, mock_graph_provider
    ):
        """Serving "nothing matched" to a user whose graph is merely down is
        wrong and unactionable."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1")]
        )
        mock_graph_provider.check_access = AsyncMock(
            side_effect=PermissionVerificationUnavailableError("graph down")
        )

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.PERMISSION_CHECK_UNAVAILABLE.value
        assert result["status_code"] == 503

    @pytest.mark.asyncio
    async def test_a_failed_verification_is_not_retried(
        self, retrieval_service, mock_graph_provider
    ):
        """A full page with nothing granted would otherwise pass every requery
        guard, and the retry would land on a graph that just failed."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            side_effect=PermissionVerificationUnavailableError("graph down")
        )

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20
        )

        assert mock_graph_provider.check_access.await_count == 1

    @pytest.mark.asyncio
    async def test_total_denial_is_an_empty_answer_not_an_outage(
        self, retrieval_service, mock_graph_provider
    ):
        """{} now only ever means "denied". A narrow scope whose hits are all
        restricted must not tell the user to retry a healthy graph."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={})
        )

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        assert result["status"] == Status.EMPTY_RESPONSE.value

    @pytest.mark.usefixtures("narrow_fallback_off")
    @pytest.mark.asyncio
    async def test_total_denial_retries_with_a_larger_fetch(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={})
        )

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20
        )

        assert retrieval_service._execute_parallel_searches.await_count == 2

    @pytest.mark.asyncio
    async def test_genuine_denial_of_some_records_is_not_degraded(
        self, retrieval_service, mock_graph_provider
    ):
        """Partial denial is a normal answer, not an outage."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1"), _hit("v2")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "r1"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        assert result["status"] != Status.PERMISSION_CHECK_UNAVAILABLE.value


class TestResultsAreCappedAtLimit:
    @pytest.mark.asyncio
    async def test_overfetched_results_are_trimmed_back(
        self, retrieval_service, mock_graph_provider
    ):
        """Over-fetching is a means, not a promise. Returning the whole
        over-fetch doubles the context handed to the LLM."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(record_group_ids_verify=frozenset({"rg"}))
        )
        hits = [_hit(f"v{i}", score=1.0 - i / 100) for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(60)})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        results, _, _ = await retrieval_service._search_and_adjudicate(
            ["q"], object(), 10, "o1", "u1",
            _containers(record_group_ids_verify=frozenset({"rg"})),
            allow_requery=False, scope_connector_ids=None,
        )

        assert len(results) == 10

    @pytest.mark.asyncio
    async def test_the_kept_results_are_the_highest_scoring(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(5)})
        )
        hits = [_hit(f"v{i}", score=i / 10) for i in range(5)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        results, _, _ = await retrieval_service._search_and_adjudicate(
            ["q"], object(), 2, "o1", "u1", _containers(app_ids=frozenset({"a"})),
            allow_requery=False, scope_connector_ids=None,
        )

        assert [r["metadata"]["virtualRecordId"] for r in results] == ["v4", "v3"]


@pytest.mark.usefixtures("narrow_fallback_off")
class TestRetryNeverRegresses:
    @pytest.mark.asyncio
    async def test_a_worse_second_attempt_is_discarded(
        self, retrieval_service, mock_graph_provider
    ):
        """A retry exists to improve recall. If the second round comes back
        worse — the graph blinked, say — the servable first answer must stand."""
        good = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(
            side_effect=[good, []]
        )
        mock_graph_provider.check_access = AsyncMock(
            side_effect=[AccessCheck(records_by_vrid={"v0": "r0"}), AccessCheck(records_by_vrid={})]
        )

        results, accessible, _ = await retrieval_service._search_and_adjudicate(
            ["q"], object(), 20, "o1", "u1",
            _containers(record_group_ids_verify=frozenset({"rg"})),
            allow_requery=True, scope_connector_ids=None,
        )

        assert accessible == {"v0": "r0"}
        assert len(results) == 1

    @pytest.mark.asyncio
    async def test_a_second_attempt_the_store_cannot_answer_keeps_the_first(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        """The wider re-query is optional; the store failing it must not cost
        the answer the first attempt already has."""
        good = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(
            side_effect=[good, VectorSearchUnavailableError(SearchFailureKind.TIMEOUT, "records")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v0": "r0"})
        )

        results, accessible, degraded = await retrieval_service._search_and_adjudicate(
            ["q"], object(), 20, "o1", "u1",
            _containers(record_group_ids_verify=frozenset({"rg"})),
            allow_requery=True, scope_connector_ids=None,
        )

        assert retrieval_service._execute_parallel_searches.await_count == 2
        assert accessible == {"v0": "r0"}
        assert len(results) == 1
        assert degraded is False

    @pytest.mark.asyncio
    async def test_a_first_attempt_the_store_cannot_answer_still_fails(
        self, retrieval_service, mock_graph_provider
    ) -> None:
        retrieval_service._execute_parallel_searches = AsyncMock(
            side_effect=VectorSearchUnavailableError(SearchFailureKind.TIMEOUT, "records")
        )

        with pytest.raises(VectorSearchUnavailableError):
            await retrieval_service._search_and_adjudicate(
                ["q"], object(), 20, "o1", "u1",
                _containers(record_group_ids_verify=frozenset({"rg"})),
                allow_requery=True, scope_connector_ids=None,
            )


class TestRouting:
    @pytest.mark.asyncio
    async def test_a_kb_scoped_request_takes_the_container_path(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                app_ids=frozenset({"kb-1"}), scope_connector_ids=frozenset({"kb-1"})
            )
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"kb": ["kb-1"]}
        )

        assert mock_graph_provider.get_accessible_containers.await_args.args[2] == {
            "kb": ["kb-1"]
        }
        mock_graph_provider.get_accessible_virtual_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_agent_fan_out_shape_takes_the_container_path(
        self, retrieval_service, mock_graph_provider
    ):
        """What every agent source call sends. NO_KB_SELECTED is part of the
        scope: it matches no app, so the scope is just the connector."""
        scope = frozenset({"app-1", "NO_KB_SELECTED"})
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                app_ids=frozenset({"app-1"}), scope_connector_ids=scope
            )
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app-1"], "kb": ["NO_KB_SELECTED"]},
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_not_awaited()

    @pytest.mark.usefixtures("narrow_fallback_off")
    @pytest.mark.asyncio
    async def test_the_verifier_is_scoped_on_every_attempt(
        self, retrieval_service, mock_graph_provider
    ):
        """Membership arrays are unioned per VRID, so the search alone cannot
        keep a record from an out-of-scope app out of the answer."""
        scope = frozenset({"kb-1"})
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                record_group_ids_verify=frozenset({"rg"}), scope_connector_ids=scope
            )
        )
        hits = [_hit(f"v{i}") for i in range(60)]
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v0": "r0"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", limit=20,
            filter_groups={"kb": ["kb-1"]},
        )

        calls = mock_graph_provider.check_access.await_args_list
        assert len(calls) == 2
        assert all(call.kwargs["connector_ids"] == scope for call in calls)

    @pytest.mark.asyncio
    async def test_an_unscoped_search_does_not_scope_the_verifier(
        self, retrieval_service, mock_graph_provider
    ):
        """None, not an empty set: an empty scope grants nothing."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "r1"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        kwargs = mock_graph_provider.check_access.await_args.kwargs
        assert kwargs["connector_ids"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "echoed",
        [None, frozenset({"kb-1", "other"}), frozenset()],
        ids=["provider-ignored-scope", "provider-widened-scope", "provider-emptied-scope"],
    )
    async def test_a_provider_that_did_not_apply_the_scope_falls_back(
        self, retrieval_service, mock_graph_provider, echoed
    ):
        """Everything downstream narrows by the provider's containers, so a
        provider that skipped the scope would widen a Collection search to the
        whole corpus with no error."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                app_ids=frozenset({"kb-1"}), scope_connector_ids=echoed
            )
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"kb": ["kb-1"]}
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_awaited()
        assert mock_graph_provider.get_accessible_virtual_record_ids.await_args.kwargs["filters"] == {
            "kb": ["kb-1"]
        }

    @pytest.mark.asyncio
    async def test_containers_outside_the_scope_fall_back(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                app_ids=frozenset({"kb-1", "app-elsewhere"}),
                scope_connector_ids=frozenset({"kb-1"}),
            )
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"kb": ["kb-1"]}
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_awaited()

    @pytest.mark.asyncio
    async def test_filter_keys_are_scoped_case_insensitively(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(
                app_ids=frozenset({"kb-1"}), scope_connector_ids=frozenset({"kb-1"})
            )
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1", filter_groups={"KB": ["kb-1"]}
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_scope_that_reaches_nothing_never_searches(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(scope_connector_ids=frozenset({"NO_KB_SELECTED"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        result = await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1",
            filter_groups={"apps": [], "kb": ["NO_KB_SELECTED"]},
        )

        assert result["status"] == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
        mock_vector_db_service.filter_collection.assert_not_awaited()
        retrieval_service._execute_parallel_searches.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra",
        [{"departments": ["d"]}, {"topics": ["t"]}],
        ids=["departments", "topics"],
    )
    async def test_a_scope_with_a_record_level_filter_falls_back_intact(
        self, retrieval_service, mock_graph_provider, extra
    ):
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1",
            filter_groups={"apps": ["app-1"], **extra},
        )

        mock_graph_provider.get_accessible_containers.assert_not_awaited()
        assert mock_graph_provider.get_accessible_virtual_record_ids.await_args.kwargs["filters"] == {
            "apps": ["app-1"], **extra
        }

    @pytest.mark.asyncio
    async def test_a_time_ranged_request_falls_back(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1",
            time_range={"source_created_after_ms": 1},
        )

        mock_graph_provider.get_accessible_containers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_declined_containers_fall_back(
        self, retrieval_service, mock_graph_provider
    ):
        """An unbackfilled connector, an oversized filter, a record-level
        predicate — all route to the path that can still answer."""
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(fallback_reason="membership_not_backfilled:x")
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"v1": "r1"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_awaited()

class TestTheLegacyEnumerationIsSkipped:
    """The entire reason for this change: ON must never enumerate the user's
    accessible records. Every other assertion here is about correctness; this
    one is the performance claim, and nothing else covers it."""

    @pytest.mark.asyncio
    async def test_on_mode_never_enumerates_accessible_record_ids(
        self, retrieval_service, mock_graph_provider
    ):
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        mock_graph_provider.get_accessible_virtual_record_ids = AsyncMock(
            return_value={"should-never-be-built": "r"}
        )
        retrieval_service._execute_parallel_searches = AsyncMock(
            return_value=[_hit("v1")]
        )
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={"v1": "r1"})
        )
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        mock_graph_provider.get_accessible_virtual_record_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_vector_filter_carries_no_virtual_record_id_term(
        self, retrieval_service, mock_graph_provider
    ):
        """The 200k-term filter this replaces. A residue `virtualRecordId IN
        [...]` would reintroduce the exact cost the containers exist to avoid.
        """
        mock_graph_provider.get_accessible_containers = AsyncMock(
            return_value=_containers(app_ids=frozenset({"a"}))
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])

        await retrieval_service.search_with_filters(
            queries=["q"], user_id="u1", org_id="o1"
        )

        kwargs = retrieval_service.vector_db_service.filter_collection.await_args.kwargs
        assert "virtualRecordId" not in kwargs["must"]


class TestTheQueryPlanIsReused:
    """A retry differs from the first attempt in nothing but `limit`, and
    embedding is the only expensive uncached step in the path. Re-embedding on
    every retry would make the over-fetch fallback cost more than the legacy
    filter it replaces."""

    @pytest.fixture
    def planned(self, retrieval_service):
        dense = MagicMock()
        dense.aembed_query = AsyncMock(return_value=[0.1, 0.2])
        retrieval_service.get_embedding_model_instance = AsyncMock(return_value=dense)
        retrieval_service._ensure_sparse_embedder = AsyncMock(return_value=None)
        retrieval_service._capabilities = MagicMock(supports_sparse_vectors=False)
        retrieval_service._run_searches = AsyncMock(return_value=[])
        return retrieval_service, dense

    @pytest.mark.asyncio
    async def test_a_second_call_sharing_a_plan_does_not_re_embed(self, planned) -> None:
        service, dense = planned
        plan = mod._QueryPlan()

        await service._execute_parallel_searches(
            ["q"], None, 10, "o1", "u1", plan=plan
        )
        await service._execute_parallel_searches(
            ["q"], None, 40, "o1", "u1", plan=plan
        )

        service.get_embedding_model_instance.assert_awaited_once()
        dense.aembed_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_reused_call_still_applies_the_new_limit(self, planned) -> None:
        """The reuse branch returns early, so a limit dropped there would make
        the retry an exact repeat of the attempt that already fell short."""
        service, _ = planned
        plan = mod._QueryPlan()

        await service._execute_parallel_searches(
            ["q"], None, 10, "o1", "u1", plan=plan
        )
        await service._execute_parallel_searches(
            ["q"], None, 40, "o1", "u1", plan=plan
        )

        assert [c.args[2] for c in service._run_searches.await_args_list] == [10, 40]

    @pytest.mark.asyncio
    async def test_without_a_plan_every_call_embeds(self, planned) -> None:
        """The mocked-`_execute_parallel_searches` tests elsewhere depend on the
        plan being caller-owned and optional."""
        service, dense = planned

        await service._execute_parallel_searches(["q"], None, 10, "o1", "u1")
        await service._execute_parallel_searches(["q"], None, 10, "o1", "u1")

        assert service.get_embedding_model_instance.await_count == 2

class TestTheContainerPathReturnsAsMuchAsTheRecordIdPath:
    """`limit` is per-query: `_run_searches` issues one request per expanded
    query and concatenates them uncapped. Trimming the adjudicated set to
    `limit` made the same search return a fraction of the context it returns
    with the flag off — invisible to every permission assertion, because
    verification denies nothing."""

    @pytest.mark.asyncio
    async def test_all_admitted_results_survive_when_nothing_is_denied(
        self, retrieval_service, mock_graph_provider
    ):
        queries = ["q1", "q2", "q3", "q4"]
        hits = [_hit(f"v{i}") for i in range(40)]
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(40)})
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        admitted, _, _ = await retrieval_service._search_and_adjudicate(
            queries, None, 25, "o1", "u1",
            _containers(app_ids=frozenset({"a"})), allow_requery=False, scope_connector_ids=None,
        )

        assert len(admitted) == 40, (
            f"nothing was denied, so all 40 accessible blocks must survive; "
            f"got {len(admitted)} - a global trim to `limit` would give 25"
        )

    @pytest.mark.asyncio
    async def test_the_budget_scales_with_the_number_of_expanded_queries(
        self, retrieval_service, mock_graph_provider
    ):
        hits = [_hit(f"v{i}") for i in range(300)]
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(300)})
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        one, _, _ = await retrieval_service._search_and_adjudicate(
            ["q"], None, 10, "o1", "u1",
            _containers(app_ids=frozenset({"a"})), allow_requery=False, scope_connector_ids=None,
        )
        four, _, _ = await retrieval_service._search_and_adjudicate(
            ["q1", "q2", "q3", "q4"], None, 10, "o1", "u1",
            _containers(app_ids=frozenset({"a"})), allow_requery=False, scope_connector_ids=None,
        )

        assert len(one) == 10
        assert len(four) == 40, (
            "four expanded queries at limit=10 is a 40-result budget, matching "
            "what the record-id path concatenates"
        )

@pytest.mark.usefixtures("narrow_fallback_off")
class TestTheRetryTargetsTheWholeFanOut:
    """`surviving` is counted across every expanded query, so comparing it to
    `limit` made the retry give up at one query's worth of results. With
    denials in play that is the same shortfall the trim fix addressed, in the
    other half of the loop."""

    @pytest.mark.asyncio
    async def test_a_multi_query_search_retries_until_the_fan_out_budget(
        self, retrieval_service, mock_graph_provider
    ):
        queries = ["q1", "q2", "q3"]
        # 40 survivors: past one query's `limit` of 25, well short of the
        # 3 x 25 = 75 the fan-out may return. Comparing against `limit` stops
        # here; comparing against the budget keeps going. Raw is kept high so
        # the corpus-exhausted guard does not decide it instead.
        hits = [_hit(f"v{i}") for i in range(200)]
        granted = {f"v{i}": f"r{i}" for i in range(40)}
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid=granted)
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        await retrieval_service._search_and_adjudicate(
            queries, None, 25, "o1", "u1",
            _containers(app_ids=frozenset({"a"}),
                        record_group_ids_verify=frozenset({"g1"})),
            allow_requery=True, scope_connector_ids=None,
        )

        assert retrieval_service._execute_parallel_searches.await_count == 2, (
            "15 survivors is short of the 75-result fan-out budget and half the "
            "vids were denied, so the shortfall is permission-related and worth "
            "a second, larger search"
        )

    @pytest.mark.asyncio
    async def test_the_cap_is_not_tripped_by_multiplying_the_per_query_ask(
        self, retrieval_service, mock_graph_provider
    ):
        """`fetch_limit` and the fan-out total are different numbers and the
        guard uses each for a different thing. Feeding the total into the
        per-query cap stops a 101-per-query search retrying at 3 queries,
        because 303 clears a ceiling that 101 does not."""
        queries = ["q1", "q2", "q3"]
        hits = [_hit(f"v{i}") for i in range(400)]
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(50)})
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        await retrieval_service._search_and_adjudicate(
            queries, None, 101, "o1", "u1",
            _containers(app_ids=frozenset({"a"})), allow_requery=True, scope_connector_ids=None,
        )

        assert retrieval_service._execute_parallel_searches.await_count == 2, (
            "101 per query is under the 300 cap; only the fan-out total clears it"
        )

    @pytest.mark.asyncio
    async def test_a_single_query_search_is_unchanged(
        self, retrieval_service, mock_graph_provider
    ):
        """One query means budget == limit, so nothing about the retry moves."""
        hits = [_hit(f"v{i}") for i in range(30)]
        mock_graph_provider.check_access = AsyncMock(
            return_value=AccessCheck(records_by_vrid={f"v{i}": f"r{i}" for i in range(30)})
        )
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=hits)

        admitted, _, _ = await retrieval_service._search_and_adjudicate(
            ["q"], None, 25, "o1", "u1",
            _containers(app_ids=frozenset({"a"})), allow_requery=True, scope_connector_ids=None,
        )

        assert retrieval_service._execute_parallel_searches.await_count == 1
        assert len(admitted) == 25



class TestTheShadowComparisonDoesNotChangeTheAnswer:
    """With ACL_FILTER_MODE=shadow a comparator sees every finished search; whatever it does (nothing, an exception, a flood of over-admits),
    the response is the one it would have been."""

    async def _answer(self, retrieval_service, mock_graph_provider, mock_vector_db_service, shadow) -> dict:
        mock_vector_db_service.supports_scope_filter = True
        retrieval_service._shadow = shadow
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(record_group_ids_verify=frozenset({"rg"})))

        async def search(queries, filter, limit, org_id, user_id=None, *, plan=None, record_cut=None) -> list:  # noqa: A002
            plan.dense, plan.sparse, plan.collections = [[0.1]], [[1]], ["c"]
            return [_hit("v-allowed"), _hit("v-denied")]

        retrieval_service._execute_parallel_searches = search
        mock_graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"}))
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[{
            "_key": "r-allowed", "virtualRecordId": "v-allowed", "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
            "connectorName": "X", "webUrl": "http://x"}])
        return await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")

    @pytest.mark.asyncio
    async def test_the_response_is_the_same_whatever_the_comparator_does(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        baseline = await self._answer(retrieval_service, mock_graph_provider, mock_vector_db_service, None)
        assert {r["metadata"]["virtualRecordId"] for r in baseline["searchResults"]} == {"v-allowed"}
        recording = MagicMock()
        failing = MagicMock()
        failing.submit.side_effect = RuntimeError("boom")
        for shadow in (recording, failing):
            answer = await self._answer(retrieval_service, mock_graph_provider, mock_vector_db_service, shadow)
            assert answer == baseline
        assert recording.submit.called
        org, user, returned, admitted, *_ = recording.submit.call_args.args
        assert (org, returned, admitted) == ("o1", {"v-allowed", "v-denied"}, {"v-allowed"})           # it sees what the real path saw, as copies

    @pytest.mark.asyncio
    async def test_a_search_that_asks_twice_hands_the_comparator_one_search_from_the_kept_attempt(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        shadow = MagicMock()
        retrieval_service._should_requery = MagicMock(side_effect=[True, False])
        await self._answer(retrieval_service, mock_graph_provider, mock_vector_db_service, shadow)
        assert mock_graph_provider.check_access.await_count == 2             # two attempts ...
        assert shadow.submit.call_count == 1                                 # ... one comparison

    @pytest.mark.asyncio
    async def test_no_comparison_is_started_when_the_access_check_was_unavailable(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        shadow = MagicMock()
        retrieval_service._shadow = shadow
        mock_vector_db_service.supports_scope_filter = True
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(record_group_ids_verify=frozenset({"rg"})))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[_hit("v-allowed")])
        mock_graph_provider.check_access = AsyncMock(side_effect=PermissionVerificationUnavailableError("down"))
        with contextlib.suppress(Exception):
            await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")
        shadow.submit.assert_not_called()

    @pytest.mark.asyncio
    async def test_without_a_comparator_nothing_is_started_or_logged(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        retrieval_service._submit_shadow = MagicMock()
        retrieval_service.logger = MagicMock()
        await self._answer(retrieval_service, mock_graph_provider, mock_vector_db_service, None)
        retrieval_service._submit_shadow.assert_not_called()
        assert not [c for c in retrieval_service.logger.method_calls if "shadow" in str(c).lower()]

    @pytest.mark.asyncio
    async def test_the_deeper_read_for_source_diversity_is_not_compared_again(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        shadow = MagicMock()
        mock_vector_db_service.supports_scope_filter = True
        retrieval_service._shadow = shadow
        containers = _containers(record_group_ids_verify=frozenset({"rg"}))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[_hit("v-allowed")])
        mock_graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"}))
        plan = mod._QueryPlan(dense=[[0.1]], collections=["c"])
        # the page's own search: one comparison
        await retrieval_service._search_and_adjudicate(["q"], "F", 10, "o1", "u1", containers, allow_requery=True, scope_connector_ids=None,
                                                        plan=plan, user_key="user-key")
        assert shadow.submit.call_count == 1
        # the same search read deeper for source diversity: none more
        await retrieval_service._diversity_candidates(
            ["q"], "F", 40, "o1", "u1", plan, containers=containers, enumerated=None, by_record_ids=AsyncMock(), record_ids_first=False,
            record_cut=None, allow_requery=True, user_key="user-key", scope_connector_ids=None, scopes=())
        assert shadow.submit.call_count == 1

    @pytest.mark.asyncio
    async def test_a_store_that_cannot_translate_the_filter_is_never_asked_to_compare(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        shadow = MagicMock()
        mock_vector_db_service.supports_scope_filter = False
        retrieval_service._shadow = shadow
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(record_group_ids_verify=frozenset({"rg"})))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[_hit("v-allowed")])
        mock_graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"}))
        await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")
        shadow.submit.assert_not_called()


class TestTheServingPlanReadsTheSearchWithTheScopeFilter:
    """With ACL_FILTER_MODE=scopes a container search carries the viewer's deferring filter for the connectors whose app document says they are
    served now, and none for the others; the record-id path never carries one; the answer is the post-check's either way."""

    def _planner(self, mock_graph_provider, docs) -> object:
        from app.services.permissions.currency import StampCurrency
        from app.services.permissions.scopes import ViewerScopes
        from app.services.permissions.serving import ServingPlanner

        scopes = MagicMock()
        scopes.scopes = AsyncMock(return_value=ViewerScopes("o1", "user-key", gated_apps=frozenset({"app"}), readable_groups=frozenset({"rg"})))
        mock_graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=lambda coll, field, ids, **k: [{"_key": i, **docs[i]} for i in ids if i in docs])
        return ServingPlanner(scopes, StampCurrency(mock_graph_provider))

    async def _search(self, retrieval_service, mock_graph_provider, mock_vector_db_service, planner) -> tuple[dict, list]:
        mock_vector_db_service.supports_scope_filter = True
        retrieval_service._planner = planner
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(record_group_ids_verify=frozenset({"rg"})))
        seen: list = []

        async def search(queries, filter, limit, org_id, user_id=None, *, plan=None, record_cut=None) -> list:  # noqa: A002
            seen.append(plan.scope_filter)
            return [_hit("v-allowed"), _hit("v-denied")]

        retrieval_service._execute_parallel_searches = search
        mock_graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"}))
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[{
            "_key": "r-allowed", "virtualRecordId": "v-allowed", "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
            "connectorName": "X", "webUrl": "http://x"}])
        return await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1"), seen

    @staticmethod
    def _current(**over) -> dict:
        from app.services.permissions.scope_fields import (
            SCOPE_FIELDS_VERSION,
            set_resolved_generation,
        )

        set_resolved_generation(3)
        return {"scopeBackfillState": "done", "scopeBackfillVersion": SCOPE_FIELDS_VERSION, "scopeBackfillGeneration": 3,
                "scopeBackfillStructureGeneration": 5, "scopeProjectionGeneration": 5, **over}

    @pytest.mark.asyncio
    async def test_a_served_connector_is_searched_with_the_filter_and_a_not_served_one_without(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        from app.services.permissions.scope_fields import set_resolved_generation

        try:
            baseline, none = await self._search(retrieval_service, mock_graph_provider, mock_vector_db_service, None)
            assert none == [None]
            served, seen = await self._search(retrieval_service, mock_graph_provider, mock_vector_db_service,
                                              self._planner(mock_graph_provider, {"app": self._current()}))
            assert seen[0] is not None and seen[0].defer and seen[0].current == {"app"} and seen[0].readable_groups == {"rg"}
            assert served == baseline                                          # the post-check decides the answer
            for over in ({"scopeProjectionGeneration": 6}, {"scopeProjectionPendingRoots": '{"r":5}'}, {"scopeBackfillState": "failed"}):
                answer, seen = await self._search(retrieval_service, mock_graph_provider, mock_vector_db_service,
                                                  self._planner(mock_graph_provider, {"app": self._current(**over)}))
                assert seen == [None] and answer == baseline                   # the legacy request, same answer
        finally:
            set_resolved_generation(None)

    @pytest.mark.asyncio
    async def test_a_store_without_the_filter_and_the_default_mode_are_the_legacy_request(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        planner = self._planner(mock_graph_provider, {"app": self._current()})
        _, seen = await self._search(retrieval_service, mock_graph_provider, mock_vector_db_service, planner)
        assert seen[0] is not None
        mock_vector_db_service.supports_scope_filter = False
        retrieval_service._planner = planner
        seen.clear()
        mock_graph_provider.get_nodes_by_field_in.reset_mock()
        await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1")
        mock_graph_provider.get_nodes_by_field_in.assert_not_awaited()           # not even the documents are read
        assert retrieval_service._planner is not None and mod.RetrievalService._planner is None       # a service built in the default mode has no planner

    @pytest.mark.asyncio
    async def test_a_degraded_search_is_counted_by_whether_it_carried_the_filter(self, retrieval_service) -> None:
        from app.plugins.telemetry.modules.permissions_metrics import SERVING_DEGRADED
        from app.services.vector_db.filters import ScopeFilter

        async def degraded_fan_out(collections, requests, limit, *, failed=None, degraded=None) -> list:
            degraded.append(True)
            return [[] for _ in requests]

        retrieval_service._fan_out_searches = degraded_fan_out
        retrieval_service._resolve_search_collections = AsyncMock(return_value=["c"])

        def count(plan: str) -> float:
            return SERVING_DEGRADED._metric.labels(plan)._value.get()

        before = {p: count(p) for p in ("scopes", "legacy")}
        for flt in (ScopeFilter(current=frozenset({"app"}), version=1, generation=1, defer=True), None):
            plan = mod._QueryPlan()
            plan.scope_filter = flt
            await retrieval_service._run_searches(["q"], None, 5, "o1", "u1", [[1.0]], [None], plan=plan)
            assert plan.degraded
        assert (count("scopes") - before["scopes"], count("legacy") - before["legacy"]) == (1, 1)


class TestTheFirstFetchIsTheLimitOnlyWhenEveryConnectorIsServedAndExact:
    """A search whose connectors the filter decides outright asks for exactly the limit; any connector that is not served, or served but not exact,
    keeps today's over-fetch; the default mode's request is the one it always was."""

    LIMIT = 20

    def _graph_docs(self, **per_app: dict) -> dict:
        return {app: TestTheServingPlanReadsTheSearchWithTheScopeFilter._current(**over) for app, over in per_app.items()}

    async def _asked(self, retrieval_service, mock_graph_provider, mock_vector_db_service, docs: dict | None, gated=frozenset({"app"})) -> tuple:
        from app.services.permissions.currency import StampCurrency
        from app.services.permissions.scopes import ViewerScopes
        from app.services.permissions.serving import ServingPlanner

        mock_vector_db_service.supports_scope_filter = True
        if docs is None:
            retrieval_service._planner = None
        else:
            scopes = MagicMock()
            scopes.scopes = AsyncMock(return_value=ViewerScopes("o1", "user-key", gated_apps=gated, readable_groups=frozenset({"rg"})))
            mock_graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=lambda coll, field, ids, **k: [{"_key": i, **docs[i]} for i in ids if i in docs])
            retrieval_service._planner = ServingPlanner(scopes, StampCurrency(mock_graph_provider))
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(record_group_ids_verify=frozenset({"rg"})))
        seen: list = []

        async def search(queries, filter, limit, org_id, user_id=None, *, plan=None, record_cut=None) -> list:  # noqa: A002
            seen.append((repr(filter), limit, plan.scope_filter))
            return [_hit("v-allowed")]

        retrieval_service._execute_parallel_searches = search
        mock_graph_provider.check_access = AsyncMock(return_value=AccessCheck(records_by_vrid={"v-allowed": "r-allowed"}))
        mock_graph_provider.get_records_by_record_ids = AsyncMock(return_value=[{
            "_key": "r-allowed", "virtualRecordId": "v-allowed", "origin": "CONNECTOR", "recordName": "n", "mimeType": "text/plain",
            "connectorName": "X", "webUrl": "http://x"}])
        await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", limit=self.LIMIT)
        return seen[0]

    @pytest.mark.asyncio
    async def test_every_connector_served_and_exact_asks_for_the_limit_and_any_other_keeps_the_over_fetch(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        from app.services.permissions.scope_fields import set_resolved_generation

        over_fetch = mod.RetrievalService._overfetch_limit(self.LIMIT, _containers(record_group_ids_verify=frozenset({"rg"})))
        assert over_fetch > self.LIMIT, "the premise: a group the access check must verify is over-fetched today"
        exact = {"scopeBackfillExact": True}
        try:
            for docs, gated, want in (
                (self._graph_docs(app=exact), frozenset({"app"}), self.LIMIT),
                (self._graph_docs(app={}), frozenset({"app"}), over_fetch),                                   # served, not exact
                (self._graph_docs(app={"scopeBackfillExact": "true"}), frozenset({"app"}), over_fetch),       # unreadable is not exact
                (self._graph_docs(app={"scopeBackfillExact": 1}), frozenset({"app"}), over_fetch),
                (self._graph_docs(app={**exact, "scopeProjectionPendingRoots": '{"r":5}'}), frozenset({"app"}), over_fetch),     # exact but not served
                (self._graph_docs(app=exact, other=exact), frozenset({"app", "other", "gone"}), over_fetch),   # a gated connector with no document
                (self._graph_docs(app=exact, other={}), frozenset({"app", "other"}), over_fetch),            # one of two is not exact
            ):
                _, asked, flt = await self._asked(retrieval_service, mock_graph_provider, mock_vector_db_service, docs, gated)
                assert asked == want and (flt is None) == ("scopeProjectionPendingRoots" in docs["app"]), (docs, asked)
        finally:
            set_resolved_generation(None)

    @pytest.mark.asyncio
    async def test_the_default_modes_request_is_the_one_it_always_was(self, retrieval_service, mock_graph_provider, mock_vector_db_service) -> None:
        from app.services.permissions.scope_fields import set_resolved_generation

        try:
            default = await self._asked(retrieval_service, mock_graph_provider, mock_vector_db_service, None)
            assert default[2] is None and default[1] == mod.RetrievalService._overfetch_limit(self.LIMIT, _containers(record_group_ids_verify=frozenset({"rg"})))
            # a planner that serves nothing leaves the request what the default mode sends, byte for byte
            not_served = await self._asked(retrieval_service, mock_graph_provider, mock_vector_db_service, self._graph_docs(app={"scopeBackfillState": "failed"}))
            assert not_served == default
        finally:
            set_resolved_generation(None)


# ---------------------------------------------------------------------------
# An edition's extra narrowing of the vector filter: one more condition, ANDed into ``must``
# ---------------------------------------------------------------------------

import os  # noqa: E402
import random  # noqa: E402

from app.services.vector_db.filters import (  # noqa: E402
    build_filter_expression,
    build_generic_conditions,
)

NARROW_FIELDS = [CONNECTOR_IDS_FIELD, RECORD_GROUP_IDS_FIELD, "virtualRecordId"]
UNIVERSE = [f"x{i}" for i in range(6)]


def _requests() -> list[tuple[str, dict]]:
    return [
        ("containers, tool ids", {"containers": _containers(app_ids=frozenset({"a"}), record_group_ids_verify=frozenset({"rg"}), direct_records={"v1": "r1"}), "ids": ["v-tool"], "selection": None}),
        ("containers, no ids", {"containers": _containers(app_ids=frozenset({"a", "b"})), "ids": None, "selection": None}),
        ("containers, selection", {"containers": _containers(app_ids=frozenset({"app-1"})), "ids": None, "selection": mod.SelectionScope(groups={"g": "app-1"})}),
    ]


class TestNoNarrowingByDefault:
    @pytest.mark.parametrize("name,case", _requests(), ids=[n for n, _ in _requests()])
    def test_the_container_clauses_are_identical_with_and_without_the_parameter(self, retrieval_service, name, case) -> None:
        build = retrieval_service._build_container_clauses
        assert build("o1", case["containers"], case["ids"], case["selection"], None) == build(
            "o1", case["containers"], case["ids"], case["selection"],
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("selection", [None, "selection"])
    @pytest.mark.parametrize("ids", [None, ["v1"]])
    async def test_the_record_id_filter_is_identical_with_and_without_the_parameter(
        self, retrieval_service, mock_vector_db_service, selection, ids,
    ) -> None:
        sel = mod.SelectionScope(groups={"g": "app-1"}) if selection else None
        mock_vector_db_service.filter_collection = AsyncMock(return_value="F")
        await retrieval_service._permission_filter("o1", None, {"v1": "r1"}, ids, sel)
        plain = mock_vector_db_service.filter_collection.await_args
        mock_vector_db_service.filter_collection.reset_mock()
        await retrieval_service._permission_filter("o1", None, {"v1": "r1"}, ids, sel, None)
        assert mock_vector_db_service.filter_collection.await_args == plain

    @pytest.mark.asyncio
    async def test_the_default_hook_answers_none(self) -> None:
        from app import edition_services

        assert await edition_services.extra_vector_narrowing(MagicMock(), "o1", "u1", {"apps": ["a"]}) is None


class TestAnInjectedNarrowing:
    def test_it_is_one_more_condition_in_must_and_never_in_should(self, retrieval_service) -> None:
        containers = _containers(app_ids=frozenset({"a"}), record_group_ids_verify=frozenset({"rg"}))
        must0, should0 = retrieval_service._build_container_clauses("o1", containers, None)
        must, should = retrieval_service._build_container_clauses(
            "o1", containers, None, None, mod.VectorNarrowing(key=RECORD_GROUP_IDS_FIELD, values=["g1", "g2"]),
        )
        assert must == {**must0, RECORD_GROUP_IDS_FIELD: ["g1", "g2"]}
        assert should == should0

    def test_a_selection_keeps_its_alternatives(self, retrieval_service) -> None:
        selection = mod.SelectionScope(groups={"sel-g": "app-1"})
        containers = _containers(app_ids=frozenset({"app-1"}))
        _, should = retrieval_service._build_container_clauses(
            "o1", containers, None, selection, mod.VectorNarrowing(key=CONNECTOR_IDS_FIELD, values=["c1"]),
        )
        assert should == selection.should_clauses(containers.app_ids)

    def test_a_narrowing_naming_a_field_the_request_already_bounds_keeps_the_ids_in_both(self, retrieval_service) -> None:
        containers = _containers(app_ids=frozenset({"a"}))
        must, _ = retrieval_service._build_container_clauses(
            "o1", containers, ["v1", "v2"], None, mod.VectorNarrowing(key="virtualRecordId", values=["v2", "v9"]),
        )
        assert must["virtualRecordId"] == ["v2"]

    @pytest.mark.parametrize("narrowing", [
        mod.VectorNarrowing(key="virtualRecordId", values=[]),
        mod.VectorNarrowing(key="orgId", values=["o2"]),
        mod.VectorNarrowing(key="metadata.orgId", values=["o2"]),
        mod.VectorNarrowing(key="", values=["x"]),
    ])
    def test_a_narrowing_that_names_nothing_or_the_org_reaches_nothing(self, retrieval_service, narrowing) -> None:
        containers = _containers(app_ids=frozenset({"a"}))
        assert retrieval_service._build_container_clauses("o1", containers, None, None, narrowing) is None

    def test_an_incomplete_narrowing_still_adds_its_condition_to_must(self, retrieval_service) -> None:
        containers = _containers(app_ids=frozenset({"a"}))
        must0, should0 = retrieval_service._build_container_clauses("o1", containers, None)
        must, should = retrieval_service._build_container_clauses(
            "o1", containers, None, None, mod.VectorNarrowing(key=CONNECTOR_IDS_FIELD, values=["c1"], incomplete=True),
        )
        assert must == {**must0, CONNECTOR_IDS_FIELD: ["c1"]} and should == should0

    def test_an_incomplete_narrowing_that_names_no_condition_leaves_the_filter_as_it_was(self, retrieval_service) -> None:
        containers = _containers(app_ids=frozenset({"a"}))
        assert retrieval_service._build_container_clauses(
            "o1", containers, None, None, mod.VectorNarrowing(incomplete=True),
        ) == retrieval_service._build_container_clauses("o1", containers, None)

    @pytest.mark.asyncio
    async def test_the_record_id_filter_gets_it_in_must(self, retrieval_service, mock_vector_db_service) -> None:
        mock_vector_db_service.filter_collection = AsyncMock(return_value="F")
        out = await retrieval_service._permission_filter(
            "o1", None, {"v1": "r1", "v2": "r2"}, None, None, mod.VectorNarrowing(key=CONNECTOR_IDS_FIELD, values=["c1"]),
        )
        assert out == ("F", ["v1", "v2"])
        mock_vector_db_service.filter_collection.assert_awaited_once_with(
            must={"orgId": "o1", "virtualRecordId": ["v1", "v2"], CONNECTOR_IDS_FIELD: ["c1"]},
        )

    @pytest.mark.asyncio
    async def test_an_incomplete_narrowing_says_so_in_the_answer_and_still_narrows(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service,
    ) -> None:
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(app_ids=frozenset({"a"})))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
        retrieval_service._resolve_selection = AsyncMock(return_value=(None, []))
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=mod.VectorNarrowing(key=CONNECTOR_IDS_FIELD, values=["a"], incomplete=True))):
            result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})
        assert result["narrowingIncomplete"] is True
        kwargs = mock_vector_db_service.filter_collection.await_args.kwargs
        assert kwargs["should"] == {CONNECTOR_IDS_FIELD: ["a"]}
        assert kwargs["must"][CONNECTOR_IDS_FIELD] == ["a"]

    @pytest.mark.asyncio
    async def test_no_narrowing_leaves_the_answer_without_the_flag(self, retrieval_service, mock_graph_provider) -> None:
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(app_ids=frozenset({"a"})))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
        retrieval_service._resolve_selection = AsyncMock(return_value=(None, []))
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=None)):
            result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})
        assert "narrowingIncomplete" not in result

    @pytest.mark.asyncio
    async def test_a_narrowing_that_names_nothing_answers_empty_without_a_vector_query(
        self, retrieval_service, mock_graph_provider,
    ) -> None:
        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(app_ids=frozenset({"a"})))
        retrieval_service._execute_parallel_searches = AsyncMock(return_value=[])
        retrieval_service._resolve_selection = AsyncMock(return_value=(None, []))
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=mod.VectorNarrowing(key="virtualRecordId", values=[]))):
            result = await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})
        assert result["status"] == Status.EMPTY_RESPONSE.value
        retrieval_service._execute_parallel_searches.assert_not_awaited()


def _matches(expr, point: dict) -> bool:
    """A small in-memory matcher for a ``FilterExpression``: ``must`` all, ``should`` at least one when present."""
    def holds(cond) -> bool:
        have = point.get(cond.key)
        want = cond.values if cond.values is not None else [cond.value]
        have = have if isinstance(have, list) else [have]
        return any(h in want for h in have if h is not None)

    return all(holds(c) for c in expr.must) and (not expr.should or any(holds(c) for c in expr.should))


SEED = int(os.environ.get("NARROWING_SEED") or int.from_bytes(os.urandom(4), "big"))


def _random_world(rng: random.Random) -> tuple:
    pick = lambda: rng.sample(UNIVERSE, rng.randint(0, 4))  # noqa: E731
    containers = _containers(
        app_ids=frozenset(pick()), record_group_ids_verify=frozenset(pick()), record_group_ids_trusted=frozenset(pick()),
        direct_records={v: f"r-{v}" for v in pick()},
    )
    tool_ids = rng.choice([None, pick()])
    narrowing = mod.VectorNarrowing(key=rng.choice(NARROW_FIELDS), values=pick(), incomplete=rng.random() < 0.15)
    points = [
        {
            "metadata.orgId": rng.choice(["o1", "o1", "o2"]),
            CONNECTOR_IDS_FIELD: rng.sample(UNIVERSE, rng.randint(0, 2)),
            RECORD_GROUP_IDS_FIELD: rng.sample(UNIVERSE, rng.randint(0, 2)),
            "metadata.virtualRecordId": rng.choice(UNIVERSE),
        }
        for _ in range(60)
    ]
    return containers, tool_ids, narrowing, points


def _expr(must, should) -> object:
    return build_filter_expression(must=must, should=should, build_conditions=build_generic_conditions)


class TestTheNarrowedFilterIsASubset:
    @pytest.mark.parametrize("n", range(40))
    def test_container_filters(self, retrieval_service, n) -> None:
        rng = random.Random(f"{SEED}-c-{n}")
        containers, tool_ids, narrowing, points = _random_world(rng)
        where = f"seed={SEED} n={n} narrowing={narrowing} tool_ids={tool_ids}"
        plain = retrieval_service._build_container_clauses("o1", containers, tool_ids)
        narrowed = retrieval_service._build_container_clauses("o1", containers, tool_ids, None, narrowing)
        plain_hits = [i for i, p in enumerate(points) if plain is not None and _matches(_expr(*plain), p)]
        narrowed_hits = [i for i, p in enumerate(points) if narrowed is not None and _matches(_expr(*narrowed), p)]
        assert set(narrowed_hits) <= set(plain_hits), where
        if narrowing.values:
            own = build_generic_conditions({narrowing.key: narrowing.values})
            for i in narrowed_hits:
                assert all(any(h in c.values for h in ([points[i].get(c.key)] if not isinstance(points[i].get(c.key), list) else points[i][c.key])) for c in own), where
        elif narrowing.incomplete:
            assert narrowed_hits == plain_hits, where
        else:
            assert narrowed_hits == [], where

    @pytest.mark.asyncio
    @pytest.mark.parametrize("n", range(40))
    async def test_record_id_filters(self, retrieval_service, mock_vector_db_service, n) -> None:
        rng = random.Random(f"{SEED}-r-{n}")
        _, tool_ids, narrowing, points = _random_world(rng)
        accessible = {v: f"r-{v}" for v in rng.sample(UNIVERSE, rng.randint(0, 5))}
        mock_vector_db_service.filter_collection = AsyncMock(side_effect=lambda **kw: _expr(kw["must"], kw.get("should")))
        where = f"seed={SEED} n={n} narrowing={narrowing} tool_ids={tool_ids}"
        plain = await retrieval_service._permission_filter("o1", None, accessible, tool_ids)
        narrowed = await retrieval_service._permission_filter("o1", None, accessible, tool_ids, None, narrowing)
        plain_hits = {i for i, p in enumerate(points) if plain is not None and _matches(plain[0], p)}
        narrowed_hits = {i for i, p in enumerate(points) if narrowed is not None and _matches(narrowed[0], p)}
        assert narrowed_hits <= plain_hits, where
        if narrowing.incomplete and not narrowing.values:
            assert narrowed_hits == plain_hits, where


class TestEveryProviderTranslatesItAsAnAnd:
    """A ``must`` with one more IN condition is the shape every provider already translates; nothing about it is new."""

    @staticmethod
    def _expr() -> object:
        return build_filter_expression(
            must={"orgId": "o1", "virtualRecordId": ["v1"], CONNECTOR_IDS_FIELD: ["c1", "c2"]}, build_conditions=build_generic_conditions,
        )

    def test_qdrant(self) -> None:
        from app.services.vector_db.qdrant.utils import QdrantUtils

        flt = QdrantUtils.filter_expression_to_qdrant(self._expr())
        assert {c.key for c in flt.must} == {"metadata.orgId", "metadata.virtualRecordId", CONNECTOR_IDS_FIELD}
        assert not flt.should

    def test_opensearch(self) -> None:
        from app.services.vector_db.opensearch.utils import OpenSearchUtils

        q = OpenSearchUtils.filter_expression_to_bool_query(self._expr())
        assert {"terms": {CONNECTOR_IDS_FIELD: ["c1", "c2"]}} in q["bool"]["must"]
        assert "should" not in q["bool"]

    def test_redis(self) -> None:
        from app.services.vector_db.redis.utils import filter_expression_to_redis_query

        q = filter_expression_to_redis_query(self._expr())
        assert "connectorIds" in q and "metadata_virtualRecordId" in q and "metadata_orgId" in q

    def test_pgvector(self) -> None:
        from app.services.vector_db.pgvector.sql_filters import compile_filter

        compiled = compile_filter(self._expr(), first_param=3)
        assert compiled.where.count(" AND ") >= 2
        assert " OR " not in compiled.where


class TestScopeFilterPathKeepsTheNarrowing:
    """Path coverage: the serving plan's scope filter (``plan_exact``) never replaces the request's own filter: ``_run_searches`` hands the vector
    store BOTH, ANDed there. So a turn that takes that path still carries the narrowing in ``filter``; there is no path on which a narrowed turn is
    searched with the scope filter alone."""

    @pytest.mark.asyncio
    async def test_a_container_turn_with_a_scope_filter_still_searches_with_the_narrowed_filter(
        self, retrieval_service, mock_graph_provider, mock_vector_db_service,
    ) -> None:
        from types import SimpleNamespace

        mock_graph_provider.get_accessible_containers = AsyncMock(return_value=_containers(app_ids=frozenset({"a"})))
        mock_vector_db_service.supports_scope_filter = True
        retrieval_service._planner = SimpleNamespace(plan_exact=AsyncMock(return_value=("SCOPE", True)))
        retrieval_service._resolve_selection = AsyncMock(return_value=(None, []))
        mock_vector_db_service.filter_collection = AsyncMock(return_value="NARROWED")
        seen: dict = {}

        async def search(queries, filter, limit, org_id, user_id, *, plan=None, record_cut=None):  # noqa: A002, ANN202
            seen["filter"], seen["scope"] = filter, plan.scope_filter
            return []

        retrieval_service._execute_parallel_searches = search
        with patch("app.edition_services.extra_vector_narrowing", AsyncMock(return_value=mod.VectorNarrowing(key="recordGroupIds", values=["g"]))):
            await retrieval_service.search_with_filters(queries=["q"], user_id="u1", org_id="o1", filter_groups={"projectApps": ["a"]})
        assert seen == {"filter": "NARROWED", "scope": "SCOPE"}
        must = mock_vector_db_service.filter_collection.await_args.kwargs["must"]
        assert must["recordGroupIds"] == ["g"] and must["orgId"] == "o1"

    @pytest.mark.asyncio
    async def test_the_request_carries_the_filter_beside_the_scope_filter_never_instead_of_it(self, retrieval_service) -> None:
        from types import SimpleNamespace

        retrieval_service._capabilities = SimpleNamespace(supports_sparse_vectors=False, supports_server_side_text_search=False)
        retrieval_service.cache_service = None
        seen: list = []

        async def fan_out(collections, requests, *a, **k):  # noqa: ANN202
            seen.extend(requests)
            return [[] for _ in requests]

        retrieval_service._fan_out_searches = fan_out
        retrieval_service._resolve_search_collections = AsyncMock(return_value=["c"])
        retrieval_service._cut_batches = MagicMock(return_value=[])
        plan = mod._QueryPlan()
        plan.scope_filter = "SCOPE"
        await retrieval_service._run_searches(["q"], "NARROWED", 5, "o1", "u1", [[0.1]], [[1]], plan=plan)
        assert [(r.filter, r.scope_filter) for r in seen] == [("NARROWED", "SCOPE")]
