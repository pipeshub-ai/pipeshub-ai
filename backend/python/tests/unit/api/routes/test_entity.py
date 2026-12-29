"""Unit tests for app.api.routes.entity module."""

import asyncio
import copy
import json
import logging
from collections.abc import Callable, Iterator
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.api.routes.entity import (
    TEAM_NAME_TAKEN,
    UserEmailUpdateRequest,
    _owner_rules_allow,
    _validate_and_filter_owner_updates,
    _validate_owner_removal,
    create_team,
    delete_team,
    get_services,
    get_team,
    get_team_users,
    get_user_teams,
    get_users,
    update_team,
    update_user_email,
)
from app.config.constants.arangodb import CollectionNames
from app.config.custom_source_stores import CustomSourcesNotSupported
from app.core.db.errors import SerializationConflict
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.base import PgBase
from app.utils.user_messages import (
    DATABASE_UNREACHABLE,
    PEOPLE_GONE,
    action_failed,
    not_found,
)
from tests.support.log_capture import assert_not_logged_mock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_request(body_dict=None, query_params=None):
    """Create a mock FastAPI Request."""
    req = MagicMock()
    req.state.user = {"userId": "user-1", "orgId": "org-1"}
    req.app.container = MagicMock()
    req.app.container.logger.return_value = MagicMock()
    req.app.state.graph_provider = AsyncMock()
    # A mock's coroutine is truthy, which would read as "retry" to the idempotent writer.
    req.app.state.graph_provider.is_write_conflict = MagicMock(return_value=False)
    req.app.state.graph_provider.find_team_by_name = AsyncMock(return_value=None)

    if body_dict is not None:
        body_bytes = json.dumps(body_dict).encode("utf-8")
        req.body = AsyncMock(return_value=body_bytes)
    else:
        req.body = AsyncMock(return_value=b"{}")

    if query_params:
        req.query_params = query_params
    else:
        req.query_params = {}

    return req


@pytest.fixture(autouse=True)
def _caller_org_is_bound() -> Iterator[None]:
    """The auth middleware binds the caller's org; these tests call handlers directly."""
    with bind(OrgContext("org-1", "user-1", "user", "jwt", "req-test")):
        yield


@pytest.fixture(autouse=True)
def _caller_is_a_member() -> Iterator[AsyncMock]:
    """Every test runs as a plain member unless it patches the role itself."""
    with patch(
        "app.api.routes.entity._caller_is_an_administrator",
        AsyncMock(return_value=False),
    ) as role:
        yield role


def _as_admin(role_patch: AsyncMock) -> None:
    role_patch.return_value = True


def _graph_provider(request):
    return request.app.state.graph_provider


def _logger(request):
    return request.app.container.logger()


# ---------------------------------------------------------------------------
# get_services
# ---------------------------------------------------------------------------

class TestGetServices:
    @pytest.mark.asyncio
    async def test_returns_graph_provider_and_logger(self):
        req = _make_request()
        services = await get_services(req)
        assert "graph_provider" in services
        assert "logger" in services
        assert services["graph_provider"] is req.app.state.graph_provider


# ---------------------------------------------------------------------------
# _validate_owner_removal
# ---------------------------------------------------------------------------

class TestValidateOwnerRemoval:
    @pytest.mark.asyncio
    async def test_empty_user_ids_returns_immediately(self):
        gp = AsyncMock()
        logger = MagicMock()
        # Should not raise, should not call graph_provider
        await _validate_owner_removal(gp, "team-1", [], logger)
        gp.get_team_owner_removal_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_owners_being_removed(self):
        gp = AsyncMock()
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": [],
            "total_owner_count": 2,
        }
        logger = MagicMock()
        await _validate_owner_removal(gp, "team-1", ["user-x"], logger)

    @pytest.mark.asyncio
    async def test_raises_when_all_owners_removed(self):
        gp = AsyncMock()
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": ["user-owner"],
            "total_owner_count": 1,
        }
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _validate_owner_removal(gp, "team-1", ["user-owner"], logger)
        assert exc.value.status_code == 400
        assert "At least one owner must remain" in exc.value.detail

    @pytest.mark.asyncio
    async def test_allows_removal_when_other_owners_remain(self):
        gp = AsyncMock()
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": ["user-owner1"],
            "total_owner_count": 3,
        }
        logger = MagicMock()
        # Should not raise
        await _validate_owner_removal(gp, "team-1", ["user-owner1"], logger)
        logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_it_answers_how_many_owners_the_removal_takes(self) -> None:
        gp = AsyncMock()
        assert await _validate_owner_removal(gp, "team-1", [], MagicMock()) == 0
        gp.get_team_owner_removal_info.assert_not_called()
        gp.get_team_owner_removal_info.return_value = {"owners_being_removed": [], "total_owner_count": 1}
        assert await _validate_owner_removal(gp, "team-1", ["reader"], MagicMock()) == 0
        gp.get_team_owner_removal_info.return_value = {"owners_being_removed": ["o1", "o2"], "total_owner_count": 3}
        assert await _validate_owner_removal(gp, "team-1", ["o1", "o2"], MagicMock()) == 2


# ---------------------------------------------------------------------------
# _validate_and_filter_owner_updates
# ---------------------------------------------------------------------------

class TestValidateAndFilterOwnerUpdates:
    @pytest.mark.asyncio
    async def test_team_not_found_raises_404(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = None
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _validate_and_filter_owner_updates(
                gp, "team-1", [{"userId": "u1", "role": "READER"}], logger
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_team_not_found_empty_team_key(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {"team": None}
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _validate_and_filter_owner_updates(
                gp, "team-1", [{"userId": "u1", "role": "READER"}], logger
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_changes_when_all_owners_unchanged(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER"},
            "owner_count": 2,
        }
        logger = MagicMock()
        filtered, count = await _validate_and_filter_owner_updates(
            gp, "team-1", [{"userId": "u1", "role": "OWNER"}], logger
        )
        assert filtered == []
        assert count == 2
        logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_bulk_operation_on_owners_raises(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER", "u2": "READER"},
            "owner_count": 2,
        }
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _validate_and_filter_owner_updates(
                gp,
                "team-1",
                [
                    {"userId": "u1", "role": "READER"},  # downgrade owner
                    {"userId": "u2", "role": "OWNER"},   # promote reader
                ],
                logger,
            )
        assert exc.value.status_code == 400
        assert "bulk operations" in exc.value.detail.lower() or "Cannot perform bulk" in exc.value.detail

    @pytest.mark.asyncio
    async def test_single_owner_downgrade_allowed_when_others_remain(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER"},
            "owner_count": 2,
        }
        logger = MagicMock()
        filtered, count = await _validate_and_filter_owner_updates(
            gp, "team-1", [{"userId": "u1", "role": "READER"}], logger
        )
        assert len(filtered) == 1
        assert filtered[0]["userId"] == "u1"
        assert count == 2

    @pytest.mark.asyncio
    async def test_single_owner_downgrade_blocked_when_last_owner(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER"},
            "owner_count": 1,
        }
        logger = MagicMock()
        with pytest.raises(HTTPException) as exc:
            await _validate_and_filter_owner_updates(
                gp, "team-1", [{"userId": "u1", "role": "READER"}], logger
            )
        assert exc.value.status_code == 400
        assert "At least one owner must remain" in exc.value.detail

    @pytest.mark.asyncio
    async def test_non_owner_update_passes_through(self):
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "READER"},
            "owner_count": 1,
        }
        logger = MagicMock()
        filtered, count = await _validate_and_filter_owner_updates(
            gp, "team-1", [{"userId": "u1", "role": "OWNER"}], logger
        )
        assert len(filtered) == 1
        assert filtered[0]["role"] == "OWNER"

    @pytest.mark.asyncio
    async def test_a_person_the_request_removes_has_no_role_left_to_change(self) -> None:
        """Judged as the team will be after the removals: owner u1 leaves, so u1's change is no owner update."""
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER", "u2": "READER"},
            "owner_count": 2,
        }
        filtered, count = await _validate_and_filter_owner_updates(
            gp, "team-1", [{"userId": "u1", "role": "READER"}, {"userId": "u2", "role": "WRITER"}], MagicMock(),
            removing={"u1"}, owners_removed=1,
        )
        assert [u["userId"] for u in filtered] == ["u1", "u2"]
        assert count == 1

    @pytest.mark.asyncio
    async def test_the_owners_a_request_removes_do_not_count_toward_the_last_owner(self) -> None:
        gp = AsyncMock()
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"u1": "OWNER"},
            "owner_count": 2,
        }
        with pytest.raises(HTTPException) as exc:
            await _validate_and_filter_owner_updates(
                gp, "team-1", [{"userId": "u1", "role": "READER"}], MagicMock(), removing={"u2"}, owners_removed=1,
            )
        assert exc.value.status_code == 400
        assert "At least one owner must remain" in exc.value.detail


# ---------------------------------------------------------------------------
# create_team
# ---------------------------------------------------------------------------

CREATOR_MONGO_ID = "507f1f77bcf86cd799439011"
MEMBER_MONGO_ID_2 = "507f1f77bcf86cd799439012"
MEMBER_MONGO_ID_3 = "507f1f77bcf86cd799439013"


def _mock_get_graph_user_keys_by_mongo_user_ids(user_ids, org_id=None, chunk_size=500):
    mapping = {
        CREATOR_MONGO_ID: "user-key-1",
        "user-1": "user-key-1",
        MEMBER_MONGO_ID_2: "graph-key-2",
        MEMBER_MONGO_ID_3: "graph-key-3",
    }
    resolved = {mid: mapping[mid] for mid in user_ids if mid in mapping}
    missing = [mid for mid in user_ids if mid not in resolved]
    if missing:
        raise ValueError(f"Users not found in graph: {missing}")
    return resolved


class TestCreateTeam:
    @pytest.mark.asyncio
    async def test_success_basic(self):
        body = {"name": "Team Alpha", "description": "Desc"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {"team": "data"}

        with patch("app.api.routes.entity.uuid.uuid4", return_value="fake-uuid"):
            resp = await create_team(req)

        assert isinstance(resp, JSONResponse)
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert content["status"] == "success"
        assert content["data"] == {"team": "data"}

    @pytest.mark.asyncio
    async def test_the_log_holds_no_team_text_and_no_member_ids(self) -> None:
        req = _make_request({"name": "Project Falcon", "description": "Secret deal",
                             "userRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "READER"}]})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = _mock_get_graph_user_keys_by_mongo_user_ids
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {"team": "data"}

        assert (await create_team(req)).status_code == 200

        log = _logger(req)
        assert "Creating team" in str(log.mock_calls)
        assert_not_logged_mock(log, "Falcon", "Secret deal", MEMBER_MONGO_ID_2, "graph-key-2", "user-key-1")

    @pytest.mark.asyncio
    async def test_name_is_trimmed_and_checked_against_the_org(self) -> None:
        req = _make_request({"name": "  QA Dup Team  "})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.get_team_with_users.return_value = {"id": "t"}

        await create_team(req)

        gp.find_team_by_name.assert_awaited_once_with(
            org_id="org-1", name="QA Dup Team", exclude_team_id=None,
        )
        (nodes, _), _ = gp.batch_upsert_nodes.call_args
        assert nodes[0]["name"] == "QA Dup Team"

    @pytest.mark.asyncio
    async def test_a_name_already_in_the_org_is_409(self) -> None:
        req = _make_request({"name": "qa dup team"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.find_team_by_name.return_value = {"id": "team-2", "name": "QA Dup Team"}

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 409
        assert exc.value.detail == TEAM_NAME_TAKEN
        gp.batch_upsert_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_blank_name_is_400(self) -> None:
        req = _make_request({"name": "   "})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 400
        gp.batch_upsert_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_name_lookup_does_not_block_the_create(self) -> None:
        req = _make_request({"name": "Team"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.find_team_by_name.side_effect = RuntimeError("db down")
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.get_team_with_users.return_value = {"id": "t"}

        resp = await create_team(req)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_not_a_404(self) -> None:
        """The provider answers None to a failed read unless told to raise; "User not
        found" for a person who is there would send them away for good."""
        req = _make_request({"name": "Team"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.side_effect = RuntimeError("LockAcquisitionTimeout")

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 503
        assert exc.value.detail == DATABASE_UNREACHABLE
        gp.get_user_by_user_id.assert_awaited_once_with("user-1", raise_on_error=True)
        gp.batch_upsert_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_user_not_found_raises_404(self):
        body = {"name": "Team"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_failed_node_creation_raises_500(self):
        body = {"name": "Team"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = None

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_failed_edge_creation_raises_500(self):
        body = {"name": "Team"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = None

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_legacy_format_user_ids(self):
        body = {"name": "Team", "userIds": [MEMBER_MONGO_ID_2, MEMBER_MONGO_ID_3], "role": "EDITOR"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = _mock_get_graph_user_keys_by_mongo_user_ids
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {"team": "data"}

        resp = await create_team(req)
        assert resp.status_code == 200
        call_args = gp.batch_create_edges.call_args_list[0]
        edges = call_args[0][0]
        assert len(edges) == 3
        member_edges = [e for e in edges if e["role"] != "OWNER"]
        assert {e["from_id"] for e in member_edges} == {"graph-key-2", "graph-key-3"}

    @pytest.mark.asyncio
    async def test_user_roles_format(self):
        body = {
            "name": "Team",
            "userRoles": [
                {"userId": MEMBER_MONGO_ID_2, "role": "EDITOR"},
                {"userId": MEMBER_MONGO_ID_3, "role": "READER"},
            ],
        }
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = _mock_get_graph_user_keys_by_mongo_user_ids
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {}

        resp = await create_team(req)
        assert resp.status_code == 200
        edges = gp.batch_create_edges.call_args_list[0][0][0]
        assert len(edges) == 3

    @pytest.mark.asyncio
    async def test_creator_not_duplicated_in_user_roles(self):
        req = _make_request({
            "name": "Team",
            "userRoles": [{"userId": CREATOR_MONGO_ID, "role": "READER"}],
        })
        req.state.user = {"userId": CREATOR_MONGO_ID, "orgId": "org-1"}
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.return_value = {}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {}

        resp = await create_team(req)
        assert resp.status_code == 200
        edges = gp.batch_create_edges.call_args_list[0][0][0]
        assert len(edges) == 1
        assert edges[0]["role"] == "OWNER"
        gp.get_graph_user_keys_by_mongo_user_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_missing_member_raises_400(self):
        body = {
            "name": "Team",
            "userRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "READER"}],
        }
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = ValueError(
            f"Users not found in graph: [{MEMBER_MONGO_ID_2}]"
        )

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 400
        # people are told who to remove, never the raw ids
        assert exc.value.detail == "Some people you picked are no longer in this workspace. Remove them and try sharing again."

    @pytest.mark.asyncio
    async def test_unknown_user_id_raises_400(self):
        body = {
            "name": "Team",
            "userRoles": [{"userId": "user-key-1", "role": "READER"}],
        }
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = ValueError(
            "Users not found in graph: ['user-key-1']"
        )

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 400
        # people are told who to remove, never the raw ids
        assert exc.value.detail == "Some people you picked are no longer in this workspace. Remove them and try sharing again."

    @pytest.mark.asyncio
    async def test_empty_user_id_in_roles_skipped(self):
        body = {
            "name": "Team",
            "userRoles": [{"userId": "", "role": "READER"}, {"userId": None, "role": "READER"}],
        }
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        gp.commit_transaction.return_value = True
        gp.get_team_with_users.return_value = {}

        resp = await create_team(req)
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_transaction_exception_triggers_rollback(self):
        body = {"name": "Team"}
        req = _make_request(body)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.side_effect = RuntimeError("db error")

        with pytest.raises(HTTPException) as exc:
            await create_team(req)
        assert exc.value.status_code == 500
        gp.rollback_transaction.assert_called_once_with("tx-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_back", [None, RuntimeError("read timed out")], ids=["none", "raises"])
    async def test_a_failed_read_back_after_the_commit_answers_with_the_team_as_written(
        self, read_back: object
    ) -> None:
        """The team is committed by then. The providers answer None to a failed read, and
        any error response makes the dashboard say "try again", which creates a second
        team; so the response carries the team that was written."""
        req = _make_request({
            "name": "Team", "description": "Desc",
            "userRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "EDITOR"}],
        })
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = _mock_get_graph_user_keys_by_mongo_user_ids
        gp.begin_transaction.return_value = "tx-1"
        gp.batch_upsert_nodes.return_value = True
        gp.batch_create_edges.return_value = True
        if isinstance(read_back, Exception):
            gp.get_team_with_users.side_effect = read_back
        else:
            gp.get_team_with_users.return_value = read_back

        with patch("app.api.routes.entity.uuid.uuid4", return_value="fake-uuid"):
            resp = await create_team(req)

        assert resp.status_code == 200
        data = json.loads(resp.body.decode())["data"]
        assert data["id"] == "fake-uuid"
        assert (data["name"], data["description"]) == ("Team", "Desc")
        assert {(m["id"], m["role"]) for m in data["members"]} == {("user-key-1", "OWNER"), ("graph-key-2", "EDITOR")}
        assert data["memberCount"] == 2
        gp.commit_transaction.assert_awaited_once_with("tx-1")
        gp.rollback_transaction.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    async def test_a_conflict_on_the_edge_write_is_retried_into_one_team(
        self, monkeypatch: pytest.MonkeyPatch, honours_explicit: bool,
    ) -> None:
        """With NEO4J_CREATE_TRANSACTIONS=false the team node commits before its edges;
        a retry must finish that team, not add one."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        req = _make_request({"name": "Team"})
        graph = _TeamGraph(conflicts_on=_EDGE_STATEMENT[honours_explicit], honours_explicit=honours_explicit)
        req.app.state.graph_provider = graph

        resp = await create_team(req)

        assert resp.status_code == 200
        assert len(graph.teams) == 1, graph.teams
        (team_key,) = graph.teams
        assert graph.edges == {("permission", "user-key-1", team_key)}
        assert graph.read_back == [team_key]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    async def test_a_failure_on_the_edge_write_leaves_no_team_unless_the_kill_switch_is_off(
        self, honours_explicit: bool,
    ) -> None:
        req = _make_request({"name": "Team"})
        graph = _TeamGraph(fails_on=_EDGE_STATEMENT[honours_explicit], honours_explicit=honours_explicit)
        req.app.state.graph_provider = graph

        with pytest.raises(HTTPException) as exc:
            await create_team(req)

        assert exc.value.status_code == 500
        assert graph.explicit_requests == [True]
        assert graph.edges == set()
        # With the kill switch off, today's auto-commit keeps the team node without its owner.
        assert len(graph.teams) == (0 if honours_explicit else 1)


class _Conflict(RuntimeError):
    pass


# The edge's statement: the node's, then (outside a transaction) the lock of the owner's memberships, then the edge's; in a transaction the edge's
# statement takes the lock itself.
_EDGE_STATEMENT = {True: 2, False: 3}


class _TeamGraph:
    """One user's teams on Neo4j with NEO4J_EXPLICIT_TRANSACTIONS off: each statement
    lands as it runs, except inside begin_transaction(explicit=True) while
    *honours_explicit* (NEO4J_CREATE_TRANSACTIONS) is on. The write numbered
    *conflicts_on* hits another writer; the one numbered *fails_on* hits an outage."""

    def __init__(self, *, conflicts_on: int | None = None, fails_on: int | None = None,
                 honours_explicit: bool = True) -> None:
        self.logger = MagicMock()
        self.teams: dict[str, dict] = {}
        self.edges: set[tuple[str, str, str]] = set()
        self.read_back: list[str] = []
        self.writes = 0
        self.conflicts_on = conflicts_on
        self.fails_on = fails_on
        self.honours_explicit = honours_explicit
        self.explicit_requests: list[bool | None] = []
        self._snapshots: dict[str, tuple[dict, set]] = {}

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, **_: object) -> dict:
        return {"_key": "user-key-1"}

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:
        return bool(explicit and self.honours_explicit)

    async def begin_transaction(self, read: list | None = None, write: list | None = None,
                                explicit: bool | None = None) -> str:
        self.explicit_requests.append(explicit)
        txn = f"txn-{len(self.explicit_requests)}"
        if explicit and self.honours_explicit:
            self._snapshots[txn] = (copy.deepcopy(self.teams), set(self.edges))
        return txn

    async def commit_transaction(self, txn: str) -> None:
        self._snapshots.pop(txn, None)

    async def rollback_transaction(self, txn: str) -> None:
        # Without a real transaction there is nothing to undo: every statement committed.
        snapshot = self._snapshots.pop(txn, None)
        if snapshot is not None:
            self.teams, self.edges = snapshot

    def is_write_conflict(self, error: BaseException) -> bool:
        return isinstance(error, _Conflict)

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return isinstance(error, _Conflict) and bool(explicit) and self.honours_explicit

    def _statement(self) -> None:
        self.writes += 1
        if self.writes == self.conflicts_on:
            raise _Conflict("DeadlockDetected")
        if self.writes == self.fails_on:
            raise RuntimeError("connection reset")

    async def batch_upsert_nodes(self, nodes: list[dict], collection: str, transaction: str | None = None) -> bool:
        self._statement()
        for node in nodes:
            self.teams.setdefault(node["_key"], {}).update(node)
        return True

    async def batch_create_edges(self, edges: list[dict], collection: str, transaction: str | None = None, *, lock_grants: list = (), lock_held: set | None = None) -> bool:
        self._statement()
        self.edges.update((collection, e["from_id"], e["to_id"]) for e in edges)
        return True

    async def find_team_by_name(self, org_id: str, name: str, exclude_team_id: str | None = None) -> None:
        return None

    async def lock_external_app_memberships(self, grants: list, transaction: str | None = None, *, lock: bool = True) -> list:
        self._statement()      # a statement like any other: it can be the one that conflicts
        return []

    async def get_team_with_users(
        self, team_id: str, org_id: str, user_key: str,
        *, include_service_accounts: bool = False, is_org_admin: bool = False,
    ) -> dict:
        self.read_back.append(team_id)
        return {"_key": team_id, "users": sorted(f for _, f, t in self.edges if t == team_id)}


class TestGetTeam:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_with_users.return_value = {"name": "T1", "users": []}

        resp = await get_team(req, "team-1")
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert content["team"]["name"] == "T1"

    @pytest.mark.asyncio
    async def test_a_member_not_in_the_team_gets_404(self) -> None:
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = None
        gp.get_team_with_users.return_value = {"name": "T1"}

        with pytest.raises(HTTPException) as exc:
            await get_team(req, "team-1")
        assert exc.value.status_code == 404
        assert exc.value.detail == not_found("This team")
        gp.get_team_with_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admin_reads_any_team_in_their_org(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = None
        gp.get_team_with_users.return_value = {"name": "T1", "canEdit": True}

        resp = await get_team(req, "team-1")

        assert resp.status_code == 200
        kwargs = gp.get_team_with_users.await_args.kwargs
        assert kwargs["is_org_admin"] is True
        assert kwargs["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_scopes_lookup_to_callers_org(self) -> None:
        # Security: the team lookup must be scoped to the caller's org so a team
        # id from another org cannot be read.
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_with_users.return_value = {"name": "T1", "users": []}

        await get_team(req, "all_other-org")

        assert gp.get_team_with_users.await_args.kwargs["org_id"] == req.state.user["orgId"]

    @pytest.mark.asyncio
    async def test_user_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_team_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_with_users.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_generic_exception_raises_500(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_with_users.side_effect = RuntimeError("unexpected")

        with pytest.raises(HTTPException) as exc:
            await get_team(req, "team-1")
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_http_exception_re_raised(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_with_users.side_effect = HTTPException(status_code=403, detail="forbidden")

        with pytest.raises(HTTPException) as exc:
            await get_team(req, "team-1")
        assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# update_team
# ---------------------------------------------------------------------------

class TestUpdateTeam:
    def _setup_authorized_request(self, body_dict):
        req = _make_request(body_dict)
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_edge.return_value = {"role": "OWNER"}
        gp.update_node.return_value = True
        gp.get_team_with_users.return_value = {"team": "updated"}
        gp.get_team_owner_removal_info.return_value = {"owners_being_removed": [], "total_owner_count": 1, "inactive_owners": []}
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = (
            _mock_get_graph_user_keys_by_mongo_user_ids
        )
        return req, gp

    @pytest.mark.asyncio
    async def test_success_update_name(self):
        req, gp = self._setup_authorized_request({"name": "New Name"})
        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert content["message"] == "Team updated successfully"

    @pytest.mark.asyncio
    async def test_success_update_description(self):
        req, gp = self._setup_authorized_request({"description": "New desc"})
        resp = await update_team(req, "team-1")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_user_not_found(self):
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_permission_edge(self):
        """Answered like delete: no role on the team reads as no such team."""
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 404
        assert exc.value.detail == not_found("This team")
        gp.update_node.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_team_that_is_not_there_is_404(self) -> None:
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_document.return_value = None
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 404
        gp.update_node.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admin_can_update_a_team_they_are_not_in(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup_authorized_request({
            "name": "Renamed",
            "addUserRoles": [{"userId": "user-1", "role": "READER"}],
        })
        gp.get_document.return_value = {"_key": "team-1", "orgId": "org-1"}
        gp.get_edge.return_value = None

        resp = await update_team(req, "team-1")

        assert resp.status_code == 200
        assert gp.update_node.await_args.args[2]["name"] == "Renamed"
        assert gp.get_team_with_users.await_args.kwargs["is_org_admin"] is True
        # with no role of their own to keep, the admin can add themselves
        edges = gp.batch_create_edges.call_args.args[0]      # through the store: the edges, then keywords
        assert [e["from_id"] for e in edges] == ["user-key-1"]

    @pytest.mark.asyncio
    async def test_an_admin_cannot_update_a_team_in_another_org(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup_authorized_request({"name": "X"})
        gp.get_document.return_value = {"_key": "team-1", "orgId": "other-org"}
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 404
        gp.update_node.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admin_who_is_a_reader_may_still_update(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup_authorized_request({"description": "d"})
        gp.get_document.return_value = {"_key": "team-1", "orgId": "org-1"}
        gp.get_edge.return_value = {"role": "READER"}

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_rename_is_trimmed(self) -> None:
        req, gp = self._setup_authorized_request({"name": "  Spaced  "})
        await update_team(req, "team-1")
        assert gp.update_node.await_args.args[2]["name"] == "Spaced"
        gp.find_team_by_name.assert_awaited_once_with(
            org_id="org-1", name="Spaced", exclude_team_id="team-1",
        )

    @pytest.mark.asyncio
    async def test_rename_to_a_name_taken_in_the_org_is_409(self) -> None:
        req, gp = self._setup_authorized_request({"name": "qa dup team"})
        gp.find_team_by_name.return_value = {"id": "team-2", "name": "QA Dup Team"}

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 409
        assert exc.value.detail == TEAM_NAME_TAKEN
        gp.update_node.assert_not_called()

    @pytest.mark.asyncio
    async def test_rename_to_blank_is_400(self) -> None:
        req, gp = self._setup_authorized_request({"name": "   "})

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 400
        gp.update_node.assert_not_called()

    @pytest.mark.asyncio
    async def test_description_only_update_skips_the_name_check(self) -> None:
        req, gp = self._setup_authorized_request({"description": "New"})
        await update_team(req, "team-1")
        gp.find_team_by_name.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_owner_permission(self):
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = {"role": "READER"}

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_team_not_found_on_update(self):
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = {"role": "OWNER"}
        gp.update_node.return_value = None

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_remove_users(self):
        body = {
            "name": "T",
            "removeUserIds": [MEMBER_MONGO_ID_2, MEMBER_MONGO_ID_3],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": [],
            "total_owner_count": 1,
        }
        gp.delete_team_member_edges.return_value = ["e1", "e2"]

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.delete_team_member_edges.assert_called_once_with(
            team_id="team-1",
            user_ids=["graph-key-2", "graph-key-3"],
            transaction=ANY,
        )

    @pytest.mark.asyncio
    async def test_add_users_legacy_format(self):
        body = {"name": "T", "addUserIds": [MEMBER_MONGO_ID_2], "role": "EDITOR"}
        req, gp = self._setup_authorized_request(body)
        gp.batch_create_edges.return_value = True

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.batch_create_edges.assert_called_once()
        edges = gp.batch_create_edges.call_args[0][0]
        assert edges[0]["from_id"] == "graph-key-2"

    @pytest.mark.asyncio
    async def test_add_users_new_format(self):
        body = {
            "name": "T",
            "addUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.batch_create_edges.return_value = True

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        edges = gp.batch_create_edges.call_args[0][0]
        assert edges[0]["from_id"] == "graph-key-2"

    @pytest.mark.asyncio
    async def test_add_user_skips_creator(self):
        body = {
            "name": "T",
            "addUserRoles": [{"userId": "user-1", "role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.get_graph_user_keys_by_mongo_user_ids.assert_called_once()
        gp.batch_create_edges.assert_not_called()

    @pytest.mark.asyncio
    async def test_add_users_missing_member_raises_400(self):
        body = {
            "name": "T",
            "addUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_graph_user_keys_by_mongo_user_ids.side_effect = ValueError(
            f"Users not found in graph: [{MEMBER_MONGO_ID_2}]"
        )

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 400
        # people are told who to remove, never the raw ids
        assert exc.value.detail == "Some people you picked are no longer in this workspace. Remove them and try sharing again."

    @pytest.mark.asyncio
    async def test_update_user_roles(self):
        body = {
            "name": "T",
            "updateUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "EDITOR"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"graph-key-2": "READER"},
            "owner_count": 1,
        }
        gp.batch_update_team_member_roles.return_value = [{"userId": "graph-key-2"}]

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.batch_update_team_member_roles.assert_called_once()
        user_roles = gp.batch_update_team_member_roles.call_args.kwargs["user_roles"]
        assert user_roles[0]["userId"] == "graph-key-2"

    @pytest.mark.asyncio
    async def test_update_user_roles_invalid_entries_skipped(self):
        body = {
            "name": "T",
            "updateUserRoles": [{"userId": "", "role": "READER"}, {"role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        # No valid user roles, so batch_update should not be called
        gp.batch_update_team_member_roles.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_user_roles_no_changes_needed(self):
        body = {
            "name": "T",
            "updateUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "OWNER"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"graph-key-2": "OWNER"},
            "owner_count": 1,
        }

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_update_user_roles_batch_error(self):
        body = {
            "name": "T",
            "updateUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "EDITOR"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"graph-key-2": "READER"},
            "owner_count": 1,
        }
        gp.batch_update_team_member_roles.side_effect = RuntimeError("db fail")

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_add_user_roles_with_empty_user_id(self):
        """Continue when userId is empty in addUserRoles."""
        body = {
            "name": "T",
            "addUserRoles": [
                {"userId": "", "role": "READER"},
                {"userId": MEMBER_MONGO_ID_2, "role": "READER"},
            ],
        }
        req, gp = self._setup_authorized_request(body)
        gp.batch_create_edges.return_value = True

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        edges = gp.batch_create_edges.call_args[0][0]
        assert len(edges) == 1
        assert edges[0]["from_id"] == "graph-key-2"

    @pytest.mark.asyncio
    async def test_add_users_batch_create_returns_falsy(self):
        """Cover branch: batch_create_edges returns falsy."""
        body = {
            "name": "T",
            "addUserRoles": [{"userId": MEMBER_MONGO_ID_2, "role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.batch_create_edges.return_value = None

        resp = await update_team(req, "team-1")
        # Should still succeed, just won't log about added users
        assert resp.status_code == 200

    @pytest.mark.asyncio
    async def test_remove_users_returns_empty(self):
        """Cover branch 412->416: deleted_list is empty/falsy."""
        body = {"name": "T", "removeUserIds": [MEMBER_MONGO_ID_2]}
        req, gp = self._setup_authorized_request(body)
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": [],
            "total_owner_count": 1,
        }
        gp.delete_team_member_edges.return_value = []

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.delete_team_member_edges.assert_called_once_with(
            team_id="team-1",
            user_ids=["graph-key-2"],
            transaction=ANY,
        )

    @pytest.mark.asyncio
    async def test_remove_users_ignores_falsy_ids(self):
        body = {"name": "T", "removeUserIds": ["", MEMBER_MONGO_ID_2]}
        req, gp = self._setup_authorized_request(body)
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": [],
            "total_owner_count": 1,
        }
        gp.delete_team_member_edges.return_value = ["e1"]

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.get_graph_user_keys_by_mongo_user_ids.assert_called_once()
        assert MEMBER_MONGO_ID_2 in gp.get_graph_user_keys_by_mongo_user_ids.call_args[0][0]
        gp.delete_team_member_edges.assert_called_once_with(
            team_id="team-1",
            user_ids=["graph-key-2"],
            transaction=ANY,
        )

    @pytest.mark.asyncio
    async def test_combined_member_ops_single_resolve(self):
        body = {
            "name": "T",
            "removeUserIds": [MEMBER_MONGO_ID_2],
            "updateUserRoles": [{"userId": MEMBER_MONGO_ID_3, "role": "WRITER"}],
            "addUserRoles": [{"userId": MEMBER_MONGO_ID_3, "role": "READER"}],
        }
        req, gp = self._setup_authorized_request(body)
        gp.get_team_owner_removal_info.return_value = {
            "owners_being_removed": [],
            "total_owner_count": 1,
        }
        gp.delete_team_member_edges.return_value = ["e1"]
        gp.get_team_permissions_and_owner_count.return_value = {
            "team": {"_key": "team-1"},
            "permissions": {"graph-key-3": "READER"},
            "owner_count": 1,
        }
        gp.batch_update_team_member_roles.return_value = [{"userId": "graph-key-3"}]
        gp.batch_create_edges.return_value = True

        resp = await update_team(req, "team-1")
        assert resp.status_code == 200
        gp.get_graph_user_keys_by_mongo_user_ids.assert_called_once()
        resolved_ids = set(gp.get_graph_user_keys_by_mongo_user_ids.call_args[0][0])
        assert resolved_ids == {MEMBER_MONGO_ID_2, MEMBER_MONGO_ID_3}

    @pytest.mark.asyncio
    async def test_generic_exception_raises_500(self):
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = {"role": "OWNER"}
        gp.update_node.side_effect = RuntimeError("oops")

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_http_exception_re_raised(self):
        req = _make_request({"name": "X"})
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = {"role": "OWNER"}
        gp.update_node.side_effect = HTTPException(status_code=409, detail="conflict")

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")
        assert exc.value.status_code == 409

class _TeamUpdateGraph:
    """One team on a store where each write lands as it runs, except inside begin_transaction(explicit=True)
    while *honours_explicit* (NEO4J_CREATE_TRANSACTIONS): there a rollback restores what was there before.
    *fail* names a write that raises an outage; *conflict_on* names one that collides with another writer *conflicts*
    times, raising *conflict_error*. *between_attempts* is another edit that commits after a rolled-back attempt."""

    conflict_error: type[Exception] = _Conflict

    def __init__(self, perms: dict[str, str], *, fail: str | None = None, conflict_on: str | None = None,
                 conflicts: int = 1, honours_explicit: bool = True,
                 between_attempts: Callable[[dict[str, str]], None] | None = None) -> None:
        self.logger = MagicMock()
        self.team = {"_key": "team-1", "name": "Old", "orgId": "org-1"}
        self.perms = dict(perms)
        self.inactive: set[str] = set()      # removed or deactivated people
        self.fail, self.conflict_on, self.conflicts, self.honours_explicit = fail, conflict_on, conflicts, honours_explicit
        self.begun: list[bool | None] = []
        self.write_txns: list[tuple[str, str | None]] = []
        self.calls: list[tuple[str, str | None]] = []      # owner-rule reads and writes, in order, with their transaction
        self.between_attempts = between_attempts
        self._snapshots: dict[str, tuple[dict, dict]] = {}

    def opens_explicit_transaction(self, explicit: bool | None) -> bool:
        return bool(explicit and self.honours_explicit)

    async def begin_transaction(self, read=None, write=None, explicit: bool | None = None) -> str:
        self.begun.append(explicit)
        txn = f"txn-{len(self.begun)}"
        if self.opens_explicit_transaction(explicit):
            self._snapshots[txn] = (copy.deepcopy(self.team), dict(self.perms))
        return txn

    async def commit_transaction(self, txn: str) -> None:
        self._snapshots.pop(txn, None)

    async def rollback_transaction(self, txn: str) -> None:
        snapshot = self._snapshots.pop(txn, None)
        if snapshot is not None:
            self.team, self.perms = snapshot
        if self.between_attempts is not None:
            self.between_attempts(self.perms)
            self.between_attempts = None

    def is_write_conflict(self, error: BaseException) -> bool:
        return isinstance(error, _Conflict)

    def is_transient_error(self, error: BaseException, *, explicit: bool | None = None) -> bool:
        return False

    def _write(self, name: str, transaction: str | None) -> None:
        self.write_txns.append((name, transaction))
        self.calls.append((name, transaction))
        if name == self.conflict_on and self.conflicts > 0:
            self.conflicts -= 1
            raise self.conflict_error("DeadlockDetected")
        if name == self.fail:
            raise RuntimeError("connection reset")

    async def get_user_by_user_id(self, user_id: str, **_: object) -> dict:
        return {"_key": user_id}

    async def get_document(self, key: str, collection: str, **_: object) -> dict | None:
        return copy.deepcopy(self.team) if key == "team-1" else None

    async def get_edge(self, from_id: str, from_coll: str, to_id: str, to_coll: str, coll: str, **_: object) -> dict | None:
        role = self.perms.get(from_id) if to_id == "team-1" else None
        return {"role": role} if role else None

    async def find_team_by_name(self, **_: object) -> None:
        return None

    async def get_graph_user_keys_by_mongo_user_ids(self, ids: list[str], org_id=None, *, chunk_size: int) -> dict[str, str]:
        if gone := sorted(i for i in ids if i.startswith("gone")):
            raise ValueError(f"Users not found in graph: {gone}")
        return {i: i for i in ids}

    async def get_team_owner_removal_info(self, team_id: str, user_ids: list[str], transaction=None) -> dict:
        self.calls.append(("get_team_owner_removal_info", transaction))
        owners = [u for u, r in self.perms.items() if r == "OWNER"]
        named = [u for u in user_ids if u in owners]
        return {"owners_being_removed": named, "total_owner_count": len(set(owners) - self.inactive),
                "inactive_owners": [u for u in named if u in self.inactive]}

    async def get_team_permissions_and_owner_count(self, team_id: str, user_ids: list[str], transaction=None) -> dict:
        self.calls.append(("get_team_permissions_and_owner_count", transaction))
        return {"team": copy.deepcopy(self.team), "permissions": {u: self.perms[u] for u in user_ids if u in self.perms},
                "owner_count": sum(r == "OWNER" and u not in self.inactive for u, r in self.perms.items()),
                "inactive_owners": [u for u in user_ids if self.perms.get(u) == "OWNER" and u in self.inactive]}

    async def get_team_with_users(self, team_id: str, org_id: str, user_key: str, **_: object) -> dict:
        return {"id": team_id, "name": self.team["name"], "members": dict(self.perms)}

    async def update_node(self, key: str, collection: str, updates: dict, transaction=None) -> bool:
        self._write("update_node", transaction)
        self.team.update(updates)
        return True

    async def delete_team_member_edges(self, team_id: str, user_ids: list[str], transaction=None) -> list[dict]:
        self._write("delete_team_member_edges", transaction)
        return [{"from_id": u, "role": self.perms.pop(u)} for u in user_ids if u in self.perms]

    async def batch_update_team_member_roles(self, team_id: str, user_roles: list[dict], timestamp: int, transaction=None) -> list[dict]:
        self._write("batch_update_team_member_roles", transaction)
        done = [ur for ur in user_roles if ur["userId"] in self.perms]
        for ur in done:
            self.perms[ur["userId"]] = ur["role"]
        return done

    async def batch_create_edges(self, edges: list[dict], collection: str, transaction=None, **_: object) -> bool:
        self._write("batch_create_edges", transaction)
        for e in edges:
            self.perms[e["from_id"]] = e["role"]
        return True

    async def lock_external_app_memberships(self, grants: list, transaction=None, **_: object) -> list:
        return []      # the added members hold no flagged membership here: the team write's read finds none


_OWNER_AND_READERS = {"user-1": "OWNER", "c": "READER", "d": "READER"}
_EDIT = {"name": "New", "removeUserIds": ["d"], "updateUserRoles": [{"userId": "c", "role": "WRITER"}],
         "addUserRoles": [{"userId": "e", "role": "READER"}]}
_EDITED = {"user-1": "OWNER", "c": "WRITER", "e": "READER"}

_REFUSALS = [
    pytest.param({"user-1": "OWNER", "d": "READER"},
                 {"name": "New", "removeUserIds": ["d"], "addUserRoles": [{"userId": "gone-1", "role": "READER"}]},
                 PEOPLE_GONE, id="people_gone"),
    pytest.param({"user-1": "OWNER", "b": "OWNER", "c": "READER", "d": "READER"},
                 {"name": "New", "removeUserIds": ["d"],
                  "updateUserRoles": [{"userId": "b", "role": "READER"}, {"userId": "c", "role": "WRITER"}]},
                 "Cannot perform bulk operations on Owner permissions. Please update Owners one at a time.", id="bulk_owner"),
    pytest.param({"user-1": "OWNER", "b": "OWNER"},
                 {"name": "New", "removeUserIds": ["b"], "updateUserRoles": [{"userId": "user-1", "role": "READER"}]},
                 "Cannot remove all owners from the team. At least one owner must remain.", id="last_owner_after_removal"),
    pytest.param({"user-1": "OWNER", "d": "READER"}, {"name": "New", "removeUserIds": ["user-1"]},
                 "Cannot remove all owners from the team. At least one owner must remain.", id="remove_the_last_owner"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("inactive", "refused"), [(set(), False), ({"user-1"}, True)])
async def test_an_owner_lowered_in_both_lists_is_one_owner_less(inactive: set[str], refused: bool) -> None:
    graph = _TeamUpdateGraph({"user-1": "OWNER", "b": "OWNER"})
    graph.inactive = inactive
    change = [{"userId": "b", "role": "READER"}]
    if refused:      # the owner who would stay is not active
        with pytest.raises(HTTPException) as exc:
            await _owner_rules_allow(graph, "team-1", [], change, MagicMock(), lowered=["b"])
        assert exc.value.status_code == 400
    else:
        assert await _owner_rules_allow(graph, "team-1", [], change, MagicMock(), lowered=["b"]) == change


class _PostgresShapedGraph(_TeamUpdateGraph):
    """Collides the way PostgreSQL does, and is asked about it the way PostgresGraphProvider answers."""

    conflict_error = SerializationConflict
    is_write_conflict = PgBase.is_write_conflict


def _applied_lines(logger: MagicMock) -> list[str]:
    return [c.args[0] for c in logger.info.call_args_list if str(c.args[0]).startswith(("Removed ", "Updated ", "Added "))]


def _transaction_errors(logger: MagicMock) -> list[str]:
    # GraphDataStore logs a rollback at its error class's level through logger.log.
    return [str(c.args[1]) for c in logger.log.call_args_list
            if c.args[0] >= logging.ERROR and "Transaction failed" in str(c.args[1])]


def _error_lines(logger: MagicMock) -> list[object]:
    return [*logger.error.call_args_list, *(c for c in logger.log.call_args_list if c.args[0] >= logging.ERROR)]


class TestUpdateTeamIsAllOrNothing:
    """A request the team service refuses or fails changes nothing; an accepted one lands whole, in one transaction."""

    @pytest.fixture(autouse=True)
    def _bump(self) -> Iterator[AsyncMock]:
        with patch("app.api.routes.entity._principals_changed", AsyncMock()) as bump:
            yield bump

    @staticmethod
    def _request(graph: _TeamUpdateGraph, body: dict) -> MagicMock:
        req = _make_request(body)
        req.app.state.graph_provider = graph
        return req

    @pytest.mark.asyncio
    @pytest.mark.parametrize("honours_explicit", [True, False], ids=["create_transactions", "kill_switch"])
    @pytest.mark.parametrize(("perms", "body", "detail"), _REFUSALS)
    async def test_a_refused_update_writes_nothing_and_opens_no_transaction(
        self, _bump: AsyncMock, perms: dict, body: dict, detail: str, honours_explicit: bool,
    ) -> None:
        graph = _TeamUpdateGraph(perms, honours_explicit=honours_explicit)
        req = self._request(graph, body)

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")

        assert (exc.value.status_code, exc.value.detail) == (400, detail)
        assert (graph.team["name"], graph.perms) == ("Old", perms)
        assert graph.begun == [] and graph.write_txns == []
        _bump.assert_not_awaited()
        logger = _logger(req)
        assert _transaction_errors(logger) == []
        # A refusal is the caller's to fix, so nothing reaches ERROR; gone members are named once at WARNING.
        assert _error_lines(logger) == []
        expected = ["Team member lookup failed: %s"] if detail == PEOPLE_GONE else []
        assert [c.args[0] for c in logger.warning.call_args_list if c.args[0].startswith("Team member")] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("fail", "detail"), [
        ("update_node", "Failed to update team"),
        ("delete_team_member_edges", "Failed to update team"),
        ("batch_update_team_member_roles", action_failed("update these people's roles")),
        ("batch_create_edges", "Failed to update team"),
    ])
    async def test_a_write_that_fails_partway_rolls_the_whole_edit_back(self, fail: str, detail: str) -> None:
        graph = _TeamUpdateGraph(_OWNER_AND_READERS, fail=fail)
        req = self._request(graph, _EDIT)

        with pytest.raises(HTTPException) as exc:
            await update_team(req, "team-1")

        assert (exc.value.status_code, exc.value.detail) == (500, detail)
        assert (graph.team["name"], graph.perms) == ("Old", _OWNER_AND_READERS)
        # Logged once, by the transaction that rolled back.
        assert len(_error_lines(_logger(req))) == 1
        assert len(_transaction_errors(_logger(req))) == 1
        assert _applied_lines(_logger(req)) == []      # nothing reported as done for the attempt that rolled back

    @pytest.mark.asyncio
    async def test_an_accepted_update_lands_whole_in_one_transaction(self, _bump: AsyncMock) -> None:
        graph = _TeamUpdateGraph(_OWNER_AND_READERS)
        req = self._request(graph, _EDIT)

        resp = await update_team(req, "team-1")

        assert resp.status_code == 200
        assert (graph.team["name"], graph.perms) == ("New", _EDITED)
        assert _applied_lines(_logger(req)) == [
            "Removed 1 users from team team-1", "Updated 1 user roles in batch", "Added 1 users to team team-1",
        ]
        assert graph.begun == [True]
        assert graph.write_txns == [
            ("update_node", "txn-1"), ("delete_team_member_edges", "txn-1"),
            ("batch_update_team_member_roles", "txn-1"), ("batch_create_edges", "txn-1"),
        ]
        # The early check outside it, then the same check again inside, after the team-node write that fences it.
        assert graph.calls == [
            ("get_team_owner_removal_info", None), ("get_team_permissions_and_owner_count", None),
            ("update_node", "txn-1"),
            ("get_team_owner_removal_info", "txn-1"), ("get_team_permissions_and_owner_count", "txn-1"),
            ("delete_team_member_edges", "txn-1"), ("batch_update_team_member_roles", "txn-1"), ("batch_create_edges", "txn-1"),
        ]
        _bump.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conflict_on", ["delete_team_member_edges", "batch_update_team_member_roles"])
    async def test_a_write_conflict_reruns_the_whole_edit_once(self, monkeypatch: pytest.MonkeyPatch, conflict_on: str) -> None:
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        graph = _TeamUpdateGraph(_OWNER_AND_READERS, conflict_on=conflict_on)
        req = self._request(graph, _EDIT)

        resp = await update_team(req, "team-1")

        assert resp.status_code == 200
        assert (graph.team["name"], graph.perms) == ("New", _EDITED)
        assert graph.begun == [True, True]
        # Reported once, for the attempt that committed, not again for the one rolled back.
        assert _applied_lines(_logger(req)) == [
            "Removed 1 users from team team-1", "Updated 1 user roles in batch", "Added 1 users to team team-1",
        ]

    @pytest.mark.asyncio
    async def test_a_postgresql_conflict_in_the_role_write_reruns_the_whole_edit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The route asks the provider whether the error is a conflict; PostgreSQL's answer must send it to the retry."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        graph = _PostgresShapedGraph(_OWNER_AND_READERS, conflict_on="batch_update_team_member_roles")

        resp = await update_team(self._request(graph, _EDIT), "team-1")

        assert resp.status_code == 200
        assert (graph.team["name"], graph.perms) == ("New", _EDITED)
        assert graph.begun == [True, True]

    @pytest.mark.asyncio
    async def test_a_retry_that_finds_a_concurrent_owner_change_refuses_and_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two owners; this edit downgrades one. Its first attempt collides, and meanwhile another edit downgrades the
        other owner. Replaying the first decision would leave the team with no owner."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

        def other_owner_downgraded(perms: dict[str, str]) -> None:
            perms["b"] = "READER"

        graph = _TeamUpdateGraph({"user-1": "OWNER", "b": "OWNER"}, conflict_on="batch_update_team_member_roles",
                                 between_attempts=other_owner_downgraded)
        body = {"name": "New", "updateUserRoles": [{"userId": "user-1", "role": "READER"}]}

        with pytest.raises(HTTPException) as exc:
            await update_team(self._request(graph, body), "team-1")

        assert (exc.value.status_code, exc.value.detail) == (
            400, "Cannot remove all owners from the team. At least one owner must remain.")
        assert graph.begun == [True, True]          # a refusal is not retried
        assert (graph.team["name"], graph.perms) == ("Old", {"user-1": "OWNER", "b": "READER"})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("conflict_on", ["batch_update_team_member_roles", "delete_team_member_edges"])
    async def test_a_write_that_keeps_colliding_is_a_conflict_the_person_can_retry(
        self, monkeypatch: pytest.MonkeyPatch, conflict_on: str,
    ) -> None:
        """Another edit of the same team kept winning: a 409 that says so, not our 500."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        graph = _TeamUpdateGraph(_OWNER_AND_READERS, conflict_on=conflict_on, conflicts=100)

        with pytest.raises(HTTPException) as exc:
            await update_team(self._request(graph, _EDIT), "team-1")

        assert exc.value.status_code == 409
        assert exc.value.detail == {
            "reasonCode": "team_changed_meanwhile",
            "message": "Someone else changed this team at the same time. Refresh the page and try again.",
        }
        assert "Deadlock" not in str(exc.value.detail) and "team-1" not in str(exc.value.detail)
        assert len(graph.begun) > 1
        assert (graph.team["name"], graph.perms) == ("Old", _OWNER_AND_READERS)

    @pytest.mark.asyncio
    async def test_the_request_is_logged_as_counts_without_names_or_ids(self) -> None:
        graph = _TeamUpdateGraph({"user-1": "OWNER", "uid-carol": "READER", "uid-dave": "READER"})
        body = {"name": "Mergers Taskforce", "description": "Project Falcon acquisition", "removeUserIds": ["uid-dave"],
                "updateUserRoles": [{"userId": "uid-carol", "role": "WRITER"}],
                "addUserRoles": [{"userId": "uid-erin", "role": "READER"}]}
        req = self._request(graph, body)

        await update_team(req, "team-1")

        logger = _logger(req)
        calls = [c for m in (logger.debug, logger.info, logger.warning, logger.error) for c in m.call_args_list]
        printed = " ".join(str(c.args[0]) % c.args[1:] if len(c.args) > 1 else str(c.args[0]) for c in calls)
        assert "Updating team team-1: rename=True, adding 1, removing 1, changing 1 roles" in printed
        for private in ("Mergers Taskforce", "Project Falcon", "uid-"):
            assert private not in printed

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("perms", "body", "after"), [
        pytest.param({"user-1": "OWNER", "b": "OWNER", "c": "READER"},
                     {"name": "New", "removeUserIds": ["b"], "updateUserRoles": [{"userId": "c", "role": "WRITER"}],
                      "addUserRoles": [{"userId": "e", "role": "READER"}]},
                     {"user-1": "OWNER", "c": "WRITER", "e": "READER"}, id="remove_an_owner_of_two"),
        # A role change for someone the same request removes is a no-op, as on main (their edge goes first).
        pytest.param({"user-1": "OWNER", "b": "OWNER"},
                     {"name": "New", "removeUserIds": ["b"], "updateUserRoles": [{"userId": "b", "role": "READER"}]},
                     {"user-1": "OWNER"}, id="remove_and_rerole_the_same_person"),
    ])
    async def test_what_main_accepts_is_still_accepted(self, perms: dict, body: dict, after: dict) -> None:
        graph = _TeamUpdateGraph(perms)

        resp = await update_team(self._request(graph, body), "team-1")

        assert resp.status_code == 200
        assert (graph.team["name"], graph.perms) == ("New", after)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("perms", "inactive", "body"), [
        pytest.param({"user-1": "OWNER", "off": "OWNER"}, {"off"}, {"removeUserIds": ["user-1"]}, id="leaves"),
        pytest.param({"user-1": "OWNER", "off": "OWNER"}, {"off"},
                     {"updateUserRoles": [{"userId": "user-1", "role": "READER"}]}, id="steps_down"),
        pytest.param({"user-1": "OWNER", "b": "OWNER", "off": "OWNER"}, {"off"},
                     {"removeUserIds": ["b", "user-1"]}, id="all_active_owners_at_once"),
        pytest.param({"user-1": "OWNER", "b": "OWNER", "off": "OWNER"}, {"off"},
                     {"removeUserIds": ["user-1"], "updateUserRoles": [{"userId": "b", "role": "READER"}]}, id="one_leaves_one_lowered"),
        pytest.param({"user-1": "OWNER", "b": "OWNER", "off": "OWNER"}, {"off"},
                     {"removeUserIds": ["user-1"], "addUserRoles": [{"userId": "b", "role": "READER"}]}, id="one_leaves_one_added_lower"),
        # Nobody active owns the team: an administrator names an active owner first.
        pytest.param({"off": "OWNER", "c": "READER"}, {"off"}, {"removeUserIds": ["off"]}, id="the_only_owner_is_inactive"),
    ])
    async def test_the_last_active_owner_stays(self, perms: dict, inactive: set, body: dict) -> None:
        graph = _TeamUpdateGraph(perms)
        graph.inactive = inactive
        with patch("app.api.routes.entity._caller_is_an_administrator", AsyncMock(return_value=True)):
            with pytest.raises(HTTPException) as exc:
                await update_team(self._request(graph, body), "team-1")

        assert (exc.value.status_code, exc.value.detail) == (
            400, "Cannot remove all owners from the team. At least one owner must remain.")
        assert graph.perms == perms
        assert graph.write_txns == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("body", "after"), [
        ({"removeUserIds": ["off"]}, {"user-1": "OWNER"}),
        ({"updateUserRoles": [{"userId": "off", "role": "READER"}]}, {"user-1": "OWNER", "off": "READER"}),
        ({"addUserRoles": [{"userId": "off", "role": "READER"}]}, {"user-1": "OWNER", "off": "READER"}),
    ], ids=["remove", "lower", "add_lower"])
    async def test_an_active_owner_may_take_the_role_from_an_inactive_one(self, body: dict, after: dict) -> None:
        graph = _TeamUpdateGraph({"user-1": "OWNER", "off": "OWNER"})
        graph.inactive = {"off"}

        resp = await update_team(self._request(graph, body), "team-1")

        assert resp.status_code == 200
        assert graph.perms == after

    @pytest.mark.asyncio
    async def test_an_owner_switched_off_between_two_attempts_no_longer_counts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        graph = _TeamUpdateGraph({"user-1": "OWNER", "b": "OWNER"}, conflict_on="delete_team_member_edges",
                                 between_attempts=lambda _perms: graph.inactive.add("b"))

        with pytest.raises(HTTPException) as exc:
            await update_team(self._request(graph, {"removeUserIds": ["user-1"]}), "team-1")

        assert exc.value.status_code == 400
        assert graph.perms == {"user-1": "OWNER", "b": "OWNER"}

    @pytest.mark.asyncio
    async def test_with_the_kill_switch_a_failed_write_keeps_the_earlier_ones(self) -> None:
        """NEO4J_CREATE_TRANSACTIONS=false auto-commits each statement: the documented limit, as for create_team."""
        graph = _TeamUpdateGraph(_OWNER_AND_READERS, fail="batch_update_team_member_roles", honours_explicit=False)

        with pytest.raises(HTTPException) as exc:
            await update_team(self._request(graph, _EDIT), "team-1")

        assert exc.value.status_code == 500
        assert graph.begun == [True]
        assert (graph.team["name"], graph.perms) == ("New", {"user-1": "OWNER", "c": "READER"})


class TestDeleteTeam:
    def _setup(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "user-key-1"}
        gp.get_document.return_value = {"_key": "team-1"}
        gp.get_edge.return_value = {"role": "OWNER"}
        return req, gp

    @pytest.mark.asyncio
    async def test_a_team_that_is_not_there_is_not_a_permissions_problem(self):
        """Deleting a team removes its permission edges along with it.

        So a team that is already gone has no edge either, and checking the
        edge first reported that as "you are not allowed" - which tells the
        reader the wrong thing, and makes deleting twice look like a
        permissions failure rather than a no-op.
        """
        req, gp = self._setup()
        gp.get_document.return_value = None

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")

        assert exc.value.status_code == 404
        assert "permission" not in exc.value.detail.lower()
        gp.delete_nodes_and_edges.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_team_you_have_no_part_in_looks_the_same_as_one_that_is_gone(self):
        """Otherwise the status code says which team ids exist.

        A caller with no edge to the team is told the same thing as a caller
        naming a team that was never there, so neither answer can be used to
        find out which is which.
        """
        req, gp = self._setup()
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as absent_exc:
            gp.get_document.return_value = None
            await delete_team(req, "team-1")

        req, gp = self._setup()
        gp.get_edge.return_value = None
        with pytest.raises(HTTPException) as no_access_exc:
            await delete_team(req, "team-1")

        assert no_access_exc.value.status_code == absent_exc.value.status_code == 404
        assert no_access_exc.value.detail == absent_exc.value.detail

    @pytest.mark.asyncio
    async def test_a_member_who_is_not_the_owner_is_told_why(self):
        """They can already see the team, so naming the real reason gives
        nothing away and saves them hunting for a team that is right there."""
        req, gp = self._setup()
        gp.get_edge.return_value = {"role": "MEMBER"}

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")

        assert exc.value.status_code == 403
        assert "permission" in exc.value.detail.lower()

    @pytest.mark.asyncio
    async def test_an_admin_deletes_a_team_they_are_not_in(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup()
        gp.get_document.return_value = {"_key": "team-1", "orgId": "org-1"}
        gp.get_edge.return_value = None

        resp = await delete_team(req, "team-1")

        assert resp.status_code == 200
        gp.delete_nodes_and_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_admin_cannot_delete_a_team_in_another_org(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup()
        gp.get_document.return_value = {"_key": "team-1", "orgId": "other-org"}
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 404
        gp.delete_nodes_and_edges.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admin_still_cannot_delete_the_all_team(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req, gp = self._setup()

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "all_org-1")
        assert exc.value.status_code == 403
        gp.delete_nodes_and_edges.assert_not_called()

    @pytest.mark.asyncio
    async def test_success(self):
        req, gp = self._setup()
        gp.delete_all_team_permissions.return_value = True

        resp = await delete_team(req, "team-1")
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert content["message"] == "Team deleted successfully"

    @pytest.mark.asyncio
    async def test_user_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_permission(self):
        """No edge at all now answers 404, so it cannot be told apart from a
        team that does not exist."""
        req, gp = self._setup()
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_non_owner_role(self):
        req, gp = self._setup()
        gp.get_edge.return_value = {"role": "MEMBER"}

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_system_all_team_cannot_be_deleted(self):
        req, gp = self._setup()

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "all_org-1")

        assert exc.value.status_code == 403
        assert "All team" in exc.value.detail
        gp.get_edge.assert_not_called()
        gp.delete_all_team_permissions.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_team_uses_delete_nodes_and_edges(self) -> None:
        """A plain node delete left the team's own grants behind on ArangoDB."""
        req, gp = self._setup()

        resp = await delete_team(req, "team-1")

        assert resp.status_code == 200
        gp.delete_all_team_permissions.assert_awaited_once_with(team_id="team-1")
        gp.delete_nodes_and_edges.assert_awaited_once_with(["team-1"], CollectionNames.TEAMS.value)
        gp.delete_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_team_failure_keeps_team(self) -> None:
        """The provider removes the edges and the vertex as one unit, so a failure leaves
        the team in place and the call can be retried."""
        req, gp = self._setup()
        gp.delete_nodes_and_edges.side_effect = RuntimeError("write conflict")

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")

        assert exc.value.status_code == 500
        assert gp.method_calls[-1][0] == "delete_nodes_and_edges"

    @pytest.mark.asyncio
    async def test_generic_exception(self):
        req, gp = self._setup()
        gp.delete_all_team_permissions.side_effect = RuntimeError("db")

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_http_exception_re_raised(self):
        req, gp = self._setup()
        gp.delete_all_team_permissions.side_effect = HTTPException(
            status_code=404, detail="not found"
        )

        with pytest.raises(HTTPException) as exc:
            await delete_team(req, "team-1")
        assert exc.value.status_code == 404


# ---------------------------------------------------------------------------
# get_user_teams
# ---------------------------------------------------------------------------

class TestGetUserTeams:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.return_value = ([{"name": "T1"}], 1)

        resp = await get_user_teams(req, search=None, page=1, limit=100, created_by=None)
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert len(content["teams"]) == 1

    @pytest.mark.asyncio
    async def test_a_member_lists_only_their_own_teams(self) -> None:
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.return_value = ([{"name": "T1"}], 1)

        await get_user_teams(req, search=None, page=1, limit=100, created_by=None)

        kwargs = gp.get_user_teams.await_args.kwargs
        assert kwargs["is_org_admin"] is False
        assert kwargs["include_service_accounts"] is False

    @pytest.mark.asyncio
    async def test_an_admin_lists_every_team_in_the_org(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.return_value = ([{"name": "T1"}], 1)

        await get_user_teams(req, search=None, page=1, limit=100, created_by=None, members_only=False)

        kwargs = gp.get_user_teams.await_args.kwargs
        assert kwargs["is_org_admin"] is True
        assert kwargs["org_id"] == "org-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scopes,all_teams", [
        (["project:read"], False),
        (["conversation:chat", "agent:execute"], False),
        (["team:read"], True),
    ])
    async def test_an_admin_token_without_team_read_gets_only_memberships(
        self, _caller_is_a_member, scopes: list[str], all_teams: bool,
    ) -> None:
        # Node treats every team id returned to a project, conversation or agent check as a membership.
        _as_admin(_caller_is_a_member)
        req = _make_request()
        req.state.user = {**req.state.user, "isOAuth": True, "oauthScopes": scopes}
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.return_value = ([{"name": "T1"}], 1)

        await get_user_teams(req, search=None, page=1, limit=100, created_by=None, members_only=False)

        kwargs = gp.get_user_teams.await_args.kwargs
        assert kwargs["is_org_admin"] is all_teams
        assert kwargs["include_service_accounts"] is all_teams

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token", [None, ["team:read"], ["team:read", "project:read"]])
    async def test_members_only_gives_an_admin_only_their_own_teams(self, _caller_is_a_member, token: list[str] | None) -> None:
        # Node's project, conversation and agent checks ask for membersOnly: a session or a team:read token included.
        _as_admin(_caller_is_a_member)
        req = _make_request()
        if token is not None:
            req.state.user = {**req.state.user, "isOAuth": True, "oauthScopes": token}
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}

        async def teams(**kwargs: object) -> tuple[list[dict], int]:
            # The admin directory lists every org team; the membership query only the ones the caller joined.
            rows = [{"id": "joined"}, {"id": "not-joined"}] if kwargs["is_org_admin"] else [{"id": "joined"}]
            return rows, len(rows)

        gp.get_user_teams.side_effect = teams

        resp = await get_user_teams(req, search=None, page=1, limit=100, created_by=None, members_only=True)

        assert [t["id"] for t in json.loads(resp.body.decode())["teams"]] == ["joined"]
        assert gp.get_user_teams.await_args.kwargs["include_service_accounts"] is False

    @pytest.mark.asyncio
    async def test_empty_results(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_user_teams.return_value = ([], 0)

        resp = await get_user_teams(req, search=None, page=1, limit=100)
        content = json.loads(resp.body.decode())
        assert content["teams"] == []
        assert content["pagination"]["pages"] == 0

    @pytest.mark.asyncio
    async def test_user_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_user_teams(req, search=None, page=1, limit=100, created_by=None)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_exception_raises_500(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.side_effect = RuntimeError("db")

        with pytest.raises(HTTPException) as exc:
            await get_user_teams(req, search=None, page=1, limit=100, created_by=None)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_created_by_mongo_id_resolved_to_graph_key(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.side_effect = [
            {"_key": "uk", "orgId": "org-1"},
            {"_key": "graph-key-2", "userId": MEMBER_MONGO_ID_2, "orgId": "org-1"},
        ]
        gp.get_user_teams.return_value = ([{"name": "T1"}], 1)

        resp = await get_user_teams(
            req,
            search=None,
            page=1,
            limit=100,
            created_by=MEMBER_MONGO_ID_2,
        )
        assert resp.status_code == 200
        assert gp.get_user_by_user_id.call_count == 2
        call_kwargs = gp.get_user_teams.call_args[1]
        assert call_kwargs["created_by"] == "graph-key-2"

    @pytest.mark.asyncio
    async def test_created_by_unknown_mongo_id_raises_400(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.side_effect = [
            {"_key": "uk", "orgId": "org-1"},
            None,
        ]

        with pytest.raises(HTTPException) as exc:
            await get_user_teams(
                req,
                search=None,
                page=1,
                limit=100,
                created_by=MEMBER_MONGO_ID_2,
            )
        assert exc.value.status_code == 400
        # a filter naming someone who isn't here is a lookup miss, not a picked person
        assert exc.value.detail == (
            "This person was removed, or you no longer have access. "
            "Refresh the page and try again."
        )
        assert MEMBER_MONGO_ID_2 not in exc.value.detail
        gp.get_user_teams.assert_not_called()

    @pytest.mark.asyncio
    async def test_pagination(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk", "orgId": "org-1"}
        gp.get_user_teams.return_value = ([{"name": "T"}] * 5, 15)

        resp = await get_user_teams(req, search=None, page=2, limit=5, created_by=None)
        content = json.loads(resp.body.decode())
        assert content["pagination"]["pages"] == 3
        assert content["pagination"]["hasNext"] is True
        assert content["pagination"]["hasPrev"] is True

class TestGetUsers:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_organization_users.return_value = ([{"name": "U1"}], 1)

        resp = await get_users(req, search=None, page=1, limit=100)
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert len(content["users"]) == 1

    @pytest.mark.asyncio
    async def test_empty_results(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_organization_users.return_value = ([], 0)

        resp = await get_users(req, search=None, page=1, limit=100)
        content = json.loads(resp.body.decode())
        assert content["users"] == []

    @pytest.mark.asyncio
    async def test_exception_raises_500(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_organization_users.side_effect = RuntimeError("db")

        with pytest.raises(HTTPException) as exc:
            await get_users(req, search=None, page=1, limit=100)
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_pagination(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_organization_users.return_value = ([{"u": "x"}] * 10, 50)

        resp = await get_users(req, search="john", page=2, limit=10)
        content = json.loads(resp.body.decode())
        assert content["pagination"]["pages"] == 5
        assert content["pagination"]["hasNext"] is True
        assert content["pagination"]["hasPrev"] is True


# ---------------------------------------------------------------------------
# get_team_users
# ---------------------------------------------------------------------------

class TestGetTeamUsers:
    @pytest.mark.asyncio
    async def test_success(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_users.return_value = {"users": [{"name": "U1"}]}

        resp = await get_team_users(req, "team-1", search=None, page=1, limit=100)
        assert resp.status_code == 200
        content = json.loads(resp.body.decode())
        assert content["team"]["users"] == [{"name": "U1"}]

    @pytest.mark.asyncio
    async def test_a_member_not_in_the_team_gets_404(self) -> None:
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_team_users(req, "team-1", search=None, page=1, limit=100)
        assert exc.value.status_code == 404
        gp.get_team_users.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_admin_reads_members_of_a_team_they_are_not_in(self, _caller_is_a_member) -> None:
        _as_admin(_caller_is_a_member)
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_edge.return_value = None
        gp.get_team_users.return_value = {"members": [], "memberCount": 0}

        resp = await get_team_users(req, "team-1", search=None, page=1, limit=100)
        assert resp.status_code == 200
        assert gp.get_team_users.await_args.kwargs["include_service_accounts"] is True

    @pytest.mark.asyncio
    async def test_user_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_team_users(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_team_not_found(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_users.return_value = None

        with pytest.raises(HTTPException) as exc:
            await get_team_users(req, "team-1")
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_generic_exception(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_users.side_effect = RuntimeError("db")

        with pytest.raises(HTTPException) as exc:
            await get_team_users(req, "team-1")
        assert exc.value.status_code == 500

    @pytest.mark.asyncio
    async def test_http_exception_re_raised(self):
        req = _make_request()
        gp = _graph_provider(req)
        gp.get_user_by_user_id.return_value = {"_key": "uk"}
        gp.get_team_users.side_effect = HTTPException(status_code=403, detail="nope")

        with pytest.raises(HTTPException) as exc:
            await get_team_users(req, "team-1")
        assert exc.value.status_code == 403


class TestUpdateUserEmail:
    def test_updates_graph_email(self):
        async def _run() -> None:
            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.return_value = {
                "email": "new@example.com",
                "mergedStubKeys": [],
            }
            body = UserEmailUpdateRequest(email="New@Example.com")

            resp = await update_user_email(req, body)

            assert resp.status_code == 200
            gp.apply_verified_user_email.assert_awaited_once_with(
                "user-1", "org-1", "new@example.com"
            )
            payload = json.loads(resp.body.decode())
            assert payload["email"] == "new@example.com"
            assert payload["mergedStubKeys"] == []

        asyncio.run(_run())

    def test_clears_accessible_records_cache_of_merged_connectors(self):
        async def _run() -> None:
            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.return_value = {
                "email": "new@example.com",
                "mergedStubKeys": ["stub-1"],
                "connectorIds": ["conn-1", "conn-2"],
            }
            with patch(
                "app.api.routes.entity.notify_connector_sync_completed", new_callable=AsyncMock
            ) as notify:
                resp = await update_user_email(req, UserEmailUpdateRequest(email="new@example.com"))

            assert resp.status_code == 200
            assert [c.args for c in notify.await_args_list] == [
                ("conn-1", "org-1"),
                ("conn-2", "org-1"),
            ]

        asyncio.run(_run())

    def test_does_not_clear_cache_when_the_graph_update_fails(self):
        async def _run() -> None:
            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.side_effect = RuntimeError("boom")
            with patch(
                "app.api.routes.entity.notify_connector_sync_completed", new_callable=AsyncMock
            ) as notify:
                with pytest.raises(HTTPException) as exc:
                    await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))

            assert exc.value.status_code == 500
            notify.assert_not_awaited()

        asyncio.run(_run())

    def test_404_when_graph_user_missing(self):
        async def _run() -> None:
            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.return_value = None

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))
            assert exc.value.status_code == 404

        asyncio.run(_run())

    def test_409_says_what_to_do_where_custom_sources_are_not_offered(self) -> None:
        async def _run() -> None:
            req = _make_request()
            _graph_provider(req).apply_verified_user_email.side_effect = CustomSourcesNotSupported

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))
            assert (exc.value.status_code, exc.value.detail) == (
                409,
                "Custom sources are not supported on ArangoDB yet. Delete the custom source, then open the link again.",
            )

        asyncio.run(_run())

    def test_409_when_email_belongs_to_another_login(self):
        async def _run() -> None:
            from app.services.graph_db.user_email_identity import (
                GraphUserEmailConflictError,
            )

            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.side_effect = GraphUserEmailConflictError(
                "Email already belongs to another login user in the graph",
                conflicting_user_id="other",
            )

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))
            assert exc.value.status_code == 409

        asyncio.run(_run())

    @pytest.mark.parametrize(
        "user",
        [
            {"orgId": "org-1"},
            {"userId": "user-1"},
            {"userId": "", "orgId": "org-1"},
            {},
        ],
    )
    def test_400_when_token_has_no_user_or_org(self, user):
        async def _run() -> None:
            req = _make_request()
            req.state.user = user
            gp = _graph_provider(req)

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))

            assert exc.value.status_code == 400
            gp.apply_verified_user_email.assert_not_called()

        asyncio.run(_run())

    def test_500_hides_the_graph_error_text(self):
        async def _run() -> None:
            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.side_effect = RuntimeError("neo4j://secret-host down")

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))

            assert exc.value.status_code == 500
            assert "secret-host" not in str(exc.value.detail)

        asyncio.run(_run())

    def test_409_does_not_leak_the_other_users_id(self):
        async def _run() -> None:
            from app.services.graph_db.user_email_identity import (
                GraphUserEmailConflictError,
            )

            req = _make_request()
            gp = _graph_provider(req)
            gp.apply_verified_user_email.side_effect = GraphUserEmailConflictError(
                "Email already belongs to another login user in the graph",
                conflicting_user_id="507f1f77bcf86cd799439011",
            )

            with pytest.raises(HTTPException) as exc:
                await update_user_email(req, UserEmailUpdateRequest(email="a@b.com"))

            assert exc.value.status_code == 409
            assert "507f1f77bcf86cd799439011" not in str(exc.value.detail)

        asyncio.run(_run())

    def test_400_when_email_invalid(self):
        with pytest.raises(ValidationError):
            UserEmailUpdateRequest(email="not-an-email")
        with pytest.raises(ValidationError):
            UserEmailUpdateRequest(email="user@")
        with pytest.raises(ValidationError):
            UserEmailUpdateRequest(email="@example.com")

