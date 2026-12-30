"""Reindexing a record or a record group answers a caller who cannot open it as it answers an id that does not exist,
in every graph store. The state of the item (in the trash, a code file, an unknown origin, no connector) is told only
to a caller who may open it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import org_context
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.provider import PostgresGraphProvider

STORES = {"arango": ArangoHTTPProvider, "neo4j": Neo4jProvider, "postgres": PostgresGraphProvider}
ORG = "org-1"
USER = {"_key": "user-key", "id": "user-key"}
NO_GRAPH_USER = pytest.mark.parametrize("user", [None, {"userId": "user-1"}], ids=["no user", "user without a key"])

APP_ON = {"id": "app-1", "isActive": True, "name": "Source"}
APP_OFF = {**APP_ON, "isActive": False}
GROUP = {"id": "item", "connectorId": "app-1", "connectorName": "CONFLUENCE"}
GROUP_WITHOUT_CONNECTOR = {"id": "item"}
SYNCED = {"id": "item", "origin": "CONNECTOR", "connectorId": "app-1", "connectorName": "CONFLUENCE"}
UPLOADED = {"id": "item", "origin": "UPLOAD", "connectorId": "kb-1", "connectorName": "KB", "recordType": "FILE"}
ODD_ORIGIN = {**SYNCED, "origin": "ELSEWHERE"}
CODE = {**SYNCED, "connectorName": "GITHUB", "recordType": "CODE_FILE"}


@pytest.fixture(params=sorted(STORES))
def store(request: pytest.FixtureRequest) -> str:
    return request.param


def _provider(store: str, item: dict | None, *, user: dict | None = USER, opens: bool = False, app: dict = APP_ON) -> object:
    """A store that holds ``item`` under the id "item"; with ``opens`` the caller has access to it."""
    cls = STORES[store]
    provider = cls.__new__(cls)
    provider.logger = MagicMock()
    documents = {"item": item, "app-1": app}
    provider.get_document = AsyncMock(side_effect=lambda key, *_a, **_k: documents.get(key))
    provider.get_user_by_user_id = AsyncMock(return_value=user)
    provider.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset({"item"} if opens else ())))
    provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb-1"})
    provider.get_user_kb_permission = AsyncMock(return_value="READER" if opens else None)
    return provider


async def _reindex_record(store: str, item: dict | None, **caller: object) -> dict:
    with org_context.bind(org_context.OrgContext(ORG, "user-1", "user", "jwt", "req-1")):
        return await _provider(store, item, **caller).reindex_single_record("item", "user-1", ORG, MagicMock())


async def _reindex_group(store: str, item: dict | None, **caller: object) -> dict:
    with org_context.bind(org_context.OrgContext(ORG, "user-1", "user", "jwt", "req-1")):
        return await _provider(store, item, **caller).reindex_record_group_records("item", 0, "user-1", ORG)


class TestRecordGroup:
    @pytest.mark.parametrize("group", [GROUP, GROUP_WITHOUT_CONNECTOR], ids=["group", "without connector"])
    async def test_no_access_answers_as_a_missing_group(self, store: str, group: dict) -> None:
        missing = await _reindex_group(store, None)
        assert missing == {"success": False, "code": 404, "reason": "Record group not found: item"}
        assert await _reindex_group(store, group) == missing

    async def test_no_access_to_a_group_of_a_disabled_connector_answers_as_a_missing_group(self, store: str) -> None:
        assert await _reindex_group(store, GROUP, app=APP_OFF) == await _reindex_group(store, None)

    @NO_GRAPH_USER
    @pytest.mark.parametrize("group", [GROUP, GROUP_WITHOUT_CONNECTOR], ids=["group", "without connector"])
    async def test_a_caller_unknown_to_the_graph_gets_the_missing_answer(
        self, store: str, group: dict, user: dict | None,
    ) -> None:
        assert await _reindex_group(store, group, user=user) == await _reindex_group(store, None, user=user)

    async def test_a_caller_with_access_is_told_the_group_has_no_connector(self, store: str) -> None:
        answer = await _reindex_group(store, GROUP_WITHOUT_CONNECTOR, opens=True)
        assert (answer["code"], answer["reason"]) == (400, "Record group does not have a connector id or name")


class TestRecord:
    @NO_GRAPH_USER
    @pytest.mark.parametrize("record", [SYNCED, UPLOADED, ODD_ORIGIN, CODE], ids=["synced", "uploaded", "odd origin", "code"])
    async def test_a_caller_unknown_to_the_graph_gets_the_missing_answer(
        self, store: str, record: dict, user: dict | None,
    ) -> None:
        missing = await _reindex_record(store, None, user=user)
        assert missing == {"success": False, "code": 404, "reason": "Record not found: item"}
        assert await _reindex_record(store, record, user=user) == missing

    async def test_no_access_to_an_unknown_origin_answers_as_a_missing_record(self, store: str) -> None:
        assert await _reindex_record(store, ODD_ORIGIN) == await _reindex_record(store, None)

    @pytest.mark.parametrize(("record", "state"), [
        (SYNCED, {"isDeleted": True}),
        (UPLOADED, {"isDeleted": True}),
        (SYNCED, {"connectorName": "GITHUB", "recordType": "CODE_FILE"}),
    ], ids=["synced in the trash", "uploaded in the trash", "code"])
    async def test_no_access_answers_the_same_whatever_the_state(self, store: str, record: dict, state: dict) -> None:
        assert await _reindex_record(store, {**record, **state}) == await _reindex_record(store, record)

    async def test_a_caller_with_a_role_is_told_the_file_is_in_the_trash(self, store: str) -> None:
        answer = await _reindex_record(store, {**UPLOADED, "isDeleted": True}, opens=True)
        assert (answer["code"], answer["reason"]) == (400, "Cannot reindex deleted record")

    @pytest.mark.parametrize("app", [APP_ON, APP_OFF], ids=["enabled", "disabled"])
    async def test_a_caller_with_access_is_told_a_code_file_needs_a_sync(self, store: str, app: dict) -> None:
        answer = await _reindex_record(store, CODE, opens=True, app=app)
        assert answer["code"] == 400
        assert "Reindex the whole repository instead" in answer["reason"]

    async def test_a_caller_with_access_is_told_the_origin_is_unknown(self, store: str) -> None:
        answer = await _reindex_record(store, ODD_ORIGIN, opens=True)
        assert (answer["code"], answer["reason"]) == (400, "Unsupported record origin: ELSEWHERE")


class TestFailedRead:
    """A read that fails during the access check is an error, not the answer for a missing item."""

    @pytest.mark.parametrize("record", [SYNCED, UPLOADED, ODD_ORIGIN, CODE], ids=["synced", "uploaded", "odd origin", "code"])
    async def test_the_record_routes_user_read_is_asked_to_raise(self, store: str, record: dict) -> None:
        assert (await _reindex_with_failing_read(store, record, "get_user_by_user_id"))["code"] == 500

    async def test_the_collection_read_is_asked_to_raise(self, store: str) -> None:
        assert (await _reindex_with_failing_read(store, UPLOADED, "_get_kb_context_for_record"))["code"] == 500

    @pytest.mark.parametrize("group", [GROUP, GROUP_WITHOUT_CONNECTOR], ids=["group", "without connector"])
    async def test_the_group_routes_user_read_is_asked_to_raise(self, store: str, group: dict) -> None:
        assert (await _reindex_with_failing_read(store, group, "get_user_by_user_id", is_group=True))["code"] == 500


async def _reindex_with_failing_read(store: str, item: dict, read: str, *, is_group: bool = False) -> dict:
    """``read`` fails as the stores do: None, unless the caller asks it to raise."""
    async def failing(*_a: object, raise_on_error: bool = False, **_k: object) -> None:
        if raise_on_error:
            raise ConnectionError("store down")

    provider = _provider(store, item)
    setattr(provider, read, failing)
    with org_context.bind(org_context.OrgContext(ORG, "user-1", "user", "jwt", "req-1")):
        if is_group:
            return await provider.reindex_record_group_records("item", 0, "user-1", ORG)
        return await provider.reindex_single_record("item", "user-1", ORG, MagicMock())
