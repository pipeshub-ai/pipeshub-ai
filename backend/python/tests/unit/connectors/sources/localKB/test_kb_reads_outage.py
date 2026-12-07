"""A graph store that cannot answer is not an absence: the knowledge-base routes answer 503 with ``Retry-After``.

The real ``kb_router`` runs over the real ``KnowledgeBaseService``. The graph fake answers as the providers do:

- ``get_user_by_user_id`` / ``get_document``: on Neo4j and ArangoDB a failed read answers None, or raises with
  ``raise_on_error=True``; on PostgreSQL the user read always raises.
- ``_get_kb_context_for_record``: a failed read answers None (it takes no ``raise_on_error``).
- ``get_user_kb_permission``: a failed read raises.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.middlewares.auth import require_scopes
from app.connectors.sources.localKB.api import kb_router as R
from app.connectors.sources.localKB.handlers import kb_service as kb_module
from app.connectors.sources.localKB.handlers.kb_service import (
    PAGE_BEYOND_LIMIT,
    TRASH_PAGE_BEYOND_LIMIT_REASON,
    KnowledgeBaseService,
)
from app.connectors.sources.localKB.push import gate
from app.connectors.sources.localKB.push.contract import PushRefusal
from app.connectors.sources.localKB.push.service import KbPushService
from app.core import org_context
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.utils.user_messages import DATABASE_UNREACHABLE, action_failed

DRIVER_TEXT = "graph down at 10.0.0.7:7687"
USER = {"_key": "uk1", "id": "uk1", "userId": "user1", "orgId": "org1", "fullName": "Ann"}
KB = "kb1"
TRASHED = {"_key": "r1", "id": "r1", "orgId": "org1", "connectorId": KB, "origin": "UPLOAD", "isDeleted": True}


class Graph:
    """A graph store that is up (with the given users, roles, records) or down, answering as the providers do."""

    def __init__(self, *, down: bool = False, postgres: bool = False, users: dict | None = None,
                 roles: dict | None = None, records: dict | None = None, contexts: dict | None = None,
                 kb_status: str = "ACTIVE", error: type[Exception] = ConnectionError) -> None:
        self.down = down
        self.postgres = postgres  # PostgreSQL's user read has no try: a failure always raises
        self.users = {"user1": USER} if users is None else users
        self.roles = {} if roles is None else roles
        self.records = {} if records is None else records
        self.contexts = {} if contexts is None else contexts
        self.kb_status = kb_status
        self.error = error
        self.users_down = False
        self.uploads_down = False
        self.context_reads = 0

    def _fail(self) -> None:
        raise self.error(DRIVER_TEXT)

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> Any:  # noqa: ANN401
        if self.down or self.users_down:
            if raise_on_error or self.postgres:
                self._fail()
            return None
        return self.users.get(user_id)

    async def get_document(self, key: str, collection: str, raise_on_error: bool = False, **_: Any) -> Any:  # noqa: ANN401
        if self.down:
            if raise_on_error:
                self._fail()
            return None
        if key == KB:
            return {"_key": KB, "id": KB, "orgId": "org1", "status": self.kb_status}
        return self.records.get(key)

    async def _get_kb_context_for_record(self, record_id: str, transaction: str | None = None) -> Any:  # noqa: ANN401
        self.context_reads += 1
        return None if self.down else self.contexts.get(record_id)

    async def get_user_kb_permission(
        self, kb_id: str, user_id: str, transaction: str | None = None, *, org_id: str | None = None,
    ) -> Any:  # noqa: ANN401
        if self.down:
            self._fail()
        return self.roles.get((kb_id, user_id))

    async def validate_folder_in_kb(self, kb_id: str, folder_id: str, **_: Any) -> bool:  # noqa: ANN401
        if self.down:
            self._fail()
        return True

    async def get_uploaded_document_ids(self, kb_id: str, under_record_ids: Any = None) -> list:  # noqa: ANN401
        if self.down or self.uploads_down:
            self._fail()
        return []

    async def get_knowledge_base(self, kb_id: str, user_id: str, **_: Any) -> Any:  # noqa: ANN401
        if self.down:
            return None
        return {"id": kb_id, "name": "Docs", "createdAtTimestamp": 1, "updatedAtTimestamp": 1, "createdBy": "user1",
                "userRole": self.roles.get((kb_id, user_id))}


def _service(graph: Graph, logger: logging.Logger | None = None) -> KnowledgeBaseService:
    return KnowledgeBaseService(
        logger=logger or MagicMock(), graph_provider=graph, kafka_service=AsyncMock(),
        processor_for_kb=AsyncMock(return_value=MagicMock()), config_service=MagicMock(),
    )


def _app(service: Any) -> FastAPI:  # noqa: ANN401
    app = FastAPI()
    app.include_router(R.kb_router)
    app.include_router(R.kb_push_router)
    app.container = MagicMock()
    app.state.graph_provider = getattr(service, "graph_provider", AsyncMock())
    app.dependency_overrides[R.get_kb_service] = lambda: service
    app.dependency_overrides[R.get_kafka_service] = lambda: AsyncMock()
    app.dependency_overrides[require_scopes] = lambda *_a, **_k: (lambda: None)

    @app.middleware("http")
    async def _user(request, call_next):  # noqa: ANN202
        request.state.user = {"userId": "user1", "orgId": "org1"}
        org_context.set_request_context(org_context.OrgContext("org1", "user1", "user", "jwt", "-"))
        return await call_next(request)

    return app


def _client(graph: Graph, logger: logging.Logger | None = None) -> TestClient:
    return TestClient(_app(_service(graph, logger)), raise_server_exceptions=False)


@pytest.fixture(autouse=True)
def _trash_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # The trash flag is a config-store read; these tests are about the graph store.
    monkeypatch.setattr(kb_module, "is_soft_delete_enabled", AsyncMock(return_value=True))


@pytest.fixture(autouse=True)
def _upload_grant_is_checked_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(R, "_granted_documents", AsyncMock(return_value=frozenset()))


def _assert_503(response: Any) -> None:  # noqa: ANN401
    assert response.status_code == 503, response.text
    assert response.headers.get("Retry-After") == "5"
    assert response.json()["detail"] == DATABASE_UNREACHABLE
    assert DRIVER_TEXT not in response.text


# ---- the access check of 16 service methods (_resolve_user_and_kb_access)

ACCESS_CHECK_ROUTES = [
    ("get", f"/api/v1/kb/{KB}", None),
    ("put", f"/api/v1/kb/{KB}", {"name": "New"}),
    ("delete", f"/api/v1/kb/{KB}", None),
    ("get", f"/api/v1/kb/{KB}/children", None),
    ("get", f"/api/v1/kb/{KB}/folder/f1/children", None),
    ("get", f"/api/v1/kb/{KB}/permissions", None),
    ("put", f"/api/v1/kb/{KB}/folder/f1", {"name": "New"}),
    ("delete", f"/api/v1/kb/{KB}/folder/f1", None),
    ("get", f"/api/v1/kb/{KB}/trash", None),
    ("post", f"/api/v1/kb/{KB}/permissions", {"role": "READER", "userIds": ["u2"]}),
    ("put", f"/api/v1/kb/{KB}/permissions", {"role": "WRITER", "userIds": ["u2"]}),
    ("delete", f"/api/v1/kb/{KB}/permissions", {"userIds": ["u2"], "teamIds": []}),
    ("delete", f"/api/v1/kb/{KB}/records", {"recordIds": ["r1"]}),
    ("delete", f"/api/v1/kb/{KB}/folder/f1/records", {"recordIds": ["r1"]}),
    ("put", f"/api/v1/kb/{KB}/record/r1/move", {"newParentId": None}),
    ("post", "/api/v1/kb/record/r1/restore", None),  # the record read comes first; see the restore tests
]
FIRST_READ_ROUTES = [
    *ACCESS_CHECK_ROUTES[:-1],
    ("post", "/api/v1/kb/", {"kbName": "Docs"}),
    ("get", "/api/v1/kb/", None),
    ("put", "/api/v1/kb/record/r1", {"updates": {"recordName": "a.pdf"}}),
]


@pytest.mark.parametrize("postgres", [False, True], ids=["neo4j-arango", "postgres"])
@pytest.mark.parametrize(("method", "path", "body"), FIRST_READ_ROUTES, ids=[f"{m} {p}" for m, p, _ in FIRST_READ_ROUTES])
def test_a_failed_caller_read_is_a_503(method: str, path: str, body: Any, postgres: bool) -> None:  # noqa: ANN401
    _assert_503(_client(Graph(down=True, postgres=postgres)).request(method, path, json=body))


def test_update_record_whose_user_read_alone_fails_is_a_503() -> None:
    graph = Graph(contexts={"r1": {"kb_id": KB}})
    graph.users_down = True
    _assert_503(_client(graph).put("/api/v1/kb/record/r1", json={"updates": {"recordName": "a.pdf"}}))


def test_update_record_reads_the_user_before_the_kb_context() -> None:
    # The context read answers None when it fails, so read after a failed user read it would say "not found".
    graph = Graph(down=True)
    _client(graph).put("/api/v1/kb/record/r1", json={"updates": {"recordName": "a.pdf"}})
    assert graph.context_reads == 0


def test_restore_whose_record_read_fails_is_a_503_not_gone() -> None:
    _assert_503(_client(Graph(down=True)).post("/api/v1/kb/record/r1/restore"))


def test_restore_records_answers_each_failed_item_with_a_503() -> None:
    response = _client(Graph(down=True)).post("/api/v1/kb/records/restore", json={"recordIds": ["r1", "r2"]})
    assert response.status_code == 200
    rows = response.json()["results"]
    assert [(r["recordId"], r["code"], r["reason"]) for r in rows] == [
        ("r1", 503, DATABASE_UNREACHABLE), ("r2", 503, DATABASE_UNREACHABLE),
    ]
    assert DRIVER_TEXT not in response.text


def test_a_non_store_failure_of_the_read_is_also_a_503() -> None:
    # Like get_document_or_503: a read that raised under raise_on_error is the store's answer, whatever the type.
    _assert_503(_client(Graph(down=True, error=RuntimeError)).get(f"/api/v1/kb/{KB}"))


def test_a_service_503_keeps_its_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    graph = Graph(roles={(KB, "uk1"): "OWNER"})
    graph.uploads_down = True  # the listing before a hard delete fails: the service answers 503 itself
    monkeypatch.setattr(kb_module, "is_soft_delete_enabled", AsyncMock(return_value=False))
    response = _client(graph).delete(f"/api/v1/kb/{KB}/folder/f1")
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "5"


def test_the_failed_read_is_logged_once_without_the_driver_text(caplog: pytest.LogCaptureFixture) -> None:
    logger = logging.getLogger("test.kb_reads_outage")
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        _client(Graph(down=True), logger).get(f"/api/v1/kb/{KB}")
    lines = [r for r in caplog.records if r.getMessage() == "kb.store_read.failed"]
    assert len(lines) == 1
    assert lines[0].outcome == "failure"
    assert lines[0].error_type == "ConnectionError"
    assert all(DRIVER_TEXT not in str(v) for r in caplog.records for v in vars(r).values())


# ---- the push API (a non-router caller of the access check)

async def test_push_authorize_refuses_with_a_retryable_503() -> None:
    push = KbPushService.__new__(KbPushService)
    push.kb_service = _service(Graph(down=True))
    with pytest.raises(PushRefusal) as refused:
        await push.authorize(KB, "user1")
    r = refused.value
    assert (r.status, r.reason, r.message) == (503, "DATABASE_UNAVAILABLE", "The database could not answer just now; retry.")
    assert r.extra.get("retryAfter") == 5


def test_the_push_route_sends_the_503_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _service(Graph(down=True))
    push = KbPushService.__new__(KbPushService)
    push.kb_service = service
    monkeypatch.setattr(R, "_push_service", lambda *_: push)
    monkeypatch.setattr(gate, "is_kb_push_enabled", AsyncMock(return_value=True))
    app = _app(service)
    app.add_middleware(gate.KbPushFlagMiddleware)
    response = TestClient(app).get(f"/api/v1/kb/{KB}/schema")
    assert response.status_code == 503
    assert response.headers.get("Retry-After") == "5"
    assert response.json()["error"]["reason"] == "DATABASE_UNAVAILABLE"


# ---- every converter site sends Retry-After with a 503 (a mocked service)

FILES = {"files": [{"record": {}, "fileRecord": {}, "filePath": "/a.txt", "lastModified": 100}]}
CONVERTER_SITES = [
    ("post", "/api/v1/kb/", {"kbName": "Docs"}, "create_knowledge_base"),
    ("get", "/api/v1/kb/", None, "list_user_knowledge_bases"),
    ("get", f"/api/v1/kb/{KB}", None, "get_knowledge_base"),
    ("put", f"/api/v1/kb/{KB}", {"name": "New"}, "update_knowledge_base"),
    ("delete", f"/api/v1/kb/{KB}", None, "delete_knowledge_base"),
    ("post", f"/api/v1/kb/{KB}/upload", FILES, "upload_records_to_kb"),
    ("post", f"/api/v1/kb/{KB}/folder/f1/upload", FILES, "upload_records_to_folder"),
    ("get", f"/api/v1/kb/{KB}/folder/f1/validate", None, "validate_folder_for_upload"),
    ("post", f"/api/v1/kb/{KB}/folder", {"name": "F"}, "create_folder_in_kb"),
    ("post", f"/api/v1/kb/{KB}/folder/f1/subfolder", {"name": "Sub"}, "create_nested_folder"),
    ("put", f"/api/v1/kb/{KB}/folder/f1", {"name": "New"}, "updateFolder"),
    ("delete", f"/api/v1/kb/{KB}/folder/f1", None, "delete_folder"),
    ("get", f"/api/v1/kb/{KB}/children", None, "get_kb_children"),
    ("get", f"/api/v1/kb/{KB}/folder/f1/children", None, "get_folder_children"),
    ("post", f"/api/v1/kb/{KB}/permissions", {"role": "READER", "userIds": ["u2"]}, "create_kb_permissions"),
    ("put", f"/api/v1/kb/{KB}/permissions", {"role": "WRITER", "userIds": ["u2"]}, "update_kb_permission"),
    ("delete", f"/api/v1/kb/{KB}/permissions", {"userIds": ["u2"], "teamIds": []}, "remove_kb_permission"),
    ("get", f"/api/v1/kb/{KB}/permissions", None, "list_kb_permissions"),
    ("put", "/api/v1/kb/record/r1", {"updates": {"recordName": "a.pdf"}}, "update_record"),
    ("delete", f"/api/v1/kb/{KB}/records", {"recordIds": ["r1"]}, "delete_records_in_kb"),
    ("delete", f"/api/v1/kb/{KB}/folder/f1/records", {"recordIds": ["r1"]}, "delete_records_in_folder"),
    ("post", "/api/v1/kb/record/r1/restore", None, "restore_record"),
    ("get", f"/api/v1/kb/{KB}/trash", None, "list_trash"),
    ("put", f"/api/v1/kb/{KB}/record/r1/move", {"newParentId": None}, "move_record"),
    # restore_records raises only a request-level 400: test_a_reasonless_refusal_keeps_the_route_words covers it.
]


def _mocked(method_name: str, refusal: dict) -> TestClient:
    service = AsyncMock()
    getattr(service, method_name).return_value = refusal
    return TestClient(_app(service), raise_server_exceptions=False)


@pytest.mark.parametrize(("method", "path", "body", "service_method"), CONVERTER_SITES,
                         ids=[s[3] for s in CONVERTER_SITES])
def test_every_route_sends_retry_after_with_a_503(method: str, path: str, body: Any, service_method: str) -> None:  # noqa: ANN401
    refusal = {"success": False, "valid": False, "code": 503, "reason": "x"}
    response = _mocked(service_method, refusal).request(method, path, json=body)
    assert (response.status_code, response.headers.get("Retry-After"), response.json()["detail"]) == (503, "5", "x")


@pytest.mark.parametrize(("code", "status"), [(400, 400), (403, 403), (404, 404), (409, 409), (500, 500), (502, 502),
                                               (9999, 500)])
def test_no_other_refusal_says_retry_after(code: int, status: int) -> None:
    with pytest.raises(HTTPException) as raised:
        R._raise_refusal({"success": False, "code": code, "reason": "x"})
    assert (raised.value.status_code, raised.value.headers) == (status, None)
    response = _mocked("get_knowledge_base", {"success": False, "code": code, "reason": "x"}).get(f"/api/v1/kb/{KB}")
    assert response.status_code == status
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("refusal", [{"success": False, "code": 400}, {"success": False, "code": 400, "reason": None}])
@pytest.mark.parametrize(("path", "body", "service_method", "words"), [
    ("/api/v1/kb/record/r1/restore", None, "restore_record", action_failed("restore this item")),
    ("/api/v1/kb/records/restore", {"recordIds": ["r1"]}, "restore_records", action_failed("restore these items")),
], ids=["restore_record", "restore_records"])
def test_a_reasonless_refusal_keeps_the_route_words(path: str, body: Any, service_method: str, words: str,  # noqa: ANN401
                                                    refusal: dict) -> None:
    response = _mocked(service_method, refusal).post(path, json=body)
    assert (response.status_code, response.json()["detail"]) == (400, words)


def test_a_reasonless_refusal_on_a_plain_route_says_unknown_error() -> None:
    response = _mocked("get_knowledge_base", {"success": False, "code": 400}).get(f"/api/v1/kb/{KB}")
    assert (response.status_code, response.json()["detail"]) == (400, "Unknown error")


def test_restore_record_with_a_reasonless_500_keeps_its_words() -> None:
    response = _mocked("restore_record", {"success": False, "code": 500, "reason": None}).post("/api/v1/kb/record/r1/restore")
    assert (response.status_code, response.json()["detail"]) == (500, action_failed("restore this item"))
    assert "Retry-After" not in response.headers


def test_trash_page_beyond_the_limit_keeps_its_json_body() -> None:
    refusal = {"success": False, "code": 400, "errorCode": PAGE_BEYOND_LIMIT, "reason": TRASH_PAGE_BEYOND_LIMIT_REASON}
    response = _mocked("list_trash", refusal).get(f"/api/v1/kb/{KB}/trash")
    assert response.status_code == 400
    assert response.json() == {"detail": TRASH_PAGE_BEYOND_LIMIT_REASON, "errorCode": PAGE_BEYOND_LIMIT}


def test_a_reasonless_trash_refusal_keeps_its_words() -> None:
    response = _mocked("list_trash", {"success": False, "code": 500}).get(f"/api/v1/kb/{KB}/trash")
    assert (response.status_code, response.json()["detail"]) == (500, action_failed("load the recently deleted items"))


# ---- a healthy store and a real absence keep their answers

def test_an_unknown_user_keeps_the_sign_in_404() -> None:
    response = _client(Graph(users={})).get(f"/api/v1/kb/{KB}")
    assert response.status_code == 404
    assert "Sign out and sign back in" in response.json()["detail"]
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize(("method", "path", "body"), [
    ("post", "/api/v1/kb/", {"kbName": "Docs"}),
    ("get", "/api/v1/kb/", None),
    ("put", "/api/v1/kb/record/r1", {"updates": {"recordName": "a.pdf"}}),
], ids=["create", "list", "update record"])
def test_an_unknown_user_keeps_user_not_found(method: str, path: str, body: Any) -> None:  # noqa: ANN401
    graph = Graph(users={}, contexts={"r1": {"kb_id": KB}})
    response = _client(graph).request(method, path, json=body)
    assert response.status_code == 404
    assert "User not found" in response.json()["detail"]
    assert "Retry-After" not in response.headers


def test_no_role_keeps_kb_not_found() -> None:
    response = _client(Graph()).get(f"/api/v1/kb/{KB}")
    assert (response.status_code, response.json()["detail"]) == (404, "Knowledge base not found")


def test_a_reader_on_a_write_route_keeps_403() -> None:
    assert _client(Graph(roles={(KB, "uk1"): "READER"})).delete(f"/api/v1/kb/{KB}/folder/f1").status_code == 403


def test_a_kb_being_deleted_keeps_409() -> None:
    graph = Graph(roles={(KB, "uk1"): "OWNER"}, kb_status=APP_STATUS_DELETING)
    assert _client(graph).put(f"/api/v1/kb/{KB}/folder/f1", json={"name": "New"}).status_code == 409


def test_a_member_reads_the_kb() -> None:
    response = _client(Graph(roles={(KB, "uk1"): "OWNER"})).get(f"/api/v1/kb/{KB}")
    assert (response.status_code, response.json()["name"]) == (200, "Docs")


@pytest.mark.parametrize("users", [None, {}], ids=["known user", "unknown user"])
def test_update_record_without_kb_context_keeps_404(users: dict | None) -> None:
    # The missing context answers first, as before the user read moved ahead of it.
    response = _client(Graph(users=users)).put("/api/v1/kb/record/r1", json={"updates": {"recordName": "a.pdf"}})
    assert (response.status_code, response.json()["detail"]) == (404, "Knowledge base context not found for record")


@pytest.mark.parametrize("records", [{}, {"r1": {**TRASHED, "orgId": "org2"}}], ids=["missing", "other org"])
def test_restore_of_an_item_that_is_not_there_keeps_404(records: dict) -> None:
    response = _client(Graph(records=records)).post("/api/v1/kb/record/r1/restore")
    assert response.status_code == 404
    assert "Retry-After" not in response.headers


async def test_push_authorize_without_a_role_keeps_kb_not_found() -> None:
    push = KbPushService.__new__(KbPushService)
    push.kb_service = _service(Graph())
    with pytest.raises(PushRefusal) as refused:
        await push.authorize(KB, "user1")
    assert (refused.value.status, refused.value.reason) == (404, "KB_NOT_FOUND")


# ---- a failure past the caller's read is still each method's own 500

@pytest.mark.parametrize(("method", "path", "body"), ACCESS_CHECK_ROUTES[:-1], ids=[f"{m} {p}" for m, p, _ in ACCESS_CHECK_ROUTES[:-1]])
def test_a_failure_after_the_user_read_stays_a_500(method: str, path: str, body: Any) -> None:  # noqa: ANN401
    graph = Graph()
    graph.get_user_kb_permission = AsyncMock(side_effect=RuntimeError(DRIVER_TEXT))
    response = _client(graph).request(method, path, json=body)
    assert response.status_code == 500
    assert "Retry-After" not in response.headers
    assert DRIVER_TEXT not in response.text


# ---- a write that already landed is not answered with a retryable 503

HIDDEN_CREATE = {"kbName": "project:x", "isHidden": True, "writerUserIds": ["user2"]}


def _create_client(graph: Graph, *, down_after_commit: bool) -> tuple[TestClient, AsyncMock]:
    """The KB write lands in one transaction; with ``down_after_commit`` the store then stops answering."""
    graph.get_graph_user_keys_by_mongo_user_ids = AsyncMock(side_effect=lambda ids, *_a, **_k: {u: f"g-{u}" for u in ids})
    tx_store = MagicMock(batch_upsert_nodes=AsyncMock(return_value=True), batch_create_edges=AsyncMock(return_value=True))
    service = _service(graph)

    async def commit(write: Any, **_: Any) -> None:  # noqa: ANN401
        if graph.down:
            graph._fail()
        await write(tx_store)
        graph.users_down = down_after_commit

    service.graph_data_store.execute_idempotent_in_transaction = commit
    return TestClient(_app(service), raise_server_exceptions=False), tx_store.batch_upsert_nodes


def test_a_create_whose_sharing_meets_the_outage_says_the_kb_was_created() -> None:
    # A 503 would invite a retry, and each retry writes a new knowledge base.
    client, kb_writes = _create_client(Graph(), down_after_commit=True)
    response = client.post("/api/v1/kb/", json=HIDDEN_CREATE)
    assert response.status_code == 500, response.text
    assert response.json()["detail"] == kb_module.KB_CREATED_SHARING_UNFINISHED_REASON
    assert "Retry-After" not in response.headers
    assert kb_writes.await_count == 1


def test_a_create_whose_first_read_fails_writes_nothing_and_is_a_503() -> None:
    client, kb_writes = _create_client(Graph(down=True), down_after_commit=True)
    _assert_503(client.post("/api/v1/kb/", json=HIDDEN_CREATE))
    assert kb_writes.await_count == 0


async def test_a_share_whose_role_change_meets_the_outage_says_the_new_members_were_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    graph = Graph(roles={(KB, "uk1"): "OWNER"})
    graph.get_graph_user_keys_by_mongo_user_ids = AsyncMock(return_value={"user2": "g2", "user3": "g3"})
    graph.get_kb_permissions = AsyncMock(return_value={"users": {"g3": "READER"}})
    graph.create_kb_permissions = AsyncMock(return_value={"success": True, "grantedCount": 1})
    service = _service(graph)
    outage = {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}
    monkeypatch.setattr(service, "update_kb_permission", AsyncMock(side_effect=[{"success": True}, outage]))
    result = await service.create_kb_permissions(KB, "user1", ["user2", "user3"], [], "WRITER")
    assert result == {"success": False, "code": 500, "reason": kb_module.KB_NEW_MEMBERS_ADDED_ROLES_UNSAVED_REASON}
    graph.create_kb_permissions.assert_awaited_once()
