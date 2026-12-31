"""Every route that saves filters decides the next sync the same way, and Exclude Paths entries are held to git's grammar.

R3-7: ``PUT /config`` saved filters without ever setting ``pendingFullSync``, so an Exclude or Include edited there never
pruned what it dropped. R3-4: a new Exclude entry the matcher does not read as git does is refused at save; an entry
already saved keeps working.
"""

from __future__ import annotations

import copy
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

    def test_an_include_change_alone_does_not_because_each_repository_acts_on_its_own_entries(self) -> None:
        inc = lambda *e: {"filters": {"sync": {"values": {"include_paths": {"operator": "in", "value": list(e)}}}}}  # noqa: E731
        assert not code_filters_need_full_sync(inc("o/r:src/"), inc("o/r:src/", "o/r:docs/"))
        assert not code_filters_need_full_sync(inc("o/r:src/"), inc())      # the entries removed
        assert not code_filters_need_full_sync({}, inc("o/r:src/"))        # a first save of nothing but entries

    def test_an_include_change_with_a_change_of_anything_else_does(self) -> None:
        def both(include: list[str], exclude: list[str]) -> dict:
            return {"filters": {"sync": {"values": {
                "include_paths": {"operator": "in", "value": include}, "exclude_paths": {"operator": "in", "value": exclude}}}}}
        assert code_filters_need_full_sync(both(["o/r:src/"], ["a/"]), both(["o/r:src/", "o/r:docs/"], ["a/", "b/"]))
        assert code_filters_need_full_sync(both(["o/r:src/"], ["a/"]), both(["o/r:src/"], ["b/"]))      # an Exclude alone is the connector's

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


    @pytest.mark.asyncio
    async def test_creating_a_github_connector_with_a_row_the_run_would_refuse_is_refused(self) -> None:
        registry = AsyncMock()
        registry.get_connector_metadata = AsyncMock(return_value={
            "config": {"auth": {"schemas": {}}}, "scope": ["team"], "supportedAuthTypes": ["OAUTH_ADMIN_CONSENT"],
        })
        registry._normalize_connector_name = MagicMock(return_value="githubteams")
        registry._get_beta_connector_names = MagicMock(return_value=set())
        registry.create_connector_instance_on_configuration = AsyncMock(return_value={"_key": "c1"})
        container = MagicMock()
        container.logger = MagicMock(return_value=logging.getLogger("test"))
        request, _ = check_request({
            "connectorType": "GitHub Teams", "instanceName": "GH", "scope": "team", "authType": "OAUTH_ADMIN_CONSENT",
            "config": {"filters": {"sync": {"values": {"exclude_paths": {"operator": "in", "value": ["docs/"]}}}}},      # no type
        })
        request.app.container = container
        request.app.state.connector_registry = registry
        with patch(f"{_ROUTER}.check_beta_connector_access", AsyncMock()), pytest.raises(HTTPException) as refused:
            await create_connector_instance(request, graph_provider=AsyncMock())
        assert refused.value.status_code == 400 and "no operator or type" in refused.value.detail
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


@pytest.mark.parametrize("key", ["include_paths", "pinned_revisions"])
@pytest.mark.parametrize("row", [
    {"operator": "", "type": "list", "value": ["acme/app:src/"]},
    {"operator": "in", "value": ["acme/app:src/"]},
    {"operator": "contains", "type": "list", "value": ["acme/app:src/"]},
], ids=["empty-operator", "no-type", "unknown-operator"])
def test_a_code_entry_row_the_sync_would_not_read_is_refused_on_save(key: str, row: dict) -> None:
    from fastapi import HTTPException

    from app.connectors.api.router import _require_filter_sections_are_objects

    with pytest.raises(HTTPException) as caught:
        _require_filter_sections_are_objects({"sync": {"values": {key: row}}})
    assert caught.value.status_code == 400 and key in str(caught.value.detail)


def test_the_rows_the_dashboard_sends_for_unset_filters_and_set_entries_are_accepted() -> None:
    from app.connectors.api.router import _require_filter_sections_are_objects

    _require_filter_sections_are_objects({"sync": {"values": {
        "include_paths": {"operator": "in", "type": "list", "value": ["acme/app:src/"]},
        "exclude_paths": {"operator": "", "type": "list", "value": []},      # a row never configured
    }}})


_GITHUB_BAD_ROWS = {
    "no-type": ("sync", {"exclude_paths": {"operator": "in", "value": ["docs/"]}}),
    "null-row": ("sync", {"exclude_paths": None}),
    "select-with-is": ("sync", {"branch": {"operator": "is", "type": "select", "value": "main"}}),
    "date-not-a-range": ("sync", {"modified": {"operator": "is_after", "type": "datetime", "value": 1700000000000}}),
    "empty-operator-over-values": ("sync", {"repo_ids": {"operator": "", "type": "multiselect", "value": ["acme/app"]}}),
    "indexing-no-type": ("indexing", {"code_files": {"operator": "is", "value": True}}),
}
_STRICT_TYPES = ["Github", "GitHub Teams", "Box", "SharePoint Online", "Notion", "Box Personal"]


def _cfg(section: str, values: dict) -> dict:
    return {"filters": {section: {"values": values}}}


@pytest.mark.parametrize("connector_type", _STRICT_TYPES)
@pytest.mark.parametrize("shape", list(_GITHUB_BAD_ROWS))
def test_a_filter_row_the_strict_run_would_refuse_is_refused_on_save(shape: str, connector_type: str) -> None:
    """The run of these connectors reads every saved row strictly, so one such row stops every later run until it is saved again."""
    from fastapi import HTTPException

    from app.connectors.api.router import _settle_filter_rows

    section, row = _GITHUB_BAD_ROWS[shape]
    with pytest.raises(HTTPException) as caught:
        _settle_filter_rows(_cfg(section, dict(row)), {}, connector_type)
    assert caught.value.status_code == 400


@pytest.mark.parametrize("shape", list(_GITHUB_BAD_ROWS))
def test_the_same_rows_are_not_this_checks_business_on_a_connector_that_reads_leniently(shape: str) -> None:
    from app.connectors.api.router import (
        _require_filter_sections_are_objects,
        _settle_filter_rows,
    )

    section, row = _GITHUB_BAD_ROWS[shape]
    _require_filter_sections_are_objects({section: {"values": row}}, "jira")      # unchanged: only pins and Include rows are held to it
    _settle_filter_rows(_cfg(section, dict(row)), {}, "jira")


@pytest.mark.parametrize("connector_type", _STRICT_TYPES)
@pytest.mark.parametrize("shape", list(_GITHUB_BAD_ROWS))
def test_a_stored_row_the_dashboard_sends_back_unchanged_does_not_lock_the_save_and_is_not_dropped(shape: str, connector_type: str) -> None:
    """The dashboard re-sends stored rows. Refusing them would lock the connector's settings; dropping them would widen what it syncs (a Box folder row) and
    change what the save stamps. The row stays and the run keeps stopping on it until it is saved again; the start-up migration removes only a null row."""
    from app.connectors.api.router import (
        _normalize_filter_sections,
        _settle_filter_rows,
    )

    section, row = _GITHUB_BAD_ROWS[shape]
    stored = _cfg(section, dict(row))
    new = _cfg(section, dict(row))
    _normalize_filter_sections(new["filters"])      # the route does this to the request first: a boolean indexing switch gains its type and operator
    expected = copy.deepcopy(new["filters"][section]["values"])
    _settle_filter_rows(new, stored, connector_type)
    assert new["filters"][section]["values"] == expected


def test_a_legacy_row_that_the_sender_changed_is_still_refused() -> None:
    from fastapi import HTTPException

    from app.connectors.api.router import _settle_filter_rows

    stored = _cfg("sync", {"exclude_paths": {"operator": "in", "value": ["docs/"]}})
    changed = _cfg("sync", {"exclude_paths": {"operator": "in", "value": ["docs/", "lib/"]}})
    with pytest.raises(HTTPException):
        _settle_filter_rows(changed, stored, "GitHub Teams")


@pytest.mark.parametrize("key", ["include_paths", "pinned_revisions"])
def test_an_unreadable_pin_or_include_row_stays_as_stored_and_a_changed_one_is_refused(key: str) -> None:
    from fastapi import HTTPException

    from app.connectors.api.router import _settle_filter_rows

    row = {"operator": "", "type": "list", "value": ["acme/app:src/"]}
    same = _cfg("sync", {key: dict(row)})
    _settle_filter_rows(same, _cfg("sync", {key: dict(row)}), "GitHub Teams")
    assert same["filters"]["sync"]["values"][key] == row      # left: the run stops on it, which keeps a repository from widening
    with pytest.raises(HTTPException):
        _settle_filter_rows(_cfg("sync", {key: {**row, "value": ["acme/app:docs/"]}}), _cfg("sync", {key: dict(row)}), "GitHub Teams")


def test_the_rows_the_dashboard_sends_are_accepted() -> None:
    from app.connectors.api.router import (
        _require_filter_sections_are_objects,
        _settle_filter_rows,
    )

    cfg = {"filters": {
        "sync": {"values": {
            "repo_ids": {"operator": "in", "type": "multiselect", "value": ["acme/app"]},
            "exclude_paths": {"operator": "in", "type": "list", "value": ["docs/"]},
            "modified": {"operator": "is_after", "type": "datetime", "value": {"start": 1700000000000, "end": None}},
            "branch": {"operator": "in", "type": "select", "value": ["main"]},
        }},
        "indexing": {"values": {"code_files": {"operator": "is", "type": "boolean", "value": True}}},
    }}
    _require_filter_sections_are_objects(cfg["filters"], "GitHub Teams")
    before = {k: dict(v) for k, v in cfg["filters"]["sync"]["values"].items()}
    _settle_filter_rows(cfg, cfg, "GitHub Teams")
    assert cfg["filters"]["sync"]["values"] == before


@pytest.mark.asyncio
@pytest.mark.parametrize("route_name", ["update_connector_instance_filters_sync_config", "update_connector_instance_config"])
@pytest.mark.parametrize("connector_type", ["Github", "GitHub Teams"])
async def test_both_save_routes_pass_the_instance_type_to_the_row_check(route_name: str, connector_type: str) -> None:
    """Dropping the type from either call would let a personal save store a row that stops every later run."""
    from app.connectors.api import router

    inst = _instance(auth_type="NONE")
    inst["type"] = connector_type
    config_service, _, request = _put(_config("a/"), {"filters": {"sync": {"values": {"exclude_paths": {"operator": "in", "value": ["docs/"]}}}}})
    with patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1), \
         patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock, return_value=inst), \
         patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x), \
         pytest.raises(HTTPException) as refused:
        route = getattr(router, route_name)
        if route_name == "update_connector_instance_filters_sync_config":
            await route("conn1", request, graph_provider=AsyncMock())
        else:
            await route("conn1", request)
    assert refused.value.status_code == 400 and "no operator or type" in refused.value.detail
    config_service.set_config.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("route_name", ["update_connector_instance_filters_sync_config", "update_connector_instance_config"])
@pytest.mark.parametrize(("connector_type", "section", "row"), [
    ("Notion", "indexing", {"pages": {"operator": "", "type": "boolean", "value": False}}),      # without operator and type the save fills them in
    ("Box Personal", "sync", {"folder_ids": {"operator": "in", "value": ["1"]}}),
])
async def test_both_save_routes_refuse_a_row_the_run_of_a_later_strict_reader_would_refuse(
    route_name: str, connector_type: str, section: str, row: dict,
) -> None:
    from app.connectors.api import router

    inst = _instance(auth_type="NONE")
    inst["type"] = connector_type
    config_service, _, request = _put(_config("a/"), {"filters": {section: {"values": row}}})
    with patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1), \
         patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock, return_value=inst), \
         patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x), \
         pytest.raises(HTTPException) as refused:
        route = getattr(router, route_name)
        if route_name == "update_connector_instance_config":
            await route("conn1", request, graph_provider=AsyncMock())
        else:
            await route("conn1", request)
    assert refused.value.status_code == 400 and next(iter(row)) in str(refused.value.detail)
    config_service.set_config.assert_not_awaited()


def _strict_readers() -> dict[str, dict]:
    """``{registered name: metadata}`` of the connectors whose source calls ``load_connector_filters(..., strict=True)``. The names come from the registered
    classes, not the text: a decorator given a constant (``ConnectorBuilder(CONNECTOR_NAME)``) names no connector in the source."""
    import importlib
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]
    readers: dict[str, dict] = {}
    for path in (root / "app" / "connectors" / "sources").rglob("*.py"):
        if not re.search(r"load_connector_filters\([^)]*strict=True", path.read_text(encoding="utf-8"), re.DOTALL):
            continue
        name = ".".join(path.relative_to(root).with_suffix("").parts)
        found = {
            value._connector_metadata["name"]: value._connector_metadata
            for value in vars(importlib.import_module(name)).values()
            if isinstance(value, type) and value.__module__ == name and getattr(value, "_connector_metadata", None)
        }
        assert found, f"{name} reads its filters strictly but registers no connector: name its connector here"
        readers.update(found)
    return readers


def test_every_connector_whose_run_reads_its_filters_strictly_is_held_to_the_row_check_on_save() -> None:
    """A name that is not registered (``GitHub`` for ``Github``) or a connector left out lets a row be saved that stops every later run."""
    from app.connectors.api.router import _STRICT_FILTER_CONNECTORS

    strict_readers = set(_strict_readers())
    assert strict_readers, "no source reads its filters strictly: the scan found nothing"
    assert strict_readers == set(_STRICT_FILTER_CONNECTORS)


def _declared_filter_fields() -> dict[str, dict[str, list[dict]]]:
    """``{connector name: {section: its declared filter fields}}`` for each connector that reads its filters strictly, from the registered metadata."""
    return {
        name: {sec: meta["config"]["filters"].get(sec, {}).get("schema", {}).get("fields", []) for sec in ("sync", "indexing")}
        for name, meta in _strict_readers().items()
    }


def _dashboard_rows(field: dict) -> list[dict]:
    """The rows the dashboard sends for one declared field: each operator it offers with the value shape of its type, and the row of a field left unset."""
    kind = field.get("filterType")
    operators = field.get("operators") or ([field["defaultOperator"]] if field.get("defaultOperator") else [])
    samples = {
        "list": [["x"]], "multiselect": [["pdf"]], "select": [["x"]], "boolean": [True],
        "datetime": [None, {"start": 1700000000000, "end": None}, {"start": 1700000000000, "end": 1700086400000}, {"start": None, "end": None}],
    }[kind]
    rows = [{"operator": op, "type": kind, "value": value} for op in operators for value in samples]
    rows.append({"operator": "", "type": kind, "value": {"start": None, "end": None} if kind == "datetime" else ([] if kind != "boolean" else None)})
    return rows


@pytest.mark.parametrize("name", sorted(_declared_filter_fields()))
def test_every_row_the_dashboard_sends_for_a_declared_filter_is_one_the_strict_read_takes(name: str) -> None:
    """Box and SharePoint Online were added to the save check with GitHub: nothing their dashboard sends may be refused."""
    from app.connectors.api.router import _settle_filter_rows

    declared = _declared_filter_fields()[name]
    section = "indexing" if name == "Notion" else "sync"      # Notion has indexing filters only
    assert declared[section], f"{name} declares no {section} filters: the registered metadata was not found"
    for section, fields in declared.items():
        for field in fields:
            for row in _dashboard_rows(field):
                config = {"filters": {section: {"values": {field["name"]: dict(row)}}}}
                try:
                    _settle_filter_rows(config, {}, name)
                except HTTPException as refused:
                    raise AssertionError(f"{name} {section}.{field['name']} {row!r} is refused: {refused.detail}") from refused
                assert field["name"] in config["filters"][section]["values"] or row["operator"] == "", "a readable row was dropped"


class TestTheRowsTheMigrationMovedStayWhereTheyAre:
    """``legacyIgnoredFilters`` is read by nothing: a save keeps it, and the response carries it for the dashboard, which reads only auth, sync and filters."""

    @pytest.mark.asyncio
    @patch(f"{_ROUTER}.get_epoch_timestamp_in_ms", return_value=1)
    @patch(f"{_ROUTER}.get_validated_connector_instance", new_callable=AsyncMock)
    @pytest.mark.parametrize("route_name", ["update_connector_instance_filters_sync_config", "update_connector_instance_config"])
    async def test_a_save_keeps_the_field(self, mock_get_inst: AsyncMock, _ts: object, route_name: str) -> None:
        from app.connectors.api import router
        from app.connectors.core.registry.strict_filter_rows import LEGACY_FIELD

        inst = _instance(auth_type="NONE")
        inst["type"] = "GitHub Teams"
        mock_get_inst.return_value = inst
        moved = {"sync": {"exclude_paths": {"operator": "not_in", "value": ["docs/"]}}}
        typed = {"values": {"exclude_paths": {"operator": "in", "type": "list", "value": ["web_tests"]}}}
        existing = {"auth": {"connectorScope": "personal"}, "filters": {"sync": {"values": {}}}, LEGACY_FIELD: moved}
        config_service, _, request = _put(existing, {"filters": {"sync": typed}})
        route = getattr(router, route_name)
        with patch(f"{_ROUTER}._trim_connector_config", side_effect=lambda x: x):
            if route_name == "update_connector_instance_filters_sync_config":
                await route("conn1", request, graph_provider=AsyncMock())
            else:
                await route("conn1", request)
        assert config_service.set_config.await_args.args[1][LEGACY_FIELD] == moved


class TestCycle84:
    @pytest.mark.parametrize("connector_type", _STRICT_TYPES)
    def test_a_save_that_started_before_the_migration_cannot_put_a_refused_row_back(self, connector_type: str) -> None:
        """The form was read before the migration moved the row out; the store now holds none, so the row the form carries is new, and a new bad row is a 400."""
        from fastapi import HTTPException

        from app.connectors.api.router import _settle_filter_rows

        stale_row = {"operator": "in", "value": ["docs/"]}      # no type
        after_migration = _cfg("sync", {})      # the row is gone from the active filters
        with pytest.raises(HTTPException) as refused:
            _settle_filter_rows(_cfg("sync", {"exclude_paths": dict(stale_row)}), after_migration, connector_type)
        assert refused.value.status_code == 400

    @pytest.mark.parametrize("connector_type", _STRICT_TYPES)
    def test_an_untouched_stored_row_that_holds_whitespace_is_not_refused_after_the_request_was_trimmed(self, connector_type: str) -> None:
        """The routes trim the request before they compare it with the stored row: the stored row is trimmed the same way for the comparison."""
        from app.connectors.api.router import (
            _settle_filter_rows,
            _trim_connector_config,
        )

        stored_row = {"operator": "in", "value": ["pdf "]}      # no type, and whitespace in a value
        stored = _cfg("sync", {"file_extensions": dict(stored_row)})
        request = _trim_connector_config(_cfg("sync", {"file_extensions": dict(stored_row)}))      # what the route hands over
        assert request["filters"]["sync"]["values"]["file_extensions"]["value"] == ["pdf"]
        _settle_filter_rows(request, stored, connector_type)      # no 400
        assert request["filters"]["sync"]["values"]["file_extensions"]["value"] == ["pdf"]

    @pytest.mark.parametrize("connector_type", _STRICT_TYPES)
    def test_a_changed_row_that_holds_whitespace_is_still_refused(self, connector_type: str) -> None:
        from fastapi import HTTPException

        from app.connectors.api.router import (
            _settle_filter_rows,
            _trim_connector_config,
        )

        stored = _cfg("sync", {"file_extensions": {"operator": "in", "value": ["pdf "]}})
        request = _trim_connector_config(_cfg("sync", {"file_extensions": {"operator": "in", "value": ["pdf ", "doc"]}}))
        with pytest.raises(HTTPException):
            _settle_filter_rows(request, stored, connector_type)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("module_name", ["github", "github_teams"])
    async def test_the_error_that_stops_a_run_on_an_unreadable_row_names_the_row_and_says_what_to_do(self, module_name: str) -> None:
        import importlib

        from app.connectors.core.registry.filters import FilterSettingsUnavailableError

        module = importlib.import_module(f"app.connectors.sources.{module_name}.connector")
        cls = module.GithubConnector if module_name == "github" else module.GitHubTeamsConnector
        c = MagicMock()
        c.repos.timestamps.cancel = AsyncMock()
        c.runtime.refresh_token_if_needed = AsyncMock()
        c.runtime.log_rate_budget = AsyncMock()
        c.drop_authenticator_link_if_listed = AsyncMock()
        c.data_entities_processor.withdraw_team_app_edge = AsyncMock()
        refusal = FilterSettingsUnavailableError("The saved filter 'include_paths' has no operator or type")
        with patch.object(module, "load_connector_filters", AsyncMock(side_effect=refusal)), pytest.raises(FilterSettingsUnavailableError) as stopped:
            await cls.run_sync(c)
        message = str(stopped.value)
        assert "include_paths" in message and "correct or remove that row" in message and '"in"' in message
        assert "docs/" not in message      # a name and a remedy, never a value


@pytest.mark.parametrize("connector_type", _STRICT_TYPES)
def test_an_indexing_switch_sent_without_type_and_operator_is_normalized_before_the_strict_row_check(connector_type: str) -> None:
    """``_normalize_filter_sections`` stores a boolean indexing switch with ``boolean`` / ``is`` first; the strict row check then judges the stored shape, so the save goes through."""
    from app.connectors.api.router import (
        _normalize_filter_sections,
        _require_filter_sections_are_objects,
        _settle_filter_rows,
    )

    body = {"indexing": {"values": {"code_files": {"value": True}}}}
    _require_filter_sections_are_objects(body, connector_type)
    _normalize_filter_sections(body)
    config = {"filters": body}
    _settle_filter_rows(config, {}, connector_type)
    assert config["filters"]["indexing"]["values"]["code_files"] == {"value": True, "type": "boolean", "operator": "is"}


@pytest.mark.parametrize(
    ("connector_type", "section", "key", "stored_row"),
    [
        ("GitHub Teams", "indexing", "pinned_revisions", {"operator": "bogus", "value": True}),      # normalizing adds the type; the operator keeps it refused
        ("Box", "indexing", "enable_manual_sync", {"operator": "bogus", "value": True}),
        ("Github", "indexing", "code_files", {"operator": "equals", "value": False}),
    ],
    ids=["teams-pinned-revisions-in-indexing", "box-bogus-operator", "github-wrong-type"],
)
def test_a_stored_refused_row_the_dashboard_sends_back_is_not_refused_after_the_request_was_normalized(
    connector_type: str, section: str, key: str, stored_row: dict,
) -> None:
    """The route normalizes the request before the check; the stored row is normalized the same way for the identity comparison."""
    from app.connectors.api.router import (
        _normalize_filter_sections,
        _settle_filter_rows,
    )

    stored = {"filters": {section: {"values": {key: dict(stored_row)}}}}
    request = copy.deepcopy(stored)
    _normalize_filter_sections(request["filters"])      # what the route did to the request
    _settle_filter_rows(request, stored, connector_type)      # no 400: the stored row, normalized, is the request's row


def _stored_with(indexing_row: dict) -> dict:
    return {
        "sync": {"values": {"exclude_paths": {"operator": "in", "type": "list", "value": ["docs/"]}, "branch": {"operator": "in ", "type": "select", "value": ["main"]}}},
        "indexing": {"values": {"enable_manual_sync": indexing_row}},
    }


#: A stored indexing row each of these refuses until it is trimmed and normalized, as the route does to the request.
_STORED_INDEXING_ROWS = {
    "typeless": {"operator": "is", "value": True},
    "typeless-with-whitespace": {"operator": "bogus ", "value": True},
    "padded-type-and-no-operator": {"value": True, "type": "boolean "},
}
_SAVES = ["sync-only", "indexing-only", "top-level-sync"]


def _the_route_s_merge(stored_config: dict, save: str) -> dict:
    """What the filters-sync and PUT-config routes hand to ``_settle_filter_rows``: the request trimmed and normalized, merged into the stored config
    (a section not sent stays as stored, raw). A top-level ``sync`` save sends no filters at all."""
    from app.connectors.api.router import (
        _normalize_filter_sections,
        _trim_connector_config,
    )

    if save == "top-level-sync":
        body: dict = {"sync": {"selectedStrategy": "MANUAL"}}
    elif save == "sync-only":
        body = {"filters": {"sync": {"values": {"exclude_paths": {"operator": "in", "type": "list", "value": ["docs/", "lib/"]}, "branch": {"operator": "in ", "type": "select", "value": ["main"]}}}}}
    else:
        body = {"filters": {"indexing": {"values": {"enable_manual_sync": copy.deepcopy(stored_config["indexing"]["values"]["enable_manual_sync"])}}}}
    body = _trim_connector_config(body)
    _normalize_filter_sections(body.get("filters"))
    return {"filters": {**copy.deepcopy(stored_config), **copy.deepcopy(body.get("filters") or {})}}


@pytest.mark.parametrize("connector_type", ["GitHub Teams", "Box", "Github", "SharePoint Online"])
@pytest.mark.parametrize("save", _SAVES)
@pytest.mark.parametrize("row_name", list(_STORED_INDEXING_ROWS))
def test_a_stored_refused_indexing_row_is_not_refused_on_a_save_that_leaves_it_alone_or_sends_it_back(connector_type: str, save: str, row_name: str) -> None:
    """A section the request did not send keeps its stored rows raw, a section it sent was trimmed and normalized: both sides of the identity check are trimmed
    first and normalized second (a padded ``type`` is only a ``boolean`` once trimmed), so a stored row the save did not change is never refused."""
    from app.connectors.api.router import _settle_filter_rows

    stored_config = _stored_with(copy.deepcopy(_STORED_INDEXING_ROWS[row_name]))
    merged = _the_route_s_merge(stored_config, save)
    _settle_filter_rows(merged, {"filters": copy.deepcopy(stored_config)}, connector_type)      # no 400


@pytest.mark.parametrize("connector_type", ["GitHub Teams", "Box", "Github", "SharePoint Online"])
def test_a_changed_indexing_row_is_still_refused(connector_type: str) -> None:
    from fastapi import HTTPException

    from app.connectors.api.router import _settle_filter_rows

    stored_config = _stored_with({"operator": "bogus ", "value": True})
    merged = _the_route_s_merge(stored_config, "indexing-only")
    merged["filters"]["indexing"]["values"]["enable_manual_sync"]["operator"] = "worse"
    with pytest.raises(HTTPException):
        _settle_filter_rows(merged, {"filters": stored_config}, connector_type)
