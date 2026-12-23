"""`get_accessible_virtual_record_ids` with the cache wired in.

The cache must not change *what* the method returns — only how often the graph
is asked. These tests pin the four-scenario branching, the first-seen-wins merge
order, the metadata-filter bypass, and the permission-model routing.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors, PermissionModel
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support import graph_read_errors
from tests.support.log_capture import failure_line

ORG = "org-1"
USER = "user-1"


class RecordingCache(AccessibleRecordsCache):
    """Real cache semantics over a dict, with a log of which entry class was used."""

    def __init__(self, enabled: bool = True) -> None:
        super().__init__(MagicMock(), None, ttl_seconds=300, enabled=False)
        self._enabled = enabled
        self.store: dict[str, dict] = {}
        self.routes: list[tuple[str, str]] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def get_or_compute_kb(self, org_id, kb_id, loader):
        self.routes.append(("kb", kb_id))
        key = f"kb:{org_id}:{kb_id}"
        if key not in self.store:
            self.store[key] = await loader()
        return self.store[key]

    async def get_or_compute_app_connector(self, org_id, connector_id, loader):
        self.routes.append(("capp", connector_id))
        key = f"capp:{org_id}:{connector_id}"
        if key not in self.store:
            self.store[key] = await loader()
        return self.store[key]

    async def get_or_compute_user_connector(self, org_id, connector_id, user_id, loader):
        self.routes.append(("cusr", connector_id))
        key = f"cusr:{org_id}:{connector_id}:{user_id}"
        if key not in self.store:
            self.store[key] = await loader()
        return self.store[key]


def _provider(cache=None, apps=None) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=cache)
    provider.client = MagicMock()
    provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
    provider.get_gated_apps = AsyncMock(return_value=apps if apps is not None else [])

    # Every underlying query is stubbed; tests assert on which ones ran.
    provider._get_virtual_ids_for_connector = AsyncMock(return_value={})
    provider._get_kb_virtual_ids = AsyncMock(return_value={})
    provider._get_kb_virtual_ids_for_kb = AsyncMock(return_value={})
    provider._get_accessible_kb_ids = AsyncMock(return_value=[])
    return provider


def _app(app_id: str, app_type: str, permission_model: str | None = None) -> dict:
    doc = {"id": app_id, "type": app_type}
    if permission_model is not None:
        doc["permissionModel"] = permission_model
    return doc


APP_LEVEL_CONNECTOR = _app("conn-app", "S3", PermissionModel.APP_LEVEL.value)


def _app_read_fails(error: Exception):  # noqa: ANN202
    """The live read of conn-app fails; conn-rec's answers."""
    async def read(*args: object, **_: object) -> dict[str, str]:
        if args[2] == "conn-app":
            raise error
        return {"vr-rec": "rec-rec"}
    return read
RECORD_LEVEL_CONNECTOR = _app("conn-rec", "DRIVE", PermissionModel.RECORD_LEVEL.value)
KB_APP = _app("kb-1", Connectors.KNOWLEDGE_BASE.value)


class TestCacheDisabledParity:
    """With no cache (connectors/indexing services) nothing may change."""

    async def test_no_cache_uses_the_live_queries(self) -> None:
        provider = _provider(cache=None, apps=[APP_LEVEL_CONNECTOR, KB_APP])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        provider._get_virtual_ids_for_connector.assert_awaited_once()
        provider._get_kb_virtual_ids.assert_awaited_once()
        provider._get_kb_virtual_ids_for_kb.assert_not_called()

    async def test_disabled_cache_uses_the_live_queries(self) -> None:
        provider = _provider(cache=RecordingCache(enabled=False), apps=[APP_LEVEL_CONNECTOR, KB_APP])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        provider._get_virtual_ids_for_connector.assert_awaited_once()
        provider._get_kb_virtual_ids.assert_awaited_once()


class TestPermissionModelRouting:
    async def test_app_level_connector_is_read_live_with_the_cache_on(self) -> None:
        """An app-level connector's read keeps its members as read and asks check_access of the rest: it is exact, and a cached copy would
        have to be read again in full to stay so, so it is never cached."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert cache.routes == []
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(USER, ORG, "conn-app", None, raise_on_error=True)

    async def test_record_level_connector_uses_the_per_user_entry(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[RECORD_LEVEL_CONNECTOR])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert cache.routes == [("cusr", "conn-rec")]
        # The loader is strict so that a failed read is never cached.
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(
            USER, ORG, "conn-rec", None, raise_on_error=True
        )

    async def test_missing_flag_defaults_to_per_user(self) -> None:
        """An instance predating the flag must not be shared across users."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[_app("conn-old", "SLACK")])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert cache.routes == [("cusr", "conn-old")]

    async def test_each_user_reads_an_app_level_connector_live(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR])
        provider._get_virtual_ids_for_connector = AsyncMock(return_value={"vr-1": "rec-1"})

        first = await provider.get_accessible_virtual_record_ids("user-a", ORG)
        second = await provider.get_accessible_virtual_record_ids("user-b", ORG)

        assert first == second == {"vr-1": "rec-1"}
        assert [c.args[0] for c in provider._get_virtual_ids_for_connector.await_args_list] == ["user-a", "user-b"]
        assert cache.store == {}

    async def test_two_users_do_not_share_a_record_level_entry(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[RECORD_LEVEL_CONNECTOR])
        provider._get_virtual_ids_for_connector = AsyncMock(
            side_effect=[{"vr-a": "rec-a"}, {"vr-b": "rec-b"}]
        )

        first = await provider.get_accessible_virtual_record_ids("user-a", ORG)
        second = await provider.get_accessible_virtual_record_ids("user-b", ORG)

        assert first == {"vr-a": "rec-a"}
        assert second == {"vr-b": "rec-b"}


class TestMetadataFilterBypass:
    async def test_metadata_filters_take_the_live_path(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"departments": ["eng"]}
        )

        assert cache.routes == []
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(
            USER, ORG, "conn-app", {"departments": ["eng"]}, time_range=None, raise_on_error=False
        )
        provider._get_kb_virtual_ids.assert_awaited_once_with(
            USER, ORG, None, {"departments": ["eng"]}, time_range=None, raise_on_error=False, exclude_app_ids=frozenset()
        )

    async def test_time_range_takes_the_live_path(self) -> None:
        """A time range narrows the result set and is not in the cache key, so
        serving a cached map would return records outside the window."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        window = {"source_created_after_ms": 1700000000000}

        await provider.get_accessible_virtual_record_ids(USER, ORG, time_range=window)

        assert cache.routes == []
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(
            USER, ORG, "conn-app", {}, time_range=window, raise_on_error=False
        )
        provider._get_kb_virtual_ids.assert_awaited_once_with(
            USER, ORG, None, {}, time_range=window, raise_on_error=False, exclude_app_ids=frozenset()
        )

    async def test_time_range_bypasses_even_with_kb_and_apps_filters(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        window = {"source_updated_before_ms": 1800000000000}

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-app"], "kb": ["kb-1"]}, time_range=window
        )

        assert cache.routes == [], "a time-filtered request must not read cached maps"

    async def test_kb_and_apps_filters_still_use_the_cache(self) -> None:
        """kb/apps select which entries to read; they are not metadata filters."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-app"], "kb": ["kb-1"]}
        )

        assert cache.routes == [("kb", "kb-1")]
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(USER, ORG, "conn-app", None, raise_on_error=True)


class TestScenarioBranching:
    async def test_scenario_1_both_filters(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-app"], "kb": ["kb-1"]}
        )

        assert cache.routes == [("kb", "kb-1")]
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(USER, ORG, "conn-app", None, raise_on_error=True)

    async def test_scenario_2_kb_filter_only_skips_connectors(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(USER, ORG, filters={"kb": ["kb-1"]})

        assert cache.routes == [("kb", "kb-1")]

    async def test_scenario_3_no_filters_queries_everything(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(USER, ORG)

        kinds = {kind for kind, _ in cache.routes}
        assert kinds == {"cusr", "kb"}
        assert "conn-app" in {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list}

    async def test_scenario_4_app_filter_only_skips_kb_entirely(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])

        await provider.get_accessible_virtual_record_ids(USER, ORG, filters={"apps": ["conn-app"]})

        assert cache.routes == []
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(USER, ORG, "conn-app", None, raise_on_error=True)
        provider._get_accessible_kb_ids.assert_not_called()

    async def test_filtered_apps_outside_the_users_access_are_dropped(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-app", "conn-not-mine"]}
        )

        provider._get_virtual_ids_for_connector.assert_awaited_once_with(USER, ORG, "conn-app", None, raise_on_error=True)


class TestMergeOrder:
    """A virtual id reached by several routes resolves to its smallest record id (``record_choice``), not to the route read first.

    The record reached first always has the larger id here, so a first-seen merge fails these tests."""

    async def test_a_kb_record_with_the_smaller_id_wins_over_the_connector_read_first(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        provider._get_virtual_ids_for_connector = AsyncMock(return_value={"vr-1": "rec-z-connector"})
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])
        provider._get_kb_virtual_ids_for_kb = AsyncMock(return_value={"vr-1": "rec-a-kb"})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-1": "rec-a-kb"}

    async def test_the_later_filtered_connector_wins_with_the_smaller_id(self) -> None:
        cache = RecordingCache()
        apps = [
            _app("conn-a", "S3", PermissionModel.APP_LEVEL.value),
            _app("conn-b", "S3", PermissionModel.APP_LEVEL.value),
        ]
        provider = _provider(cache, apps=apps)
        ids = {"conn-a": "rec-9", "conn-b": "rec-1"}
        provider._get_virtual_ids_for_connector = AsyncMock(side_effect=lambda *a, **_: {"vr-1": ids[a[2]]})

        out = await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-a", "conn-b"]}
        )

        assert out == {"vr-1": "rec-1"}

    async def test_the_kb_union_keeps_the_smallest_id_whatever_the_kb_order(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1", "kb-2"])
        ids = {"kb-1": "rec-9", "kb-2": "rec-1"}
        provider._get_kb_virtual_ids_for_kb = AsyncMock(side_effect=lambda kb_id: {"vr-1": ids[kb_id]})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-1": "rec-1"}


class TestKbAccessResolution:
    async def test_kb_filter_is_intersected_with_live_access(self) -> None:
        """A user must not read a KB entry they cannot reach."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"kb": ["kb-1", "kb-forbidden"]}
        )

        assert cache.routes == [("kb", "kb-1")]

    async def test_no_kb_access_reads_nothing(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=[])

        out = await provider.get_accessible_virtual_record_ids(USER, ORG, filters={"kb": ["kb-1"]})

        assert out == {}
        assert cache.routes == []

    async def test_access_query_failure_falls_back_to_the_live_path(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(side_effect=RuntimeError("bolt down"))
        provider._get_kb_virtual_ids = AsyncMock(return_value={"vr-1": "rec-1"})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-1": "rec-1"}
        provider._get_kb_virtual_ids.assert_awaited_once_with(
            USER, ORG, None, None, raise_on_error=False, exclude_app_ids=frozenset()
        )

    async def test_per_kb_failure_falls_back_to_the_live_path(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])
        provider._get_kb_virtual_ids_for_kb = AsyncMock(side_effect=RuntimeError("bolt down"))
        provider._get_kb_virtual_ids = AsyncMock(return_value={"vr-live": "rec-live"})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-live": "rec-live"}


class TestConnectorFallback:
    async def test_cache_error_falls_back_to_the_live_connector_query(self) -> None:
        cache = RecordingCache()

        async def boom(*args, **kwargs):
            raise RuntimeError("redis exploded")

        cache.get_or_compute_user_connector = boom
        provider = _provider(cache, apps=[RECORD_LEVEL_CONNECTOR])
        provider._get_virtual_ids_for_connector = AsyncMock(return_value={"vr-1": "rec-1"})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-1": "rec-1"}
        provider._get_virtual_ids_for_connector.assert_awaited_once_with(
            USER, ORG, "conn-rec", None, raise_on_error=False
        )

    async def test_a_failed_whole_app_read_raises_and_is_never_walked(self) -> None:
        """The walk leaves out a record that only belongs to an app that opens every record, so it cannot stand in for the whole-app read."""
        provider = _provider(RecordingCache(), apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR])
        provider._get_virtual_ids_for_connector = AsyncMock(side_effect=_app_read_fails(graph_read_errors.unmarked()))

        with pytest.raises(ConnectionError):
            await provider.get_accessible_virtual_record_ids(USER, ORG, raise_on_error=True)

        assert [c.kwargs for c in provider._get_virtual_ids_for_connector.await_args_list if c.args[2] == "conn-app"] == [{"raise_on_error": True}]

    @pytest.mark.parametrize(("make_error", "error_class", "level"), graph_read_errors.CASES)
    async def test_a_failed_whole_app_read_answers_nothing_for_that_app_and_logs_once(
        self, caplog, make_error, error_class, level
    ) -> None:
        provider = _provider(RecordingCache(), apps=[APP_LEVEL_CONNECTOR, RECORD_LEVEL_CONNECTOR])
        provider.logger = logging.getLogger("test.accessible_records_routing")
        provider._get_virtual_ids_for_connector = AsyncMock(side_effect=_app_read_fails(make_error()))
        caplog.set_level(logging.DEBUG, logger="test.accessible_records_routing")

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-rec": "rec-rec"}
        # the failed read of the app-level connector is not followed by a walk of it
        assert [c.kwargs for c in provider._get_virtual_ids_for_connector.await_args_list if c.args[2] == "conn-app"] == [{"raise_on_error": True}]
        fields = failure_line(caplog.records, "graph.provider.failed", error_class, level, *graph_read_errors.SENTINELS,
                              handler="_get_connector_virtual_ids_cached")
        assert (fields["op"], fields["connector_id"]) == ("_get_connector_virtual_ids_cached", "conn-app")


class TestKbReclassificationFromAppsFilter:
    """KB app IDs placed in the `apps` filter must be reclassified to the
    `kb` filter so they reach the KB query path instead of being silently
    dropped by Scenario 4.

    This is the root cause of the MCP intermittent 404 bug: the MCP SDK
    sends all source IDs (connectors + KB collections) in `filters.apps`
    with `filters.kb = []`, which triggers Scenario 4 (connector-only)
    and skips KB queries entirely.
    """

    async def test_kb_id_in_apps_reclassified_to_kb_filter(self) -> None:
        """A KB app UUID in `apps` with empty `kb` must be moved to the KB
        query path, not treated as a connector."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["kb-1"], "kb": []}
        )

        assert ("kb", "kb-1") in cache.routes
        assert all(kind == "kb" for kind, _ in cache.routes)

    async def test_mixed_ids_split_correctly(self) -> None:
        """A mix of connector and KB IDs in `apps` must split: connector IDs
        stay in apps, KB IDs move to kb."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["conn-app", "kb-1"], "kb": []}
        )

        kinds = {kind for kind, _ in cache.routes}
        assert "conn-app" in {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list}, "connector should still be queried"
        assert "kb" in kinds, "KB should be queried after reclassification"

    async def test_kb_id_in_apps_merged_with_existing_kb_filter(self) -> None:
        """KB IDs in `apps` are merged with any already-present `kb` filter,
        preserving insertion order and deduplicating."""
        cache = RecordingCache()
        kb2 = _app("kb-2", Connectors.KNOWLEDGE_BASE.value)
        provider = _provider(cache, apps=[KB_APP, kb2])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1", "kb-2"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["kb-2"], "kb": ["kb-1"]}
        )

        kb_routes = [rid for kind, rid in cache.routes if kind == "kb"]
        assert "kb-1" in kb_routes
        assert "kb-2" in kb_routes

    async def test_inaccessible_kb_id_in_apps_is_dropped(self) -> None:
        """A KB ID the user cannot access must not be reclassified — it must
        be dropped during the access check, not leak into results."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["kb-not-mine"], "kb": []}
        )

        assert cache.routes == []

    async def test_only_kb_collection_no_connectors_via_apps(self) -> None:
        """The exact MCP bug scenario: user has only KB collections, MCP
        sends the KB ID in `apps` with `kb: []`. Must return KB results."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])
        provider._get_kb_virtual_ids_for_kb = AsyncMock(return_value={"vr-1": "rec-1"})

        out = await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["kb-1"], "kb": []}
        )

        assert out == {"vr-1": "rec-1"}

    async def test_kb_only_apps_filter_no_explicit_kb_key(self) -> None:
        """When `kb` key is absent entirely (not just empty), KB IDs in
        `apps` must still be reclassified."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": ["kb-1"]}
        )

        assert ("kb", "kb-1") in cache.routes

    async def test_empty_apps_filter_not_affected(self) -> None:
        """Empty `apps` with empty `kb` must still hit Scenario 3
        (search everything), unchanged by the reclassification logic."""
        cache = RecordingCache()
        provider = _provider(cache, apps=[APP_LEVEL_CONNECTOR, KB_APP])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])

        await provider.get_accessible_virtual_record_ids(
            USER, ORG, filters={"apps": [], "kb": []}
        )

        kinds = {kind for kind, _ in cache.routes}
        assert "conn-app" in {c.args[2] for c in provider._get_virtual_ids_for_connector.await_args_list}
        assert "kb" in kinds


class TestUnchangedPreconditions:
    async def test_unknown_user_returns_empty(self) -> None:
        provider = _provider(RecordingCache())
        provider.get_user_by_user_id = AsyncMock(return_value=None)

        assert await provider.get_accessible_virtual_record_ids(USER, ORG) == {}

    async def test_user_with_no_apps_still_checks_kb(self) -> None:
        cache = RecordingCache()
        provider = _provider(cache, apps=[])
        provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-1"])
        provider._get_kb_virtual_ids_for_kb = AsyncMock(return_value={"vr-1": "rec-1"})

        out = await provider.get_accessible_virtual_record_ids(USER, ORG)

        assert out == {"vr-1": "rec-1"}
