"""Unit tests for gitlab ProjectsSync and module-level namespace helpers.

Covers:
- _namespace_full_path, _namespace_is_group, _namespace_under_any_prefix,
  _longest_matching_group_path: pure static helpers
- _resolve_projects_with_filters: PROJECT_IDS IN, GROUP_IDS IN, NOT_IN, unscoped
- _sync_projects: error isolation — one project failure does not abort others
- _create_permission_from_principal: user found, user missing + pseudo-group
- _transform_restrictions_to_permissions: wires through to _create_permission
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.gitlab.projects import (
    PrincipalLookupError,
    ProjectsSync,
    _longest_matching_group_path,
    _namespace_full_path,
    _namespace_is_group,
    _namespace_under_any_prefix,
)
from app.models.entities import AppUserGroup
from tests.unit.connectors.core.test_has_stored_permissions import processor_over
from tests.unit.connectors.core.test_note_kept_user_group import CopiesStore

from app.connectors.sources.gitlab_personal.connector import GitLabPersonalProjectsSync

from .conftest import failed_res, make_mock_connector, paged_res

GROUPS = CollectionNames.GROUPS.value

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Project factory helpers
# ---------------------------------------------------------------------------

def _project(pid: int, path: str, ns_kind: str = "group", ns_path: str | None = None) -> MagicMock:
    p = MagicMock()
    p.id = pid
    p.path_with_namespace = path
    p.default_branch = "main"
    ns = MagicMock()
    ns.kind = ns_kind
    ns.full_path = ns_path or path.rsplit("/", 1)[0]
    p.namespace = ns
    return p


def _member(uid: int = 1, access_level: int = 40) -> MagicMock:
    m = MagicMock()
    m.id = uid
    m.access_level = access_level
    return m


def _make_sync_filter(op: str, values: list) -> MagicMock:
    f = MagicMock()
    f.is_empty.return_value = not values
    f.operator = op
    f.value = values
    return f


# ===========================================================================
# Static helper tests
# ===========================================================================


class TestNamespaceFullPath:
    def test_returns_full_path_from_namespace(self) -> None:
        p = _project(1, "eng/proj", ns_path="eng")
        assert _namespace_full_path(p) == "eng"

    def test_returns_none_when_no_namespace(self) -> None:
        p = MagicMock()
        p.namespace = None
        assert _namespace_full_path(p) is None

    def test_returns_none_when_no_full_path(self) -> None:
        p = MagicMock()
        p.namespace = MagicMock()
        p.namespace.full_path = None
        assert _namespace_full_path(p) is None

    def test_dict_namespace(self) -> None:
        p = MagicMock()
        p.namespace = {"full_path": "my-org"}
        assert _namespace_full_path(p) == "my-org"


class TestNamespaceIsGroup:
    def test_group_kind_returns_true(self) -> None:
        p = _project(1, "eng/proj", ns_kind="group")
        assert _namespace_is_group(p) is True

    def test_user_kind_returns_false(self) -> None:
        p = _project(1, "user/proj", ns_kind="user")
        assert _namespace_is_group(p) is False

    def test_no_namespace_returns_false(self) -> None:
        p = MagicMock()
        p.namespace = None
        assert _namespace_is_group(p) is False


class TestNamespaceUnderAnyPrefix:
    def test_exact_match(self) -> None:
        assert _namespace_under_any_prefix("eng", ["eng"]) is True

    def test_child_match(self) -> None:
        assert _namespace_under_any_prefix("eng/backend", ["eng"]) is True

    def test_no_match(self) -> None:
        assert _namespace_under_any_prefix("other", ["eng"]) is False

    def test_none_namespace(self) -> None:
        assert _namespace_under_any_prefix(None, ["eng"]) is False

    def test_partial_prefix_no_match(self) -> None:
        # "engineering" should NOT match prefix "eng" (no trailing slash boundary)
        assert _namespace_under_any_prefix("engineering", ["eng"]) is False


class TestLongestMatchingGroupPath:
    def test_returns_longest_matching_prefix(self) -> None:
        result = _longest_matching_group_path("eng/backend/api", ["eng", "eng/backend"])
        assert result == "eng/backend"

    def test_no_match_returns_none(self) -> None:
        assert _longest_matching_group_path("other/team", ["eng"]) is None

    def test_empty_inputs(self) -> None:
        assert _longest_matching_group_path(None, ["eng"]) is None
        assert _longest_matching_group_path("eng", []) is None


# ===========================================================================
# _resolve_projects_with_filters
# ===========================================================================


class TestResolveProjectsWithFilters:
    async def test_project_ids_in_fetches_specific_projects(self) -> None:
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        proj_filter = _make_sync_filter("in", ["eng/proj-a"])
        c.sync_filters = {SyncFilterKey.PROJECT_IDS: proj_filter}
        c.data_source = MagicMock()

        proj = _project(1, "eng/proj-a")
        res = MagicMock(success=True, data=proj, error=None)
        c.runtime.ds_call = AsyncMock(return_value=res)

        projects_sync = ProjectsSync(c)
        projects_sync._build_included_group_hierarchy = AsyncMock(return_value=[])

        result = await projects_sync._resolve_projects_with_filters()
        assert len(result) == 1

    @pytest.mark.parametrize("sync_class", [ProjectsSync, GitLabPersonalProjectsSync])
    async def test_a_project_or_group_gitlab_will_not_list_is_a_warning(self, sync_class) -> None:
        """The run ends incomplete and that line decides when it alerts: the listing failure itself is a WARNING."""
        from app.connectors.core.registry.filters import SyncFilterKey

        for key, value in ((SyncFilterKey.PROJECT_IDS, "eng/gone"), (SyncFilterKey.GROUP_IDS, "eng")):
            c = make_mock_connector()
            c.sync_filters = {key: _make_sync_filter("in", [value])}
            c.data_source = MagicMock()
            c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=False, data=None, error="403 Forbidden", status_code=403))
            c.runtime.paged_list = AsyncMock(return_value=MagicMock(success=False, data=None, error="503", status_code=503))
            c.removed_projects.moved_or_remove = AsyncMock(return_value=None)
            projects_sync = sync_class(c)
            projects_sync._build_included_group_hierarchy = AsyncMock(return_value=[])

            assert await projects_sync._resolve_projects_with_filters() == []
            projects_sync.logger.error.assert_not_called()
            projects_sync.logger.warning.assert_called()

    async def test_group_ids_in_expands_to_projects(self) -> None:
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        grp_filter = _make_sync_filter("in", ["eng"])
        c.sync_filters = {SyncFilterKey.GROUP_IDS: grp_filter}
        c.data_source = MagicMock()

        p1 = _project(1, "eng/proj-a")
        p2 = _project(2, "eng/sub/proj-b")
        c.runtime.paged_list = AsyncMock(return_value=paged_res([p1, p2]))

        projects_sync = ProjectsSync(c)
        projects_sync._build_included_group_hierarchy = AsyncMock(return_value=[])

        result = await projects_sync._resolve_projects_with_filters()
        assert len(result) == 2

    async def test_no_filters_lists_all_projects(self) -> None:
        c = make_mock_connector()
        c.sync_filters = None
        c.data_source = MagicMock()

        p1 = _project(1, "ns/proj")
        c.scope = MagicMock()
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=paged_res([p1]))

        projects_sync = ProjectsSync(c)
        projects_sync._build_included_group_hierarchy = AsyncMock(return_value=[])

        result = await projects_sync._resolve_projects_with_filters()
        assert len(result) >= 1

    async def test_project_ids_not_in_excludes_project(self) -> None:
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        proj_filter = _make_sync_filter("not_in", ["eng/excluded"])
        c.sync_filters = {SyncFilterKey.PROJECT_IDS: proj_filter}
        c.data_source = MagicMock()

        p1 = _project(1, "eng/keep")
        p2 = _project(2, "eng/excluded")
        c.scope = MagicMock()
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=paged_res([p1, p2]))

        projects_sync = ProjectsSync(c)
        projects_sync._build_included_group_hierarchy = AsyncMock(return_value=[])

        result = await projects_sync._resolve_projects_with_filters()
        paths = [p.path_with_namespace for p in result]
        assert "eng/excluded" not in paths


# ===========================================================================
# _sync_projects error isolation
# ===========================================================================


class TestSyncProjectsErrorIsolation:
    async def test_single_project_failure_does_not_abort_others(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()

        p1 = _project(1, "eng/proj-a")
        p2 = _project(2, "eng/proj-b")

        projects_sync = ProjectsSync(c)
        projects_sync._resolve_projects_with_filters = AsyncMock(return_value=[p1, p2])
        projects_sync._sync_project_members_as_pseudo = AsyncMock(
            side_effect=[Exception("boom for proj-a"), None]
        )

        c.issues = MagicMock()
        c.issues.fetch_issues_batched = AsyncMock()
        c.merge_requests = MagicMock()
        c.merge_requests.fetch_prs_batched = AsyncMock()
        c.repos = MagicMock()
        c.repos.run = AsyncMock()

        await projects_sync._sync_projects()
        # Both projects should have been attempted (issues/MRs for p2 should be called)
        assert c.issues.fetch_issues_batched.call_count >= 1

    async def test_code_step_raise_does_not_abort_remaining_projects(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()

        p1 = _project(1, "eng/proj-a")
        p2 = _project(2, "eng/proj-b")

        projects_sync = ProjectsSync(c)
        projects_sync._resolve_projects_with_filters = AsyncMock(return_value=[p1, p2])
        projects_sync._sync_project_members_as_pseudo = AsyncMock()

        c.issues = MagicMock()
        c.issues.fetch_issues_batched = AsyncMock()
        c.merge_requests = MagicMock()
        c.merge_requests.fetch_prs_batched = AsyncMock()
        c.repos = MagicMock()
        c.repos.run = AsyncMock(side_effect=[RuntimeError("graph fail"), None])

        await projects_sync._sync_projects()
        assert c.repos.run.await_count == 2

    async def test_the_code_is_walked_before_the_merge_requests_are_read(self) -> None:
        """Indexing links an MR to the files it changed through the code checkpoint, which the first
        walk writes only when it ends; an MR read before that would never be linked."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        projects_sync = ProjectsSync(c)
        projects_sync._resolve_projects_with_filters = AsyncMock(return_value=[_project(1, "eng/proj-a")])
        order: list[str] = []
        projects_sync._sync_project_members_as_pseudo = AsyncMock(side_effect=lambda _p: order.append("members"))
        c.issues = MagicMock()
        c.issues.fetch_issues_batched = AsyncMock(side_effect=lambda _p: order.append("issues"))
        c.merge_requests = MagicMock()
        c.merge_requests.fetch_prs_batched = AsyncMock(side_effect=lambda _p: order.append("merge_requests"))
        c.repos = MagicMock()
        c.repos.run = AsyncMock(side_effect=lambda *_a: order.append("code"))

        await projects_sync._sync_projects()

        assert order == ["members", "issues", "code", "merge_requests"]


# ===========================================================================
# _create_permission_from_principal
# ===========================================================================


class TestCreatePermissionFromPrincipal:
    async def test_user_found_returns_user_permission(self) -> None:
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        user = MagicMock()
        user.email = "found@example.com"

        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=user)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=None)

        from app.models.permission import EntityType, PermissionType
        result = await projects_sync._create_permission_from_principal(
            EntityType.USER.value, "user-123", PermissionType.OWNER.value,
        )
        assert result is not None
        assert result.email == "found@example.com"

    async def test_user_not_found_creates_pseudo_group(self) -> None:
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=None)

        pseudo = MagicMock()
        pseudo.source_user_group_id = "pseudo-123"
        projects_sync._create_pseudo_group = AsyncMock(return_value=pseudo)

        from app.models.permission import EntityType, PermissionType
        result = await projects_sync._create_permission_from_principal(
            EntityType.USER.value,
            "user-999",
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )
        assert result is not None
        c.data_entities_processor.note_kept_user_group.assert_not_awaited()

    async def test_reused_pseudo_group_is_noted_kept(self) -> None:
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        group = AppUserGroup(
            id="g1",
            app_name=Connectors.GITLAB,
            connector_id=c.connector_id,
            source_user_group_id="42",
            name="pseudo_42",
            org_id="org-1",
        )
        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=group)
        projects_sync._create_pseudo_group = AsyncMock()

        from app.models.permission import EntityType, PermissionType
        result = await projects_sync._create_permission_from_principal(
            EntityType.USER.value,
            "42",
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )

        assert result is not None
        assert result.entity_type == EntityType.GROUP
        assert result.external_id == "42"
        c.data_entities_processor.note_kept_user_group.assert_awaited_once_with(c.connector_id, "42", access_read=True)
        projects_sync._create_pseudo_group.assert_not_awaited()
        c.note_sync_problem.assert_not_called()

    async def test_every_stored_copy_of_a_reused_pseudo_group_is_kept_by_a_full_sync(self) -> None:
        # Older syncs could store several copies with one external id; the lookup returns one.
        copies = [{"_key": "n1", "externalGroupId": "42"}, {"_key": "n2", "externalGroupId": "42"}]
        processor = processor_over(CopiesStore(copies))
        processor.get_user_by_source_id = AsyncMock(return_value=None)
        processor.get_user_group_by_external_id = AsyncMock(return_value=AppUserGroup(
            id="n1",
            app_name=Connectors.GITLAB,
            connector_id="c1",
            source_user_group_id="42",
            name="pseudo_42",
            org_id="org-1",
        ))
        c = make_mock_connector()
        c.connector_id = "c1"
        c.data_entities_processor = processor
        run = processor.begin_full_sync_run("c1")

        from app.models.permission import EntityType, PermissionType
        result = await ProjectsSync(c)._create_permission_from_principal(
            EntityType.USER.value,
            "42",
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )

        assert result is not None and result.external_id == "42"
        assert run.has(GROUPS, "n1") and run.has(GROUPS, "n2")
        c.note_sync_problem.assert_not_called()

    async def test_a_pseudo_group_that_cannot_be_kept_makes_the_run_incomplete(self) -> None:
        c = make_mock_connector()
        group = AppUserGroup(
            id="g1",
            app_name=Connectors.GITLAB,
            connector_id=c.connector_id,
            source_user_group_id="42",
            name="pseudo_42",
            org_id="org-1",
        )
        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=group)
        c.data_entities_processor.note_kept_user_group = AsyncMock(side_effect=RuntimeError("lookup failed"))

        from app.models.permission import EntityType, PermissionType
        result = await ProjectsSync(c)._create_permission_from_principal(
            EntityType.USER.value,
            "42",
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )

        assert result is not None and result.external_id == "42"
        c.note_sync_problem.assert_called_once()

    async def test_user_found_does_not_note_a_group(self) -> None:
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        user = MagicMock()
        user.email = "found@example.com"
        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=user)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock()

        from app.models.permission import EntityType, PermissionType
        result = await projects_sync._create_permission_from_principal(
            EntityType.USER.value,
            "user-123",
            PermissionType.OWNER.value,
            create_pseudo_group_if_missing=True,
        )

        assert result is not None
        assert result.entity_type == EntityType.USER
        c.data_entities_processor.get_user_group_by_external_id.assert_not_awaited()
        c.data_entities_processor.note_kept_user_group.assert_not_awaited()

    async def test_a_failed_lookup_raises_instead_of_dropping_the_grant(self) -> None:
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        c.data_entities_processor.get_user_by_source_id = AsyncMock(
            side_effect=Exception("DB error")
        )

        from app.models.permission import EntityType, PermissionType
        with pytest.raises(PrincipalLookupError):
            await projects_sync._create_permission_from_principal(
                EntityType.USER.value, "user-999", PermissionType.OWNER.value,
            )

    @pytest.mark.parametrize("failing", ["get_user_by_source_id", "get_user_group_by_external_id"])
    async def test_a_lookup_the_store_could_not_read_is_not_not_found(self, failing: str) -> None:
        """The store answers None for a failed read unless asked to raise."""
        c = make_mock_connector()

        async def lookup(*_args: object, raise_on_error: bool = False, **_kwargs: object) -> None:
            if raise_on_error:
                raise RuntimeError("store unavailable")

        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=None)
        setattr(c.data_entities_processor, failing, AsyncMock(side_effect=lookup))
        projects_sync = ProjectsSync(c)
        projects_sync._create_pseudo_group = AsyncMock(return_value=MagicMock(source_user_group_id="42"))

        from app.models.permission import EntityType, PermissionType
        with pytest.raises(PrincipalLookupError):
            await projects_sync._create_permission_from_principal(
                EntityType.USER.value, "42", PermissionType.OWNER.value,
                create_pseudo_group_if_missing=True,
            )
        projects_sync._create_pseudo_group.assert_not_awaited()

    async def test_a_pseudo_group_that_cannot_be_written_raises(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=None)
        c.data_entities_processor.get_user_group_by_external_id = AsyncMock(return_value=None)
        c.data_entities_processor.on_new_user_groups = AsyncMock(side_effect=RuntimeError("DB error"))

        from app.models.permission import EntityType, PermissionType
        with pytest.raises(PrincipalLookupError):
            await ProjectsSync(c)._create_permission_from_principal(
                EntityType.USER.value, "42", PermissionType.OWNER.value,
                create_pseudo_group_if_missing=True,
            )


# ===========================================================================
# sync_all_projects — checkpoint update
# ===========================================================================


class TestSyncAllProjectsCheckpoint:
    async def test_updates_checkpoint_after_sync(self) -> None:
        """sync_all_projects calls update_sync_point after _sync_projects."""
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)
        projects_sync._sync_projects = AsyncMock()

        await projects_sync.sync_all_projects()

        c.record_sync_point.update_sync_point.assert_called_once()
        call_kwargs = c.record_sync_point.update_sync_point.call_args[0]
        assert call_kwargs is not None


# ===========================================================================
# _sync_projects — empty project list warning
# ===========================================================================


class TestSyncProjectsEmptyWarning:
    async def test_warns_when_no_projects(self) -> None:
        """Warning logged when _resolve_projects_with_filters returns empty list."""
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)
        projects_sync._resolve_projects_with_filters = AsyncMock(return_value=[])

        await projects_sync._sync_projects()

        c.logger.warning.assert_called()


# ===========================================================================
# _build_included_group_hierarchy
# ===========================================================================


class TestBuildIncludedGroupHierarchy:
    async def test_grp_in_paths_returned(self) -> None:
        """GROUP_IDS IN: the listed group paths are included in hierarchy."""
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        p = _project(1, "eng/proj", ns_path="eng")
        result = await projects_sync._build_included_group_hierarchy(
            candidates=[p], grp_in=["eng"], grp_not_in=[], proj_in=[]
        )
        assert "eng" in result

    async def test_proj_in_namespace_paths_added(self) -> None:
        """PROJECT_IDS IN: namespace paths of candidate group projects added."""
        c = make_mock_connector()
        projects_sync = ProjectsSync(c)

        p = _project(1, "eng/proj", ns_kind="group", ns_path="eng")
        result = await projects_sync._build_included_group_hierarchy(
            candidates=[p], grp_in=[], grp_not_in=[], proj_in=["eng/proj"]
        )
        assert "eng" in result

    async def test_grp_not_in_excludes_groups(self) -> None:
        """GROUP_IDS NOT_IN: excluded group paths are not in hierarchy."""
        c = make_mock_connector()

        g_ok = MagicMock()
        g_ok.full_path = "keep"
        g_excl = MagicMock()
        g_excl.full_path = "exclude"
        scope_res = MagicMock(success=True, data=[g_ok, g_excl], error=None)
        c.scope = MagicMock()
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=scope_res)

        p = _project(1, "keep/proj", ns_path="keep")
        projects_sync = ProjectsSync(c)
        result = await projects_sync._build_included_group_hierarchy(
            candidates=[p], grp_in=[], grp_not_in=["exclude"], proj_in=[]
        )
        assert "exclude" not in result
        assert "keep" in result


# ===========================================================================
# _ensure_gitlab_group_record_groups
# ===========================================================================


class TestEnsureGitlabGroupRecordGroups:
    async def test_happy_path_creates_record_group(self) -> None:
        """Group members found → RecordGroup created with permissions."""
        c = make_mock_connector()
        c.data_source = MagicMock()

        group = MagicMock()
        group.full_path = "eng"
        group.name = "Engineering"
        group.web_url = "https://gitlab.com/eng"
        group_res = MagicMock(success=True, data=group, error=None)

        member = _member(uid=1, access_level=40)
        members_res = MagicMock(success=True, data=[member], error=None)

        async def ds_call_side(fn, *args, **kwargs):
            if "get_group" in str(fn):
                return group_res
            if "list_group_members" in str(fn) and "list_group_members_all" not in str(fn):
                return members_res
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.creator_user_permission = MagicMock(return_value=None)

        projects_sync = ProjectsSync(c)
        from app.models.permission import EntityType, PermissionType, Permission
        perm = Permission(email="dev@example.com", type=PermissionType.OWNER.value, entity_type=EntityType.USER)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=perm)

        await projects_sync._ensure_gitlab_group_record_groups(["eng"])
        c.data_entities_processor.on_new_record_groups.assert_called_once()

    async def test_group_not_found_uses_creator_fallback(self) -> None:
        """Group not accessible → creator-only RecordGroup created."""
        c = make_mock_connector()
        c.data_source = MagicMock()

        fail_res = MagicMock(success=False, data=None, error="forbidden")
        c.runtime.ds_call = AsyncMock(return_value=fail_res)

        from app.models.permission import Permission, EntityType, PermissionType
        creator_perm = Permission(email="creator@example.com", type=PermissionType.OWNER.value, entity_type=EntityType.USER)
        c.creator_token_view_permission = MagicMock(return_value=creator_perm)

        projects_sync = ProjectsSync(c)
        await projects_sync._ensure_gitlab_group_record_groups(["eng"])

        c.data_entities_processor.on_new_record_groups.assert_called_once()

    async def test_unsynced_ancestor_is_not_a_parent(self) -> None:
        """A subgroup whose parent is outside this sync hangs off the app, not an empty placeholder."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        group = MagicMock()
        group.full_path = "a/b"
        group.name = "b"
        group.web_url = None

        async def ds_call_side(fn, *args, **kwargs) -> MagicMock:
            if "get_group" in str(fn):
                return MagicMock(success=True, data=group, error=None)
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.creator_user_permission = MagicMock(return_value=None)
        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=None)

        await projects_sync._ensure_gitlab_group_record_groups(["a/b"])

        payload = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        rg, _perms = payload[0]
        assert rg.parent_external_group_id is None
        assert rg.inherit_permissions is False

    async def test_synced_ancestor_is_the_parent(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()

        def group_for(path: str) -> MagicMock:
            group = MagicMock()
            group.full_path = path
            group.name = path.split("/")[-1]
            group.web_url = None
            return group

        async def ds_call_side(fn, *args, **kwargs) -> MagicMock:
            if "get_group" in str(fn):
                path = args[0] if args else kwargs.get("group_id")
                return MagicMock(success=True, data=group_for(path), error=None)
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.creator_user_permission = MagicMock(return_value=None)
        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=None)

        await projects_sync._ensure_gitlab_group_record_groups(["a/b", "a"])

        written = {
            rg.external_group_id: rg
            for call in c.data_entities_processor.on_new_record_groups.call_args_list
            for rg, _perms in call[0][0]
        }
        assert written["a"].parent_external_group_id is None
        assert written["a/b"].parent_external_group_id == "a"
        assert written["a/b"].inherit_permissions is True

    async def test_minimal_access_member_is_not_granted_on_the_group(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        group = MagicMock()
        group.full_path = "eng"
        group.name = "Engineering"
        group.web_url = None
        member = _member(uid=1, access_level=5)
        member.id = 1

        async def ds_call_side(fn, *args, **kwargs) -> MagicMock:
            if "get_group" in str(fn):
                return MagicMock(success=True, data=group, error=None)
            if "list_group_members" in str(fn) and "list_group_members_all" not in str(fn):
                return MagicMock(success=True, data=[member], error=None)
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.creator_user_permission = MagicMock(return_value=None)
        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=MagicMock())

        await projects_sync._ensure_gitlab_group_record_groups(["eng"])

        _rg, perms = c.data_entities_processor.on_new_record_groups.call_args[0][0][0]
        assert perms == []

    async def test_member_list_failure_keeps_the_stored_group_access(self) -> None:
        """Group found but member listing fails: the group is written with unknown grants.

        ``None`` keeps what is stored. A substitute list (the members of its projects)
        would reach every project through inheritance.
        """
        c = make_mock_connector()
        c.data_source = MagicMock()

        group = MagicMock()
        group.full_path = "eng"
        group.name = "Engineering"
        group.web_url = "https://gitlab.com/eng"
        group_res = MagicMock(success=True, data=group, error=None)
        members_fail_res = MagicMock(success=False, data=None, error="forbidden")

        async def ds_call_side(fn, *args, **kwargs):
            if "get_group" in str(fn):
                return group_res
            if "list_group_members" in str(fn):
                return members_fail_res
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.creator_user_permission = MagicMock(return_value=MagicMock(email="owner@example.com"))

        projects_sync = ProjectsSync(c)
        await projects_sync._ensure_gitlab_group_record_groups(["eng"])

        rg, perms = c.data_entities_processor.on_new_record_groups.call_args[0][0][0]
        assert rg.external_group_id == "eng"
        assert perms is None

    async def test_a_member_lookup_failure_keeps_the_stored_group_access(self) -> None:
        """One member whose identity cannot be read must not be dropped from the group."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        group = MagicMock(full_path="eng", web_url="https://gitlab.com/eng")
        group.name = "Engineering"
        members = [_member(uid=1, access_level=30), _member(uid=2, access_level=30)]
        for m in members:
            m.state = "active"
            m.membership_state = "active"

        async def ds_call_side(fn, *args, **kwargs) -> MagicMock:
            if "list_group_members" in str(fn):
                return MagicMock(success=True, data=members, error=None)
            return MagicMock(success=True, data=group, error=None)

        async def lookup(source_user_id: str, **_kwargs: object) -> MagicMock:
            if source_user_id == "2":
                raise RuntimeError("store unavailable")
            return MagicMock(email=f"user{source_user_id}@example.com")

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.data_entities_processor.get_user_by_source_id = AsyncMock(side_effect=lookup)
        c.creator_user_permission = MagicMock(return_value=MagicMock(email="owner@example.com"))

        await ProjectsSync(c)._ensure_gitlab_group_record_groups(["eng"])

        rg, perms = c.data_entities_processor.on_new_record_groups.call_args[0][0][0]
        assert rg.external_group_id == "eng"
        assert perms is None, "a member list missing an unreadable member would replace the stored one"
        c.note_sync_problem.assert_called_once()


# ===========================================================================
# _sync_project_members_as_pseudo
# ===========================================================================


class TestSyncProjectMembersAsPseudo:
    async def test_tiered_access_creates_five_record_groups(self) -> None:
        """Members with various access levels produce 5 RecordGroups."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None

        project = _project(1, "eng/proj")
        project.name = "proj"

        # One member with DEVELOPER access (level=30)
        member = _member(uid=1, access_level=30)
        member.id = 1
        members_res = MagicMock(success=True, data=[member], error=None)
        c.runtime.ds_call = AsyncMock(return_value=members_res)

        from app.models.permission import Permission, EntityType, PermissionType
        perm = Permission(email="dev@example.com", type=PermissionType.OWNER.value, entity_type=EntityType.USER)

        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=perm)

        await projects_sync._sync_project_members_as_pseudo(project)

        c.data_entities_processor.on_new_record_groups.assert_called_once()
        assert c.runtime.ds_call.await_count == 1
        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert set(acl) == {
            "1",
            "1-work-items",
            "1-confidential-work-items",
            "1-merge-requests",
            "1-code-repository",
        }
        # Reporter and above keep the project folder and every child group.
        assert all(len(perms) == 1 for perms in acl.values())

    async def test_guest_is_excluded_from_confidential_work_items(self) -> None:
        """Guest (10) reads ordinary issues but not confidential ones, nor code/MRs."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None

        project = _project(1, "eng/proj")
        project.name = "proj"
        member = _member(uid=1, access_level=10)
        member.id = 1
        c.runtime.ds_call = AsyncMock(
            return_value=MagicMock(success=True, data=[member], error=None)
        )

        from app.models.permission import EntityType, Permission, PermissionType
        perm = Permission(
            email="guest@example.com",
            type=PermissionType.OWNER.value,
            entity_type=EntityType.USER,
        )
        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=perm)
        await projects_sync._sync_project_members_as_pseudo(project)

        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert acl["1"] == [perm]
        assert acl["1-work-items"] == [perm]
        assert acl["1-confidential-work-items"] == []
        assert acl["1-merge-requests"] == []
        assert acl["1-code-repository"] == []

    async def test_planner_sees_issues_not_code_or_merge_requests(self) -> None:
        """Planner (15) can read issues, including confidential, but not the repository or MRs."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None

        project = _project(1, "eng/proj")
        project.name = "proj"
        member = _member(uid=1, access_level=15)
        member.id = 1
        c.runtime.ds_call = AsyncMock(
            return_value=MagicMock(success=True, data=[member], error=None)
        )

        from app.models.permission import EntityType, Permission, PermissionType
        perm = Permission(
            email="planner@example.com",
            type=PermissionType.OWNER.value,
            entity_type=EntityType.USER,
        )
        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(return_value=perm)
        await projects_sync._sync_project_members_as_pseudo(project)

        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert acl["1"] == [perm]
        assert acl["1-work-items"] == [perm]
        assert acl["1-confidential-work-items"] == [perm]
        assert acl["1-merge-requests"] == []
        assert acl["1-code-repository"] == []

    async def test_minimal_access_gets_no_project_grant(self) -> None:
        """Minimal Access (5) cannot see the project. A project grant would open inherited issues."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None

        project = _project(1, "eng/proj")
        project.name = "proj"
        member = _member(uid=1, access_level=5)
        member.id = 1
        c.runtime.ds_call = AsyncMock(
            return_value=MagicMock(success=True, data=[member], error=None)
        )
        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        projects_sync = ProjectsSync(c)
        projects_sync._transform_restrictions_to_permissions = AsyncMock(
            return_value=MagicMock()
        )
        await projects_sync._sync_project_members_as_pseudo(project)

        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert all(perms == [] for perms in acl.values())

    async def test_a_member_lookup_failure_keeps_the_stored_project_access(self) -> None:
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None
        project = _project(1, "eng/proj")
        project.name = "proj"
        members = [_member(uid=1, access_level=30), _member(uid=2, access_level=30)]
        for m in members:
            m.state = "active"
            m.membership_state = "active"
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=members, error=None))

        async def lookup(source_user_id: str, **_kwargs: object) -> MagicMock:
            if source_user_id == "2":
                raise RuntimeError("store unavailable")
            return MagicMock(email=f"user{source_user_id}@example.com")

        c.data_entities_processor.get_user_by_source_id = AsyncMock(side_effect=lookup)
        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        await ProjectsSync(c)._sync_project_members_as_pseudo(project)

        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert len(acl) == 5
        assert all(perms is None for perms in acl.values()), "None keeps the stored grants"
        c.note_sync_problem.assert_called_once()

    async def test_a_minimal_access_member_whose_lookup_fails_does_not_keep_the_stored_access(self) -> None:
        """Minimal Access (5) gets no grant, so its identity is never read: a member downgraded
        to it loses access even when the store cannot read who they are."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None
        project = _project(1, "eng/proj")
        project.name = "proj"
        members = [_member(uid=1, access_level=30), _member(uid=2, access_level=5)]
        for m in members:
            m.state = "active"
            m.membership_state = "active"
        c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=members, error=None))

        async def lookup(source_user_id: str, **_kwargs: object) -> MagicMock:
            if source_user_id == "2":
                raise RuntimeError("store unavailable")
            return MagicMock(email=f"user{source_user_id}@example.com")

        c.data_entities_processor.get_user_by_source_id = AsyncMock(side_effect=lookup)
        c.users = MagicMock()
        c.users._inject_creator_member_into = MagicMock()

        await ProjectsSync(c)._sync_project_members_as_pseudo(project)

        looked_up = [call.args[0] if call.args else call.kwargs.get("source_user_id")
                     for call in c.data_entities_processor.get_user_by_source_id.await_args_list]
        assert "2" not in looked_up
        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert all(perms is not None for perms in acl.values()), "the rewrite is not held back"
        assert all(len(perms) == 1 for perms in acl.values()), "only the Developer is granted"
        c.note_sync_problem.assert_not_called()

    @pytest.mark.parametrize("listing", [
        MagicMock(success=True, data=[], error=None),
        MagicMock(success=False, data=None, error="boom", status_code=500),
    ])
    async def test_unknown_members_with_nothing_stored_and_no_creator_still_write_the_groups(
        self, listing: MagicMock,
    ) -> None:
        """/members/all lists inherited members too, so an empty list means unknown, not nobody:
        the groups are written with no grants (hidden) instead of left for stub groups."""
        c = make_mock_connector()
        c.data_source = MagicMock()
        c._gitlab_included_group_paths = None
        project = _project(1, "eng/proj")
        project.name = "proj"
        c.runtime.ds_call = AsyncMock(return_value=listing)

        await ProjectsSync(c)._sync_project_members_as_pseudo(project)

        c.data_entities_processor.on_new_record_groups.assert_awaited_once()
        call_args = c.data_entities_processor.on_new_record_groups.call_args[0][0]
        acl = {group.external_group_id: perms for group, perms in call_args}
        assert set(acl) == {
            "1", "1-work-items", "1-confidential-work-items", "1-merge-requests", "1-code-repository",
        }
        assert all(perms is None for perms in acl.values())


class TestBuildProjectRecordGroupsParentPath:
    def test_sets_parent_for_group_namespace(self) -> None:
        """Project under a group namespace gets parent_external_group_id set."""
        c = make_mock_connector()
        c._gitlab_included_group_paths = ["eng"]

        p = _project(1, "eng/proj", ns_path="eng")
        projects_sync = ProjectsSync(c)
        rgs = projects_sync._build_project_record_groups(p)
        project_rg = rgs[0]
        # Parent should be set to "eng"
        assert project_rg.parent_external_group_id == "eng"


# ===========================================================================
# _create_pseudo_group
# ===========================================================================


class TestCreatePseudoGroup:
    async def test_creates_and_returns_app_user_group(self) -> None:
        """_create_pseudo_group creates AppUserGroup and calls on_new_user_groups."""
        c = make_mock_connector()
        c.data_entities_processor.on_new_user_groups = AsyncMock()

        projects_sync = ProjectsSync(c)
        result = await projects_sync._create_pseudo_group("user-99")

        assert result is not None
        assert result.source_user_group_id == "user-99"
        c.data_entities_processor.on_new_user_groups.assert_called_once()

    async def test_a_failed_write_raises(self) -> None:
        c = make_mock_connector()
        c.data_entities_processor.on_new_user_groups = AsyncMock(side_effect=Exception("DB error"))

        with pytest.raises(Exception, match="DB error"):
            await ProjectsSync(c)._create_pseudo_group("user-99")


# ===========================================================================
# _longest_matching_group_path — prefix match
# ===========================================================================


class TestLongestMatchingGroupPathPrefixMatch:
    def test_exact_match_works(self) -> None:
        """Exact path match returns that path."""
        result = _longest_matching_group_path("eng", ["eng", "other"])
        assert result == "eng"

    def test_child_path_returns_parent(self) -> None:
        """Child path with deep namespace returns longest matching prefix."""
        result = _longest_matching_group_path("eng/backend/api", ["eng", "eng/backend", "ops"])
        assert result == "eng/backend"


class TestGrantsFollowTheAddressHolder:
    async def test_after_a_handoff_the_new_holder_keeps_a_members_grant(self) -> None:
        from app.models.permission import EntityType, PermissionType
        from tests.support.address_handoff import handed_over

        c = make_mock_connector()
        user = MagicMock()
        user.email = "dev@example.com"
        c.data_entities_processor.get_user_by_source_id = AsyncMock(return_value=user)
        accounts = await handed_over(c.connector_id, "dev@example.com", "41", "42")

        grant = await ProjectsSync(c)._create_permission_from_principal(
            EntityType.USER.value, "42", PermissionType.OWNER.value,
        )

        assert accounts.holds(grant.email, grant.external_id)
