"""A store that cannot answer just now, met inside a knowledge-base service method, is a 503 with ``Retry-After``.

Each service method ends in a catch-all that answers a dict. A failure ``error_class.retry_later`` classes as the store
not answering (a ``ConnectionError``, a ``TimeoutError``) is the service's 503 refusal, the one ``_read_or_refusal``
answers; any other failure (a bug of ours) stays the method's 500. The graph fake lets the caller's access reads
through and fails every other call, so the failure lands in the method's own catch-all.
"""

from __future__ import annotations

import ast
import inspect
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares.auth import require_scopes
from app.connectors.services.late_write_sweep import LateWriteSweepIntentError
from app.connectors.sources.localKB.api import kb_router as R
from app.connectors.sources.localKB.handlers import kb_service as kb_module
from app.connectors.sources.localKB.handlers.kb_service import (
    KB_CREATED_SHARING_UNFINISHED_REASON,
    KnowledgeBaseService,
)
from app.connectors.sources.localKB.upload_grant import GrantedDocument
from app.core import org_context
from app.core.db.errors import CommitOutcomeUnknown
from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING
from app.utils.user_messages import DATABASE_UNREACHABLE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

DRIVER_TEXT = "graph down at 10.0.0.7:7687"
USER = {"_key": "uk1", "id": "uk1", "userId": "user1", "orgId": "org1", "fullName": "Ann"}
KB = "kb1"
DOCUMENTS = {
    "f1": {"_key": "f1", "id": "f1", "recordName": "Old", "isFile": False},
    **{
        key: {"_key": key, "id": key, "orgId": "org1", "connectorId": KB, "origin": "UPLOAD", "isDeleted": True,
              "deleteBatchId": f"batch-{key}"}
        for key in ("r1", "r2")
    },
}
OUTAGES = [ConnectionError(DRIVER_TEXT), TimeoutError(DRIVER_TEXT)]


class Graph:
    """The caller's account, its OWNER role, the KB, folder f1 and trashed records r1 and r2 read fine; every other call raises
    ``error``."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.kb_status = "ACTIVE"

    async def get_user_by_user_id(self, user_id: str, **_: Any) -> dict:  # noqa: ANN401
        return USER

    async def get_user_kb_permission(self, kb_id: str, user_id: str, **_: Any) -> str:  # noqa: ANN401
        return "OWNER"

    async def get_document(self, key: str, collection: str, **_: Any) -> dict | None:  # noqa: ANN401
        if key == KB:
            return {"_key": KB, "id": KB, "orgId": "org1", "status": self.kb_status}
        return DOCUMENTS.get(key)

    async def validate_folder_in_kb(self, kb_id: str, folder_id: str, **_: Any) -> bool:  # noqa: ANN401
        return True

    def is_write_conflict(self, error: BaseException) -> bool:
        return False

    def __getattr__(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def fail(*_a: Any, **_k: Any) -> Any:  # noqa: ANN401
            raise self.error

        return fail


def _service(graph: Graph) -> KnowledgeBaseService:
    service = KnowledgeBaseService(
        logger=MagicMock(), graph_provider=graph, kafka_service=AsyncMock(),
        processor_for_kb=AsyncMock(side_effect=graph.error), config_service=MagicMock(),
    )
    service.graph_data_store = MagicMock(execute_idempotent_in_transaction=AsyncMock(side_effect=graph.error))
    return service


@pytest.fixture(autouse=True)
def _no_side_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    # The trash flag, the cleanup intents and the cache bumps are other stores; these tests are about the graph store.
    monkeypatch.setattr(kb_module, "is_soft_delete_enabled", AsyncMock(return_value=True))
    for intent in ("record_pending_entity_cleanup", "record_pending_storage_release", "record_pending_late_write_sweep"):
        monkeypatch.setattr(kb_module, intent, AsyncMock())
    monkeypatch.setattr(kb_module, "notify_principals_changed", AsyncMock())
    monkeypatch.setattr(kb_module, "notify_kb_records_changed", AsyncMock())


async def _finish_delete(service: KnowledgeBaseService) -> dict:
    # The cascade's own steps answer their failures; what reaches the catch-all is one that raised.
    service.graph_provider.kb_status = APP_STATUS_DELETING
    service._run_delete = AsyncMock(side_effect=service.graph_provider.error)
    return await service.finish_delete("org1", KB)


# One call per method that ends in a catch-all, each failing inside its own try.
CALLS: dict[str, Callable[[KnowledgeBaseService], Awaitable[dict]]] = {
    "create_knowledge_base": lambda s: s.create_knowledge_base("user1", "org1", "Docs"),
    "get_knowledge_base": lambda s: s.get_knowledge_base(KB, "user1"),
    "list_user_knowledge_bases": lambda s: s.list_user_knowledge_bases("user1", "org1"),
    "update_knowledge_base": lambda s: s.update_knowledge_base(KB, "user1", {"groupName": "New"}),
    "delete_knowledge_base": lambda s: s.delete_knowledge_base(KB, "user1", "org1"),
    "finish_delete": _finish_delete,
    "create_folder_in_kb": lambda s: s.create_folder_in_kb(KB, "F", "user1", "org1"),
    "create_nested_folder": lambda s: s.create_nested_folder(KB, "f1", "F", "user1", "org1"),
    "updateFolder": lambda s: s.updateFolder("f1", KB, "user1", "F"),
    "delete_folder": lambda s: s.delete_folder(KB, "f1", "user1"),
    "update_record": lambda s: s.update_record("user1", "r1", {"recordName": "a.pdf"}),
    "delete_records_in_kb": lambda s: s.delete_records_in_kb(KB, ["r1"], "user1"),
    "delete_records_in_folder": lambda s: s.delete_records_in_folder(KB, "f1", ["r1"], "user1"),
    "restore_record": lambda s: s.restore_record("r1", "user1", "org1"),
    "list_trash": lambda s: s.list_trash(KB, "user1", "org1"),
    "create_kb_permissions": lambda s: s.create_kb_permissions(KB, "user1", ["u2"], [], "READER"),
    "update_kb_permission": lambda s: s.update_kb_permission(KB, "user1", ["u2"], [], "WRITER"),
    "remove_kb_permission": lambda s: s.remove_kb_permission(KB, "user1", ["u2"], []),
    "list_kb_permissions": lambda s: s.list_kb_permissions(KB, "user1"),
    "upload_records_to_kb": lambda s: s.upload_records_to_kb(
        KB, "user1", "org1", [{"filePath": "a.pdf", "record": {"_key": "n1", "recordName": "a.pdf"}}], {"n1": GrantedDocument("d1", "application/pdf", "pdf")},
    ),
    "move_record": lambda s: s.move_record(KB, "r1", None, "user1"),
    "get_kb_children": lambda s: s.get_kb_children(KB, "user1"),
    "get_folder_children": lambda s: s.get_folder_children(KB, "f1", "user1"),
}


@pytest.mark.parametrize("outage", OUTAGES, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("method", CALLS)
async def test_an_outage_in_the_catch_all_is_a_503(method: str, outage: Exception) -> None:
    result = await CALLS[method](_service(Graph(outage)))
    assert result == {"success": False, "code": 503, "reason": DATABASE_UNREACHABLE}


@pytest.mark.parametrize("method", CALLS)
async def test_a_bug_in_the_catch_all_stays_a_500(method: str) -> None:
    result = await CALLS[method](_service(Graph(KeyError("orgId"))))
    assert result["success"] is False
    assert result["code"] == 500
    assert result["reason"] != DATABASE_UNREACHABLE


def test_every_catch_all_answers_through_failed_and_is_covered() -> None:
    # A new catch-all that answers a 500 of its own would turn an outage into a 500 again; a new one through
    # `_failed` needs a row in CALLS.
    tree = ast.parse(inspect.getsource(kb_module))
    handlers = [
        (fn.name, handler)
        for fn in ast.walk(tree)
        if isinstance(fn, ast.AsyncFunctionDef)
        for handler in ast.walk(fn)
        if isinstance(handler, ast.ExceptHandler) and handler.type is not None and ast.unparse(handler.type) == "Exception"
    ]
    bodies = [(name, ast.unparse(ast.Module(body=h.body, type_ignores=[]))) for name, h in handlers]
    assert not [name for name, body in bodies if "'code': 500" in body or "_error_response(500" in body]
    assert {name for name, body in bodies if "_failed(e," in body} == set(CALLS) - {"upload_records_to_kb"} | {"_upload_records"}


def _lost_commit_reply() -> Exception:
    try:
        try:
            raise ConnectionError(DRIVER_TEXT)
        except ConnectionError as lost:
            raise CommitOutcomeUnknown("the connection closed after COMMIT was sent") from lost
    except CommitOutcomeUnknown as e:
        return e


def _wrapped_lost_commit_reply() -> Exception:
    error = RuntimeError("write failed")
    error.__cause__ = _lost_commit_reply()
    return error


@pytest.mark.parametrize("error", [_lost_commit_reply, _wrapped_lost_commit_reply], ids=["raw", "wrapped"])
async def test_a_create_whose_commit_outcome_is_unknown_stays_500(error: Callable[[], Exception]) -> None:
    # The KB may have been written: a 503 would invite a retry, and each create makes a new knowledge base.
    result = await CALLS["create_knowledge_base"](_service(Graph(error())))
    assert result["code"] == 500
    assert result["reason"] != DATABASE_UNREACHABLE


@pytest.mark.parametrize(("cause", "code"), [(ConnectionError(DRIVER_TEXT), 503), (KeyError("orgId"), 500)],
                         ids=["outage", "bug"])
async def test_a_delete_whose_cleanup_record_cannot_be_written_answers_by_its_cause(
    monkeypatch: pytest.MonkeyPatch, cause: Exception, code: int,
) -> None:
    # Nothing is deleted before the cleanup is recorded, so the outage is a true "try again".
    def refuse() -> None:
        raise LateWriteSweepIntentError("could not read the record groups to sweep") from cause

    monkeypatch.setattr(kb_module, "record_pending_late_write_sweep", AsyncMock(side_effect=lambda *a, **k: refuse()))
    service = _service(Graph(KeyError("unused")))
    service._mark_deleting = AsyncMock()
    result = await service.delete_knowledge_base(KB, "user1", "org1")
    assert (result["success"], result["code"]) == (False, code)
    service._mark_deleting.assert_not_awaited()


# ---- the contracts a raised 503 would break: they need the refusal as a dict

async def test_create_whose_sharing_meets_an_outage_after_the_write_is_a_500_with_the_landed_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A retry would write a second knowledge base, so the outage in the sharing step must not invite one.
    service = _service(Graph(ConnectionError(DRIVER_TEXT)))
    service.graph_data_store = MagicMock(execute_idempotent_in_transaction=AsyncMock())
    service._validate_hidden_member_grants = AsyncMock(return_value=None)  # the outage starts after the write
    monkeypatch.setattr(kb_module, "assign_lane_to_new_connector", AsyncMock())
    result = await service.create_knowledge_base(
        "user1", "org1", "Docs", is_hidden=True, owner_user_id="user1", reader_user_ids=["u2"],
    )
    assert result == {"success": False, "code": 500, "reason": KB_CREATED_SHARING_UNFINISHED_REASON}


async def test_restore_records_answers_each_item_whose_restore_met_an_outage_with_a_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(Graph(ConnectionError(DRIVER_TEXT)))
    result = await service.restore_records(["r1", "r2"], "user1", "org1")
    assert (result["code"], result["failedCount"]) == (200, 2)
    assert [(r["recordId"], r["code"], r["reason"]) for r in result["results"]] == [
        ("r1", 503, DATABASE_UNREACHABLE), ("r2", 503, DATABASE_UNREACHABLE),
    ]


async def test_storage_release_finisher_gets_a_refusal_not_an_exception() -> None:
    # The storage-release loop reads `success` off the dict and reschedules.
    result = await _finish_delete(_service(Graph(ConnectionError(DRIVER_TEXT))))
    assert result["success"] is False
    assert result["code"] == 503


# ---- through the real router: what the web app gets

def _client(service: KnowledgeBaseService) -> TestClient:
    app = FastAPI()
    app.include_router(R.kb_router)
    app.container = MagicMock()
    app.state.graph_provider = service.graph_provider
    app.dependency_overrides[R.get_kb_service] = lambda: service
    app.dependency_overrides[R.get_kafka_service] = lambda: AsyncMock()
    app.dependency_overrides[require_scopes] = lambda *_a, **_k: (lambda: None)

    @app.middleware("http")
    async def _user(request, call_next):  # noqa: ANN202
        request.state.user = {"userId": "user1", "orgId": "org1"}
        org_context.set_request_context(org_context.OrgContext("org1", "user1", "user", "jwt", "-"))
        return await call_next(request)

    return TestClient(app, raise_server_exceptions=False)


ROUTES = [
    ("get", "/api/v1/kb/", None),
    ("post", "/api/v1/kb/", {"kbName": "Docs"}),
    ("get", f"/api/v1/kb/{KB}/permissions", None),
    ("delete", f"/api/v1/kb/{KB}/records", {"recordIds": ["r1"]}),
]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_the_route_answers_503_with_retry_after(method: str, path: str, body: Any) -> None:  # noqa: ANN401
    response = _client(_service(Graph(ConnectionError(DRIVER_TEXT)))).request(method, path, json=body)
    assert response.status_code == 503, response.text
    assert response.headers.get("Retry-After") == "5"
    assert response.json()["detail"] == DATABASE_UNREACHABLE
    assert DRIVER_TEXT not in response.text


@pytest.mark.parametrize(("method", "path", "body"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_the_route_answers_a_bug_with_500(method: str, path: str, body: Any) -> None:  # noqa: ANN401
    response = _client(_service(Graph(KeyError("orgId")))).request(method, path, json=body)
    assert response.status_code == 500, response.text
    assert "Retry-After" not in response.headers
