"""
Unit tests for KnowledgeBaseService (app/connectors/sources/localKB/handlers/kb_service.py).

Covers:
- create_knowledge_base (success, user not found, tx failure, exception)
- get_knowledge_base (success, user not found, no permission, not found, exception)
- list_user_knowledge_bases (success, user not found, sort validation, exception)
- update_knowledge_base (success, user not found, no permission, not found, exception)
- delete_knowledge_base (success, user not found, no permission, exception)
- create_folder_in_kb (success, validation fail, name conflict, exception)
- create_nested_folder (success, validation fail, parent not found, name conflict, exception)
- updateFolder (success, user not found, no permission, folder not found, name conflict, exception)
- delete_folder (success, user not found, no permission, folder not found, exception)
- update_record (success, no kb context, user not found, no permission, exception)
- delete_records_in_kb (success, user not found, no permission, exception)
- delete_records_in_folder (success, user not found, no permission, folder not found, exception)
- create_kb_permissions (success, empty input, invalid role, exception)
- update_kb_permission (various validation paths)
- remove_kb_permission (various validation paths)
- list_kb_permissions (success, user not found, no permission, exception)
"""

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from app.config.constants.arangodb import CollectionNames, DeleteSource, ProgressStatus
from app.config.constants.service import DefaultEndpoints
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.localKB.handlers.kb_service import (
    FOLDER_DEPTH_LIMIT_REASON,
    FOLDER_NAME_DOT_REASON,
    UPLOAD_PATH_SEGMENT_REASON,
    KnowledgeBaseService,
    folder_levels_in_path,
    is_dot_folder_name,
    upload_path_has_invalid_segment,
)
from app.core import org_context
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import FileRecord, SourcePerson
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.common.utils import KB_MAX_FOLDER_DEPTH
from app.services.graph_db.interface.graph_db_provider import (
    IGraphDBProvider,
    MoveDestinationMissing,
)
from app.utils.user_messages import DATABASE_UNREACHABLE, action_failed
from tests.support.config_double import bridge_cas


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))


# Fixtures live in conftest.py (service, mock_graph_provider, mock_processor, …)


def _mock_mongo_to_graph(user_ids, org_id=None, chunk_size=500):
    return {uid: f"gk_{uid}" for uid in user_ids}


def _setup_kb_owner_resolve(service):
    service.graph_provider.get_user_by_user_id = AsyncMock(
        return_value={"id": "rk1", "_key": "rk1", "orgId": "org-1"}
    )
    service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
    service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
        side_effect=_mock_mongo_to_graph
    )
    service.graph_provider.get_nodes_by_field_in = AsyncMock(
        side_effect=_teams_in_org({"org-1": ["t1", "t2"], "org-2": ["t-other-org"]})
    )


def _teams_in_org(teams_by_org):
    async def lookup(collection, field, values, return_fields=None, *, raise_on_error=False):
        assert (collection, field) == (CollectionNames.TEAMS.value, "id")
        return [
            {"id": team, "orgId": org}
            for org, teams in teams_by_org.items()
            for team in teams
            if team in values
        ]
    return lookup


MOVE_INTO_ARCHIVE_REFUSED = (
    "'Archive' is in Recently deleted, so you can't move items into it. "
    "Restore it first, or choose another folder."
)


def _folder_in_trash() -> AsyncMock:
    """``validate_folder_in_kb`` for a folder of the KB that is in the trash."""

    async def validate(
        _kb_id: str, _folder_id: str, _transaction: str | None = None,
        *, visibility: RecordVisibility = RecordVisibility.LIVE,
    ) -> bool:
        return visibility is not RecordVisibility.LIVE

    return AsyncMock(side_effect=validate)


def _setup_writer(service):
    service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
    service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")


def _minimal_upload_record_dict(**overrides):
    base = {
        "id": "rec-upload-1",
        "_key": "rec-upload-1",
        "orgId": "org1",
        "recordName": "a.pdf",
        "recordType": "FILE",
        "externalRecordId": "ext-a",
        "version": 1,
        "origin": "UPLOAD",
        "connectorName": "KB",
        "connectorId": "kb1",
        "createdAtTimestamp": 1,
        "updatedAtTimestamp": 1,
    }
    base.update(overrides)
    return base


def _upload_analysis(*, parent_folder_id=None):
    return {
        "parent_folder_id": parent_folder_id,
        "sorted_folder_paths": ["docs"],
        "folder_hierarchy": {
            "docs": {"name": "docs", "parent_path": None, "level": 1},
        },
        "file_destinations": {
            0: {"type": "folder", "folder_hierarchy_path": "docs", "folder_id": "folder-docs"},
        },
    }


# ===========================================================================
# create_knowledge_base
# ===========================================================================


from app.connectors.sources.localKB.upload_grant import GrantedDocument  # noqa: E402

pytestmark = pytest.mark.usefixtures("hard_delete_by_default")  # these cover the hard delete


class _AnyGrant(dict):
    """Stands for a grant that names every record key and gives it the document ``ext-<key>``: these tests are about
    what the service builds, not who may upload (that is test_kb_upload_grant.py and
    test_kb_upload_foreign_pointer.py)."""

    def get(self, key, default=None) -> object:
        return GrantedDocument(f"ext-{key}", "application/pdf", "pdf")

    def __contains__(self, item: object) -> bool:
        return True


_ANY_GRANT = _AnyGrant()


class TestCreateKnowledgeBase:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "_key": "uk1", "fullName": "Test User"
        })
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        result = await service.create_knowledge_base("user1", "org1", "My KB")
        assert result["success"] is True
        assert result["name"] == "My KB"
        assert result["userRole"] == "OWNER"

    @pytest.mark.asyncio
    async def test_created_by_stores_external_user_id_not_graph_key(self, service):
        """createdBy must be the external user_id (matches every other connector
        type's convention, and what connector_registry._can_access_connector
        compares against) — not the internal graph user_key."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "graph-key-uk1", "_key": "graph-key-uk1", "fullName": "Test User"
        })
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        await service.create_knowledge_base("external-user-1", "org1", "My KB")

        kb_data = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert kb_data["createdBy"] == "external-user-1"
        assert kb_data["vectorMembershipBackfilled"] is True

    @pytest.mark.asyncio
    async def test_hidden_kb_is_owned_by_owner_user_id_not_the_caller(self, service) -> None:
        async def lookup(user_id: str, **_kwargs: object) -> dict | None:
            users = {
                "editor-1": {"id": "ek1", "_key": "ek1", "fullName": "Ed", "orgId": "org1"},
                "owner-1": {"id": "ok1", "_key": "ok1", "fullName": "Ow", "orgId": "org1"},
            }
            return users.get(user_id)

        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=lookup)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=_mock_mongo_to_graph
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        result = await service.create_knowledge_base(
            "editor-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
        )

        assert result["success"] is True
        assert result["userRole"] == "READER"
        kb_data = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert kb_data["createdBy"] == "owner-1"
        assert kb_data["isHidden"] is True
        assert kb_data["initiatedBy"] == "editor-1"
        perm_edges = next(
            call.args[0]
            for call in service.graph_provider.batch_create_edges.call_args_list
            if call.kwargs.get("collection") == CollectionNames.PERMISSION.value
        )
        # In the project only through a team: the team's grant is all they get.
        assert {edge["from_id"]: edge["role"] for edge in perm_edges} == {"ok1": "OWNER"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("change", "code"), [
        ({}, 409),
        ({"orgId": "org-other"}, None),  # another organization's says nothing, and answers like one that is gone
        ({"isHidden": False}, None),
        ({"isDeleted": True}, None),
        ({"status": "DELETING"}, None),
        (None, None),
    ])
    async def test_a_hidden_kb_does_not_replace_one_that_is_still_there(self, service, change: dict | None, code: int | None) -> None:
        there = None if change is None else {"id": "kb-old", "orgId": "org1", "type": "KB", "isHidden": True, **change}
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "ok1", "orgId": "org1"})
        service.graph_provider.get_document = AsyncMock(return_value=there)
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        result = await service.create_knowledge_base("owner-1", "org1", "project:x", is_hidden=True, replaces_id="kb-old")

        assert (result["success"], result.get("code")) == (code is None, code)
        assert service.graph_provider.batch_upsert_nodes.called is (code is None)

    @pytest.mark.asyncio
    async def test_owner_user_id_is_rejected_unless_the_kb_is_hidden(self, service) -> None:
        result = await service.create_knowledge_base(
            "user1", "org1", "My KB", owner_user_id="owner-1",
        )
        assert result["success"] is False
        assert result["code"] == 400
        service.graph_provider.get_user_by_user_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_owner_in_another_org_is_not_found(self, service) -> None:
        async def lookup(user_id: str, **_kwargs: object) -> dict | None:
            if user_id == "editor-1":
                return {"id": "ek1", "orgId": "org1"}
            return {"id": "ok1", "orgId": "org-other"}

        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=lookup)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={},
        )

        result = await service.create_knowledge_base(
            "editor-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
        )
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_hidden_create_shares_remaining_members_as_the_owner(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "ok1", "orgId": "org1", "fullName": "Ow"}
        )
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=_mock_mongo_to_graph
        )
        service.graph_provider.get_nodes_by_field_in = AsyncMock(
            side_effect=_teams_in_org({"org1": ["team-1"]})
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()
        service.create_kb_permissions = AsyncMock(
            return_value={"success": True, "grantedCount": 1}
        )

        result = await service.create_knowledge_base(
            "owner-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
            writer_user_ids=["editor-1"],
            reader_user_ids=["viewer-1"],
            team_ids=["team-1"],
        )

        assert result["success"] is True
        assert service.create_kb_permissions.await_count == 3
        assert service.create_kb_permissions.await_args_list[0].args[1] == "owner-1"
        assert service.create_kb_permissions.await_args_list[0].args[2] == ["editor-1"]
        assert service.create_kb_permissions.await_args_list[1].args[2] == ["viewer-1"]
        assert service.create_kb_permissions.await_args_list[2].args[3] == ["team-1"]

    @pytest.mark.asyncio
    async def test_hidden_create_names_the_teams_that_may_change_the_files(self, service) -> None:
        service.create_kb_permissions = AsyncMock(return_value={"success": True})
        assert await service._share_hidden_kb_as_owner("kb1", "owner-1", [], [], ["views", "edits"], ["edits"]) is None
        assert [(c.args[3], c.args[4], c.kwargs) for c in service.create_kb_permissions.await_args_list] == [
            (["views"], "READER", {"by_project": True}), (["edits"], "WRITER", {"by_project": True})]

    @pytest.mark.asyncio
    async def test_hidden_create_does_not_demote_the_requester_via_reader_grants(
        self, service,
    ) -> None:
        async def lookup(user_id: str, **_kwargs: object) -> dict | None:
            users = {
                "editor-1": {"id": "ek1", "_key": "ek1", "fullName": "Ed", "orgId": "org1"},
                "owner-1": {"id": "ok1", "_key": "ok1", "fullName": "Ow", "orgId": "org1"},
            }
            return users.get(user_id)

        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=lookup)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=_mock_mongo_to_graph
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()
        service.create_kb_permissions = AsyncMock(
            return_value={"success": True, "grantedCount": 1}
        )

        result = await service.create_knowledge_base(
            "editor-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
            writer_user_ids=["editor-1"],
            reader_user_ids=["editor-1", "viewer-1"],
        )

        assert result["success"] is True
        assert result["userRole"] == "WRITER"
        perm_edges = next(
            call.args[0]
            for call in service.graph_provider.batch_create_edges.call_args_list
            if call.kwargs.get("collection") == CollectionNames.PERMISSION.value
        )
        assert {edge["from_id"]: edge["role"] for edge in perm_edges} == {
            "ok1": "OWNER",
            "ek1": "WRITER",
        }
        assert service.create_kb_permissions.await_count == 1
        share = service.create_kb_permissions.await_args_list[0]
        assert share.args[2] == ["viewer-1"]
        assert share.args[4] == "READER"

    @pytest.mark.asyncio
    async def test_a_direct_viewer_who_creates_a_hidden_kb_keeps_the_viewer_role(self, service) -> None:
        async def lookup(user_id: str, **_kwargs: object) -> dict | None:
            users = {"viewer-1": {"id": "vk1", "orgId": "org1"}, "owner-1": {"id": "ok1", "orgId": "org1"}}
            return users.get(user_id)

        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=lookup)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(side_effect=_mock_mongo_to_graph)
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        result = await service.create_knowledge_base(
            "viewer-1", "org1", "project:x", is_hidden=True, owner_user_id="owner-1", reader_user_ids=["viewer-1"],
        )

        assert result["userRole"] == "READER"
        perm_edges = next(
            call.args[0]
            for call in service.graph_provider.batch_create_edges.call_args_list
            if call.kwargs.get("collection") == CollectionNames.PERMISSION.value
        )
        assert {edge["from_id"]: edge["role"] for edge in perm_edges} == {"ok1": "OWNER", "vk1": "READER"}

    @pytest.mark.asyncio
    async def test_owner_user_id_matching_the_caller_stays_owner(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "ok1", "orgId": "org1", "fullName": "Ow"}
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()

        result = await service.create_knowledge_base(
            "owner-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
        )

        assert result["success"] is True
        assert result["userRole"] == "OWNER"
        kb_data = service.graph_provider.batch_upsert_nodes.call_args[0][0][0]
        assert kb_data["createdBy"] == "owner-1"
        perm_edges = next(
            call.args[0]
            for call in service.graph_provider.batch_create_edges.call_args_list
            if call.kwargs.get("collection") == CollectionNames.PERMISSION.value
        )
        assert {edge["from_id"]: edge["role"] for edge in perm_edges} == {"ok1": "OWNER"}

    @pytest.mark.asyncio
    async def test_a_failed_member_share_is_not_reported_as_created(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "ok1", "orgId": "org1", "fullName": "Ow"}
        )
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=_mock_mongo_to_graph
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        service.graph_provider.batch_create_edges = AsyncMock(return_value=True)
        service.graph_provider.commit_transaction = AsyncMock()
        service.create_kb_permissions = AsyncMock(
            return_value={"success": False, "code": 403, "reason": "share refused"}
        )

        result = await service.create_knowledge_base(
            "owner-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
            writer_user_ids=["editor-1"],
        )

        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_a_missing_grant_user_is_refused_before_the_kb_is_written(
        self, service,
    ) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "ok1", "orgId": "org1", "fullName": "Ow"}
        )
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={}
        )
        service.graph_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await service.create_knowledge_base(
            "owner-1",
            "org1",
            "project:x",
            is_hidden=True,
            owner_user_id="owner-1",
            writer_user_ids=["gone-1"],
        )

        assert result["success"] is False
        assert result["code"] == 400
        service.graph_provider.batch_upsert_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_initial_grants_are_rejected_unless_hidden(self, service) -> None:
        result = await service.create_knowledge_base(
            "user1", "org1", "My KB", writer_user_ids=["editor-1"],
        )
        assert result["success"] is False
        assert result["code"] == 400
        service.graph_provider.get_user_by_user_id.assert_not_called()

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.create_knowledge_base("user1", "org1", "My KB")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_transaction_creation_fails(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "fullName": "Test"
        })
        service.graph_provider.begin_transaction = AsyncMock(side_effect=Exception("tx error"))

        result = await service.create_knowledge_base("user1", "org1", "My KB")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_db_operation_fails_rollback(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "fullName": "Test"
        })
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(side_effect=Exception("insert error"))
        service.graph_provider.rollback_transaction = AsyncMock()

        result = await service.create_knowledge_base("user1", "org1", "My KB")
        assert result["success"] is False
        service.graph_provider.rollback_transaction.assert_called_once_with("txn1")

    @pytest.mark.asyncio
    async def test_empty_name(self, service):
        result = await service.create_knowledge_base("user1", "org1", "   ")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_rollback_also_fails(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "uk1", "fullName": "Test"}
        )
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider.batch_upsert_nodes = AsyncMock(side_effect=RuntimeError("db down"))
        service.graph_provider.rollback_transaction = AsyncMock(side_effect=RuntimeError("rollback down"))

        result = await service.create_knowledge_base("user1", "org1", "My KB")
        assert result["success"] is False
        assert result["code"] == 500
        service.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_a_write_conflict_is_retried_with_the_same_kb(self, service) -> None:
        """Ten creates by one user at once deadlock on Neo4j (nightly 10/07)."""
        deadlock = RuntimeError("Neo.TransientError.Transaction.DeadlockDetected")
        provider = service.graph_provider
        provider.is_write_conflict = MagicMock(side_effect=lambda e: e is deadlock)
        provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1", "fullName": "Test"})
        provider.begin_transaction = AsyncMock(side_effect=["txn1", "txn2"])
        provider.batch_upsert_nodes = AsyncMock(return_value=True)
        provider.batch_create_edges = AsyncMock(side_effect=[deadlock, True, True, True])
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()

        with patch("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", new=AsyncMock()):
            result = await service.create_knowledge_base("user1", "org1", "My KB")

        assert result["success"] is True
        provider.rollback_transaction.assert_awaited_once_with("txn1")
        provider.commit_transaction.assert_awaited_once_with("txn2")
        written = [call.args[0][0]["id"] for call in provider.batch_upsert_nodes.call_args_list]
        assert written == [result["id"], result["id"]]
        assert provider.batch_create_edges.await_count == 4

    @pytest.mark.asyncio
    async def test_a_failure_that_is_not_a_write_conflict_is_not_retried(self, service) -> None:
        provider = service.graph_provider
        provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1", "fullName": "Test"})
        provider.begin_transaction = AsyncMock(return_value="txn1")
        provider.batch_upsert_nodes = AsyncMock(return_value=True)
        provider.batch_create_edges = AsyncMock(side_effect=RuntimeError("constraint"))
        provider.rollback_transaction = AsyncMock()

        result = await service.create_knowledge_base("user1", "org1", "My KB")

        assert result == {"success": False, "code": 500, "reason": action_failed("create this knowledge base")}
        provider.begin_transaction.assert_awaited_once()
        provider.rollback_transaction.assert_awaited_once_with("txn1")


# ===========================================================================
# get_knowledge_base
# ===========================================================================


class TestGetKnowledgeBase:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1"
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_knowledge_base = AsyncMock(return_value={
            "id": "kb1", "name": "KB"
        })

        result = await service.get_knowledge_base("kb1", "user1")
        assert result["id"] == "kb1"

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.get_knowledge_base("kb1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_no_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await service.get_knowledge_base("kb1", "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        service.graph_provider.get_knowledge_base = AsyncMock(return_value=None)

        result = await service.get_knowledge_base("kb1", "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))

        result = await service.get_knowledge_base("kb1", "user1")
        assert result["success"] is False


# ===========================================================================
# list_user_knowledge_bases
# ===========================================================================


class TestListUserKnowledgeBases:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=(
            [{"id": "kb1", "name": "KB1"}],
            1,
            {"permissions": ["OWNER", "READER"]},
        ))

        result = await service.list_user_knowledge_bases("user1", "org1")
        assert len(result["knowledgeBases"]) == 1
        assert result["pagination"]["totalCount"] == 1

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.list_user_knowledge_bases("user1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_invalid_sort_by_defaults(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=([], 0, {}))

        result = await service.list_user_knowledge_bases(
            "user1", "org1", sort_by="invalid_field", sort_order="invalid"
        )
        assert "knowledgeBases" in result

    @pytest.mark.asyncio
    async def test_pagination_metadata(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=(
            [{"id": f"kb{i}"} for i in range(5)],
            25,
            {},
        ))

        result = await service.list_user_knowledge_bases("user1", "org1", page=2, limit=5)
        assert result["pagination"]["page"] == 2
        assert result["pagination"]["hasNext"] is True
        assert result["pagination"]["hasPrev"] is True

    @pytest.mark.asyncio
    async def test_graph_returns_error_dict(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=(
            {"success": False, "reason": "error"},
            0,
            {},
        ))

        result = await service.list_user_knowledge_bases("user1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("error"))

        result = await service.list_user_knowledge_bases("user1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sort_by", ["name", "createdAtTimestamp", "updatedAtTimestamp", "userRole"])
    async def test_every_documented_sort_field_reaches_the_graph(self, service, sort_by: str) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=([], 0, {}))

        await service.list_user_knowledge_bases("user1", "org1", sort_by=sort_by)

        assert service.graph_provider.list_user_knowledge_bases.await_args.kwargs["sort_by"] == sort_by

    @pytest.mark.asyncio
    async def test_applied_filters_populated(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.list_user_knowledge_bases = AsyncMock(return_value=([], 0, {}))

        result = await service.list_user_knowledge_bases(
            "user1",
            "org1",
            search="docs",
            permissions=["OWNER"],
            sort_by="updatedAtTimestamp",
            sort_order="desc",
        )
        applied = result["filters"]["applied"]
        assert applied["search"] == "docs"
        assert applied["permissions"] == ["OWNER"]
        assert applied["sort_by"] == "updatedAtTimestamp"
        assert applied["sort_order"] == "desc"


# ===========================================================================
# update_knowledge_base
# ===========================================================================


class TestUpdateKnowledgeBase:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.update_knowledge_base = AsyncMock(return_value=True)

        result = await service.update_knowledge_base("kb1", "user1", {"groupName": "New Name"})
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.update_knowledge_base("kb1", "user1", {})
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.update_knowledge_base("kb1", "user1", {})
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.update_knowledge_base = AsyncMock(return_value=None)

        result = await service.update_knowledge_base("kb1", "user1", {})
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_empty_name(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")

        result = await service.update_knowledge_base("kb1", "user1", {"name": "  "})
        assert result["success"] is False
        assert result["code"] == 400


# ===========================================================================
# delete_knowledge_base
# ===========================================================================


class TestDeleteKnowledgeBase:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "fullName": "Test User"
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": []
        })

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is True
        assert result["code"] == 200

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_not_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "fullName": "Test"
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["WRITER", "READER", None])
    async def test_the_initiator_can_delete_an_empty_hidden_kb(self, service, role: str | None) -> None:
        """An editor through a team holds no writer role on the copy they made."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "ek1", "fullName": "Ed",
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=role)
        service.graph_provider.get_document = AsyncMock(
            return_value={"isHidden": True, "initiatedBy": "editor-1"},
        )
        service.graph_provider.get_uploaded_document_ids = AsyncMock(return_value=[])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [],
        })

        result = await service.delete_knowledge_base("kb-orphan", "editor-1", "org1")
        assert result["success"] is True
        assert result["code"] == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "code"), [("WRITER", 403), ("READER", 403), (None, 404)])
    async def test_nobody_else_can_delete_a_hidden_orphan(self, service, role: str | None, code: int) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "ek2", "fullName": "Other",
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=role)
        service.graph_provider.get_document = AsyncMock(
            return_value={"isHidden": True, "initiatedBy": "editor-1"},
        )
        service.graph_provider.get_uploaded_document_ids = AsyncMock(return_value=[])

        result = await service.delete_knowledge_base("kb-orphan", "editor-2", "org1")
        assert result["success"] is False
        assert result["code"] == code
        service.graph_provider.delete_connector_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_initiator_cannot_delete_a_hidden_kb_that_has_files(
        self, service,
    ) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "ek1", "fullName": "Ed",
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        service.graph_provider.get_document = AsyncMock(
            return_value={"isHidden": True, "initiatedBy": "editor-1"},
        )
        service.graph_provider.get_uploaded_document_ids = AsyncMock(
            return_value=["doc-1"],
        )

        result = await service.delete_knowledge_base("kb1", "editor-1", "org1")
        assert result["success"] is False
        assert result["code"] == 403
        service.graph_provider.delete_connector_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_fails(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "uk1", "fullName": "Test"
        })
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": False
        })

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_a_503(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result == {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}

    @pytest.mark.asyncio
    async def test_publishes_bulk_delete_event(self, service, mock_kafka_service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True,
            "virtual_record_ids": ["v1", "v2"],
        })

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is True
        # The record cleanup, then the entity cleanup.
        sent = [c.args[1] for c in mock_kafka_service.publish_event.await_args_list]
        assert [e["eventType"] for e in sent] == ["bulkDeleteRecords", "deleteConnectorEntities"]
        event = sent[0]
        assert event["payload"]["virtualRecordIds"] == ["v1", "v2"]

    @pytest.mark.asyncio
    async def test_kafka_publish_failure_still_succeeds(self, service, mock_kafka_service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True,
            "virtual_record_ids": ["v1"],
        })
        mock_kafka_service.publish_event = AsyncMock(side_effect=RuntimeError("kafka down"))

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is True
        service.logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_the_entity_cleanup_intent_is_recorded_before_the_graph_delete(
        self, service, mock_config_service,
    ) -> None:
        calls: list[str] = []

        async def record(key, value):
            calls.append(f"intent:{key}")
            return True

        async def delete_graph(**kwargs):
            calls.append("graph-delete")
            return {"success": True, "virtual_record_ids": []}

        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(side_effect=delete_graph)
        mock_config_service.set_config = AsyncMock(side_effect=record)
        bridge_cas(mock_config_service)

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is True
        assert calls[:3] == [
            "intent:/services/entityCleanup/pending/org1/kb1/r",
            "intent:/services/storageRelease/pending/org1/kb1/r",
            "intent:/services/lateWriteSweep/pending/org1/kb1/r",
        ]
        # The knowledge base itself, which answers name too.
        assert calls[3].startswith("intent:/services/janitor/conversationRecordRedaction/pending/org1/kb1/")
        assert calls[4] == "graph-delete"

    @pytest.mark.asyncio
    async def test_the_late_write_intent_keeps_the_kbs_record_group(self, service, mock_config_service) -> None:
        """A KB file's code links carry the KB's record group and no connectorId, and the group goes with the delete."""
        written: dict[str, dict] = {}

        async def record(key, value) -> bool:
            written[key] = value
            return True

        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_nodes_by_filters = AsyncMock(return_value=[{"_key": "kb1"}])
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={"success": True, "virtual_record_ids": []})
        mock_config_service.get_config = AsyncMock(return_value=None)
        mock_config_service.set_config = AsyncMock(side_effect=record)

        assert (await service.delete_knowledge_base("kb1", "user1", "org1"))["success"] is True
        assert written["/services/lateWriteSweep/pending/org1/kb1/r"]["recordGroupIds"] == ["kb1"]
        # The harness also reads the KB's publications on delete; the group read is the one on record groups.
        group_reads = [
            c.kwargs for c in service.graph_provider.get_nodes_by_filters.await_args_list
            if c.kwargs.get("collection") == CollectionNames.RECORD_GROUPS.value
        ]
        assert [r["filters"] for r in group_reads] == [{"connectorId": "kb1"}]

    @pytest.mark.asyncio
    async def test_no_graph_delete_without_a_recorded_intent(self, service, mock_config_service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock()
        mock_config_service.set_config = AsyncMock(return_value=False)
        bridge_cas(mock_config_service)

        result = await service.delete_knowledge_base("kb1", "user1", "org1")
        assert result["success"] is False and result["code"] == 500
        service.graph_provider.delete_connector_instance.assert_not_awaited()

    @staticmethod
    def _entity_events(kafka) -> list[dict]:
        return [
            c.args[1] for c in kafka.publish_event.await_args_list
            if c.args[1]["eventType"] == "deleteConnectorEntities"
        ]

    @pytest.mark.asyncio
    async def test_entity_cleanup_is_published_for_the_indexing_service(self, service, mock_kafka_service):
        """Run in the indexing service's retried handler, not inline here
        where a failure was only logged after the graph rows were gone (KG-45)."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [], "record_group_ids": ["rg-1", "rg-2"],
        })
        result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["success"] is True
        (event,) = self._entity_events(mock_kafka_service)
        assert event["payload"] == {
            "orgId": "org1", "connectorId": "kb1", "connectorName": None,
            "recordGroupIds": ["rg-1", "rg-2"],
        }

    @pytest.mark.asyncio
    async def test_an_empty_graph_list_is_passed_as_is(self, service, mock_kafka_service):
        """[] means the graph knew of no groups; None would make the store scan
        every record point for them, which Redis cannot do past 10k."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [], "record_group_ids": [],
        })

        await service.delete_knowledge_base("kb1", "user1", "org1")

        (event,) = self._entity_events(mock_kafka_service)
        assert event["payload"]["recordGroupIds"] == []

    @pytest.mark.asyncio
    async def test_no_record_groups_from_the_graph_lets_the_store_recover_them(self, service, mock_kafka_service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [],
        })

        await service.delete_knowledge_base("kb1", "user1", "org1")

        (event,) = self._entity_events(mock_kafka_service)
        assert event["payload"]["recordGroupIds"] is None


class TestDeleteKBStorageCleanup:
    """Tests for the background blob-storage cleanup on KB delete."""

    @pytest.mark.asyncio
    async def test_cleanup_task_is_spawned(self, service, mock_config_service):
        """delete_knowledge_base must schedule _cleanup_kb_storage as a background task."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": [],
        })

        with patch("app.connectors.sources.localKB.handlers.kb_service.asyncio") as mock_asyncio:
            mock_asyncio.create_task = MagicMock()
            result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["success"] is True
        mock_asyncio.create_task.assert_called_once()
        coro = mock_asyncio.create_task.call_args[0][0]
        coro.close()

    @staticmethod
    def _helper(result=None, error=None):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            StorageReleaseResult,
        )

        helper = AsyncMock()
        helper.release_connector_storage = AsyncMock(
            return_value=result or StorageReleaseResult(completed=True), side_effect=error,
        )
        return helper

    async def _cleanup(self, service, helper):
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.StorageCleanupHelper",
            return_value=helper,
        ):
            await service._cleanup_kb_storage("org1", "kb1")

    @pytest.mark.asyncio
    async def test_a_completed_release_clears_its_intent(self, service, mock_config_service):
        helper = self._helper()
        mock_config_service.list_keys_in_directory = AsyncMock(side_effect=lambda prefix: [f"{prefix}r"] if "/pending/" in prefix else [])
        mock_config_service.get_config = AsyncMock(side_effect=lambda key, *_a, **_k: {"orgId": "org1", "connectorId": "kb1", "requestedAt": 1} if "/pending/org1/" in key else None)

        await self._cleanup(service, helper)

        helper.release_connector_storage.assert_awaited_once_with("org1", "kb1")
        mock_config_service.delete_config.assert_awaited_once_with("/services/storageRelease/pending/org1/kb1/r")
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_an_unfinished_release_keeps_its_intent_for_a_retry(self, service, mock_config_service):
        from app.connectors.core.base.data_processor.storage_cleanup import (
            StorageReleaseResult,
        )

        helper = self._helper(StorageReleaseResult(completed=False, failed=1))

        await self._cleanup(service, helper)

        mock_config_service.delete_config.assert_not_awaited()
        key, intent = mock_config_service.set_config.await_args.args
        assert key == "/services/storageRelease/pending/org1/kb1/r"
        assert intent["attempts"] == 1 and intent["nextAttemptAt"] > 0
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_release_that_raises_keeps_its_intent(self, service, mock_config_service):
        helper = self._helper(error=RuntimeError("storage unreachable"))

        await self._cleanup(service, helper)

        mock_config_service.delete_config.assert_not_awaited()
        helper.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_release_is_recorded_before_the_kb_records_are_deleted(
        self, service, mock_config_service,
    ):
        _setup_kb_owner_resolve(service)
        calls = []
        mock_config_service.set_config = AsyncMock(side_effect=lambda key, _v: calls.append(key) or True)
        bridge_cas(mock_config_service)
        service.graph_provider.delete_connector_instance = AsyncMock(
            side_effect=lambda **kw: calls.append("delete") or {"success": True}
        )

        with patch("app.connectors.sources.localKB.handlers.kb_service.asyncio") as mock_asyncio:
            mock_asyncio.create_task = MagicMock()
            await service.delete_knowledge_base("kb1", "user1", "org1")
            mock_asyncio.create_task.call_args[0][0].close()

        redaction = [c for c in calls if c.startswith("/services/janitor/conversationRecordRedaction/pending/org1/kb1/")]
        assert calls == [
            "/services/entityCleanup/pending/org1/kb1/r", "/services/storageRelease/pending/org1/kb1/r",
            "/services/lateWriteSweep/pending/org1/kb1/r", *redaction, "delete",
        ] and len(redaction) == 1

    @pytest.mark.asyncio
    async def test_a_failed_graph_delete_leaves_its_intent_to_the_reconciler(self, service, mock_config_service):
        # A concurrent delete of the same KB may have committed; its intent must survive this failure.
        _setup_kb_owner_resolve(service)
        service.graph_provider.delete_connector_instance = AsyncMock(
            return_value={"success": False, "error": "Connector instance kb1 not found"}
        )

        result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["success"] is False
        self._assert_intents_kept(mock_config_service)

    @staticmethod
    def _assert_intents_kept(config_service) -> None:
        """The delete lease is a hint the delete removes itself; the intents must stay."""
        deleted = [c.args[0] for c in config_service.delete_config.await_args_list]
        assert not [k for k in deleted if "/storageRelease/" in k or "/entityCleanup/" in k], deleted

    @pytest.mark.asyncio
    async def test_a_refused_upload_removal_leaves_its_intent_to_the_reconciler(self, service, mock_config_service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_uploaded_document_ids = AsyncMock(side_effect=RuntimeError("graph down"))

        result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["code"] == 503
        service.graph_provider.delete_connector_instance.assert_not_called()
        self._assert_intents_kept(mock_config_service)

    @pytest.mark.asyncio
    async def test_a_storage_intent_that_cannot_be_recorded_stops_the_delete(
        self, service, mock_config_service,
    ):
        _setup_kb_owner_resolve(service)
        mock_config_service.set_config = AsyncMock(
            side_effect=lambda key, _v: "storageRelease" not in key
        )

        result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["success"] is False and result["code"] == 500
        service.graph_provider.delete_connector_instance.assert_not_called()

    @pytest.mark.asyncio
    async def test_delete_response_not_blocked_by_cleanup(self, service, mock_config_service):
        """The API returns success immediately; cleanup runs asynchronously."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.delete_connector_instance = AsyncMock(return_value={
            "success": True, "virtual_record_ids": ["v1"],
        })

        with patch("app.connectors.sources.localKB.handlers.kb_service.asyncio") as mock_asyncio:
            mock_asyncio.create_task = MagicMock()
            result = await service.delete_knowledge_base("kb1", "user1", "org1")

        assert result["success"] is True
        assert result["code"] == 200
        mock_asyncio.create_task.assert_called_once()
        assert mock_asyncio.create_task.call_args[1]["name"] == "kb-cleanup-kb1"
        coro = mock_asyncio.create_task.call_args[0][0]
        coro.close()


class TestCreateFolderInKb:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)

        result = await service.create_folder_in_kb("kb1", "Folder", "user1", "org1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_validation_fails(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={
            "valid": False, "success": False, "code": 403, "reason": "No permission"
        })

        result = await service.create_folder_in_kb("kb1", "Folder", "user1", "org1")
        assert result.get("valid") is False

    @pytest.mark.asyncio
    async def test_name_conflict(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "existing"})

        result = await service.create_folder_in_kb("kb1", "Folder", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(side_effect=Exception("error"))

        result = await service.create_folder_in_kb("kb1", "Folder", "user1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_empty_name(self, service):
        result = await service.create_folder_in_kb("kb1", "  ", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 400


# ===========================================================================
# create_nested_folder
# ===========================================================================


class TestCreateNestedFolder:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)

        result = await service.create_nested_folder("kb1", "parent1", "SubFolder", "user1", "org1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_parent_not_found(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)

        result = await service.create_nested_folder("kb1", "parent1", "SubFolder", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_a_parent_in_the_trash_is_refused_and_says_so(self, service) -> None:
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = _folder_in_trash()
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Reports"})

        result = await service.create_nested_folder("kb1", "parent1", "SubFolder", "user1", "org1")

        assert result == {
            "success": False,
            "code": 409,
            "reason": "'Reports' is in Recently deleted, so you can't create a folder in it. "
            "Restore it first, or choose another folder.",
        }
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_duplicate_name_in_parent(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "existing"})

        result = await service.create_nested_folder("kb1", "parent1", "Sub", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 409


# ===========================================================================
# get_folder_contents
# ===========================================================================


# ===========================================================================
# updateFolder
# ===========================================================================


class TestUpdateFolder:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Old Name"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        mock_folder = MagicMock()
        mock_folder.record_name = "Old Name"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_folder)

        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result["success"] is True
        service.processor_for_kb.assert_awaited_once_with("kb1")
        service.processor_for_kb.return_value.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_folder_not_in_kb(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)

        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_name_conflict(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Old Name"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "existing"})

        result = await service.updateFolder("f1", "kb1", "user1", "Existing")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_empty_name(self, service):
        _setup_writer(service)
        result = await service.updateFolder("f1", "kb1", "user1", "  ")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_unchanged_name_skips_update(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Docs"})

        result = await service.updateFolder("f1", "kb1", "user1", "Docs")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_record_metadata_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_case_only_rename_is_applied(self, service) -> None:
        # "reports" -> "Reports" used to answer 200 "unchanged" and do nothing.
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "reports"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        folder = MagicMock()
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=folder)

        result = await service.updateFolder("f1", "kb1", "user1", "Reports")

        assert result["success"] is True
        assert folder.record_name == "Reports"
        service.processor_for_kb.return_value.on_record_metadata_update.assert_awaited_once_with(folder)

    @pytest.mark.asyncio
    async def test_folder_document_missing(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value=None)

        result = await service.updateFolder("f1", "kb1", "user1", "Renamed")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_folder_record_missing(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Old"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=None)

        result = await service.updateFolder("f1", "kb1", "user1", "New")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_folder_record_unreadable_is_not_reported_as_missing(self, service) -> None:
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Old"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider.get_file_record_by_id = AsyncMock(side_effect=GraphQueryError("unavailable"))

        result = await service.updateFolder("f1", "kb1", "user1", "New")
        assert result == {"success": False, "code": 500, "reason": action_failed("rename this folder")}


# ===========================================================================
# delete_folder
# ===========================================================================


class TestDeleteFolder:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_records_deleted_cascade.assert_awaited_once_with(
            ["f1"], "kb1", delete_source=DeleteSource.USER, deleted_by_user_id="uk1", soft_delete=False
        )

    @pytest.mark.asyncio
    async def test_not_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_folder_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(side_effect=RuntimeError("db"))
        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_success_but_vector_cleanup_pending(self, service):
        """The folder (graph data) is genuinely gone even though the
        vector-cleanup event could not be published; the caller must see an
        honest success + pending-cleanup flag, not a false 500 (#3008)."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "successfully_deleted": 1,
            "total_requested": 1,
            "vectorCleanupPending": True,
            "vectorCleanupFailedRecordIds": ["f1"],
        })

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["f1"]

    @pytest.mark.asyncio
    async def test_a_pending_cleanup_without_record_ids_is_still_a_success(self, service) -> None:
        """The folder is gone once the cascade returns; a missing id list must not turn that into a 500."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "softDeleted": True,
            "vectorCleanupPending": True,
            "vectorCleanupFailedVirtualRecordIds": ["v1"],
        })

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is True and result["code"] == 200
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == []

    @pytest.mark.asyncio
    async def test_cascade_failure_is_not_reported_as_success(self, service):
        """If the recursive delete itself failed (not just the cleanup-event
        publish), delete_folder must not paper over it with a hardcoded
        success response."""
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": False,
            "reason": "graph write failed",
        })

        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is False


# ===========================================================================
# update_record
# ===========================================================================


class TestRecordEditContext:

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "code"), [("OWNER", None), ("WRITER", None), ("READER", 403), (None, 404)])
    async def test_only_owners_and_writers_may_edit(self, service, role, code):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=role)

        _, refusal = await service._record_edit_context("user1", "rec1")

        assert (refusal or {}).get("code") == code
        service.graph_provider.get_user_kb_permission.assert_awaited_once_with("kb1", "uk1", org_id="org1")

    @pytest.mark.asyncio
    async def test_a_record_outside_any_collection_is_not_found(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value=None)
        assert (await service._record_edit_context("user1", "rec1"))[1]["code"] == 404


class TestUpdateRecord:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={
            "kb_id": "kb1"
        })
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        mock_record = MagicMock()
        mock_record.record_name = "old"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "new"})

        result = await service.update_record("user1", "rec1", {"recordName": "new"})
        assert result["success"] is True
        service.processor_for_kb.assert_awaited_once_with("kb1")
        service.processor_for_kb.return_value.on_record_metadata_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_kb_context(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value=None)

        result = await service.update_record("user1", "rec1", {})
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.update_record("user1", "rec1", {})
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_insufficient_permission(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.update_record("user1", "rec1", {})
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_no_kb_role_returns_404(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await service.update_record("user1", "rec1", {"recordName": "new"})
        assert result["success"] is False
        assert result["code"] == 404
        assert result["reason"] == "Record not found"

    @pytest.mark.asyncio
    async def test_rename_empty_name(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})

        result = await service.update_record("user1", "rec1", {"recordName": "  "})
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_rename_duplicate_sibling(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(
            side_effect=[
                {},  # the KB, read to see that it is not being deleted
                {"recordName": "old.pdf"},
                {"isFile": True, "mimeType": "application/pdf"},
            ]
        )
        service.graph_provider.get_record_parent_info = AsyncMock(
            return_value={"id": "parent1", "type": "record"}
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value={"id": "other"})

        result = await service.update_record("user1", "rec1", {"recordName": "taken.pdf"})
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("is_file", "name", "reason"), [
        (True, "n" * 256, "This name is too long. Use at most 255 characters."),
        (True, "\x07", "Record name cannot be empty"),
        (False, "n" * 256, "This name is too long. Use at most 255 characters."),
        (False, "a/b", 'Folder names cannot contain "/" or "\\".'),
        (False, "a\\b", 'Folder names cannot contain "/" or "\\".'),
        (False, " .. ", 'Folder names cannot be ".", ".." or only whitespace.'),
    ])
    async def test_a_name_a_create_refuses_is_refused(
        self, service: KnowledgeBaseService, *, is_file: bool, name: str, reason: str
    ) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(side_effect=[{}, {"recordName": "old"}, {"isFile": is_file}])

        result = await service.update_record("user1", "rec1", {"recordName": name})

        assert result == {"success": False, "code": 400, "reason": reason}
        service.processor_for_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_renamed_to_a_sibling_folders_name_is_refused(self, service: KnowledgeBaseService) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(side_effect=[{}, {"recordName": "old"}, {"isFile": False}])
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "parent1", "type": "record"})
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "other"})

        result = await service.update_record("user1", "folder1", {"recordName": "Taken"})

        assert (result["success"], result["code"]) == (False, 409)
        assert service.graph_provider.find_folder_by_name_in_parent.await_args.kwargs["parent_folder_id"] == "parent1"
        service.processor_for_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_file_name_keeps_its_slash_and_loses_its_control_characters(self, service: KnowledgeBaseService) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "old"}, {"isFile": True}, {"recordName": "Q1/Q2"}]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value=None)
        stored = MagicMock()
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=stored)

        result = await service.update_record("user1", "rec1", {"recordName": "Q1/\x07Q2"})

        assert result["success"] is True
        assert stored.record_name == "Q1/Q2"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("taken", [True, False])
    async def test_check_only_answers_for_the_name_and_saves_nothing(self, service: KnowledgeBaseService, *, taken: bool) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "old"}, {"isFile": True, "mimeType": "application/pdf"}]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value={"id": "other"} if taken else None)

        result = await service.update_record("user1", "rec1", {"recordName": "new"}, check_only=True)

        assert (result["success"], result.get("code")) == ((False, 409) if taken else (True, None))
        service.processor_for_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_kb_context_not_found(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value=None)
        result = await service.update_record("user1", "rec1", {"recordName": "x"})
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_file_content_update(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        mock_record = MagicMock()
        mock_record.record_name = "file.pdf"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "file.pdf"})

        result = await service.update_record(
            "user1", "rec1", {"recordName": "file.pdf"},
            file_metadata={"lastModified": 999},
        )
        assert result["success"] is True
        service.processor_for_kb.return_value.on_record_content_update.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rename_unchanged_skips_duplicate_check(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(
            side_effect=[
                {},  # the KB, read to see that it is not being deleted
                {"recordName": "same.pdf"},
                {"isFile": True, "mimeType": "application/pdf"},
                {"recordName": "same.pdf"},
            ]
        )
        mock_record = MagicMock()
        mock_record.record_name = "same.pdf"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)

        result = await service.update_record("user1", "rec1", {"recordName": "same.pdf"})
        assert result["success"] is True
        service.graph_provider.find_file_by_name_in_parent.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rename_record_document_missing(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(return_value=None)

        result = await service.update_record("user1", "rec1", {"recordName": "new.pdf"})
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_file_record_not_found(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=None)

        result = await service.update_record("user1", "rec1", {})
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_file_record_unreadable_is_not_reported_as_missing(self, service) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_file_record_by_id = AsyncMock(side_effect=GraphQueryError("unavailable"))

        result = await service.update_record("user1", "rec1", {})
        assert result == {"success": False, "code": 500, "reason": action_failed("update this file")}
        service.processor_for_kb.return_value.on_record_metadata_update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ignores_unmapped_update_keys(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        mock_record = MagicMock()
        mock_record.record_name = "file.pdf"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "file.pdf"})

        result = await service.update_record(
            "user1", "rec1", {"recordName": "file.pdf", "unknownField": "x"}
        )
        assert result["success"] is True
        service.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_rename_duplicate_in_parent_folder(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(
            side_effect=[
                {},  # the KB, read to see that it is not being deleted
                {"recordName": "old.pdf"},
                {"isFile": True, "mimeType": "application/pdf"},
            ]
        )
        service.graph_provider.get_record_parent_info = AsyncMock(
            return_value={"id": "parent1", "type": "record"}
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value={"id": "dup"})

        result = await service.update_record("user1", "rec1", {"recordName": "taken.pdf"})
        assert result["success"] is False
        assert "this folder" in result["reason"]


# ===========================================================================
# delete_records_in_kb
# ===========================================================================


class TestDeleteRecordsInKb:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")

        result = await service.delete_records_in_kb("kb1", ["r1", "r2"], "user1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_records_deleted_cascade.assert_awaited_once_with(
            ["r1", "r2"], "kb1", delete_source=DeleteSource.USER, deleted_by_user_id="uk1", soft_delete=False
        )

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_insufficient_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_none_matched_returns_404(self, service):
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "total_requested": 1,
            "successfully_deleted": 0,
            "failed_records": [{"record_id": "r1"}],
        })

        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_strips_event_data_from_response(self, service):
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "total_requested": 1,
            "successfully_deleted": 1,
            "eventData": {"payloads": [{"recordId": "r1"}]},
        })

        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is True
        assert "eventData" not in result

    @pytest.mark.asyncio
    async def test_processor_failure(self, service):
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": False,
            "reason": "db error",
        })
        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(side_effect=RuntimeError("boom"))
        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_processor_returns_none(self, service):
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value=None)
        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_surfaces_vector_cleanup_pending(self, service):
        """Deletion succeeded; only the cleanup-event publish failed after
        retries. The bulk path must report this honestly too (#3008)."""
        _setup_writer(service)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "total_requested": 1,
            "successfully_deleted": 1,
            "vectorCleanupPending": True,
            "vectorCleanupFailedRecordIds": ["r1"],
        })

        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is True
        assert result["vectorCleanupPending"] is True
        assert result["vectorCleanupFailedRecordIds"] == ["r1"]


# ===========================================================================
# delete_records_in_folder
# ===========================================================================


class TestDeleteRecordsInFolder:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)

        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_records_deleted_cascade.assert_awaited_once_with(
            ["r1"], "kb1", within_folder_id="f1", delete_source=DeleteSource.USER, deleted_by_user_id="uk1",
            soft_delete=False,
        )

    @pytest.mark.asyncio
    async def test_the_delete_is_scoped_to_the_folder_in_the_same_query(self, service):
        """The cascade gets the folder, so containment is checked where the delete runs."""
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)

        await service.delete_records_in_folder("kb1", "f1", ["in-f1", "in-f2"], "user1")

        service.processor_for_kb.return_value.on_records_deleted_cascade.assert_awaited_once_with(
            ["in-f1", "in-f2"], "kb1", within_folder_id="f1", delete_source=DeleteSource.USER,
            deleted_by_user_id="uk1", soft_delete=False,
        )

    @pytest.mark.asyncio
    async def test_only_ids_outside_the_folder_answers_404(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)
        # What the real cascade reports when no root passed the containment check.
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True, "deleted_records": [], "total_requested": 2,
            "successfully_deleted": 0, "failed_count": 2,
            "failed_records": [
                {"record_id": "in-f2", "reason": "Validation failed"},
                {"record_id": "root", "reason": "Validation failed"},
            ],
        })

        result = await service.delete_records_in_folder("kb1", "f1", ["in-f2", "root"], "user1")

        assert result["success"] is False
        assert result["code"] == 404
        assert {f["record_id"] for f in result["failed_records"]} == {"in-f2", "root"}

    @pytest.mark.asyncio
    async def test_insufficient_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_folder_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=False)

        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_none_matched_returns_404(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": True,
            "total_requested": 1,
            "successfully_deleted": 0,
        })

        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_processor_failure(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value={
            "success": False,
            "reason": "delete failed",
        })
        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False


    @pytest.mark.asyncio
    async def test_processor_returns_none(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(return_value=None)

        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_exists_in_kb = AsyncMock(side_effect=RuntimeError("db"))
        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# create_kb_permissions
# ===========================================================================


class TestCreateKbPermissions:
    @pytest.mark.asyncio
    async def test_success(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={
            "success": True, "grantedCount": 2
        })

        result = await service.create_kb_permissions(
            "kb1", "requester1", ["u1", "u2"], [], "READER"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_names_only_who_gains_access_or_a_new_role(self, service) -> None:
        """The share notices go to these lists, so a repeat share tells no one."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER", "gk_u3": "WRITER"}, "teams": {"t1": None},
        })
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 2})
        service.update_kb_permission = AsyncMock(return_value={"success": True})

        result = await service.create_kb_permissions("kb1", "requester1", ["u1", "u2", "u3"], ["t1", "t2"], "READER")

        assert result["addedUsers"] == ["u2"]
        assert result["addedTeams"] == ["t2"]
        assert result["updatedUsers"] == ["u3"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("change", ["create_kb_permissions", "update_kb_permission", "remove_kb_permission"])
    @pytest.mark.parametrize(("hidden", "by_project", "role", "code"), [
        (True, False, "OWNER", 403),
        (False, True, "OWNER", 403),
        # Only somebody with access learns that these are a project's files.
        (True, False, None, 404),
        (True, True, "OWNER", None),
        (False, False, "OWNER", None),
    ])
    async def test_only_the_project_changes_who_may_open_its_files(
        self, service, change: str, hidden: bool, by_project: bool, role: str | None, code: int | None,
    ) -> None:
        _setup_kb_owner_resolve(service)
        graph = service.graph_provider
        graph.get_user_kb_permission = AsyncMock(return_value=role)
        graph.get_document = AsyncMock(return_value={"createdBy": "someone", "isHidden": hidden})
        graph.get_kb_permissions = AsyncMock(return_value={"users": {"gk_u1": "WRITER"}, "teams": {}})
        graph.count_kb_owners = AsyncMock(return_value=1)
        graph.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 0})
        graph.update_kb_permission = AsyncMock(return_value=True)
        graph.remove_kb_permission = AsyncMock(return_value=True)
        args = ["kb1", "requester1", ["u1"], []] + ([] if change == "remove_kb_permission" else ["READER"])

        result = await getattr(service, change)(*args, by_project=by_project)

        writes = [graph.create_kb_permissions, graph.update_kb_permission, graph.remove_kb_permission]
        if code is None:
            assert result["success"] is True
            assert any(w.await_count for w in writes)
            return
        assert (result["success"], result["code"]) == (False, code)
        assert ("project" in result["reason"]) == (code == 403)
        assert not any(w.await_count for w in writes)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("kb", "owner", "code"), [
        ({}, {}, None),
        ({"orgId": "org2"}, {}, 404),
        ({"orgId": None}, {}, 404),
        (None, {}, 404),
        ({"isHidden": False}, {}, 403),
        ({"status": "DELETING"}, {}, 409),
        ({}, None, 410),
        ({}, {"isActive": False}, 410),
        ({}, {"isDisabled": True}, 410),
    ])
    async def test_the_projects_owner_is_given_its_files(self, service, kb: dict | None, owner: dict | None, code: int | None) -> None:
        graph = service.graph_provider
        graph.get_document = AsyncMock(
            return_value=None if kb is None else {"id": "kb1", "orgId": "org1", "type": "KB", "isHidden": True, **kb})
        graph.get_user_by_user_id = AsyncMock(return_value=None if owner is None else {"id": "gk_u1", "isActive": True, **owner})
        graph.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 1})
        with org_context.for_org("org1", job="test"):
            result = await service.give_project_files_to_owner("kb1", "u1")
        if code is None:
            assert result["success"] is True
            graph.create_kb_permissions.assert_awaited_once_with(
                kb_id="kb1", requester_id="u1", user_ids=["gk_u1"], team_ids=[], role="OWNER")
            graph.get_user_by_user_id.assert_awaited_once_with("u1", raise_on_error=True, org_id="org1")
            return
        assert (result["success"], result["code"]) == (False, code)
        graph.create_kb_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_repeat_share_names_no_one(self, service) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {"t1": None},
        })
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 0})

        result = await service.create_kb_permissions("kb1", "requester1", ["u1"], ["t1"], "READER")

        assert (result["addedUsers"], result["addedTeams"], result["updatedUsers"]) == ([], [], [])

    @pytest.mark.asyncio
    async def test_an_existing_members_role_changes_only_through_the_guarded_update(self, service) -> None:
        """The write overwrites an existing grant's role, so re-sharing would
        let an owner demote the creator past update_kb_permission's guards."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"gk_u1": "OWNER", "gk_u3": "READER"}, "teams": {}},
        )
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 1})
        service.update_kb_permission = AsyncMock(return_value={"success": True})

        result = await service.create_kb_permissions("kb1", "requester1", ["u1", "u2", "u3"], [], "READER")

        assert result["success"] is True
        assert service.update_kb_permission.await_args_list == [
            call("kb1", "requester1", ["u1"], [], "READER", validate_only=True, by_project=False),
            call("kb1", "requester1", ["u1"], [], "READER", by_project=False),
        ]
        assert service.graph_provider.create_kb_permissions.await_args.kwargs["user_ids"] == ["gk_u2"]

    @pytest.mark.asyncio
    async def test_role_changes_are_written_after_the_new_members(self, service) -> None:
        """The requester may be lowering their own role; written first, the
        provider would then refuse to add anyone."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"gk_u1": "OWNER"}, "teams": {}},
        )
        order: list[str] = []
        service.graph_provider.create_kb_permissions = AsyncMock(
            side_effect=lambda **_: order.append("create") or {"success": True, "grantedCount": 1},
        )
        service.update_kb_permission = AsyncMock(
            side_effect=lambda *a, validate_only=False, **_: order.append("check" if validate_only else "update")
            or {"success": True},
        )

        await service.create_kb_permissions("kb1", "requester1", ["u1", "u2"], [], "WRITER")

        assert order == ["check", "create", "update"]

    @pytest.mark.asyncio
    async def test_a_refused_role_change_writes_nothing(self, service) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"gk_u1": "OWNER"}, "teams": {}},
        )
        service.graph_provider.create_kb_permissions = AsyncMock()
        refusal = {"success": False, "code": 403, "reason": "The creator's role cannot be changed"}
        service.update_kb_permission = AsyncMock(return_value=refusal)

        result = await service.create_kb_permissions("kb1", "requester1", ["u1", "u2"], [], "READER")

        assert result == refusal
        service.graph_provider.create_kb_permissions.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_role_change_that_fails_still_announces_the_new_members(self, service) -> None:
        """The new members are already written when the role change runs, so
        caches built before them must go whether or not it succeeds."""
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"gk_u1": "OWNER"}, "teams": {}},
        )
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 1})
        failure = {"success": False, "code": 500, "reason": "could not update"}
        service.update_kb_permission = AsyncMock(
            side_effect=lambda *a, validate_only=False, **_: {"success": True} if validate_only else failure,
        )

        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.notify_kb_records_changed", AsyncMock(),
        ) as notified:
            result = await service.create_kb_permissions("kb1", "requester1", ["u1", "u2"], [], "READER")

        assert result == failure
        assert service.graph_provider.create_kb_permissions.await_args.kwargs["user_ids"] == ["gk_u2"]
        notified.assert_awaited_once_with("kb1", scope_org="org1")  # the org the package fixture binds, as a request does

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["ORGANIZER", "COMMENTER", "FILEORGANIZER"])
    async def test_a_retired_role_is_not_granted(self, service, role) -> None:
        """Decision 41: retired roles read as READER and are never written."""
        result = await service.create_kb_permissions("kb1", "requester1", ["u1"], [], role)
        assert result["success"] is False and result["code"] == 400

    @pytest.mark.asyncio
    async def test_empty_input(self, service):
        result = await service.create_kb_permissions(
            "kb1", "requester1", [], [], "READER"
        )
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_invalid_role_for_users(self, service):
        result = await service.create_kb_permissions(
            "kb1", "requester1", ["u1"], [], "INVALID_ROLE"
        )
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_teams_only_success(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={
            "success": True,
            "grantedCount": 1,
        })
        result = await service.create_kb_permissions("kb1", "requester1", [], ["t1"], "")
        assert result["success"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("role", "by_project", "stored"), [
        ("WRITER", True, {"t1": "WRITER", "all_org1": "READER"}),
        ("READER", True, {"t1": "READER", "all_org1": "READER"}),
        # An older caller names none.
        ("", True, {"t1": "READER", "all_org1": "READER"}),
        (None, True, {"t1": "READER", "all_org1": "READER"}),
        ("WRITER", False, None),
    ])
    async def test_a_teams_level_is_stored_for_project_files_only(
        self, service, role: str | None, by_project: bool, stored: dict | None,
    ) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_document = AsyncMock(return_value={"isHidden": by_project, "orgId": "org-1"})
        service.graph_provider.get_nodes_by_field_in = AsyncMock(side_effect=_teams_in_org({"org-1": ["t1", "all_org1"]}))
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 2})

        result = await service.create_kb_permissions("kb1", "requester1", [], ["t1", "all_org1"], role, by_project=by_project)

        assert result["success"] is True, result
        assert service.graph_provider.create_kb_permissions.await_args.kwargs.get("team_roles") == stored

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["OWNER", "ADMIN"])
    async def test_a_project_gives_a_team_no_other_level(self, service, role: str) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock()
        result = await service.create_kb_permissions("kb1", "requester1", [], ["t1"], role, by_project=True)
        assert (result["success"], result["code"]) == (False, 400)
        service.graph_provider.create_kb_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_setting_a_level_leaves_the_organizations_team_and_says_when_it_failed(self, service) -> None:
        change = service.graph_provider.set_project_files_team_level = AsyncMock(return_value=["t1"])
        assert await service.set_project_files_team_level("kb1", "org1", ["t1", "all_org1", "t1"], "WRITER") == {
            "success": True, "changedTeams": ["t1"]}
        change.assert_awaited_once_with("kb1", ["t1"], "WRITER", "org1", only_missing=True)
        await service.set_project_files_team_level("kb1", "org1", ["t1", "all_org1"], "READER")
        change.assert_awaited_with("kb1", ["t1", "all_org1"], "READER", "org1", only_missing=False)
        change.side_effect = RuntimeError("store down")
        assert (await service.set_project_files_team_level("kb1", "org1", ["t1"], "WRITER"))["success"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("team_ids", [["t-missing"], ["t1", "t-missing"], ["t-other-org"]])
    async def test_team_outside_requester_org_is_not_found(self, service, team_ids):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock()

        result = await service.create_kb_permissions("kb1", "requester1", [], team_ids, "")

        assert result["success"] is False
        assert result["code"] == 404
        # The person sharing sees what to do, never raw team ids.
        assert "Refresh the page" in result["reason"]
        assert not any(team_id in result["reason"] for team_id in team_ids)
        service.graph_provider.create_kb_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_teams_in_requester_org_are_granted(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={
            "success": True, "grantedCount": 3
        })

        result = await service.create_kb_permissions(
            "kb1", "requester1", ["u1"], ["t1", "t2"], "READER"
        )

        assert result["success"] is True
        kwargs = service.graph_provider.create_kb_permissions.await_args.kwargs
        assert kwargs["team_ids"] == ["t1", "t2"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failed_read", ["requester", "teams"])
    async def test_a_failed_read_is_an_outage_not_a_missing_team(self, service, failed_read: str) -> None:
        _setup_kb_owner_resolve(service)
        graph = service.graph_provider
        graph.create_kb_permissions = AsyncMock()

        def failing(empty: list | None) -> Callable[..., Awaitable[list | None]]:
            # As the providers do: a failed read is empty unless the caller asks for the error.
            async def read(*_args: object, raise_on_error: bool = False, **_kwargs: object) -> list | None:
                if raise_on_error:
                    raise GraphQueryError("unavailable") from ConnectionError("down")
                return empty
            return read

        if failed_read == "teams":
            graph.get_nodes_by_field_in = AsyncMock(side_effect=failing([]))
        else:
            # Only the read of the team check fails; the ones before it answer.
            team_check = service._teams_not_in_requester_org

            async def check(*args: object, **kwargs: object) -> dict | None:
                graph.get_user_by_user_id = AsyncMock(side_effect=failing(None))
                return await team_check(*args, **kwargs)

            service._teams_not_in_requester_org = check
        result = await service.create_kb_permissions("kb1", "requester1", [], ["t1"], "")

        assert result == {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}
        graph.create_kb_permissions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_graph_create_failure(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock(return_value={
            "success": False,
            "reason": "graph error",
        })
        result = await service.create_kb_permissions("kb1", "requester1", ["u1"], [], "READER")
        assert result["success"] is False


    @pytest.mark.asyncio
    async def test_partial_user_resolution_failure(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "gk_u1"}
        )
        result = await service.create_kb_permissions(
            "kb1", "requester1", ["u1", "u-missing"], [], "READER"
        )
        assert result["success"] is False
        assert result["code"] == 400


# ===========================================================================
# update_kb_permission
# ===========================================================================


class TestUpdateKbPermission:
    @pytest.mark.asyncio
    async def test_no_users_or_teams(self, service):
        result = await service.update_kb_permission("kb1", "req1", [], [], "READER")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_teams_cannot_be_updated(self, service):
        result = await service.update_kb_permission("kb1", "req1", [], ["t1"], "READER")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_requester_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "READER")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_requester_not_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "READER")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_invalid_role(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "BADROLE")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.update_kb_permission = AsyncMock(return_value=True)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_names_only_users_whose_role_changed(self, service) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER", "gk_u2": "WRITER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.update_kb_permission = AsyncMock(return_value=True)

        result = await service.update_kb_permission("kb1", "req1", ["u1", "u2"], [], "WRITER")

        assert result["success"] is True
        assert result["changedUsers"] == ["u1"]

    @pytest.mark.asyncio
    async def test_all_targets_skipped(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "gk_unknown"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={"users": {}, "teams": {}})
        service.graph_provider.count_kb_owners = AsyncMock(return_value=1)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_teams_not_allowed(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        result = await service.update_kb_permission("kb1", "req1", [], ["t1"], "WRITER")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_kb_not_found(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value=None)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_cannot_change_creator_permission(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"creator-mongo": "creator-gk", "u1": "creator-gk"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"creator-gk": "OWNER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "creator-mongo"})

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_hidden_kb_allows_demoting_the_creator_when_another_owner_remains(
        self, service,
    ) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "rk1", "orgId": "org-1"}
        )
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"creator-mongo": "creator-gk", "u1": "creator-gk"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"creator-gk": "OWNER"}, "teams": {}}
        )
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(
            return_value={"createdBy": "creator-mongo", "isHidden": True}
        )
        service.graph_provider.update_kb_permission = AsyncMock(return_value=True)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER", by_project=True)
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_cannot_change_other_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "other-owner", "creator-mongo": "creator-gk"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"other-owner": "OWNER", "rk1": "OWNER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "creator-mongo"})

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_bulk_owner_update_rejected(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "gk_u1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "gk_u1", "u2": "gk_u2"},
                {"u1": "gk_u1"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "OWNER", "gk_u2": "OWNER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})

        result = await service.update_kb_permission("kb1", "u1", ["u1", "u2"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_cannot_demote_last_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "gk_u1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "gk_u1"},
                {"u1": "gk_u1"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "OWNER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=0)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})

        result = await service.update_kb_permission("kb1", "u1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_graph_update_failure(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "rk1"})
        service.graph_provider.update_kb_permission = AsyncMock(return_value=False)

        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "WRITER")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_success_with_skipped_user(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "gk_u1", "u2": "gk_missing"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "rk1"})
        service.graph_provider.update_kb_permission = AsyncMock(return_value=True)

        result = await service.update_kb_permission("kb1", "req1", ["u1", "u2"], [], "WRITER")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_bulk_promote_to_owner_allowed(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "gk_u1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "gk_u1", "u2": "gk_u2"},
                {"u1": "gk_u1"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER", "gk_u2": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=1)
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "u1"})
        service.graph_provider.update_kb_permission = AsyncMock(return_value=True)

        result = await service.update_kb_permission("kb1", "u1", ["u1", "u2"], [], "OWNER")
        assert result["success"] is True


# ===========================================================================
# remove_kb_permission
# ===========================================================================


class TestRemoveKbPermission:
    @pytest.mark.asyncio
    async def test_no_users_or_teams(self, service):
        result = await service.remove_kb_permission("kb1", "req1", [], [])
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_requester_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_requester_not_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_cannot_remove_all_owners(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"u1": "OWNER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=0)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_names_only_users_who_had_access(self, service) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["u1", "u2"], [])

        assert result["success"] is True
        assert result["removedUsers"] == ["u1"]

    @pytest.mark.asyncio
    async def test_reader_may_remove_only_their_own_permission(self, service: KnowledgeBaseService) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_req1": "READER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "owner1"})
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["req1"], [])

        assert result["success"] is True
        service.graph_provider.remove_kb_permission.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_reader_cannot_remove_someone_else_alongside_themselves(self, service: KnowledgeBaseService) -> None:
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["req1", "u1"], [])

        assert result["success"] is False
        assert result["code"] == 403
        service.graph_provider.remove_kb_permission.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_all_targets_skipped(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "gk_missing"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={"users": {}, "teams": {}})

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_kb_not_found(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value=None)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_cannot_remove_creator(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            return_value={"u1": "creator-gk"}
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"creator-gk": "OWNER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "creator-mongo"})
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "creator-gk"},
                {"creator-mongo": "creator-gk"},
            ]
        )

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_hidden_kb_allows_removing_the_creator_when_another_owner_remains(
        self, service,
    ) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "rk1", "orgId": "org-1"}
        )
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "creator-gk"},
                {"creator-mongo": "creator-gk"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"creator-gk": "OWNER"}, "teams": {}}
        )
        service.graph_provider.get_document = AsyncMock(
            return_value={"createdBy": "creator-mongo", "isHidden": True}
        )
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [], by_project=True)
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_hidden_kb_still_refuses_removing_the_last_owner(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "rk1", "orgId": "org-1"}
        )
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "creator-gk"},
                {"creator-mongo": "creator-gk"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(
            return_value={"users": {"creator-gk": "OWNER"}, "teams": {}}
        )
        service.graph_provider.get_document = AsyncMock(
            return_value={"createdBy": "creator-mongo", "isHidden": True}
        )
        service.graph_provider.count_kb_owners = AsyncMock(return_value=0)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [], by_project=True)
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_cannot_remove_other_owner(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1", "orgId": "org-1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=[
                {"u1": "other-owner"},
                {"creator-mongo": "creator-gk"},
            ]
        )
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"other-owner": "OWNER", "rk1": "OWNER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "creator-mongo"})
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_success_with_skipped_team(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "rk1"})
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], ["missing-team"])
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_graph_remove_failure(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {"gk_u1": "READER"}, "teams": {}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "rk1"})
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=False)

        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_remove_team_permission(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.get_kb_permissions = AsyncMock(return_value={
            "users": {}, "teams": {"team-1": True}
        })
        service.graph_provider.get_document = AsyncMock(return_value={"createdBy": "rk1"})
        service.graph_provider.count_kb_owners = AsyncMock(return_value=2)
        service.graph_provider.remove_kb_permission = AsyncMock(return_value=True)

        result = await service.remove_kb_permission("kb1", "req1", [], ["team-1"])
        assert result["success"] is True


class _Owners:
    """The owners of one collection, with the count and the writes of the graph stores. ``meanwhile`` runs once, just
    before the collection is locked: what another request committed by then."""

    def __init__(self, service: KnowledgeBaseService, *owners: str, inactive: tuple[str, ...] = (), caller: str = "u1") -> None:
        self.roles = {f"gk_{o}": "OWNER" for o in owners}
        self.inactive = {f"gk_{o}" for o in inactive}
        self.meanwhile = None
        self.present = True
        self.written_in: list[str | None] = []
        graph = service.graph_provider
        graph.begin_transaction = AsyncMock(return_value="txn-1")
        graph.opens_explicit_transaction = MagicMock(return_value=True)
        graph.get_user_by_user_id = AsyncMock(return_value={"id": f"gk_{caller}", "_key": f"gk_{caller}", "orgId": "org-1"})
        graph.get_user_kb_permission = AsyncMock(return_value="OWNER")
        graph.get_graph_user_keys_by_mongo_user_ids = AsyncMock(side_effect=_mock_mongo_to_graph)
        graph.get_document = AsyncMock(return_value={"createdBy": "creator"})
        graph.get_kb_permissions = AsyncMock(side_effect=lambda **_: {"users": dict(self.roles), "teams": {}})
        graph.count_kb_owners = AsyncMock(side_effect=self._count)
        graph.update_node_fields_if_match = AsyncMock(side_effect=self._lock)
        graph.update_kb_permission = AsyncMock(side_effect=self._update)
        graph.remove_kb_permission = AsyncMock(side_effect=self._remove)

    async def _count(self, kb_id: str, transaction: str | None = None, *, besides: tuple[str, ...] = ()) -> int:
        return sum(r == "OWNER" and u not in self.inactive and u not in besides for u, r in self.roles.items())

    async def _lock(self, key: str, collection: str, updates: dict, expected: dict, transaction: str | None = None) -> bool:
        assert (key, collection, updates, expected, transaction) == ("kb1", CollectionNames.APPS.value, {"type": "KB"}, {"type": "KB"}, "txn-1")
        if self.meanwhile:
            self.meanwhile()
        return self.present

    async def _update(self, *, user_ids: list[str], new_role: str, transaction: str | None = None, **_: object) -> bool:
        self.written_in.append(transaction)
        self.roles.update(dict.fromkeys(user_ids, new_role))
        return True

    async def _remove(self, *, user_ids: list[str], transaction: str | None = None, **_: object) -> bool:
        self.written_in.append(transaction)
        for user in user_ids:
            self.roles.pop(user, None)
        return True


async def _step_down(service: KnowledgeBaseService, how: str, *people: str, caller: str = "u1") -> dict:
    if how == "update":
        return await service.update_kb_permission("kb1", caller, list(people), [], "READER")
    return await service.remove_kb_permission("kb1", caller, list(people), [])


@pytest.mark.parametrize("how", ["update", "remove"])
class TestTheLastActiveOwnerStays:
    async def test_an_inactive_owner_does_not_let_the_last_active_one_go(self, service: KnowledgeBaseService, how: str) -> None:
        owners = _Owners(service, "u1", "off", inactive=("off",))
        before = dict(owners.roles)

        result = await _step_down(service, how, "u1")

        assert (result["success"], result["code"]) == (False, 400)
        assert result["reason"] == "Cannot remove all owners from the knowledge base. At least one owner must remain."
        assert owners.roles == before and owners.written_in == []

    async def test_an_owner_may_go_while_another_active_one_stays(self, service: KnowledgeBaseService, how: str) -> None:
        owners = _Owners(service, "u1", "u2")
        assert (await _step_down(service, how, "u1"))["success"] is True
        assert owners.roles.get("gk_u1") != "OWNER"
        assert owners.written_in == ["txn-1"]

    async def test_the_creator_may_take_the_role_from_an_inactive_owner(self, service: KnowledgeBaseService, how: str) -> None:
        owners = _Owners(service, "creator", "off", inactive=("off",), caller="creator")
        assert (await _step_down(service, how, "off", caller="creator"))["success"] is True
        assert owners.roles["gk_creator"] == "OWNER" and owners.roles.get("gk_off") != "OWNER"

    @pytest.mark.parametrize("other", ["stepped_down", "switched_off"])
    async def test_the_count_is_taken_again_under_the_lock(self, service: KnowledgeBaseService, how: str, other: str) -> None:
        owners = _Owners(service, "u1", "u2")

        def meanwhile() -> None:
            if other == "stepped_down":
                owners.roles["gk_u2"] = "READER"
            else:
                owners.inactive.add("gk_u2")

        owners.meanwhile = meanwhile
        result = await _step_down(service, how, "u1")

        assert (result["success"], result["code"]) == (False, 400)
        assert owners.roles["gk_u1"] == "OWNER" and owners.written_in == []

    async def test_the_same_person_changed_by_another_request_meanwhile_is_no_refusal(self, service: KnowledgeBaseService, how: str) -> None:
        owners = _Owners(service, "creator", "u2", caller="creator")
        if how == "update":
            owners.meanwhile = lambda: owners.roles.update(gk_u2="READER")
        else:
            owners.meanwhile = lambda: owners.roles.pop("gk_u2")

        assert (await _step_down(service, how, "u2", caller="creator"))["success"] is True
        assert owners.roles == ({"gk_creator": "OWNER", "gk_u2": "READER"} if how == "update" else {"gk_creator": "OWNER"})

    async def test_a_collection_deleted_meanwhile_is_not_found(self, service: KnowledgeBaseService, how: str) -> None:
        owners = _Owners(service, "u1", "u2")
        owners.present = False
        result = await _step_down(service, how, "u1")
        assert (result["success"], result["code"]) == (False, 404)
        assert owners.written_in == []


# ===========================================================================
# list_kb_permissions
# ===========================================================================


class TestListKbPermissions:
    @pytest.mark.asyncio
    async def test_success(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.list_kb_permissions = AsyncMock(return_value=[
            {"userId": "u1", "role": "OWNER"}
        ])

        result = await service.list_kb_permissions("kb1", "req1")
        assert result["success"] is True
        assert len(result["permissions"]) == 1

    @pytest.mark.asyncio
    async def test_requester_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await service.list_kb_permissions("kb1", "req1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_no_access(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "rk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await service.list_kb_permissions("kb1", "req1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("error"))

        result = await service.list_kb_permissions("kb1", "req1")
        assert result["success"] is False


# ===========================================================================
# update_record - exception path
# ===========================================================================


class TestUpdateRecordException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider._get_kb_context_for_record = AsyncMock(side_effect=Exception("db error"))
        result = await service.update_record("user1", "rec1", {})
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# delete_records_in_kb - exception path
# ===========================================================================


class TestDeleteRecordsInKbException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.delete_records_in_kb("kb1", ["r1"], "user1")
        assert result["success"] is False


# ===========================================================================
# delete_records_in_folder - exception path
# ===========================================================================


class TestDeleteRecordsInFolderException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.delete_records_in_folder("kb1", "f1", ["r1"], "user1")
        assert result["success"] is False


# ===========================================================================
# create_kb_permissions - exception path
# ===========================================================================


class TestCreateKbPermissionsException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_kb_owner_resolve(service)
        service.graph_provider.create_kb_permissions = AsyncMock(side_effect=Exception("db error"))
        result = await service.create_kb_permissions("kb1", "req1", ["u1"], [], "READER")
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# update_kb_permission - exception path
# ===========================================================================


class TestUpdateKbPermissionException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.update_kb_permission("kb1", "req1", ["u1"], [], "READER")
        assert result["success"] is False


# ===========================================================================
# remove_kb_permission - exception path
# ===========================================================================


class TestRemoveKbPermissionException:
    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.remove_kb_permission("kb1", "req1", ["u1"], [])
        assert result["success"] is False


# ===========================================================================
# delete_folder - exception path
# ===========================================================================


class TestDeleteFolderException:
    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_a_503(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.delete_folder("kb1", "f1", "user1")
        assert result == {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}

    @pytest.mark.asyncio
    async def test_delete_fails(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.processor_for_kb.return_value.on_records_deleted_cascade = AsyncMock(side_effect=Exception("delete failed"))
        result = await service.delete_folder("kb1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# updateFolder - exception path
# ===========================================================================


class TestUpdateFolderException:
    @pytest.mark.asyncio
    async def test_a_failed_user_read_is_a_503(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("db error"))
        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result == {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}

    @pytest.mark.asyncio
    async def test_user_not_found(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)
        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_update_fails(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Old Name"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value=None)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=MagicMock())
        service.processor_for_kb.return_value.on_record_metadata_update = AsyncMock(
            side_effect=RuntimeError("graph write failed")
        )
        result = await service.updateFolder("f1", "kb1", "user1", "New Name")
        assert result["success"] is False


# ===========================================================================
# get_folder_contents - exception path
# ===========================================================================


# ===========================================================================
# create_nested_folder - more coverage
# ===========================================================================


class TestCreateNestedFolderMore:
    @pytest.mark.asyncio
    async def test_validation_fails(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={
            "valid": False, "success": False, "code": 403, "reason": "No permission"
        })
        result = await service.create_nested_folder("kb1", "p1", "Sub", "user1", "org1")
        assert result.get("valid") is False

    @pytest.mark.asyncio
    async def test_name_conflict(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "existing"})
        result = await service.create_nested_folder("kb1", "p1", "Sub", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_exception(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(side_effect=Exception("error"))
        result = await service.create_nested_folder("kb1", "p1", "Sub", "user1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_empty_name(self, service):
        result = await service.create_nested_folder("kb1", "p1", "  ", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 400


# ===========================================================================
# upload_records_to_kb and upload_records_to_folder
# ===========================================================================


class TestUploadRecords:
    @pytest.mark.asyncio
    async def test_upload_records_to_kb(self, service):
        service._upload_records = AsyncMock(return_value={"success": True, "totalCreated": 1})
        result = await service.upload_records_to_kb("kb1", "user1", "org1", [{"name": "test.txt"}], _ANY_GRANT)
        service._upload_records.assert_awaited_once_with(
            "kb1", "user1", "org1", [{"name": "test.txt"}], parent_folder_id=None, granted_documents=_ANY_GRANT
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_upload_records_to_folder(self, service):
        service._upload_records = AsyncMock(return_value={"success": True, "totalCreated": 1})
        result = await service.upload_records_to_folder("kb1", "f1", "user1", "org1", [{"name": "test.txt"}], _ANY_GRANT)
        service._upload_records.assert_awaited_once_with(
            "kb1", "user1", "org1", [{"name": "test.txt"}], parent_folder_id="f1", granted_documents=_ANY_GRANT
        )
        assert result["success"] is True


# ===========================================================================
# validate_folder_for_upload
# ===========================================================================


class TestValidateFolderForUpload:
    @pytest.mark.asyncio
    async def test_valid_folder_returns_valid(self, service):
        service.graph_provider.validate_folder_for_upload = AsyncMock(
            return_value={"valid": True, "upload_target": "folder", "user_role": "OWNER"}
        )

        result = await service.validate_folder_for_upload("kb1", "f1", "user1", "org1")

        assert result["valid"] is True
        service.graph_provider.validate_folder_for_upload.assert_awaited_once_with(
            kb_id="kb1", folder_id="f1", user_id="user1", org_id="org1"
        )

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_propagates_404(self, service):
        service.graph_provider.validate_folder_for_upload = AsyncMock(
            return_value={"valid": False, "success": False, "code": 404, "reason": "Folder f1 not found in KB kb1"}
        )

        result = await service.validate_folder_for_upload("kb1", "f1", "user1", "org1")

        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_nonexistent_folder_propagates_404(self, service):
        service.graph_provider.validate_folder_for_upload = AsyncMock(
            return_value={"valid": False, "success": False, "code": 404, "reason": "Folder ghost not found"}
        )

        result = await service.validate_folder_for_upload("kb1", "ghost", "user1", "org1")

        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permission_propagates_403(self, service):
        service.graph_provider.validate_folder_for_upload = AsyncMock(
            return_value={"valid": False, "success": False, "code": 403, "reason": "Insufficient permissions"}
        )

        result = await service.validate_folder_for_upload("kb1", "f1", "user1", "org1")

        assert result["valid"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_passes_all_arguments_correctly(self, service):
        service.graph_provider.validate_folder_for_upload = AsyncMock(
            return_value={"valid": True, "upload_target": "folder"}
        )

        await service.validate_folder_for_upload("my-kb", "my-folder", "my-user", "my-org")

        service.graph_provider.validate_folder_for_upload.assert_awaited_once_with(
            kb_id="my-kb",
            folder_id="my-folder",
            user_id="my-user",
            org_id="my-org",
        )


# ===========================================================================
# _build_kb_folder_record
# ===========================================================================


class TestBuildKbFolderRecord:
    def test_folder_record_fields(self, service):
        folder = service._build_kb_folder_record("kb1", "fid", "Docs", "org1", None)
        assert folder.is_file is False
        assert folder.indexing_status == ProgressStatus.COMPLETED.value
        assert folder.connector_id == "kb1"
        assert folder.parent_external_record_id is None


# ===========================================================================
# sibling conflict helpers
# ===========================================================================


class TestSiblingConflictHelpers:
    @pytest.mark.asyncio
    async def test_folder_conflict(self, service):
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "other"})
        err = await service._assert_no_folder_sibling_conflict("kb1", "parent1", "Docs", "self")
        assert err["code"] == 409

    @pytest.mark.asyncio
    async def test_folder_no_conflict(self, service):
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        assert await service._assert_no_folder_sibling_conflict("kb1", None, "Docs", "self") is None

    @pytest.mark.asyncio
    async def test_file_conflict(self, service):
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value={"id": "dup"})
        err = await service._assert_no_file_sibling_conflict(
            "kb1", "parent1", "a.pdf", "application/pdf", "self"
        )
        assert err["code"] == 409

    def test_file_mime_type_prefers_the_record_and_falls_back_to_the_file_node(self, service) -> None:
        assert service._file_mime_type({"mimeType": "text/plain"}, {"mimeType": "application/pdf"}) == "text/plain"
        assert service._file_mime_type({}, {"mimeType": "application/pdf"}) == "application/pdf"
        assert service._file_mime_type({}, {}) == ""


# ===========================================================================
# _resolve_user_ids_to_graph_keys
# ===========================================================================


class TestResolveUserIds:
    @pytest.mark.asyncio
    async def test_empty_list(self, service):
        keys, err = await service._resolve_user_ids_to_graph_keys([], "req1")
        assert keys == []
        assert err is None

    @pytest.mark.asyncio
    async def test_missing_mapping(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"orgId": "org1"})
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(return_value=None)
        keys, err = await service._resolve_user_ids_to_graph_keys(["u1"], "req1")
        assert keys is None
        assert err["code"] == 400

    @pytest.mark.asyncio
    async def test_value_error(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"orgId": "org1"})
        service.graph_provider.get_graph_user_keys_by_mongo_user_ids = AsyncMock(
            side_effect=ValueError("bad chunk")
        )
        keys, err = await service._resolve_user_ids_to_graph_keys(["u1"], "req1")
        assert keys is None
        assert err["code"] == 400

    @pytest.mark.asyncio
    async def test_unknown_requester_gets_a_next_step_not_an_id(self, service) -> None:
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)
        _, _, err = await service._resolve_user_and_kb_access("kb1", "user-mongo-123")
        assert err["code"] == 404
        assert "Sign out and sign back in" in err["reason"]
        assert "user-mongo-123" not in err["reason"]

    @pytest.mark.asyncio
    async def test_malformed_user_record(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"fullName": "No Key"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        _, _, err = await service._resolve_user_and_kb_access("kb1", "user1")
        assert err["code"] == 500


# ===========================================================================
# move_record
# ===========================================================================


class TestMoveRecord:
    @pytest.mark.asyncio
    async def test_file_destination_conflict(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old-parent"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(
            side_effect=[
                {},  # the KB, read to see that it is not being deleted
                {"recordName": "a.pdf"},
                {"isFile": True, "mimeType": "application/pdf"},
            ]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value={"id": "dup"})

        result = await service.move_record("kb1", "rec1", "new-folder", "user1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_folder_destination_conflict(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old-parent"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=True)
        service.graph_provider.is_record_descendant_of = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(return_value={"recordName": "Docs"})
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value={"id": "dup"})

        result = await service.move_record("kb1", "folder1", "new-parent", "user1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_success_move_file(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old-parent"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(
            side_effect=[
                {},  # the KB, read to see that it is not being deleted
                {"recordName": "a.pdf"},
                {"isFile": True, "mimeType": "application/pdf"},
            ]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value=None)
        mock_record = MagicMock()
        mock_record.external_record_id = "ext-1"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)

        result = await service.move_record("kb1", "rec1", "new-folder", "user1")
        assert result["success"] is True
        service.processor_for_kb.return_value.on_records_moved.assert_awaited_once()

    @staticmethod
    def _through_the_processor(service, stored: FileRecord) -> AsyncMock:
        """Move *stored* through the real processor over a mocked store; return that store."""
        _setup_writer(service)
        graph = service.graph_provider
        graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        graph.get_record_parent_info = AsyncMock(return_value={"id": "old-folder"})
        graph.validate_folder_in_kb = AsyncMock(return_value=True)
        graph.is_record_folder = AsyncMock(return_value=False)
        graph.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "a.pdf"}, {"isFile": True, "mimeType": "application/pdf"}]
        )
        graph.find_file_by_name_in_parent = AsyncMock(return_value=None)
        graph.get_file_record_by_id = AsyncMock(return_value=stored.model_copy())

        tx_store = AsyncMock()
        tx_store.get_record_by_external_id = AsyncMock(return_value=stored)
        transaction = AsyncMock()
        transaction.__aenter__.return_value = tx_store
        transaction.__aexit__.return_value = False
        processor = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), AsyncMock())
        processor.data_store_provider.transaction.return_value = transaction
        processor._get_storage_cleanup = MagicMock(return_value=None)
        processor.messaging_producer = AsyncMock()
        service.processor_for_kb = AsyncMock(return_value=processor)
        return tx_store

    @staticmethod
    def _stored_file() -> FileRecord:
        return FileRecord.from_arango_record(
            arango_base_file_record={"isFile": True, "extension": "pdf", "name": "a.pdf"},
            arango_base_record=_minimal_upload_record_dict(externalParentId="old-folder"),
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("new_parent", "written_parent"), [("new-folder", "new-folder"), ("", None)])
    async def test_a_move_writes_the_record_and_its_parent_edge_together(
        self, service, new_parent: str, written_parent: str | None
    ) -> None:
        tx_store = self._through_the_processor(service, self._stored_file())

        result = await service.move_record("kb1", "rec-upload-1", new_parent, "user1")

        assert result["success"] is True, result
        tx_store.upsert_record_under_parent.assert_awaited_once()
        record, parent = tx_store.upsert_record_under_parent.await_args.args
        assert (record.id, record.parent_external_record_id, parent) == (
            "rec-upload-1", written_parent, written_parent
        )
        # On Neo4j each of these commits on its own, so the move must not be made of them.
        tx_store.delete_parent_child_edge_to_record.assert_not_awaited()
        tx_store.batch_upsert_records.assert_not_awaited()
        tx_store.create_record_relation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_move_whose_write_fails_is_answered_as_a_failure(self, service) -> None:
        tx_store = self._through_the_processor(service, self._stored_file())
        tx_store.upsert_record_under_parent.side_effect = RuntimeError("LockAcquisitionTimeout")

        result = await service.move_record("kb1", "rec-upload-1", "new-folder", "user1")

        assert result == {"success": False, "code": 500, "reason": action_failed("move this file")}
        tx_store.upsert_record_under_parent.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_move_into_a_folder_deleted_on_the_way_is_answered_as_not_found(self, service) -> None:
        """The folder passed the check above and was gone when the move was written."""
        tx_store = self._through_the_processor(service, self._stored_file())
        tx_store.upsert_record_under_parent.side_effect = MoveDestinationMissing("rec-upload-1", "new-folder")
        service.graph_provider.validate_folder_in_kb = AsyncMock(side_effect=[True, False])

        result = await service.move_record("kb1", "rec-upload-1", "new-folder", "user1")

        assert result == {
            "success": False, "code": 404, "reason": "Target folder new-folder not found in KB kb1",
        }

    @pytest.mark.asyncio
    async def test_a_move_into_a_folder_trashed_on_the_way_says_it_is_in_the_trash(self, service) -> None:
        """The folder passed the check above and was in the trash when the move was written."""
        tx_store = self._through_the_processor(service, self._stored_file())
        tx_store.upsert_record_under_parent.side_effect = MoveDestinationMissing("rec-upload-1", "new-folder")
        service.graph_provider.validate_folder_in_kb = AsyncMock(side_effect=[True, True])
        service.graph_provider.get_document.side_effect = [
            {}, {"recordName": "a.pdf"}, {"isFile": True, "mimeType": "application/pdf"}, {"recordName": "Archive"},
        ]

        result = await service.move_record("kb1", "rec-upload-1", "new-folder", "user1")

        assert result == {"success": False, "code": 409, "reason": MOVE_INTO_ARCHIVE_REFUSED}
        assert [c.kwargs.get("visibility") for c in service.graph_provider.validate_folder_in_kb.await_args_list] == [
            None, RecordVisibility.DELETED,
        ]

    @pytest.mark.asyncio
    async def test_a_move_into_a_folder_in_the_trash_is_refused_and_says_so(self, service) -> None:
        _setup_writer(service)
        graph = service.graph_provider
        graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        graph.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        graph.validate_folder_in_kb = _folder_in_trash()
        graph.get_document = AsyncMock(return_value={"recordName": "Archive"})

        result = await service.move_record("kb1", "rec1", "trashed-folder", "user1")

        assert result == {"success": False, "code": 409, "reason": MOVE_INTO_ARCHIVE_REFUSED}
        graph.validate_folder_in_kb.assert_any_await("kb1", "trashed-folder")
        service.processor_for_kb.return_value.on_records_moved.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_in_the_trash_is_refused_also_for_an_item_already_in_it(self, service) -> None:
        _setup_writer(service)
        graph = service.graph_provider
        graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        graph.get_record_parent_info = AsyncMock(return_value={"id": "trashed-folder"})
        graph.validate_folder_in_kb = _folder_in_trash()
        graph.get_document = AsyncMock(return_value={"recordName": "Archive"})

        result = await service.move_record("kb1", "rec1", "trashed-folder", "user1")

        assert result == {"success": False, "code": 409, "reason": MOVE_INTO_ARCHIVE_REFUSED}
        service.processor_for_kb.return_value.on_records_moved.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_folder_in_the_trash_whose_name_cannot_be_read_is_still_refused(self, service) -> None:
        _setup_writer(service)
        graph = service.graph_provider
        graph._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        graph.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        graph.validate_folder_in_kb = _folder_in_trash()
        async def read(key: str, collection: str, **_: object) -> dict:
            if collection == "apps":
                return {}  # the KB is live; only the folder's name cannot be read
            raise RuntimeError("read timed out")

        graph.get_document = AsyncMock(side_effect=read)

        result = await service.move_record("kb1", "rec1", "trashed-folder", "user1")

        assert result == {
            "success": False,
            "code": 409,
            "reason": "That folder is in Recently deleted, so you can't move items into it. "
            "Restore it first, or choose another folder.",
        }
        service.processor_for_kb.return_value.on_records_moved.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_noop_when_already_at_destination(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "folder1"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)

        result = await service.move_record("kb1", "rec1", "folder1", "user1")
        assert result["success"] is True
        assert "already" in result["message"].lower()
        service.processor_for_kb.return_value.on_records_moved.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_target_folder_not_found(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)

        result = await service.move_record("kb1", "rec1", "missing", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_exception_rolls_back_transaction(self, service):
        _setup_writer(service)
        service.graph_provider.begin_transaction = AsyncMock(return_value="txn1")
        service.graph_provider._get_kb_context_for_record = AsyncMock(side_effect=RuntimeError("boom"))
        service.graph_provider.rollback_transaction = AsyncMock()

        result = await service.move_record("kb1", "rec1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_record_not_in_kb(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "other-kb"})
        result = await service.move_record("kb1", "rec1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_move_folder_into_self(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        result = await service.move_record("kb1", "folder1", "folder1", "user1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_circular_folder_move(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=True)
        service.graph_provider.is_record_descendant_of = AsyncMock(return_value=True)
        result = await service.move_record("kb1", "parent", "child", "user1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_move_to_root_success(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old-parent"})
        service.graph_provider.is_record_folder = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "a.pdf"}, {"isFile": True, "mimeType": "application/pdf"}]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value=None)
        mock_record = MagicMock()
        mock_record.external_record_id = "ext-1"
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=mock_record)

        result = await service.move_record("kb1", "rec1", None, "user1")
        assert result["success"] is True
        assert result["newParentId"] is None

    @pytest.mark.asyncio
    async def test_record_document_missing(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(return_value=None)
        result = await service.move_record("kb1", "rec1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_file_record_missing_at_move(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=False)
        service.graph_provider.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "a.pdf"}, {"isFile": True, "mimeType": "application/pdf"}]
        )
        service.graph_provider.find_file_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider.get_file_record_by_id = AsyncMock(return_value=None)
        result = await service.move_record("kb1", "rec1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 404


# ===========================================================================
# get_folder_children
# ===========================================================================


class TestGetFolderChildren:
    @pytest.mark.asyncio
    async def test_no_access(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)
        result = await service.get_folder_children("kb1", "f1", "user1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_folder_children = AsyncMock(return_value={
            "success": True,
            "totalCount": 2,
            "counts": {"folders": 1, "records": 1},
            "availableFilters": {},
        })
        result = await service.get_folder_children("kb1", "f1", "user1", page=1, limit=10)
        assert result["success"] is True
        assert result["pagination"]["totalItems"] == 2

    @pytest.mark.asyncio
    async def test_folder_not_in_kb(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)
        result = await service.get_folder_children("kb1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_provider_not_found(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_folder_children = AsyncMock(
            return_value={"success": False, "reason": "Folder not found", "code": 404}
        )
        result = await service.get_folder_children("kb1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_provider_failure_without_a_code_is_not_a_404(self, service):
        """A failure the provider did not word for a reader is ours to explain."""
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_folder_children = AsyncMock(return_value={"success": False})
        result = await service.get_folder_children("kb1", "f1", "user1")
        assert result["code"] == 500
        assert result["reason"] == action_failed("open this folder")

    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(side_effect=RuntimeError("db"))
        result = await service.get_folder_children("kb1", "f1", "user1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_invalid_sort_defaults(self, service):
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_folder_children = AsyncMock(return_value={
            "success": True,
            "totalCount": 1,
            "counts": {"folders": 0, "records": 1},
            "availableFilters": {},
        })
        await service.get_folder_children("kb1", "f1", "user1", sort_by="bad", sort_order="sideways")
        call_kwargs = service.graph_provider.get_folder_children.await_args.kwargs
        assert call_kwargs["sort_by"] == "name"
        assert call_kwargs["sort_order"] == "asc"


class TestGetKbChildrenExtended:
    @pytest.mark.asyncio
    async def test_provider_failure(self, service):
        """Wording we don't recognise may be exception text, so it isn't passed on."""
        _setup_writer(service)
        service.graph_provider.get_kb_children = AsyncMock(return_value={
            "success": False,
            "reason": "KB missing",
        })
        result = await service.get_kb_children("kb1", "user1")
        assert result["success"] is False
        assert result["code"] == 500
        assert result["reason"] == action_failed("open this knowledge base")
        assert "KB missing" not in result["reason"]

    @pytest.mark.asyncio
    async def test_provider_says_not_found(self, service):
        """The providers' own not-found line is what a person needs to read."""
        _setup_writer(service)
        service.graph_provider.get_kb_children = AsyncMock(return_value={
            "success": False,
            "reason": "Knowledge base not found",
            "code": 404,
        })
        result = await service.get_kb_children("kb1", "user1")
        assert result["code"] == 404
        assert result["reason"] == "Knowledge base not found"

    @pytest.mark.asyncio
    async def test_exception(self, service):
        _setup_writer(service)
        service.graph_provider.get_kb_children = AsyncMock(side_effect=RuntimeError("db"))
        result = await service.get_kb_children("kb1", "user1")
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# get_kb_children
# ===========================================================================


class TestGetKbChildren:
    @pytest.mark.asyncio
    async def test_no_access(self, service):
        service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
        service.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)
        result = await service.get_kb_children("kb1", "user1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_success_includes_permissions(self, service):
        _setup_writer(service)
        service.graph_provider.get_kb_children = AsyncMock(return_value={
            "success": True,
            "totalCount": 5,
            "counts": {"folders": 1, "records": 4},
            "availableFilters": {},
        })
        result = await service.get_kb_children("kb1", "user1", page=1, limit=5)
        assert result["success"] is True
        assert result["userPermission"]["canUpload"] is True

    @pytest.mark.asyncio
    async def test_invalid_sort_defaults(self, service):
        _setup_writer(service)
        service.graph_provider.get_kb_children = AsyncMock(return_value={
            "success": True,
            "totalCount": 1,
            "counts": {"folders": 0, "records": 1},
            "availableFilters": {},
        })
        await service.get_kb_children("kb1", "user1", sort_by="bad", sort_order="sideways")
        call_kwargs = service.graph_provider.get_kb_children.await_args.kwargs
        assert call_kwargs["sort_by"] == "name"
        assert call_kwargs["sort_order"] == "asc"


# ===========================================================================
# _upload_records and upload helpers
# ===========================================================================


class TestUploadRecordsPipeline:
    @pytest.mark.asyncio
    async def test_storage_url_default_on_config_error(self, service, mock_config_service):
        mock_config_service.get_config = AsyncMock(side_effect=RuntimeError("etcd down"))
        url = await service._get_storage_url()
        assert url == DefaultEndpoints.STORAGE_ENDPOINT.value

    @pytest.mark.asyncio
    async def test_storage_url_from_config(self, service, mock_config_service):
        mock_config_service.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://custom:9000"}})
        url = await service._get_storage_url()
        assert url == "http://custom:9000"

    def test_build_kb_file_record_signed_url(self, service):
        record = _minimal_upload_record_dict(recordName="report.pdf", externalRecordId="ext-99")
        file_rec = {"name": "report.pdf", "mimeType": "application/pdf", "isFile": True}
        built = service._build_kb_file_record("kb1", record, file_rec, "parent-folder", "http://storage:3001", org_id="org1", granted_documents=_ANY_GRANT)
        assert isinstance(built, FileRecord)
        # the document comes from the grant, not from the body's externalRecordId ("ext-99")
        assert built.fetch_signed_url.endswith("/api/v1/document/internal/ext-rec-upload-1/download")

    def test_build_kb_file_record_root_no_parent(self, service):
        record = _minimal_upload_record_dict()
        file_rec = {"name": "root.pdf", "mimeType": "application/pdf", "isFile": True}
        built = service._build_kb_file_record("kb1", record, file_rec, None, "http://storage:3001", org_id="org1", granted_documents=_ANY_GRANT)
        assert built.parent_external_record_id is None

    def test_build_kb_file_record_skips_signed_url_without_storage_url(self, service) -> None:
        record = _minimal_upload_record_dict()
        file_rec = {"name": "root.pdf", "mimeType": "application/pdf", "isFile": True}
        built = service._build_kb_file_record("kb1", record, file_rec, None, "", org_id="org1", granted_documents=_ANY_GRANT)
        assert built.fetch_signed_url is None

    def test_build_kb_file_record_ignores_client_statuses_and_content_id(self, service) -> None:
        record = _minimal_upload_record_dict(
            indexingStatus=ProgressStatus.COMPLETED.value,
            extractionStatus=ProgressStatus.COMPLETED.value,
            virtualRecordId="vr-client",
            isPlaceholder=True,
            isInternal=True,
        )
        file_rec = {"name": "root.pdf", "mimeType": "application/pdf", "isFile": False}
        built = service._build_kb_file_record("kb1", record, file_rec, None, "http://storage:3001", org_id="org1", granted_documents=_ANY_GRANT)
        assert built.indexing_status == ProgressStatus.QUEUED.value
        assert built.extraction_status == ProgressStatus.NOT_STARTED.value
        assert built.virtual_record_id is None
        assert (built.is_placeholder, built.is_internal, built.is_file) == (False, False, True)

    def test_build_kb_file_record_stamps_uploader(self, service) -> None:
        record = _minimal_upload_record_dict()
        file_rec = {"name": "root.pdf", "mimeType": "application/pdf", "isFile": True}
        built = service._build_kb_file_record(
            "kb1", record, file_rec, None, "http://storage:3001", uploaded_by="u-ext", org_id="org1", granted_documents=_ANY_GRANT
        )
        assert built.uploaded_by == "u-ext"
        assert built.to_arango_base_record()["uploadedBy"] == "u-ext"
        assert "createdBy" not in built.to_arango_base_record()

    def test_build_kb_file_record_ignores_client_supplied_uploader(self, service) -> None:
        record = _minimal_upload_record_dict()
        record["uploadedBy"] = "attacker"
        file_rec = {"name": "root.pdf", "mimeType": "application/pdf", "isFile": True}
        built = service._build_kb_file_record(
            "kb1", record, file_rec, None, "http://storage:3001", uploaded_by="u-ext", org_id="org1", granted_documents=_ANY_GRANT
        )
        assert built.uploaded_by == "u-ext"
        assert built.to_arango_base_record()["uploadedBy"] == "u-ext"
        assert "createdBy" not in built.to_arango_base_record()

    @pytest.mark.asyncio
    async def test_resolve_upload_folders_reuses_existing(self, service):
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(
            return_value={"_key": "existing-folder"}
        )
        folder_map, new_records = await service._resolve_upload_folders("kb1", "org1", _upload_analysis())
        assert folder_map["docs"] == "existing-folder"
        assert new_records == []

    @pytest.mark.asyncio
    async def test_resolve_upload_folders_creates_new(self, service):
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        folder_map, new_records = await service._resolve_upload_folders("kb1", "org1", _upload_analysis())
        assert folder_map["docs"]
        assert len(new_records) == 1
        assert new_records[0].is_file is False

    @pytest.mark.asyncio
    async def test_resolve_upload_folders_broken_hierarchy(self, service):
        analysis = {
            "parent_folder_id": None,
            "sorted_folder_paths": ["child"],
            "folder_hierarchy": {
                "child": {"name": "child", "parent_path": "missing-parent", "level": 2},
            },
        }
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        with pytest.raises(ValueError, match="Parent folder resolution failed"):
            await service._resolve_upload_folders("kb1", "org1", analysis)

    @pytest.mark.asyncio
    async def test_build_upload_file_records_skips_duplicate(self, service):
        service.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(
            return_value={("report.pdf", "application/pdf", "")}
        )
        service.graph_provider._normalize_name = lambda n: n
        service.graph_provider._normalized_name_variants_lower = lambda n: [n.lower()]
        files = [{
            "filePath": "docs/report.pdf",
            "record": {"recordName": "report.pdf"},
            "fileRecord": {"name": "report.pdf", "mimeType": "application/pdf"},
        }]
        analysis = {"parent_folder_id": None, "file_destinations": {0: {"type": "root"}}}
        records, skipped, failed = await service._build_upload_file_records(
            "kb1", files, analysis, "http://storage:3001"
        )
        assert records == []
        assert skipped[0]["reason"] == "DUPLICATE_NAME"
        assert failed == []

    @pytest.mark.asyncio
    async def test_build_upload_file_records_missing_folder_id(self, service):
        service.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(return_value=set())
        service.graph_provider._normalize_name = lambda n: n
        service.graph_provider._normalized_name_variants_lower = lambda n: [n.lower()]
        files = [{"filePath": "orphan.pdf", "record": {}, "fileRecord": {"name": "orphan.pdf"}}]
        analysis = {
            "parent_folder_id": "parent1",
            "file_destinations": {0: {"type": "folder", "folder_id": None}},
        }
        records, skipped, failed = await service._build_upload_file_records(
            "kb1", files, analysis, "http://storage:3001"
        )
        assert records == []
        assert failed == ["orphan.pdf"]

    @pytest.mark.asyncio
    async def test_upload_records_folders_then_files(self, service, mock_config_service):
        mock_config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3001"}}
        )
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})
        service.graph_provider._analyze_upload_structure = MagicMock(return_value=_upload_analysis())
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider._populate_file_destinations = MagicMock()
        service.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(return_value=set())
        service.graph_provider._normalize_name = lambda n: n or ""
        service.graph_provider._normalized_name_variants_lower = lambda n: [n.lower()] if n else []
        service.graph_provider._generate_upload_message = MagicMock(return_value="uploaded")
        files = [{
            "filePath": "docs/a.pdf",
            "record": _minimal_upload_record_dict(recordName="a.pdf", externalRecordId="ext-a"),
            "fileRecord": {"name": "a.pdf", "mimeType": "application/pdf", "isFile": True},
        }]
        result = await service._upload_records("kb1", "user1", "org1", files, parent_folder_id=None, granted_documents=_ANY_GRANT)
        assert result["success"] is True
        assert result["foldersCreated"] == 1
        entities = service.processor_for_kb.return_value.on_new_records.await_args[0][0]
        assert entities[0][0].is_file is False
        assert entities[1][0].is_file is True
        # The file records who uploaded it.
        # Folders never index, so they stay unstamped.
        assert entities[1][0].uploaded_by == "user1"
        assert entities[0][0].uploaded_by is None

    @pytest.mark.asyncio
    async def test_concurrent_uploads_of_one_name_create_one_record(self, service, mock_config_service) -> None:
        """Two uploads of report.pdf to the same place at the same moment: the second is a duplicate."""
        import asyncio

        mock_config_service.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://storage:3001"}})
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})
        service.graph_provider._analyze_upload_structure = MagicMock(side_effect=lambda files, v: {
            "parent_folder_id": None,
            "sorted_folder_paths": [],
            "folder_hierarchy": {},
            "file_destinations": {0: {"type": "root"}},
        })
        service.graph_provider._populate_file_destinations = MagicMock()
        service.graph_provider._normalize_name = lambda n: n or ""
        service.graph_provider._normalized_name_variants_lower = lambda n: [n.lower()] if n else []
        service.graph_provider._generate_upload_message = MagicMock(return_value="done")

        stored: set = set()

        async def existing_names(kb_id: str, parent_folder_id: str | None) -> set[tuple[str, str, str]]:
            await asyncio.sleep(0)
            return set(stored)

        async def write(entities: list) -> None:
            # The commit lands after the other upload has had a chance to read.
            await asyncio.sleep(0.01)
            for record, _ in entities:
                stored.add((record.record_name.lower(), record.mime_type, record.extension or ""))

        service.graph_provider._fetch_existing_file_names_in_parent = AsyncMock(side_effect=existing_names)
        service.processor_for_kb.return_value.on_new_records = AsyncMock(side_effect=write)

        async def upload(ext_id: str) -> dict:
            return await service._upload_records("kb-race", "user1", "org1", [{
                "filePath": "report.pdf",
                "record": _minimal_upload_record_dict(
                    recordName="report.pdf", externalRecordId=ext_id, mimeType="application/pdf",
                ),
                "fileRecord": {"name": "report.pdf", "mimeType": "application/pdf", "isFile": True},
            }], parent_folder_id=None, granted_documents=_ANY_GRANT)

        first, second = await asyncio.gather(upload("ext-1"), upload("ext-2"))

        assert sorted([first["totalCreated"], second["totalCreated"]]) == [0, 1]
        skipped = first["skippedFiles"] + second["skippedFiles"]
        assert [s["reason"] for s in skipped] == ["DUPLICATE_NAME"]
        assert service.processor_for_kb.return_value.on_new_records.await_count == 1

    @pytest.mark.asyncio
    async def test_upload_records_invalid_context(self, service):
        service.graph_provider._validate_upload_context = AsyncMock(
            return_value={"valid": False, "success": False, "code": 404, "reason": "KB not found"}
        )
        result = await service._upload_records("kb1", "user1", "org1", [], parent_folder_id=None, granted_documents=_ANY_GRANT)
        assert result["valid"] is False
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_records_empty_files(self, service, mock_config_service):
        mock_config_service.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://storage:3001"}})
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})
        service.graph_provider._analyze_upload_structure = MagicMock(return_value={
            "parent_folder_id": None,
            "sorted_folder_paths": [],
            "folder_hierarchy": {},
            "file_destinations": {},
        })
        service.graph_provider._populate_file_destinations = MagicMock()
        service.graph_provider._generate_upload_message = MagicMock(return_value="done")
        result = await service._upload_records("kb1", "user1", "org1", [], parent_folder_id=None, granted_documents=_ANY_GRANT)
        assert result["success"] is True
        assert result["totalCreated"] == 0
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_records_unexpected_error(self, service):
        service.graph_provider._validate_upload_context = AsyncMock(side_effect=RuntimeError("boom"))
        result = await service._upload_records("kb1", "user1", "org1", [], parent_folder_id=None, granted_documents=_ANY_GRANT)
        assert result["success"] is False
        assert result["code"] == 500


# ===========================================================================
# Folder nesting limit (KB_MAX_FOLDER_DEPTH)
# ===========================================================================


def _nested_path(levels: int) -> str:
    return "/".join([f"L{i}" for i in range(levels)] + ["f.txt"])


class TestFolderDepthLimit:
    @pytest.mark.parametrize("path, levels", [
        ("a.txt", 0), ("top/a.txt", 1), ("top/sub/a.txt", 2), ("/top//a.txt", 1), ("", 0),
    ])
    def test_folder_levels_in_path(self, path, levels):
        assert folder_levels_in_path(path) == levels

    @pytest.mark.asyncio
    async def test_create_nested_folder_at_the_limit_succeeds(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        service.graph_provider.get_folder_depth = AsyncMock(return_value=KB_MAX_FOLDER_DEPTH - 1)

        result = await service.create_nested_folder("kb1", "parent1", "Sub", "user1", "org1")

        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_create_nested_folder_past_the_limit_is_rejected(self, service):
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_folder_depth = AsyncMock(return_value=KB_MAX_FOLDER_DEPTH)

        result = await service.create_nested_folder("kb1", "parent1", "Sub", "user1", "org1")

        assert result["code"] == 400
        assert result["reason"] == FOLDER_DEPTH_LIMIT_REASON
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_past_the_limit_creates_nothing(self, service):
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})
        service.graph_provider.get_folder_depth = AsyncMock(return_value=KB_MAX_FOLDER_DEPTH - 2)

        result = await service._upload_records(
            "kb1", "user1", "org1", [{"filePath": _nested_path(3), "record": {"_key": "k1", "recordName": "a.pdf"}}], parent_folder_id="deep", granted_documents=_ANY_GRANT
        )

        assert result["code"] == 400
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_move_folder_whose_subtree_would_pass_the_limit_is_rejected(self, service):
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": "old-parent"})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.is_record_folder = AsyncMock(return_value=True)
        service.graph_provider.is_record_descendant_of = AsyncMock(return_value=False)
        service.graph_provider.get_folder_depth = AsyncMock(return_value=KB_MAX_FOLDER_DEPTH - 5)
        service.graph_provider.get_folder_subtree_height = AsyncMock(return_value=5)

        result = await service.move_record("kb1", "folder1", "new-parent", "user1")

        assert result["code"] == 400
        assert result["reason"] == FOLDER_DEPTH_LIMIT_REASON


# ===========================================================================
# Upload path segments ('.'/'..' are not folder names)
# ===========================================================================


class TestUploadPathSegments:
    @pytest.mark.parametrize("path", [
        "../../t.txt", "../t.txt", "a/../b.txt", "./t.txt", "a/./b.txt",
        "a//b.txt", ".", "..", "/leading.txt", "a/", "a/b/",
        # The gateway trims folder names, so a padded "." or ".." is the same folder.
        " .. /t.txt", "a/ . /b.txt", "\t..\t/t.txt",
        # A blank folder is refused by the gateway for create/rename too.
        " /t.txt", "a/   /b.txt",
    ])
    def test_invalid_segment_detected(self, path: str) -> None:
        assert upload_path_has_invalid_segment(path) is True

    @pytest.mark.parametrize("path", [
        "", "report.pdf", "docs/report.pdf", "a/b/c.txt",
        "..txt", ".env", "a/..keep/b.txt", "v1.2/data.csv", ".../x.txt", "..x/.env",
        "a.b/c.d/e.f", "...", "docs/...",
        # Encoded or backslashed dots are literal names: nothing decodes or splits them.
        "%2e%2e/x.txt", "%2E/x.txt", "a\\..\\b.txt",
    ])
    def test_legitimate_path_allowed(self, path: str) -> None:
        assert upload_path_has_invalid_segment(path) is False

    @pytest.mark.parametrize(("name", "is_dot"), [
        (".", True), ("..", True), (" . ", True), ("\t..\n", True),
        ("...", False), (".env", False), ("..keep", False), ("a.b", False), ("", False),
    ])
    def test_is_dot_folder_name(self, name: str, is_dot: bool) -> None:
        assert is_dot_folder_name(name) is is_dot

    @staticmethod
    def _upload(path: str, key: str = "k1") -> dict:
        return {
            "filePath": path,
            "record": _minimal_upload_record_dict(_key=key, id=key, recordName=path.rsplit("/", 1)[-1] or "a.pdf"),
            "fileRecord": {"name": path.rsplit("/", 1)[-1] or "a.pdf", "mimeType": "application/pdf", "isFile": True},
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["../../t.txt", "docs/../t.txt", " .. /t.txt", "docs//t.txt"])
    async def test_upload_with_a_bad_segment_creates_nothing(self, service, path: str) -> None:
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})

        result = await service._upload_records(
            "kb1", "user1", "org1", [self._upload(path)], parent_folder_id=None, granted_documents=_ANY_GRANT
        )

        assert result == {"success": False, "code": 400, "reason": UPLOAD_PATH_SEGMENT_REASON}
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_rejected_if_any_file_has_a_bad_segment(self, service) -> None:
        service.graph_provider._validate_upload_context = AsyncMock(return_value={"valid": True})

        result = await service._upload_records(
            "kb1", "user1", "org1",
            [self._upload("docs/ok.txt", "k1"), self._upload("docs/../evil.txt", "k2")],
            parent_folder_id=None, granted_documents=_ANY_GRANT,
        )

        assert result["code"] == 400
        assert result["reason"] == UPLOAD_PATH_SEGMENT_REASON
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_upload_with_dotted_folder_names_still_creates_them(self, service, mock_config_service) -> None:
        """Real names with dots ("...", "a.b", "..keep") are folders like any other."""
        mock_config_service.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://storage:3001"}})
        gp = service.graph_provider
        gp._validate_upload_context = AsyncMock(return_value={"valid": True, "upload_target": "kb_root"})
        gp._analyze_upload_structure = lambda files, validation: IGraphDBProvider._analyze_upload_structure(
            gp, files, validation
        )
        gp._populate_file_destinations = lambda analysis, folder_map: IGraphDBProvider._populate_file_destinations(
            gp, analysis, folder_map
        )
        gp.find_folder_by_name_in_parent = AsyncMock(return_value=None)
        gp._fetch_existing_file_names_in_parent = AsyncMock(return_value=set())
        gp._normalize_name = lambda n: n or ""
        gp._normalized_name_variants_lower = lambda n: [n.lower()] if n else []
        gp._generate_upload_message = MagicMock(return_value="uploaded")

        result = await service._upload_records(
            "kb1", "user1", "org1", [self._upload(".../a.b/..keep/.env")],
            parent_folder_id=None, granted_documents=_ANY_GRANT,
        )

        assert result["success"] is True
        assert result["foldersCreated"] == 3
        entities = service.processor_for_kb.return_value.on_new_records.await_args[0][0]
        assert [e.record_name for e, _ in entities] == ["...", "a.b", "..keep", ".env"]


class TestFolderNameDotGuard:
    """The connector refuses "." and ".." folder names itself, as the gateway does."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [".", "..", " .. "])
    async def test_create_in_root_refuses_a_dot_name(self, service, name: str) -> None:
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})

        result = await service.create_folder_in_kb("kb1", name, "user1", "org1")

        assert result == {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [".", "..", " . "])
    async def test_create_nested_refuses_a_dot_name(self, service, name: str) -> None:
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})

        result = await service.create_nested_folder("kb1", "parent1", name, "user1", "org1")

        assert result == {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}
        service.processor_for_kb.return_value.on_new_records.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", [".", ".."])
    async def test_rename_refuses_a_dot_name(self, service, name: str) -> None:
        service._resolve_user_and_kb_access = AsyncMock(return_value=("uk1", "OWNER", None))
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)

        result = await service.updateFolder("folder1", "kb1", "user1", name)

        assert result == {"success": False, "code": 400, "reason": FOLDER_NAME_DOT_REASON}
        service.graph_provider.validate_folder_in_kb.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("name", ["...", ".env", "..keep"])
    async def test_create_accepts_real_dotted_names(self, service, name: str) -> None:
        service.graph_provider._validate_folder_creation = AsyncMock(return_value={"valid": True})
        service.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)

        result = await service.create_folder_in_kb("kb1", name, "user1", "org1")

        assert result["success"] is True
        assert result["name"] == name


# ===========================================================================
# Uploader recorded as the creator of uploaded records
# ===========================================================================


def _stub_upload_pipeline(service: KnowledgeBaseService, mock_config_service: AsyncMock, validation: dict) -> None:
    mock_config_service.get_config = AsyncMock(return_value={"storage": {"endpoint": "http://storage:3001"}})
    gp = service.graph_provider
    gp._validate_upload_context = AsyncMock(return_value=validation)
    gp._analyze_upload_structure = MagicMock(return_value=_upload_analysis())
    gp.find_folder_by_name_in_parent = AsyncMock(return_value=None)
    gp._populate_file_destinations = MagicMock()
    gp._fetch_existing_file_names_in_parent = AsyncMock(return_value=set())
    gp._normalize_name = lambda n: n or ""
    gp._normalized_name_variants_lower = lambda n: [n.lower()] if n else []
    gp._generate_upload_message = MagicMock(return_value="uploaded")


_UPLOAD_FILES = [{
    "filePath": "docs/a.pdf",
    "record": _minimal_upload_record_dict(recordName="a.pdf", externalRecordId="ext-a"),
    "fileRecord": {"name": "a.pdf", "mimeType": "application/pdf", "isFile": True},
}]


class TestUploadRecordsCreator:
    @pytest.mark.asyncio
    async def test_uploader_is_created_by_on_files_and_new_folders(self, service, mock_config_service) -> None:
        uploader = {"_key": "user-key-1", "userId": "user1", "orgId": "org1",
                    "email": "ann@acme.com", "fullName": "Ann Uploader"}
        _stub_upload_pipeline(service, mock_config_service, {"valid": True, "user": uploader, "user_key": "user-key-1"})

        await service._upload_records("kb1", "user1", "org1", [dict(f) for f in _UPLOAD_FILES], parent_folder_id=None, granted_documents=_ANY_GRANT)

        entities = service.processor_for_kb.return_value.on_new_records.await_args[0][0]
        expected = SourcePerson(email="ann@acme.com", display_name="Ann Uploader")
        assert [record.created_by for record, _ in entities] == [expected, expected]
        assert all(record.authored_by is None for record, _ in entities)

    @pytest.mark.asyncio
    async def test_uploader_without_email_names_no_one(self, service, mock_config_service) -> None:
        _stub_upload_pipeline(service, mock_config_service, {"valid": True, "user": {"_key": "user-key-1"}})

        await service._upload_records("kb1", "user1", "org1", [dict(f) for f in _UPLOAD_FILES], parent_folder_id=None, granted_documents=_ANY_GRANT)

        entities = service.processor_for_kb.return_value.on_new_records.await_args[0][0]
        assert all(record.created_by is None for record, _ in entities)


class TestReplacedFileChecksum:
    """New bytes on a record never keep the old bytes' checksum, which duplicate detection matches on."""

    async def test_replacing_a_file_clears_the_checksum(self) -> None:
        graph = AsyncMock()
        graph.get_file_record_by_id = AsyncMock(return_value=FileRecord.from_arango_record({"isFile": True}, {
            "_key": "r", "orgId": "o", "recordName": "n", "recordType": "FILE", "externalRecordId": "e",
            "externalRevisionId": "1", "version": 0, "origin": "UPLOAD", "connectorName": "KB", "connectorId": "kb",
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "md5Checksum": "of-the-old-bytes",
        }))
        graph.get_document = AsyncMock(return_value={"recordName": "n"})
        graph.get_records_people_summary = AsyncMock(return_value={})
        processor = AsyncMock()
        svc = KnowledgeBaseService(MagicMock(), graph, MagicMock(), processor_for_kb=AsyncMock(return_value=processor))
        svc._record_edit_context = AsyncMock(return_value=({"kb_id": "kb"}, None))

        result = await svc.update_record("u", "r", {}, file_metadata={"lastModified": 1, "size": 3})

        assert result["success"] is True
        written = processor.on_record_content_update.await_args[0][0]
        assert (written.md5_hash, written.size_in_bytes) == (None, 3)


class TestPushedRecordFileReplace:
    """A pushed record's file cannot be replaced; a rename can."""

    async def _service(self, revision: str) -> tuple[KnowledgeBaseService, AsyncMock]:
        graph = AsyncMock()
        graph.get_file_record_by_id = AsyncMock(return_value=MagicMock(external_revision_id=revision, source_timestamp_origin="UPLOAD"))
        graph.get_document = AsyncMock(return_value={"recordName": "n"})
        graph.get_records_people_summary = AsyncMock(return_value={})
        processor = AsyncMock()
        svc = KnowledgeBaseService(MagicMock(), graph, MagicMock(), processor_for_kb=AsyncMock(return_value=processor))
        svc._record_edit_context = AsyncMock(return_value=({"kb_id": "kb"}, None))
        return svc, processor

    async def test_pushed_record_file_replace_refused(self) -> None:
        svc, processor = await self._service("pb1:" + "a" * 64 + ":" + "b" * 16)
        result = await svc.update_record("u", "r", {}, file_metadata={"lastModified": 1})
        assert result["success"] is False and result["code"] == 409 and "RECORD_IS_PUSHED" in result["reason"]
        processor.on_record_content_update.assert_not_called()

    async def test_rename_of_a_pushed_record_is_allowed(self) -> None:
        svc, processor = await self._service("pb1:" + "a" * 64 + ":" + "b" * 16)
        result = await svc.update_record("u", "r", {"recordName": "new"})
        assert result["success"] is True
        processor.on_record_metadata_update.assert_called_once()

    async def test_ordinary_upload_file_replace_still_works(self) -> None:
        svc, processor = await self._service("1700000000000")
        result = await svc.update_record("u", "r", {}, file_metadata={"lastModified": 1})
        assert result["success"] is True
        processor.on_record_content_update.assert_called_once()


class TestKeepCreator:
    @pytest.mark.asyncio
    async def test_a_reloaded_record_is_named_after_its_existing_creator(self, service) -> None:
        service.graph_provider.get_records_people_summary = AsyncMock(
            return_value={"r1": {"author": {"id": "u1", "collection": "users", "name": "Ann"}, "lastModifiedBy": None}},
        )
        # Listed first and with an email, but not the creator: an outsider the record also names.
        service.graph_provider.get_record_people = AsyncMock(return_value=[
            {"id": "a0", "name": "Out", "email": "out@x.io"}, {"id": "u1", "name": "Ann", "email": "ann@acme.com"},
        ])
        record = MagicMock(id="r1", org_id="org1", created_by=None)

        assert await service._keep_creator(record) is record

        assert record.created_by == SourcePerson(email="ann@acme.com", display_name="Ann")
        service.graph_provider.get_record_people.assert_awaited_once_with("r1", "org1")
        service.graph_provider.get_records_people_summary.assert_awaited_once_with(
            ["r1"], "org1", author_edges=["CREATED_BY"], modifier_edges=[], name_from_email=True,
        )

    @pytest.mark.asyncio
    async def test_a_record_with_no_creator_stays_without_one(self, service) -> None:
        service.graph_provider.get_records_people_summary = AsyncMock(return_value={})
        service.graph_provider.get_record_people = AsyncMock(
            return_value=[{"id": "a0", "name": "Out", "email": "out@x.io"}],
        )
        record = MagicMock(id="r1", org_id="org1", created_by=None)

        await service._keep_creator(record)

        assert record.created_by is None


class TestTrashedItemsAnswerLikeMissingOnes:
    """A folder or record in the trash is opened, renamed, replaced and moved only after a restore."""

    @pytest.mark.asyncio
    async def test_a_trashed_folders_children_answer_like_an_unknown_folder(self, service) -> None:
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = _folder_in_trash()

        result = await service.get_folder_children("kb1", "f1", "user1")

        assert result == {"success": False, "code": 404, "reason": "Folder not found in knowledge base"}
        service.graph_provider.get_folder_children.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_trashed_folder_is_not_renamed(self, service) -> None:
        _setup_writer(service)
        service.graph_provider.validate_folder_in_kb = _folder_in_trash()

        result = await service.updateFolder("f1", "kb1", "user1", "New Name")

        assert result == {"success": False, "code": 404, "reason": "Folder not found in knowledge base"}
        service.processor_for_kb.return_value.on_record_metadata_update.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_metadata", [None, {"size": 3}])
    @pytest.mark.parametrize("stored", [None, {"recordName": "old", "isDeleted": True}])
    async def test_a_trashed_record_is_not_updated(self, service, file_metadata, stored) -> None:
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_document = AsyncMock(side_effect=[{}, stored])  # the KB, then the record

        result = await service.update_record("user1", "rec1", {"recordName": "new"}, file_metadata)

        assert result == {"success": False, "code": 404, "reason": "Record not found"}
        service.graph_provider.get_file_record_by_id.assert_not_awaited()
        service.processor_for_kb.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("current_parent", ["old-parent", "new-folder"])
    async def test_a_trashed_record_is_not_moved(self, service, current_parent) -> None:
        """Also not answered as already in place when it is."""
        _setup_writer(service)
        service.graph_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        service.graph_provider.get_record_parent_info = AsyncMock(return_value={"id": current_parent})
        service.graph_provider.validate_folder_in_kb = AsyncMock(return_value=True)
        service.graph_provider.get_document = AsyncMock(
            side_effect=[{}, {"recordName": "a.pdf", "isDeleted": True}]  # the KB, then the record
        )

        result = await service.move_record("kb1", "rec1", "new-folder", "user1")

        assert result == {"success": False, "code": 404, "reason": "Record rec1 not found"}
        service.processor_for_kb.return_value.on_records_moved.assert_not_awaited()
