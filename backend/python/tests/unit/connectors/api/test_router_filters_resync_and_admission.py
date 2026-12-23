"""Every route that saves filters decides the next sync the same way, and Exclude Paths entries are held to git's grammar.

R3-7: ``PUT /config`` saved filters without ever setting ``pendingFullSync``, so an Exclude or Include edited there never
pruned what it dropped. R3-4: a new Exclude entry the matcher does not read as git does is refused at save; an entry
already saved keeps working.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    _validate_sync_filter_selections,
    create_connector_instance,
    update_connector_instance_config,
    update_connector_instance_filters_sync_config,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.registry.code_indexing_flags import (
    code_filters_need_full_sync,
    exclude_path_problems,
)
from app.connectors.core.registry.filters import SyncFilterKey
from tests.unit.connectors.api.test_router_auth_save_rules import check_request
from tests.unit.connectors.api.test_router_update_config import (
    _build_config_service,
    _build_connector_registry,
    _build_container,
    _instance,
    _mock_request,
)

_ROUTER = "app.connectors.api.router"
_KEY = SyncFilterKey.EXCLUDE_PATHS.value


def _values(*entries: str) -> dict:
    return {"values": {_KEY: {"operator": "in", "value": list(entries)}}}


def _indexing(**switches: bool) -> dict:
    return {"values": {k: {"operator": "is", "type": "boolean", "value": v} for k, v in switches.items()}}


def _config(*entries: str, indexing: dict | None = None) -> dict:
    return {"auth": {"connectorScope": "personal"}, "filters": {"sync": _values(*entries), "indexing": indexing or {}}}


class TestOneRuleForTheNextSync:
    def test_a_changed_exclude_list_needs_a_full_sync(self) -> None:
        assert code_filters_need_full_sync(_config("a/"), _config("a/", "b/"))

    def test_the_same_filters_do_not(self) -> None:
        assert not code_filters_need_full_sync(_config("a/"), _config("a/"))

    def test_the_first_save_of_sync_filters_does(self) -> None:
        assert code_filters_need_full_sync({}, _config("a/"))

    def test_a_branch_change_alone_does_not(self) -> None:
        old = {"filters": {"sync": {"values": {"branch": {"value": ["a"]}}}}}
        new = {"filters": {"sync": {"values": {"branch": {"value": ["b"]}}}}}
        assert not code_filters_need_full_sync(old, new)

    def test_a_pin_change_alone_does_not_and_a_first_save_of_only_pins_does_not(self) -> None:
        pins = lambda *e: {"filters": {"sync": {"values": {"pinned_revisions": {"operator": "in", "value": list(e)}}}}}  # noqa: E731
        assert not code_filters_need_full_sync(pins("o/r@v1"), pins("o/r@v2"))
        assert not code_filters_need_full_sync({}, pins("o/r@v1"))
        assert code_filters_need_full_sync({}, {"filters": {"sync": _values("a/")}})

    def test_an_include_change_does(self) -> None:
        inc = lambda *e: {"filters": {"sync": {"values": {"include_paths": {"operator": "in", "value": list(e)}}}}}  # noqa: E731
        assert code_filters_need_full_sync(inc("o/r:src/"), inc("o/r:src/", "o/r:docs/"))

    def test_a_code_indexing_switch_does(self) -> None:
        # The payload a save stores: ``filters.indexing.values.<key>`` holds the operator, the type and the value.
        old = {"filters": {"sync": _values("a/"), "indexing": _indexing(test_files=False)}}
        new = {"filters": {"sync": _values("a/"), "indexing": _indexing(test_files=True)}}
        assert code_filters_need_full_sync(old, new)
        assert code_filters_need_full_sync(new, old)

    def test_switching_code_files_off_does(self) -> None:
        assert code_filters_need_full_sync(_config("a/", indexing=_indexing(code_files=True)), _config("a/", indexing=_indexing(code_files=False)))

    def test_a_row_and_the_default_it_stands_for_are_the_same_setting(self) -> None:
        # Code files are on, test files off, when a row is absent.
        assert not code_filters_need_full_sync(_config("a/"), _config("a/", indexing=_indexing(code_files=True, test_files=False)))
        assert not code_filters_need_full_sync(_config("a/", indexing=_indexing(test_files=True)), _config("a/", indexing=_indexing(test_files=True)))


def _put(existing: dict, body: dict) -> tuple[AsyncMock, AsyncMock, MagicMock]:
    config_service = _build_config_service(existing_config=existing)
    registry = _build_connector_registry()
    request = _mock_request(container=_build_container(config_service), connector_registry=registry, is_admin=True, body=body)
    return config_service, registry, request


class TestPutConfigSetsPendingFullSync:
    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_a_changed_filter_marks_the_next_sync_full(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        _, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "web_tests")}})
        await update_connector_instance_config("conn1", request)
        assert registry.update_connector_instance.call_args_list[0].kwargs["updates"][ConnectorStateKeys.PENDING_FULL_SYNC] is True

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_the_same_filters_sent_back_do_not(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        _, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/")}})
        await update_connector_instance_config("conn1", request)
        assert ConnectorStateKeys.PENDING_FULL_SYNC not in registry.update_connector_instance.call_args.kwargs["updates"]


class TestExcludeEntriesAreAdmittedAtSave:
    def test_a_new_entry_outside_the_grammar_is_named(self) -> None:
        problems = exclude_path_problems(_values("ok/", "a\\*b", "[é]")["values"], {})
        assert len(problems) == 1 and repr("a\\*b") in problems[0] and "[é]" in problems[0] and "ok/" not in problems[0]

    def test_an_entry_sent_as_an_object_is_judged_and_compared_by_its_id(self) -> None:
        sent = {_KEY: {"operator": "in", "value": [{"id": "!keep.txt", "label": "Keep"}, {"id": "ok/", "label": "ok"}]}}
        assert "!keep.txt" in exclude_path_problems(sent, {})[0]
        # The same entry as a plain string is judged the same, and one already saved (in either form) is not judged again.
        assert exclude_path_problems({_KEY: {"value": ["!keep.txt"]}}, {})
        assert exclude_path_problems(sent, {_KEY: {"value": ["!keep.txt", "ok/"]}}) == []
        assert exclude_path_problems({_KEY: {"value": ["!keep.txt"]}}, sent) == []

    def test_an_entry_already_saved_keeps_working(self) -> None:
        saved = _values("a[[:digit:]]b")["values"]
        assert exclude_path_problems(saved, saved) == []

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_the_save_route_refuses_it_with_a_400(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        config_service, _, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "[z-a]")}})
        with pytest.raises(HTTPException) as refused:
            await update_connector_instance_config("conn1", request)
        assert refused.value.status_code == 400 and "[z-a]" in refused.value.detail
        config_service.set_config.assert_not_awaited()


class TestTheOtherWaysToSaveAFilter:
    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_filters_sync_marks_the_next_sync_full_like_put_config(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        """both routes decide the same, so each is tested."""
        mock_get_inst.return_value = _instance(auth_type="NONE")
        config_service, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "web_tests")}})
        with patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x):
            await update_connector_instance_filters_sync_config("conn1", request, graph_provider=AsyncMock())
        assert registry.update_connector_instance.call_args_list[0].kwargs["updates"][ConnectorStateKeys.PENDING_FULL_SYNC] is True

    def test_the_first_save_of_sync_filters_needs_a_full_sync(self) -> None:
        assert code_filters_need_full_sync({}, {"filters": {"sync": _values("a/")}})
        assert code_filters_need_full_sync({"auth": {}}, {"filters": {"sync": {"values": {}}}})

    @pytest.mark.asyncio
    async def test_an_unknown_connector_type_is_still_held_to_the_exclude_rules(self) -> None:
        """no metadata is no reason to store a pattern git reads differently."""
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value=None)
        bad = {"filters": {"sync": _values("fine/", "a\\b")}}
        with pytest.raises(HTTPException) as refused:
            await _validate_sync_filter_selections(registry, "Nothing", bad, "saving", stored_sync_values={}, new_folder_rules=True)
        assert refused.value.status_code == 400 and "a\\\\b" in refused.value.detail
        await _validate_sync_filter_selections(registry, "Nothing", {"filters": {"sync": _values("fine/")}}, "saving", new_folder_rules=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("declared", [[], ["include_paths"], None], ids=["no-fields", "only-include", "unknown-type"])
    async def test_pinned_revisions_and_include_paths_are_refused_on_a_connector_that_does_not_declare_them(self, declared: list | None) -> None:
        """Another connector type has no repository to look up: a 400, not an error from the lookup."""
        registry = AsyncMock()
        meta = None if declared is None else {"config": {"filters": {"sync": {"schema": {"fields": [{"name": n} for n in declared]}}}}}
        registry.get_connector_metadata = AsyncMock(return_value=meta)
        values = {SyncFilterKey.INCLUDE_PATHS.value: {"operator": "in", "value": ["o/r:src/"]}}
        with pytest.raises(HTTPException) as refused:
            await _validate_sync_filter_selections(
                registry, "Other", {"filters": {"sync": {"values": values}}}, "saving", stored_sync_values={}, new_folder_rules=True,
            )
        assert refused.value.status_code == 400 and "not available for this connector" in refused.value.detail

    @pytest.mark.asyncio
    async def test_a_connector_that_declares_both_filters_accepts_them_and_a_saved_entry_never_blocks_a_save(self) -> None:
        registry = AsyncMock()
        fields = [{"name": SyncFilterKey.PINNED_REVISIONS.value}, {"name": SyncFilterKey.INCLUDE_PATHS.value}]
        registry.get_connector_metadata = AsyncMock(return_value={"config": {"filters": {"sync": {"schema": {"fields": fields}}}}})
        values = {SyncFilterKey.INCLUDE_PATHS.value: {"operator": "in", "type": "list", "value": ["o/r:src/"]}}
        await _validate_sync_filter_selections(
            registry, "GitHub Teams", {"filters": {"sync": {"values": values}}}, "saving", stored_sync_values={}, new_folder_rules=True,
        )
        # an entry that is already stored is not "added": a connector that dropped the filter later still saves its other changes
        registry.get_connector_metadata = AsyncMock(return_value={"config": {"filters": {"sync": {"schema": {"fields": []}}}}})
        await _validate_sync_filter_selections(
            registry, "Old", {"filters": {"sync": {"values": values}}}, "saving", stored_sync_values=values, new_folder_rules=True,
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("connector_type", "accepted"), [("GitLab", True), ("GitLab Personal", True), ("GitHub Teams", False)])
    async def test_a_subgroup_project_path_is_an_entry_only_for_gitlab(self, connector_type: str, accepted: bool) -> None:
        registry = AsyncMock()
        from app.connectors.sources.github.connector import GithubConnector
        from app.connectors.sources.gitlab.connector import GitLabConnector
        from app.connectors.sources.gitlab_personal.connector import (
            GitLabPersonalConnector,
        )

        real = {"GitHub Teams": GithubConnector, "GitLab": GitLabConnector, "GitLab Personal": GitLabPersonalConnector}[connector_type]
        registry.get_connector_metadata = AsyncMock(return_value=real._connector_metadata)  # the real schema, not a stand-in
        required = {f["name"]: {"operator": "in", "type": f["filterType"], "value": ["1"]} for f in real._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"] if f.get("required")}
        values = {**required, SyncFilterKey.PINNED_REVISIONS.value: {"operator": "in", "type": "list", "value": ["grp/sub/proj@v1"]}}
        save = _validate_sync_filter_selections(
            registry, connector_type, {"filters": {"sync": {"values": values}}}, "saving", stored_sync_values={}, new_folder_rules=True,
        )
        if accepted:
            await save
        else:
            with pytest.raises(HTTPException) as refused:
                await save
            assert refused.value.status_code == 400 and "expected `owner/repo`" in refused.value.detail

    @pytest.mark.asyncio
    async def test_creating_a_connector_with_a_bad_exclude_is_refused_before_it_exists(self) -> None:
        """the create route stores filters too."""
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value={
            "config": {"auth": {"schemas": {}}}, "scope": ["team"], "supportedAuthTypes": ["OAUTH_ADMIN_CONSENT"],
        })
        registry._normalize_connector_name = MagicMock(return_value="onedrive")
        registry._get_beta_connector_names = MagicMock(return_value=set())
        registry.create_connector_instance_on_configuration = AsyncMock(return_value={"_key": "c1"})
        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("test"))
        request, _ = check_request({
            "connectorType": "OneDrive", "instanceName": "OneDrive", "scope": "team", "authType": "OAUTH_ADMIN_CONSENT",
            "config": {"filters": {"sync": _values("a[[:digit:]]b")}},
        })
        request.app.container = container
        request.app.state.connector_registry = registry
        with patch(f"{_ROUTER}.check_beta_connector_access", AsyncMock()), pytest.raises(HTTPException) as refused:
            await create_connector_instance(request, graph_provider=AsyncMock())
        assert refused.value.status_code == 400 and "a[[:digit:]]b" in refused.value.detail
        registry.create_connector_instance_on_configuration.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", [SyncFilterKey.PINNED_REVISIONS.value, SyncFilterKey.INCLUDE_PATHS.value])
    async def test_creating_a_connector_with_a_typed_pin_or_include_entry_is_refused_because_nothing_can_look_it_up(self, key: str) -> None:
        """A new connector is not signed in: an entry would be stored as typed, with an id the client wrote, and never checked again."""
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value={
            "config": {"auth": {"schemas": {}}}, "scope": ["team"], "supportedAuthTypes": ["OAUTH_ADMIN_CONSENT"],
        })
        registry._normalize_connector_name = MagicMock(return_value="onedrive")
        registry._get_beta_connector_names = MagicMock(return_value=set())
        registry.create_connector_instance_on_configuration = AsyncMock(return_value={"_key": "c1"})
        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("test"))
        entry = "other/name#4242@" + "a" * 40 if key == SyncFilterKey.PINNED_REVISIONS.value else "other/name#4242:src/"
        request, _ = check_request({
            "connectorType": "OneDrive", "instanceName": "OneDrive", "scope": "team", "authType": "OAUTH_ADMIN_CONSENT",
            "config": {"filters": {"sync": {"values": {key: {"operator": "in", "value": [entry]}}}}},
        })
        request.app.container = container
        request.app.state.connector_registry = registry
        with patch(f"{_ROUTER}.check_beta_connector_access", AsyncMock()), pytest.raises(HTTPException) as refused:
            await create_connector_instance(request, graph_provider=AsyncMock())
        assert refused.value.status_code == 400 and "sign in" in refused.value.detail.lower()
        registry.create_connector_instance_on_configuration.assert_not_awaited()


class TestTheFullSyncOwedSurvivesAFailedWrite:
    """The marker is written before the filters, so a refused save leaves the change visible to the retry (nothing is stored without its sync)."""

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_put_config_refuses_the_save_when_the_marker_cannot_be_written(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        config_service, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "web_tests")}})
        registry.update_connector_instance = AsyncMock(return_value=None)
        with pytest.raises(HTTPException) as refused:
            await update_connector_instance_config("conn1", request)
        assert refused.value.status_code == 404
        config_service.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_filters_sync_refuses_the_save_when_the_marker_cannot_be_written(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        config_service, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "web_tests")}})
        registry.update_connector_instance = AsyncMock(return_value=None)
        with patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x), pytest.raises(HTTPException) as refused:
            await update_connector_instance_filters_sync_config("conn1", request, graph_provider=AsyncMock())
        assert refused.value.status_code == 404
        config_service.set_config.assert_not_awaited()

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    async def test_the_marker_is_written_before_the_configuration(self, mock_get_inst: AsyncMock, _ts: object) -> None:
        mock_get_inst.return_value = _instance(auth_type="NONE")
        config_service, registry, request = _put(_config("a/"), {"filters": {"sync": _values("a/", "web_tests")}})
        order: list[str] = []
        registry.update_connector_instance.side_effect = lambda **kw: order.append("registry") or {"_key": "conn1"}
        config_service.set_config.side_effect = lambda *a, **kw: order.append("config") or True
        await update_connector_instance_config("conn1", request)
        assert order[0:2] == ["registry", "config"]
        assert registry.update_connector_instance.call_args_list[0].kwargs["updates"] == {ConnectorStateKeys.PENDING_FULL_SYNC: True}
