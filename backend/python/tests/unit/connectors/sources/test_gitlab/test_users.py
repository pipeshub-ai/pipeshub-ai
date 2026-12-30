"""Unit tests for gitlab UsersSync.

Covers:
- sync_users: routing between scoped and unscoped paths
- _resolve_user_sync_scope: filter combinations
- _sync_users_scoped: member collection, any_success, creator fallback
- _inject_creator_member_into: no duplicate injection
- _build_creator_member_stub: correct stub construction
- _enrich_members_with_full_user: partial failures don't abort
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.connector.failure_notices import ReconnectRequiredError
from app.connectors.sources.gitlab.users import UsersSync, _filter_op_val, _note_member
from tests.support.log_capture import (
    assert_event_absent,
    assert_not_logged_mock,
    logged_line,
)

from .conftest import make_mock_connector

pytestmark = pytest.mark.anyio


def _make_sync_filter(op: str, values: list) -> MagicMock:
    f = MagicMock()
    f.is_empty.return_value = not values
    f.operator = op
    f.value = values
    return f


def _make_member(uid: int = 1, email: str = "user@example.com") -> MagicMock:
    m = MagicMock()
    m.id = uid
    m.email = email
    m.username = f"user{uid}"
    return m


# ===========================================================================
# _filter_op_val helper
# ===========================================================================


class TestFilterOpVal:
    def test_string_operator(self) -> None:
        f = MagicMock()
        f.operator = "in"
        assert _filter_op_val(f) == "in"

    def test_enum_operator(self) -> None:
        class FakeOp:
            value = "not_in"

        f = MagicMock()
        f.operator = FakeOp()
        assert _filter_op_val(f) == "not_in"


# ===========================================================================
# _resolve_user_sync_scope
# ===========================================================================


class TestResolveUserSyncScope:
    async def test_no_sync_filters_returns_none(self) -> None:
        c = make_mock_connector()
        c.sync_filters = None
        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        assert result is None

    async def test_empty_sync_filters_returns_none(self) -> None:
        c = make_mock_connector()
        c.sync_filters = {}
        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        assert result is None

    async def test_project_ids_in_sets_project_targets(self) -> None:
        c = make_mock_connector()
        proj_filter = _make_sync_filter("in", ["ns/proj-a", "ns/proj-b"])
        from app.connectors.core.registry.filters import SyncFilterKey
        c.sync_filters = {SyncFilterKey.PROJECT_IDS: proj_filter}
        users = UsersSync(c)

        result = await users._resolve_user_sync_scope()
        assert result is not None
        group_targets, project_targets = result
        assert "ns/proj-a" in project_targets
        assert "ns/proj-b" in project_targets

    async def test_group_ids_in_sets_group_targets(self) -> None:
        c = make_mock_connector()
        grp_filter = _make_sync_filter("in", ["eng", "ops"])
        from app.connectors.core.registry.filters import SyncFilterKey
        c.sync_filters = {SyncFilterKey.GROUP_IDS: grp_filter}
        users = UsersSync(c)

        result = await users._resolve_user_sync_scope()
        assert result is not None
        group_targets, _ = result
        assert "eng" in group_targets

    async def test_project_ids_in_short_circuits_group_in(self) -> None:
        """When PROJECT_IDS IN is set, GROUP_IDS IN should be ignored."""
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        proj_filter = _make_sync_filter("in", ["ns/proj"])
        grp_filter = _make_sync_filter("in", ["eng"])
        c.sync_filters = {
            SyncFilterKey.PROJECT_IDS: proj_filter,
            SyncFilterKey.GROUP_IDS: grp_filter,
        }
        users = UsersSync(c)

        result = await users._resolve_user_sync_scope()
        assert result is not None
        group_targets, project_targets = result
        # PROJECT_IDS IN takes precedence; group targets should be empty
        assert group_targets == []
        assert "ns/proj" in project_targets


# ===========================================================================
# sync_users routing
# ===========================================================================


class TestSyncUsers:
    async def test_no_filters_calls_unscoped(self) -> None:
        c = make_mock_connector()
        c.sync_filters = None
        users = UsersSync(c)
        users._sync_users_unscoped = AsyncMock()
        users._sync_users_scoped = AsyncMock()
        users._resolve_user_sync_scope = AsyncMock(return_value=None)

        await users.sync_users()
        users._sync_users_unscoped.assert_called_once()
        users._sync_users_scoped.assert_not_called()

    async def test_with_scope_calls_scoped(self) -> None:
        c = make_mock_connector()
        users = UsersSync(c)
        users._sync_users_scoped = AsyncMock()
        users._sync_users_unscoped = AsyncMock()
        users._resolve_user_sync_scope = AsyncMock(return_value=(["eng"], ["ns/proj"]))

        await users.sync_users()
        users._sync_users_scoped.assert_called_once_with(["eng"], ["ns/proj"])
        users._sync_users_unscoped.assert_not_called()


# ===========================================================================
# _inject_creator_member_into
# ===========================================================================


class TestInjectCreatorMember:
    def test_does_not_inject_if_creator_already_present(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = 42
        c.creator_email = "creator@example.com"
        users = UsersSync(c)

        existing_member = _make_member(uid=42, email="creator@example.com")
        member_dict = {42: existing_member}

        result = users._inject_creator_member_into(member_dict)
        assert len(member_dict) == 1
        assert result is True

    def test_injects_creator_when_not_present(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = 99
        c.creator_email = "creator@example.com"
        users = UsersSync(c)

        member_dict: dict = {}

        result = users._inject_creator_member_into(member_dict)
        assert 99 in member_dict
        assert result is True


# ===========================================================================
# _build_creator_member_stub
# ===========================================================================


class TestBuildCreatorMemberStub:
    def test_returns_none_when_no_user_id_or_email(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        users = UsersSync(c)

        stub = users._build_creator_member_stub()
        assert stub is None

    def test_returns_stub_with_gitlab_user_id(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = 77
        c.creator_email = "creator@example.com"
        users = UsersSync(c)

        stub = users._build_creator_member_stub()
        assert stub is not None
        assert getattr(stub, "id", None) == 77

    def test_returns_none_when_no_user_id_but_email_present(self) -> None:
        # Both user_id AND email are required; email alone is not enough.
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = "creator@example.com"
        users = UsersSync(c)

        stub = users._build_creator_member_stub()
        assert stub is None


# ===========================================================================
# _enrich_members_with_full_user (concurrency + partial failure)
# ===========================================================================


class TestEnrichMembersWithFullUser:
    async def test_partial_failure_does_not_abort(self) -> None:
        c = make_mock_connector()
        users = UsersSync(c)

        members = [_make_member(uid=i) for i in range(3)]
        dict_member = {m.id: m for m in members}

        async def _ds_call(fn, member_id, **kwargs):
            if member_id == 1:
                raise Exception("API error for uid=1")
            full = MagicMock()
            full.id = member_id
            full.public_email = f"user{member_id}@example.com"
            res = MagicMock()
            res.success = True
            res.data = full
            return res

        c.runtime.ds_call = AsyncMock(side_effect=_ds_call)
        enriched = await users._enrich_members_with_full_user(dict_member)

        # Should still return members despite one failure
        assert len(enriched) >= 2

    async def test_enriches_public_email(self) -> None:
        c = make_mock_connector()
        users = UsersSync(c)

        member = _make_member(uid=10)
        dict_member = {member.id: member}

        full = MagicMock()
        full.id = 10
        full.public_email = "enriched@example.com"
        res = MagicMock()
        res.success = True
        res.data = full
        c.runtime.ds_call = AsyncMock(return_value=res)

        enriched = await users._enrich_members_with_full_user(dict_member)

        # Enrichment should return dict with all members
        assert len(enriched) == 1

    @pytest.mark.parametrize("listed", [None, ""])
    async def test_a_member_listed_without_an_email_still_has_its_profile_read(self, listed) -> None:
        """With an admin token the profile carries the private email the listing leaves out."""
        c = make_mock_connector()
        users = UsersSync(c)
        member = SimpleNamespace(id=7, attributes={"public_email": listed})
        profile = SimpleNamespace(id=7, public_email=None, email="private@example.com")
        c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data=profile))

        enriched = await users._enrich_members_with_full_user({7: member})

        assert enriched[7] is profile

    async def test_a_profile_read_keeps_the_membership_state_of_the_member_row(self) -> None:
        """The profile (GET /users/:id) has no membership: an awaiting membership must not read as active after it."""
        c = make_mock_connector()
        users = UsersSync(c)
        member = SimpleNamespace(id=7, attributes={"public_email": None, "membership_state": "awaiting"})
        profile = SimpleNamespace(id=7, attributes={"id": 7, "email": "private@example.com", "state": "active"})
        c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data=profile))

        enriched = await users._enrich_members_with_full_user({7: member})

        assert enriched[7].membership_state == "awaiting" and enriched[7].email == "private@example.com"

    async def test_a_member_listed_with_its_email_is_not_looked_up(self) -> None:
        c = make_mock_connector()
        users = UsersSync(c)
        member = SimpleNamespace(id=8, attributes={"public_email": "dev@example.com"})
        c.runtime.ds_call = AsyncMock()

        enriched = await users._enrich_members_with_full_user({8: member})

        assert enriched[8] is member
        c.runtime.ds_call.assert_not_called()

    async def test_an_admin_token_looks_up_a_member_listed_with_its_email(self) -> None:
        """Only the profile shows an admin the account's own address."""
        c = make_mock_connector()
        c._is_admin = True
        users = UsersSync(c)
        member = SimpleNamespace(id=8, attributes={"public_email": "dev@example.com"})
        profile = SimpleNamespace(id=8, public_email="dev@example.com", email="private@example.com")
        c.runtime.ds_call = AsyncMock(return_value=SimpleNamespace(success=True, data=profile))

        enriched = await users._enrich_members_with_full_user({8: member})

        assert enriched[8] is profile

    async def test_get_user_failure_uses_member_payload(self) -> None:
        """When get_user fails, the original member payload is kept."""
        c = make_mock_connector()
        users = UsersSync(c)

        member = _make_member(uid=5, email="orig@example.com")
        dict_member = {member.id: member}

        fail_res = MagicMock()
        fail_res.success = False
        fail_res.data = None
        fail_res.error = "not found"
        c.runtime.ds_call = AsyncMock(return_value=fail_res)

        enriched = await users._enrich_members_with_full_user(dict_member)
        assert 5 in enriched
        # Original member returned
        assert enriched[5] is member


# ===========================================================================
# _resolve_user_sync_scope NOT_IN paths
# ===========================================================================


class TestResolveUserSyncScopeNotIn:
    async def test_group_ids_not_in_excludes_groups(self) -> None:
        """GROUP_IDS NOT_IN: visible groups minus excluded prefixes."""
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        grp_filter = _make_sync_filter("not_in", ["eng"])
        c.sync_filters = {SyncFilterKey.GROUP_IDS: grp_filter}

        # Simulate scope listing groups
        g_eng = MagicMock()
        g_eng.full_path = "eng"
        g_ops = MagicMock()
        g_ops.full_path = "ops"
        scope_res = MagicMock()
        scope_res.success = True
        scope_res.data = [g_eng, g_ops]
        c.scope = MagicMock()
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=scope_res)

        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        assert result is not None
        group_targets, _ = result
        assert "eng" not in group_targets
        assert "ops" in group_targets

    async def test_group_ids_not_in_list_failure_empty_targets(self) -> None:
        """When group listing fails for NOT_IN, group_targets is empty."""
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        grp_filter = _make_sync_filter("not_in", ["eng"])
        c.sync_filters = {SyncFilterKey.GROUP_IDS: grp_filter}

        scope_res = MagicMock()
        scope_res.success = False
        scope_res.data = None
        scope_res.error = "API error"
        c.scope = MagicMock()
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=scope_res)

        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        # Returns tuple with empty group_targets (not None) to avoid unscoped fallback
        assert result is not None
        group_targets, _ = result
        assert group_targets == []

    async def test_project_ids_not_in_excludes_projects(self) -> None:
        """PROJECT_IDS NOT_IN: visible projects minus excluded paths."""
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        proj_filter = _make_sync_filter("not_in", ["ns/excluded"])
        c.sync_filters = {SyncFilterKey.PROJECT_IDS: proj_filter}

        p_ok = MagicMock()
        p_ok.path_with_namespace = "ns/ok"
        p_excl = MagicMock()
        p_excl.path_with_namespace = "ns/excluded"
        proj_res = MagicMock()
        proj_res.success = True
        proj_res.data = [p_ok, p_excl]
        c.scope = MagicMock()
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=proj_res)

        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        assert result is not None
        _, project_targets = result
        assert "ns/excluded" not in project_targets
        assert "ns/ok" in project_targets

    async def test_project_ids_not_in_list_failure_empty_targets(self) -> None:
        """When project listing fails for NOT_IN, project_targets is empty."""
        c = make_mock_connector()
        from app.connectors.core.registry.filters import SyncFilterKey
        proj_filter = _make_sync_filter("not_in", ["ns/excluded"])
        c.sync_filters = {SyncFilterKey.PROJECT_IDS: proj_filter}

        proj_res = MagicMock()
        proj_res.success = False
        proj_res.data = None
        proj_res.error = "API error"
        c.scope = MagicMock()
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=proj_res)

        users = UsersSync(c)
        result = await users._resolve_user_sync_scope()
        assert result is not None
        _, project_targets = result
        assert project_targets == []


# ===========================================================================
# _sync_users_scoped
# ===========================================================================


class TestSyncUsersScoped:
    async def test_scoped_happy_path_calls_sync_users_from_projects_groups(self) -> None:
        """Scoped path collects group members and calls _sync_users_from_projects_groups."""
        c = make_mock_connector()
        c._gitlab_user_id = 1
        c.creator_email = "creator@example.com"

        member = _make_member(uid=1, email="creator@example.com")

        # ds_call for group members_all
        members_res = MagicMock(success=True, data=[member], error=None)
        # paged_list for list_group_projects (subgroup expansion)
        proj = MagicMock()
        proj.id = 10
        proj.path_with_namespace = "grp/proj"
        proj_res = MagicMock(success=True, data=[proj], error=None)
        # ds_call for project members_all (subgroup project)
        proj_members_res = MagicMock(success=True, data=[member], error=None)

        call_count = 0

        async def ds_call_side(fn, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if "list_group_members_all" in str(fn):
                return members_res
            if "list_project_members_all" in str(fn):
                return proj_members_res
            return MagicMock(success=True, data=[], error=None)

        c.runtime.ds_call = AsyncMock(side_effect=ds_call_side)
        c.runtime.paged_list = AsyncMock(return_value=proj_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        await users._sync_users_scoped(["grp"], [])

        users._sync_users_from_projects_groups.assert_called_once()

    async def test_scoped_group_member_failure_falls_back_gracefully(self) -> None:
        """When group member listing fails, the run continues with creator fallback."""
        c = make_mock_connector()
        c._gitlab_user_id = 99
        c.creator_email = "creator@example.com"

        members_fail = MagicMock(success=False, data=None, error="403 Forbidden")
        c.runtime.ds_call = AsyncMock(return_value=members_fail)
        proj_res = MagicMock(success=True, data=[], error=None)
        c.runtime.paged_list = AsyncMock(return_value=proj_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        # Should not raise — creator can be injected
        await users._sync_users_scoped(["grp"], [])
        users._sync_users_from_projects_groups.assert_called_once()

    async def test_scoped_explicit_project_path_walked(self) -> None:
        """Explicit project_paths are walked for members."""
        c = make_mock_connector()
        c._gitlab_user_id = 1
        c.creator_email = "creator@example.com"

        member = _make_member(uid=1)
        proj_members_res = MagicMock(success=True, data=[member], error=None)
        c.runtime.ds_call = AsyncMock(return_value=proj_members_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        await users._sync_users_scoped([], ["ns/proj"])

        users._sync_users_from_projects_groups.assert_called_once()
        # Verify ds_call was called for list_project_members_all
        c.runtime.ds_call.assert_called()


# ===========================================================================
# _sync_users_unscoped
# ===========================================================================


class TestSyncUsersUnscoped:
    async def test_unscoped_happy_path(self) -> None:
        """Unscoped path: groups + projects synced, _sync_users_from_projects_groups called."""
        c = make_mock_connector()
        c._gitlab_user_id = 1
        c.creator_email = "creator@example.com"

        group = MagicMock()
        group.id = 10
        groups_res = MagicMock(success=True, data=[group], error=None)

        project = MagicMock()
        project.id = 20
        projects_res = MagicMock(success=True, data=[project], error=None)

        member = _make_member(uid=1)
        members_res = MagicMock(success=True, data=[member], error=None)

        c.scope = MagicMock()
        c.scope.list_groups_scope_kwargs = MagicMock(return_value={})
        c.scope.list_projects_scope_kwargs = MagicMock(return_value={})
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=groups_res)
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=projects_res)

        c.runtime.ds_call = AsyncMock(return_value=members_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        await users._sync_users_unscoped()

        users._sync_users_from_projects_groups.assert_called_once()

    async def test_unscoped_both_fail_with_creator_does_not_raise(self) -> None:
        """Both groups and projects fail; creator present: no exception raised."""
        c = make_mock_connector()
        c._gitlab_user_id = 99
        c.creator_email = "creator@example.com"

        fail_res = MagicMock(success=False, data=None, error="timeout")
        c.scope = MagicMock()
        c.scope.list_groups_scope_kwargs = MagicMock(return_value={})
        c.scope.list_projects_scope_kwargs = MagicMock(return_value={})
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=fail_res)
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=fail_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        # Should not raise since creator is available
        await users._sync_users_unscoped()
        users._sync_users_from_projects_groups.assert_called_once()

    async def test_unscoped_both_fail_no_creator_raises(self) -> None:
        """Both groups and projects fail AND no creator: RuntimeError raised."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None

        fail_res = MagicMock(success=False, data=None, error="timeout")
        c.scope = MagicMock()
        c.scope.list_groups_scope_kwargs = MagicMock(return_value={})
        c.scope.list_projects_scope_kwargs = MagicMock(return_value={})
        c.scope.paged_list_groups_with_role_fallback = AsyncMock(return_value=fail_res)
        c.scope.paged_list_projects_with_role_fallback = AsyncMock(return_value=fail_res)

        users = UsersSync(c)
        users._enrich_members_with_full_user = AsyncMock(side_effect=lambda d: d)
        users._sync_users_from_projects_groups = AsyncMock()

        with pytest.raises(RuntimeError):
            await users._sync_users_unscoped()


# ===========================================================================
# _inject_creator_member_into — stub=None path
# ===========================================================================


class TestInjectCreatorMemberStubNone:
    def test_returns_false_when_stub_is_none(self) -> None:
        """When _build_creator_member_stub returns None, inject returns False."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        users = UsersSync(c)

        member_dict: dict = {1: _make_member(uid=1)}
        result = users._inject_creator_member_into(member_dict)
        assert result is False
        # Dict unchanged
        assert len(member_dict) == 1


# ===========================================================================
# _sync_users_from_projects_groups
# ===========================================================================


class TestSyncUsersFromProjectsGroups:
    async def test_creator_email_bypass(self) -> None:
        """A creator who holds the token (GET /user returned their email) and has no public_email on
        the token account's row gets their PipesHub email on it."""
        c = make_mock_connector()
        c._gitlab_user_id = 42
        c.creator_email = "creator@example.com"
        c._token_account_email = "creator@example.com"

        # Member with no public_email and no email, but matches creator id
        member = SimpleNamespace(
            id=42,
            username="creator",
            name="Creator User",
            public_email="",
            email="",
        )
        dict_member = {42: member}
        users = UsersSync(c)

        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups(dict_member)

        c.data_entities_processor.on_new_app_users.assert_called_once()
        call_args = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert len(call_args) == 1
        assert call_args[0].email == "creator@example.com"

    async def test_skip_no_email_member(self) -> None:
        """Members without any email are skipped."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None

        member = SimpleNamespace(
            id=5,
            username="noemail",
            name="No Email",
            public_email="",
            email="",
        )
        dict_member = {5: member}
        users = UsersSync(c)

        c.data_entities_processor.on_new_app_users = AsyncMock()

        await users._sync_users_from_projects_groups(dict_member)

        c.data_entities_processor.on_new_app_users.assert_not_called()

    async def test_pseudo_group_migration_called_for_each_user(self) -> None:
        """migrate_group_to_user_by_external_id is called for each synced user."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None

        m1 = SimpleNamespace(id=1, username="alice", name="Alice", public_email="alice@example.com", email="")
        m2 = SimpleNamespace(id=2, username="bob", name="Bob", public_email="bob@example.com", email="")
        dict_member = {1: m1, 2: m2}

        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups(dict_member)

        assert c.data_entities_processor.migrate_group_to_user_by_external_id.call_count == 2

    async def test_migration_failure_logged_not_raised(self) -> None:
        """A failed pseudo-group migration is logged but does not abort."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None

        member = SimpleNamespace(id=3, username="charlie", name="Charlie", public_email="charlie@example.com", email="")
        dict_member = {3: member}

        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock(
            side_effect=Exception("migration failed")
        )

        # Should not raise
        await users._sync_users_from_projects_groups(dict_member)
        c.logger.warning.assert_called()

    async def test_an_account_that_cannot_use_gitlab_is_not_linked(self) -> None:
        """Blocked, banned, deactivated or awaiting accounts sharing an active user's address must not take it."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        rows = {"active": ("active", None), "blocked": ("blocked", None), "banned": ("banned", None),
                "deactivated": ("deactivated", None), "awaiting": ("active", "awaiting"), "plain": (None, None)}
        dict_member = {
            i: SimpleNamespace(id=i, username=key, name=key, public_email="maya@example.com", email="",
                               **({"state": state} if state else {}),
                               **({"membership_state": membership} if membership else {}))
            for i, (key, (state, membership)) in enumerate(rows.items(), start=1)
        }
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups(dict_member)

        linked = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert [u.full_name for u in linked] == ["active", "plain"]

    async def test_a_linked_account_listed_blocked_is_withdrawn(self) -> None:
        """Linked before it was blocked, banned or deactivated, it keeps no grant; an awaiting membership alone
        withdraws nobody, as the user may be an active member elsewhere."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        rows = {1: ("active", None), 2: ("blocked", None), 3: ("banned", None), 4: ("deactivated", None),
                5: ("active", "awaiting")}
        dict_member = {
            i: SimpleNamespace(id=i, username=f"u{i}", name=f"u{i}", public_email=f"u{i}@example.com", email="",
                               state=state, **({"membership_state": membership} if membership else {}))
            for i, (state, membership) in rows.items()
        }
        c.data_entities_processor.get_app_user_links = AsyncMock(return_value=[
            SimpleNamespace(id=f"n-{i}", source_user_id=str(i), email=None) for i in rows
        ])
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await UsersSync(c)._sync_users_from_projects_groups(dict_member)

        gone = c.data_entities_processor.withdraw_app_user_access.await_args.args[1]
        assert sorted(u.source_user_id for u in gone) == ["2", "3", "4"]

    async def test_the_listed_email_is_kept_when_the_profile_has_none(self) -> None:
        """An enterprise user listed with ``email`` (an Owner token on GitLab.com) whose profile, read
        with a non-admin token, has none becomes a user under the listed address (#7158)."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        profile = SimpleNamespace(id=7, username="priya", name="Priya", public_email="")
        listed = SimpleNamespace(id=7, username="priya", name="Priya", email="priya@acme.com")
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups({7: profile}, {7: listed})

        (app_user,) = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert app_user.email == "priya@acme.com"
        assert app_user.source_user_id == "7"
        c.data_entities_processor.migrate_group_to_user_by_external_id.assert_awaited_once_with(
            group_external_id="7", user_email="priya@acme.com", connector_id=c.connector_id,
        )

    async def test_the_profile_email_comes_before_the_listed_one(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        profile = SimpleNamespace(id=8, username="sam", name="Sam", public_email="", email="sam@corp.example")
        listed = SimpleNamespace(id=8, username="sam", name="Sam", email="sam@other.example")
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups({8: profile}, {8: listed})

        (app_user,) = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert app_user.email == "sam@corp.example"

    async def test_skipped_members_are_counted_in_a_warning(self) -> None:
        """Members GitLab shows no email for are skipped, and a warning with the counts says so."""
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        c._is_admin = False
        hidden = SimpleNamespace(id=5, username="noemail", name="No Email", public_email="")
        shown = SimpleNamespace(id=6, username="pub", name="Pub", public_email="pub@example.com")
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups({5: hidden, 6: shown}, {5: hidden, 6: shown})

        (app_user,) = c.data_entities_processor.on_new_app_users.call_args[0][0]
        assert app_user.email == "pub@example.com"
        warnings = [
            call for call in c.logger.log.call_args_list
            if call.args[:2] == (logging.WARNING, "gitlab.users.skipped_without_email")
        ]
        assert len(warnings) == 1
        fields = warnings[0].kwargs["extra"]
        assert (fields["skipped"], fields["members"], fields["admin_token"]) == (1, 2, False)
        assert fields["inactive"] == 0
        assert_not_logged_mock(c.logger, "pub@example.com")

    async def test_inactive_members_are_counted_apart_from_the_email_less(self, caplog: pytest.LogCaptureFixture) -> None:
        """A blocked account and an awaiting membership are not "skipped without email": they are in ``inactive``."""
        c = make_mock_connector()
        c.logger = logging.getLogger("gitlab-users-test")
        c._gitlab_user_id = None
        c.creator_email = None
        c._is_admin = False
        hidden = SimpleNamespace(id=5, username="noemail", name="No Email", public_email="", state="active")
        shown = SimpleNamespace(id=6, username="pub", name="Pub", public_email="pub@example.com", state="active")
        blocked = SimpleNamespace(id=7, username="gone", name="Gone", public_email="", state="blocked")
        awaiting = SimpleNamespace(
            id=8, username="wait", name="Wait", public_email="wait@example.com", state="active",
            membership_state="awaiting",
        )
        members = {5: hidden, 6: shown, 7: blocked, 8: awaiting}
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        with caplog.at_level(logging.INFO, logger="gitlab-users-test"):
            await users._sync_users_from_projects_groups(members, dict(members))

        line = logged_line(caplog.records, logging.WARNING, "gitlab.users.skipped_without_email")
        assert (line.skipped, line.inactive, line.members) == (1, 2, 4)

    async def test_no_warning_when_only_inactive_members_are_left_out(self, caplog: pytest.LogCaptureFixture) -> None:
        """Not linking an account that cannot use GitLab is intended, so it raises no missing-email warning."""
        c = make_mock_connector()
        c.logger = logging.getLogger("gitlab-users-test")
        c._gitlab_user_id = None
        c.creator_email = None
        c._is_admin = False
        shown = SimpleNamespace(id=6, username="pub", name="Pub", public_email="pub@example.com", state="active")
        blocked = SimpleNamespace(id=7, username="gone", name="Gone", public_email="", state="blocked")
        members = {6: shown, 7: blocked}
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        with caplog.at_level(logging.INFO, logger="gitlab-users-test"):
            await users._sync_users_from_projects_groups(members, dict(members))

        assert_event_absent(caplog.records, "gitlab.users.skipped_without_email")

    async def test_no_warning_when_every_member_has_an_email(self) -> None:
        c = make_mock_connector()
        c._gitlab_user_id = None
        c.creator_email = None
        member = SimpleNamespace(id=9, username="pub", name="Pub", public_email="pub@example.com")
        users = UsersSync(c)
        c.data_entities_processor.on_new_app_users = AsyncMock()
        c.data_entities_processor.migrate_group_to_user_by_external_id = AsyncMock()

        await users._sync_users_from_projects_groups({9: member}, {9: member})

        assert not [
            call for call in c.logger.log.call_args_list
            if call.args[1:2] == ("gitlab.users.skipped_without_email",)
        ]


class TestSignedOutDuringUserSync:
    async def test_members_are_not_saved_when_a_later_read_finds_the_sign_in_dead(self) -> None:
        c = make_mock_connector()
        c.run_state.reject("GitLab rejected this connector's sign-in.")
        users = UsersSync(c)
        with pytest.raises(ReconnectRequiredError):
            await users._sync_users_from_projects_groups({1: _make_member()})
        c.data_entities_processor.on_new_app_users.assert_not_awaited()
        c.data_entities_processor.migrate_group_to_user_by_external_id.assert_not_called()

    async def test_profile_reads_stop_once_the_sign_in_is_dead(self) -> None:
        c = make_mock_connector()
        c.run_state.reject("GitLab rejected this connector's sign-in.")
        c.runtime.ds_call = AsyncMock()
        member = _make_member()
        member.attributes = {}
        enriched = await UsersSync(c)._enrich_members_with_full_user({1: member})
        c.runtime.ds_call.assert_not_awaited()
        assert enriched == {1: member}


def test_a_membership_awaiting_approval_never_replaces_an_active_one() -> None:
    """One row per user: a user active in one group and awaiting approval in another stays an active member,
    whichever row is read last."""
    active = SimpleNamespace(id=7, membership_state="active")
    awaiting = SimpleNamespace(id=7, membership_state="awaiting")
    for rows in ((active, awaiting), (awaiting, active)):
        dict_member: dict = {}
        for row in rows:
            _note_member(dict_member, row)
        assert dict_member[7] is active


class TestAfterFailedMemberRead:
    """Why a configured project's member read failed, read from the project itself: a member list may be refused
    while the project reads."""

    @staticmethod
    def _users(found: SimpleNamespace | None) -> UsersSync:
        c = make_mock_connector()
        c.runtime.ds_call = AsyncMock(return_value=found)
        return UsersSync(c)

    async def test_a_project_that_reads_is_not_refused_whatever_its_member_list_answered(self) -> None:
        users = self._users(SimpleNamespace(success=True, status_code=200,
                                            data=SimpleNamespace(id=11, path_with_namespace="acme/web")))
        assert await users._after_failed_member_read("acme/web") == (False, None)
        (method, *args), _ = users.c.runtime.ds_call.await_args
        assert (method, args) == (users.c.data_source.get_project, ["acme/web"])

    @pytest.mark.parametrize("status", [403, 404])
    @pytest.mark.parametrize("project", ["acme/web", 11])
    async def test_a_project_gitlab_refuses_is_refused(self, status: int, project: str | int) -> None:
        users = self._users(SimpleNamespace(success=False, status_code=status, data=None))
        assert await users._after_failed_member_read(project) == (True, None)

    async def test_a_moved_project_is_read_again_under_its_id(self) -> None:
        moved = SimpleNamespace(id=11, path_with_namespace="acme/web-renamed")
        users = self._users(SimpleNamespace(success=True, status_code=200, data=moved))
        assert await users._after_failed_member_read("acme/web") == (False, 11)

    @pytest.mark.parametrize("found", [
        SimpleNamespace(success=True, status_code=200, data=SimpleNamespace(id=11, path_with_namespace="acme/web")),
        SimpleNamespace(success=False, status_code=503, data=None),
    ])
    async def test_a_project_still_at_its_path_or_unread_is_neither(self, found: SimpleNamespace) -> None:
        users = self._users(found)
        assert await users._after_failed_member_read("acme/web") == (False, None)

    async def test_a_read_by_id_is_never_redirected_again(self) -> None:
        users = self._users(SimpleNamespace(success=True, status_code=200,
                                            data=SimpleNamespace(id=11, path_with_namespace="acme/web-renamed")))
        assert await users._after_failed_member_read(11) == (False, None)
