import asyncio
import inspect
import json
import re
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.middlewares.auth import _normalize_scoped_payload
from app.api.middlewares.token_policy import AuthTokenType
from app.connectors.sources.localKB.api import kb_router as kb_router_module
from app.connectors.sources.localKB.api.kb_router import (
    HTTP_INTERNAL_SERVER_ERROR,
    HTTP_MAX_STATUS,
    HTTP_MIN_STATUS,
    _parse_comma_separated_str,
    _parse_string_id_list,
    kb_router,
)
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core import org_context


def _make_app(kb_service_mock=None, kafka_service_mock=None, logger_mock=None):
    app = FastAPI()
    app.include_router(kb_router)

    _kb = kb_service_mock or AsyncMock()
    _kafka = kafka_service_mock or AsyncMock()
    _logger = logger_mock or MagicMock()

    container = MagicMock()
    container.logger.return_value = _logger
    container.kafka_service.return_value = _kafka
    app.container = container
    app.state.graph_provider = AsyncMock()

    app.dependency_overrides = {}

    from app.connectors.sources.localKB.api.kb_router import get_kb_service, get_kafka_service
    from app.api.middlewares.auth import require_scopes

    app.dependency_overrides[get_kb_service] = lambda: _kb
    app.dependency_overrides[get_kafka_service] = lambda: _kafka

    def _noop_scopes(*args, **kwargs):
        async def _dep():
            pass
        return _dep
    app.dependency_overrides[require_scopes] = _noop_scopes

    @app.middleware("http")
    async def inject_user(request, call_next):
        request.state.user = {"userId": "user1", "orgId": "org1"}
        return await call_next(request)

    return app, _kb, _kafka


@pytest.fixture(autouse=True)
def _upload_grant_is_checked_elsewhere() -> Iterator[None]:
    """These tests are about the handlers' plumbing with a mocked service. The grant check itself
    (a missing, forged, expired or mis-bound grant is refused) is tested in test_kb_upload_grant.py."""
    with patch("app.connectors.sources.localKB.api.kb_router._granted_documents", AsyncMock(return_value=frozenset())):
        yield


class TestParseCommaSeparatedStr:
    def test_none(self):
        assert _parse_comma_separated_str(None) is None

    def test_empty_string(self):
        assert _parse_comma_separated_str("") is None

    def test_single_value(self):
        assert _parse_comma_separated_str("one") == ["one"]

    def test_multiple_values(self):
        assert _parse_comma_separated_str("a, b, c") == ["a", "b", "c"]

    def test_trailing_commas(self):
        assert _parse_comma_separated_str(",a,,b,") == ["a", "b"]

    def test_whitespace_only_items(self):
        assert _parse_comma_separated_str(",  ,  ,") == []


class TestParseStringIdList:
    def test_none(self) -> None:
        assert _parse_string_id_list(None, "writerUserIds") is None

    def test_strips_values(self) -> None:
        assert _parse_string_id_list([" a ", "b"], "writerUserIds") == ["a", "b"]

    def test_rejects_empty_string(self) -> None:
        with pytest.raises(HTTPException) as exc:
            _parse_string_id_list(["ok", ""], "writerUserIds")
        assert exc.value.status_code == 400


class TestConstants:
    def test_http_constants(self):
        assert HTTP_MIN_STATUS == 100
        assert HTTP_MAX_STATUS == 600
        assert HTTP_INTERNAL_SERVER_ERROR == 500


class TestCreateKnowledgeBase:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Test",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "OWNER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 200
        assert resp.json()["id"] == "kb1"

    def test_kbname_field_accepted(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Alt",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "OWNER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"kbName": "Alt"})
        assert resp.status_code == 200

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"other": "field"})
        assert resp.status_code == 400

    def test_empty_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": ""})
        assert resp.status_code == 400

    def test_whitespace_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "   "})
        assert resp.status_code == 400

    def test_non_string_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": 123})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", content="not json", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_returns_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 409, "reason": "Already exists"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 409

    def test_service_returns_none(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value=None)
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500

    def test_service_returns_invalid_code(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 9999, "reason": "Bad"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(side_effect=RuntimeError("boom"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500

    def test_is_hidden_true_boolean_accepted(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Hidden",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "OWNER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Hidden", "isHidden": True})
        assert resp.status_code == 200
        kb_svc.create_knowledge_base.assert_called_once()
        call_kwargs = kb_svc.create_knowledge_base.call_args
        assert call_kwargs.kwargs.get("is_hidden") is True

    def test_is_hidden_string_rejected(self):
        app, _, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Bad", "isHidden": "false"})
        assert resp.status_code == 400
        assert "boolean" in resp.json()["detail"].lower()

    def test_is_hidden_integer_rejected(self):
        app, _, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Bad", "isHidden": 1})
        assert resp.status_code == 400

    def test_owner_user_id_rejected_unless_hidden(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/",
            json={"name": "Notes", "ownerUserId": "owner-1"},
        )
        assert resp.status_code == 400
        kb_svc.create_knowledge_base.assert_not_called()

    def test_owner_user_id_and_grants_passed_when_hidden(self) -> None:
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Hidden",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "WRITER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={
            "name": "Hidden",
            "isHidden": True,
            "ownerUserId": "owner-1",
            "writerUserIds": ["editor-1"],
            "readerUserIds": ["viewer-1"],
            "teamIds": ["team-1"],
        })
        assert resp.status_code == 200
        kwargs = kb_svc.create_knowledge_base.call_args.kwargs
        assert kwargs["is_hidden"] is True
        assert kwargs["owner_user_id"] == "owner-1"
        assert kwargs["writer_user_ids"] == ["editor-1"]
        assert kwargs["reader_user_ids"] == ["viewer-1"]
        assert kwargs["team_ids"] == ["team-1"]

    def test_writer_user_ids_must_be_strings(self) -> None:
        app, _, _ = _make_app()
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/",
            json={"name": "Hidden", "isHidden": True, "writerUserIds": [1]},
        )
        assert resp.status_code == 400

    def test_empty_owner_user_id_rejected(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/",
            json={"name": "Hidden", "isHidden": True, "ownerUserId": "  "},
        )
        assert resp.status_code == 400
        kb_svc.create_knowledge_base.assert_not_called()

    def test_grants_rejected_unless_hidden(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/",
            json={"name": "Notes", "writerUserIds": ["editor-1"]},
        )
        assert resp.status_code == 400
        kb_svc.create_knowledge_base.assert_not_called()


class TestListUserKnowledgeBases:
    _valid_pagination = {
        "page": 1, "limit": 20, "totalCount": 0,
        "totalPages": 0, "hasNext": False, "hasPrev": False,
    }
    _valid_filters = {
        "applied": {"search": None, "permissions": None},
        "available": {"permissions": ["OWNER", "READER", "WRITER"]},
    }

    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [], "pagination": self._valid_pagination, "filters": self._valid_filters
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 200

    def test_with_query_params(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [], "pagination": self._valid_pagination, "filters": self._valid_filters
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/?page=2&limit=10&search=test&permissions=OWNER,READER&sort_by=name&sort_order=desc")
        assert resp.status_code == 200
        call_kwargs = kb_svc.list_user_knowledge_bases.call_args.kwargs
        assert call_kwargs["page"] == 2
        assert call_kwargs["permissions"] == ["OWNER", "READER"]

    def test_the_folders_truncated_flag_reaches_the_caller(self) -> None:
        app, kb_svc, _ = _make_app()
        kb = {"id": "kb1", "name": "KB", "createdAtTimestamp": 1, "updatedAtTimestamp": 2, "createdBy": "u1",
              "folders": [{"id": f"f{i:03}", "name": f"f{i:03}"} for i in range(100)]}
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [{**kb, "foldersTruncated": True}, {**kb, "id": "kb2", "folders": []}],
            "pagination": self._valid_pagination, "filters": self._valid_filters,
        })
        resp = TestClient(app).get("/api/v1/kb/")
        assert resp.status_code == 200
        first, second = resp.json()["knowledgeBases"]
        assert len(first["folders"]) == 100 and first["foldersTruncated"] is True
        assert second["foldersTruncated"] is False          # a store that leaves it out has not truncated

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 500


class TestGetKnowledgeBase:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(return_value={
            "id": "kb1", "name": "Test", "createdAtTimestamp": 100,
            "updatedAtTimestamp": 100, "createdBy": "u1"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 500


class TestUpdateKnowledgeBase:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"name": "New"})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_a_refused_field_comes_back_without_the_value_sent(self) -> None:
        # F47: only `input` is dropped; Node logs this body.
        app, kb_svc, _ = _make_app()
        description = "F47SEED-kb-description-Ada " + "y" * 2000
        resp = TestClient(app).put("/api/v1/kb/kb1", json={"description": description})
        assert resp.status_code == 422
        (entry,) = resp.json()["detail"]
        assert "input" not in entry
        assert entry["loc"] == ["description"]
        assert entry["msg"] == "String should have at most 2000 characters"
        assert entry["ctx"] == {"max_length": 2000}
        assert entry["url"].startswith("https://errors.pydantic.dev/")
        assert "F47SEED" not in resp.text
        kb_svc.update_knowledge_base.assert_not_called()

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "No permission"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"name": "New Name"})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(side_effect=RuntimeError("error"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"description": "Updated"})
        assert resp.status_code == 500


class TestDeleteKnowledgeBase:
    def test_success_no_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"recordId": "r1"}],
                "eventType": "DELETE", "topic": "test-topic"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_success_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"recordId": "r1"}],
                "eventType": "DELETE", "topic": "test-topic"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka down"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 500


def _oauth(*scopes: str) -> dict:
    return {"userId": "user1", "orgId": "org1", "isOAuth": True, "oauthScopes": list(scopes)}


class TestProjectScopeOnlyOnProjectKb:
    """Node's project routes call these KB routes with the caller's project-scoped token."""

    OK = {
        "delete_knowledge_base": {"success": True},
        "create_kb_permissions": {"success": True, "grantedCount": 1, "grantedUsers": ["u2"],
                                  "grantedTeams": [], "role": "READER", "kbId": "kb1", "details": {}},
        "remove_kb_permission": {"success": True, "userIds": ["u2"], "teamIds": [], "kbId": "kb1"},
        "list_kb_permissions": {"success": True, "permissions": [], "kbId": "kb1", "totalCount": 0},
    }
    CALLS = [
        ("delete", "/api/v1/kb/kb1", None, "delete_knowledge_base", "project:delete", "kb:delete"),
        ("post", "/api/v1/kb/kb1/permissions", {"userIds": ["u2"], "role": "READER"},
         "create_kb_permissions", "project:write", "kb:write"),
        ("delete", "/api/v1/kb/kb1/permissions", {"userIds": ["u2"]},
         "remove_kb_permission", "project:write", "kb:delete"),
        ("get", "/api/v1/kb/kb1/permissions", None, "list_kb_permissions", "project:write", "kb:read"),
    ]

    def _call(self, user, kb_doc, method, path, body, service_method) -> tuple:
        app, kb_svc, _ = _make_app(user=user)
        app.state.graph_provider.get_document = AsyncMock(return_value=kb_doc)
        setattr(kb_svc, service_method, AsyncMock(return_value=self.OK[service_method]))
        resp = TestClient(app).request(method, path, json=body)
        return resp, getattr(kb_svc, service_method)

    @pytest.mark.parametrize("method,path,body,service_method,project_scope,_", CALLS)
    def test_project_scope_reaches_project_linked_kb(self, method, path, body, service_method, project_scope, _) -> None:
        kb_doc = {"id": "kb1", "orgId": "org1", "isHidden": True}
        resp, called = self._call(_oauth(project_scope), kb_doc, method, path, body, service_method)
        assert resp.status_code == 200
        called.assert_awaited_once()

    @pytest.mark.parametrize("kb_doc", [
        {"id": "kb1", "orgId": "org1", "isHidden": False},
        {"id": "kb1", "orgId": "org1"},
        {"id": "kb1", "orgId": "org2", "isHidden": True},
        None,
    ])
    @pytest.mark.parametrize("method,path,body,service_method,project_scope,_", CALLS)
    def test_project_scope_refused_on_any_other_kb(self, kb_doc, method, path, body, service_method, project_scope, _) -> None:
        resp, called = self._call(_oauth(project_scope), kb_doc, method, path, body, service_method)
        assert resp.status_code == 403
        called.assert_not_awaited()

    @pytest.mark.parametrize("method,path,body,service_method,_,kb_scope", CALLS)
    def test_kb_scope_unchanged_and_skips_the_lookup(self, method, path, body, service_method, _, kb_scope) -> None:
        app, kb_svc, _k = _make_app(user=_oauth(kb_scope))
        setattr(kb_svc, service_method, AsyncMock(return_value=self.OK[service_method]))
        resp = TestClient(app).request(method, path, json=body)
        assert resp.status_code == 200
        app.state.graph_provider.get_document.assert_not_awaited()

    @pytest.mark.parametrize("method,path,body,service_method,_,__", CALLS)
    def test_token_with_neither_scope_refused(self, method, path, body, service_method, _, __) -> None:
        resp, called = self._call(_oauth("project:read"), {"orgId": "org1", "isHidden": True}, method, path, body, service_method)
        assert resp.status_code == 403
        called.assert_not_awaited()

    @pytest.mark.parametrize("method,path,body,service_method,project_scope,_", CALLS)
    def test_failed_kb_read_is_retryable(self, method, path, body, service_method, project_scope, _) -> None:
        app, kb_svc, _k = _make_app(user=_oauth(project_scope))
        app.state.graph_provider.get_document = AsyncMock(side_effect=ConnectionError("graph down"))
        setattr(kb_svc, service_method, AsyncMock(return_value=self.OK[service_method]))
        resp = TestClient(app).request(method, path, json=body)
        assert resp.status_code == 503
        getattr(kb_svc, service_method).assert_not_awaited()


def _service(*scopes: str, **claims: str) -> dict:
    return {"orgId": "org1", "token_type": AuthTokenType.SCOPED.value, "scopes": list(scopes), **claims}


@pytest.mark.parametrize(("user", "sent", "by_project"), [
    (None, {}, False), (None, {"byProject": "yes"}, False), (_service("project-files:grant", userId="user1"), {"byProject": True}, True)])
def test_a_grant_is_the_projects_only_with_its_service_token(user, sent, by_project) -> None:
    method, path, body, service_method = TestProjectScopeOnlyOnProjectKb.CALLS[1][:4]
    app, kb_svc, _k = _make_app(user=user)
    called = AsyncMock(return_value=TestProjectScopeOnlyOnProjectKb.OK[service_method])
    setattr(kb_svc, service_method, called)
    assert TestClient(app).request(method, path, json={**body, **sent}).status_code == 200
    assert (called.await_args.kwargs["by_project"], called.await_args.kwargs["requester_id"]) == (by_project, "user1")


@pytest.mark.parametrize(("user", "sent"), [
    (None, {"byProject": True}),
    (_oauth("project:write"), {"byProject": True}),
    (_service("project-files:grant", userId="user1"), {}),
    (_service("principal:erase", userId="user1"), {"byProject": True}),
    (_service("principal:erase"), {"byProject": True}),
])
def test_no_other_call_is_the_projects(user, sent) -> None:
    app, kb_svc, _k = _make_app(user=user)
    app.state.graph_provider.get_document = AsyncMock(return_value={"id": "kb1", "orgId": "org1", "isHidden": True})
    with org_context.for_org("org1", job="test"):
        answer = TestClient(app).post("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"], "teamIds": [], "role": "OWNER", **sent})
    assert answer.status_code == 403
    kb_svc.create_kb_permissions.assert_not_awaited()
    kb_svc.give_project_files_to_owner.assert_not_awaited()


@pytest.mark.parametrize(("change", "status"), [
    ({}, 200), ({"role": "WRITER"}, 400), ({"userIds": ["u1", "u2"]}, 400), ({"userIds": []}, 400), ({"teamIds": ["t1"]}, 400)])
def test_without_a_user_only_the_owner_is_given_access(change, status) -> None:
    app, kb_svc, _k = _make_app(user=_service("project-files:grant"))
    kb_svc.give_project_files_to_owner = AsyncMock(return_value=TestProjectScopeOnlyOnProjectKb.OK["create_kb_permissions"])
    body = {"userIds": ["u1"], "teamIds": [], "role": "OWNER", "byProject": True, **change}
    assert TestClient(app).post("/api/v1/kb/kb1/permissions", json=body).status_code == status
    assert [c.args for c in kb_svc.give_project_files_to_owner.await_args_list] == ([("kb1", "u1")] if status == 200 else [])
    kb_svc.create_kb_permissions.assert_not_awaited()


@pytest.mark.parametrize(("limit", "status"), [
    ({"apps": ["kb1"], "recordGroups": [], "records": []}, 200), ({"apps": ["kb2"]}, 403), ({"apps": "kb1"}, 403), ({}, 403),
    (None, 200), ("missing", 401), ("kb1", 401), ([], 401)])
def test_a_projects_grant_keeps_the_limit_of_the_token_that_asked_for_it(monkeypatch, limit, status) -> None:
    async def outside(_graph, _user, _org, ids, limited, **_) -> set[str]:
        return set() if limited is None else set(ids) - set(limited["apps"])

    monkeypatch.setattr("app.api.connection_limit.outside_connection", outside)
    claims = {"orgId": "org1", "userId": "user1", "scopes": ["project-files:grant"], "knowledgeLimit": limit}
    if limit == "missing":
        del claims["knowledgeLimit"]
    try:
        user = _normalize_scoped_payload(claims, "token")
    except HTTPException as e:
        assert e.status_code == status
        return
    app, kb_svc, _k = _make_app(user=user)
    kb_svc.create_kb_permissions = AsyncMock(return_value=TestProjectScopeOnlyOnProjectKb.OK["create_kb_permissions"])
    answer = TestClient(app).post("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"], "teamIds": [], "role": "READER", "byProject": True})
    assert (answer.status_code, kb_svc.create_kb_permissions.await_count) == (status, int(status == 200))


def test_a_token_limited_to_other_collections_does_not_read_who_has_access(monkeypatch) -> None:
    """A project reads that with its caller's own token before it sends a grant."""
    monkeypatch.setattr("app.api.connection_limit.ids_outside_connection", AsyncMock(side_effect=lambda *a, **_: set(a[-1])))
    app, kb_svc, _k = _make_app(user=_oauth("project:write", "kb:read"))
    assert TestClient(app).get("/api/v1/kb/kb1/permissions").status_code == 403
    kb_svc.list_kb_permissions.assert_not_awaited()


@pytest.mark.parametrize(("user", "sent", "by_project"), [
    (None, {}, False), (None, {"byProject": "yes"}, False), (_service("project-files:grant", userId="user1"), {"byProject": True}, True)])
def test_a_removal_is_the_projects_only_with_its_service_token(user, sent, by_project) -> None:
    method, path, body, service_method = TestProjectScopeOnlyOnProjectKb.CALLS[2][:4]
    app, kb_svc, _k = _make_app(user=user)
    called = AsyncMock(return_value=TestProjectScopeOnlyOnProjectKb.OK[service_method])
    setattr(kb_svc, service_method, called)
    assert TestClient(app).request(method, path, json={**body, **sent}).status_code == 200
    assert (called.await_args.kwargs["by_project"], called.await_args.kwargs["requester_id"]) == (by_project, "user1")


@pytest.mark.parametrize(("user", "sent"), [
    (None, {"byProject": True}),
    (_oauth("project:write"), {"byProject": True}),
    (_service("project-files:grant", userId="user1"), {}),
    (_service("project-files:grant"), {"byProject": True}),
    (_service("principal:erase", userId="user1"), {"byProject": True}),
])
def test_no_other_removal_is_the_projects(user, sent) -> None:
    app, kb_svc, _k = _make_app(user=user)
    app.state.graph_provider.get_document = AsyncMock(return_value={"id": "kb1", "orgId": "org1", "isHidden": True})
    kb_svc.remove_kb_permission = AsyncMock()
    with org_context.for_org("org1", job="test"):
        answer = TestClient(app).request("DELETE", "/api/v1/kb/kb1/permissions", json={"userIds": ["u1"], "teamIds": [], **sent})
    assert answer.status_code == 403
    kb_svc.remove_kb_permission.assert_not_awaited()


class TestProjectFilesTeamLevel:
    """What the stored project gives teams that already have access to its files, set by the project service itself."""

    BODY = {"teamIds": ["t1"], "role": "WRITER"}
    SERVICE = {"orgId": "org1", "token_type": "scoped", "scopes": ["project-files:level"]}

    def _post(self, user: dict, body: dict) -> tuple:
        app, kb_svc, _k = _make_app(user=user)
        kb_svc.set_project_files_team_level = AsyncMock(return_value={"success": True, "changedTeams": ["t1"]})
        return TestClient(app).post("/api/v1/kb/kb1/internal/team-level", json=body), kb_svc.set_project_files_team_level

    def test_the_organization_is_the_tokens(self) -> None:
        resp, called = self._post(self.SERVICE, self.BODY)
        assert (resp.status_code, resp.json()) == (200, {"changedTeams": ["t1"]})
        called.assert_awaited_once_with("kb1", "org1", ["t1"], "WRITER")

    @pytest.mark.parametrize("user", [
        {"orgId": "org1", "userId": "u1"},
        {**SERVICE, "scopes": ["entity:user:write"]},
        {"orgId": "org1", "userId": "u1", "isOAuth": True, "oauthScopes": ["project-files:level", "kb:write", "project:write"]},
    ])
    def test_nobodys_own_sign_in_reaches_it(self, user: dict) -> None:
        resp, called = self._post(user, self.BODY)
        assert resp.status_code == 403
        called.assert_not_awaited()

    @pytest.mark.parametrize("change", [{"role": "OWNER"}, {"teamIds": []}, {"orgId": "org2"}])
    def test_takes_nothing_else(self, change: dict) -> None:
        resp, called = self._post(self.SERVICE, {**self.BODY, **change})
        assert resp.status_code in (400, 422)
        called.assert_not_awaited()


def test_a_projects_grant_ends_before_its_caller_stops_waiting(monkeypatch) -> None:
    monkeypatch.setattr(kb_router_module, "PROJECT_GRANT_SECONDS", 0.05)
    changed = AsyncMock()
    monkeypatch.setattr(kb_router_module, "notify_kb_records_changed", changed)
    app, kb_svc, _k = _make_app(user=_service("project-files:grant", userId="user1"))
    ended = []

    async def slow(**_: object) -> dict:
        try:
            await asyncio.sleep(0.3)
        except asyncio.CancelledError:
            ended.append(True)
            raise
        return TestProjectScopeOnlyOnProjectKb.OK["create_kb_permissions"]

    kb_svc.create_kb_permissions = slow
    body = {"userIds": ["u1"], "teamIds": [], "role": "READER"}
    assert TestClient(app).post("/api/v1/kb/kb1/permissions", json={**body, "byProject": True}).status_code == 503
    assert ended == [True]
    changed.assert_awaited_once()      # part of it may be written
    app, kb_svc, _k = _make_app()
    kb_svc.create_kb_permissions = slow
    assert TestClient(app).post("/api/v1/kb/kb1/permissions", json=body).status_code == 200


class TestCreateFolderInKbRoot:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": True, "id": "f1", "name": "Folder", "webUrl": "/"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "Folder"})
        assert resp.status_code == 200

    def test_foldername_field(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": True, "id": "f1", "name": "Folder", "webUrl": "/"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"folderName": "Folder"})
        assert resp.status_code == 200

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": False, "code": 409, "reason": "Conflict"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "F"})
        assert resp.status_code == 409

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "F"})
        assert resp.status_code == 500

    def test_reject_parent_id_in_body(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp1 = client.post("/api/v1/kb/kb1/folder", json={"name": "F", "parentId": "p1"})
        assert resp1.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp1.json()["detail"]

        resp2 = client.post("/api/v1/kb/kb1/folder", json={"name": "F", "parent_id": "p1"})
        assert resp2.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp2.json()["detail"]
        kb_svc.create_folder_in_kb.assert_not_called()

    def test_reject_folder_id_in_body(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "F", "folderId": "p1"})
        assert resp.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp.json()["detail"]
        kb_svc.create_folder_in_kb.assert_not_called()

    def test_reject_parent_id_in_query(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp1 = client.post("/api/v1/kb/kb1/folder?parentId=p1", json={"name": "F"})
        assert resp1.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp1.json()["detail"]

        resp2 = client.post("/api/v1/kb/kb1/folder?parent_id=p1", json={"name": "F"})
        assert resp2.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp2.json()["detail"]
        kb_svc.create_folder_in_kb.assert_not_called()

    def test_reject_folder_id_in_query(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder?folderId=f1", json={"name": "F"})
        assert resp.status_code == 400
        assert "Cannot nest folders via the root endpoint" in resp.json()["detail"]
        kb_svc.create_folder_in_kb.assert_not_called()


class TestCreateNestedFolder:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(return_value={
            "success": True, "id": "f2", "name": "Sub", "webUrl": "/sub"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={"name": "Sub"})
        assert resp.status_code == 200

    def test_reject_conflicting_query_params(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/kb1/folder/p1/subfolder?folderId=other",
            json={"name": "Sub"}
        )
        assert resp.status_code == 400
        assert "Conflicting folderId" in resp.json()["detail"]
        kb_svc.create_nested_folder.assert_not_called()

    def test_reject_repeated_conflicting_query_params(self) -> None:
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        for query in (
            "folderId=p1&folderId=other",
            "folderId=other&folderId=p1",
            "parentId=other&parentId=p1",
            "parent_id=p1&parent_id=other",
        ):
            resp = client.post(
                f"/api/v1/kb/kb1/folder/p1/subfolder?{query}",
                json={"name": "Sub"}
            )
            assert resp.status_code == 400
            assert "Conflicting" in resp.json()["detail"]
        kb_svc.create_nested_folder.assert_not_called()

    def test_accept_matching_query_params(self) -> None:
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(return_value={
            "success": True, "id": "f2", "name": "Sub", "webUrl": "/sub"
        })
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/kb1/folder/p1/subfolder?folderId=p1",
            json={"name": "Sub"}
        )
        assert resp.status_code == 200

    def test_accept_repeated_matching_query_params(self) -> None:
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(return_value={
            "success": True, "id": "f2", "name": "Sub", "webUrl": "/sub"
        })
        client = TestClient(app)
        resp = client.post(
            "/api/v1/kb/kb1/folder/p1/subfolder?folderId=p1&folderId=p1&parentId=p1&parent_id=p1",
            json={"name": "Sub"}
        )
        assert resp.status_code == 200
        kb_svc.create_nested_folder.assert_called_once()

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={"name": "Sub"})
        assert resp.status_code == 500


class TestLegacyFolderContentsRouteIsGone:
    def test_the_route_no_longer_exists(self):
        """Decision 89: no caller, broken on Neo4j, replaced by the knowledge hub."""
        app, _, _ = _make_app()
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/user/user1")
        assert resp.status_code in (404, 405)


class TestUpdateFolder:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "New"})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "No permission"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "N"})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "N"})
        assert resp.status_code == 500


class TestDeleteFolder:
    def test_success_no_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "DELETE", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "DELETE", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 500


class TestUploadRecordsToKb:
    def _files_body(self):
        return {"files": [{"record": {}, "fileRecord": {}, "filePath": "/a.txt", "lastModified": 100}]}

    def test_success_no_events(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "UPLOAD", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_no_files(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json={"files": []})
        assert resp.status_code == 400

    def test_missing_files_key(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 500

    def test_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "UPLOAD", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200


class TestUploadRecordsToFolder:
    def _files_body(self):
        return {"files": [{"record": {}, "fileRecord": {}, "filePath": "/a.txt", "lastModified": 100}]}

    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_no_files(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json={"files": []})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "KB not found"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 500


class TestRemovedCreateRecordsRoutes:
    """KB-48: these routes called service methods that no longer exist and answered 500."""

    def test_post_kb_records_is_not_routed(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/records", json={"records": [], "fileRecords": []})
        assert resp.status_code == 405

    def test_post_folder_records_is_not_routed(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/records", json={"records": [], "fileRecords": []})
        assert resp.status_code == 405


class TestRemovedListRecordsRoute:
    def test_get_kb_records_is_not_routed(self):
        app, kb_svc, _ = _make_app()
        resp = TestClient(app).get("/api/v1/kb/kb1/records")
        assert resp.status_code == 405


class TestGetKbChildren:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(return_value={
            "success": True, "children": [], "counts": {"folders": 0, "records": 0}
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 500


class TestGetFolderChildren:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(return_value={
            "success": True, "children": []
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 500


class TestCreateKbPermissions:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(return_value={
            "success": True, "grantedCount": 1, "grantedUsers": ["u1"],
            "grantedTeams": [], "role": "READER", "kbId": "kb1", "details": {}
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "READER"
        })
        assert resp.status_code == 200

    def test_users_without_role(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"]})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(return_value={
            "success": False, "code": 400, "reason": "Bad"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"teamIds": ["t1"]})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"teamIds": ["t1"]})
        assert resp.status_code == 500


class TestUpdateKbPermission:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(return_value={
            "success": True, "userIds": ["u1"], "teamIds": [],
            "newRole": "WRITER", "kbId": "kb1"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 200

    def test_missing_role(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"]})
        assert resp.status_code == 400

    def test_teams_rejected(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": [], "teamIds": ["t1"], "role": "READER"
        })
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 500


class TestRemoveKbPermission:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(return_value={
            "success": True, "userIds": ["u1"], "teamIds": [], "kbId": "kb1"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 500


class TestListKbPermissions:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(return_value={
            "success": True, "permissions": [], "kbId": "kb1", "totalCount": 0
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 500


class TestUpdateRecord:
    def test_success(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": True, "recordId": "r1",
            "updatedRecord": {"id": "r1", "name": "new"},
            "timestamp": 1234567890,
        })
        gp = app.state.graph_provider
        gp._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1", "kb_name": "KB"})
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.get_knowledge_base = AsyncMock(return_value={"id": "kb1", "name": "KB"})
        gp.get_knowledge_hub_parent_node = AsyncMock(return_value=None)

        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {"name": "new"}})
        assert resp.status_code == 200

    def test_the_person_is_read_in_the_org_the_request_is_bound_to(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The org comes from the request's bound context, not from a field of its user payload."""
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": True, "recordId": "r1",
            "updatedRecord": {"id": "r1", "name": "new"},
            "timestamp": 1234567890,
        })
        monkeypatch.setattr("app.connectors.sources.localKB.api.kb_router._bound_org_id", lambda: "org-bound")
        gp = app.state.graph_provider
        gp._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1", "kb_name": "KB"})
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.get_knowledge_base = AsyncMock(return_value={"id": "kb1", "name": "KB"})
        gp.get_knowledge_hub_parent_node = AsyncMock(return_value=None)

        resp = TestClient(app).put("/api/v1/kb/record/r1", json={"updates": {"name": "new"}})

        assert resp.status_code == 200
        gp.get_user_by_user_id.assert_awaited_once_with("user1", org_id="org-bound", raise_on_error=True)

    def test_a_failed_user_read_leaves_the_role_unknown(self) -> None:
        """The update went through; a store failure while reloading the person is not a revoked role."""
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": True, "recordId": "r1",
            "updatedRecord": {"id": "r1", "name": "new"},
            "timestamp": 1234567890,
        })
        gp = app.state.graph_provider

        async def read(_user_id: str, *, org_id: str | None = None, raise_on_error: bool = False) -> dict | None:
            if raise_on_error:
                raise RuntimeError("graph down")
            return {"_key": "uk1", "orgId": org_id}

        gp._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1", "kb_name": "KB"})
        gp.get_user_by_user_id = AsyncMock(side_effect=read)
        gp.get_user_kb_permission = AsyncMock(return_value=None)
        gp.get_knowledge_base = AsyncMock(return_value={"id": "kb1", "name": "KB"})
        gp.get_knowledge_hub_parent_node = AsyncMock(return_value=None)

        resp = TestClient(app).put("/api/v1/kb/record/r1", json={"updates": {"name": "new"}})
        assert resp.status_code == 200
        assert resp.json()["userPermission"] is None

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {}})
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {}})
        assert resp.status_code == 500


class TestDeleteRecordsInKb:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(return_value={
            "success": True, "message": "Deleted", "deleteType": "bulk"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 500


class TestDeleteRecordsInFolder:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_folder = AsyncMock(return_value={
            "success": True, "message": "Deleted", "deleteType": "bulk"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 500


class TestMoveRecord:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 200

    def test_move_to_root(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": None})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 403

    def test_a_folder_in_the_trash_is_answered_with_409_and_its_words(self) -> None:
        app, kb_svc, _ = _make_app()
        reason = (
            "'Archive' is in Recently deleted, so you can't move items into it. "
            "Restore it first, or choose another folder."
        )
        kb_svc.move_record = AsyncMock(return_value={"success": False, "code": 409, "reason": reason})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 409
        assert resp.json()["detail"] == reason

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 500

# =============================================================================
# Merged from test_kb_router_full_coverage.py
# =============================================================================

def _make_app(kb_service_mock=None, kafka_service_mock=None, logger_mock=None, user=None):
    app = FastAPI()
    app.include_router(kb_router)

    _kb = kb_service_mock or AsyncMock()
    _kafka = kafka_service_mock or AsyncMock()
    _logger = logger_mock or MagicMock()

    container = MagicMock()
    container.logger.return_value = _logger
    container.kafka_service.return_value = _kafka
    app.container = container
    app.state.graph_provider = AsyncMock()

    app.dependency_overrides = {}

    from app.connectors.sources.localKB.api.kb_router import get_kb_service, get_kafka_service
    from app.api.middlewares.auth import require_scopes

    app.dependency_overrides[get_kb_service] = lambda: _kb
    app.dependency_overrides[get_kafka_service] = lambda: _kafka

    def _noop_scopes(*args, **kwargs):
        async def _dep():
            pass
        return _dep
    app.dependency_overrides[require_scopes] = _noop_scopes

    @app.middleware("http")
    async def inject_user(request, call_next):
        request.state.user = user or {"userId": "user1", "orgId": "org1"}
        return await call_next(request)

    return app, _kb, _kafka


class TestParseCommaSeparatedStrFullCoverage:
    def test_none(self):
        assert _parse_comma_separated_str(None) is None

    def test_empty_string(self):
        assert _parse_comma_separated_str("") is None

    def test_single_value(self):
        assert _parse_comma_separated_str("one") == ["one"]

    def test_multiple_values(self):
        assert _parse_comma_separated_str("a, b, c") == ["a", "b", "c"]

    def test_trailing_commas(self):
        assert _parse_comma_separated_str(",a,,b,") == ["a", "b"]

    def test_whitespace_only_items(self):
        assert _parse_comma_separated_str(",  ,  ,") == []


class TestConstantsFullCoverage:
    def test_http_constants(self):
        assert HTTP_MIN_STATUS == 100
        assert HTTP_MAX_STATUS == 600
        assert HTTP_INTERNAL_SERVER_ERROR == 500


class TestCreateKnowledgeBaseFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Test",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "OWNER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 200
        assert resp.json()["id"] == "kb1"

    def test_kbname_field_accepted(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": True, "id": "kb1", "name": "Alt",
            "createdAtTimestamp": 100, "updatedAtTimestamp": 100, "userRole": "OWNER"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"kbName": "Alt"})
        assert resp.status_code == 200

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"other": "field"})
        assert resp.status_code == 400

    def test_empty_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": ""})
        assert resp.status_code == 400

    def test_whitespace_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "   "})
        assert resp.status_code == 400

    def test_non_string_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": 123})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", content="not json", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_returns_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 409, "reason": "Already exists"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 409

    def test_service_returns_none(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value=None)
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500

    def test_service_returns_invalid_code(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 9999, "reason": "Bad"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_knowledge_base = AsyncMock(side_effect=RuntimeError("boom"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/", json={"name": "Test"})
        assert resp.status_code == 500


class TestListUserKnowledgeBasesFullCoverage:
    _valid_pagination = {
        "page": 1, "limit": 20, "totalCount": 0,
        "totalPages": 0, "hasNext": False, "hasPrev": False,
    }
    _valid_filters = {
        "applied": {"search": None, "permissions": None},
        "available": {"permissions": ["OWNER", "READER", "WRITER"]},
    }

    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [], "pagination": self._valid_pagination, "filters": self._valid_filters
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 200

    def test_with_query_params(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "knowledgeBases": [], "pagination": self._valid_pagination, "filters": self._valid_filters
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/?page=2&limit=10&search=test&permissions=OWNER,READER&sort_by=name&sort_order=desc")
        assert resp.status_code == 200
        call_kwargs = kb_svc.list_user_knowledge_bases.call_args.kwargs
        assert call_kwargs["page"] == 2
        assert call_kwargs["permissions"] == ["OWNER", "READER"]

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_user_knowledge_bases = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/")
        assert resp.status_code == 500


class TestGetKnowledgeBaseFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(return_value={
            "id": "kb1", "name": "Test", "createdAtTimestamp": 100,
            "updatedAtTimestamp": 100, "createdBy": "u1"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_knowledge_base = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1")
        assert resp.status_code == 500


class TestUpdateKnowledgeBaseFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"name": "New"})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "No permission"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"name": "Updated Name"})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_knowledge_base = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1", json={"description": "Updated"})
        assert resp.status_code == 500


class TestDeleteKnowledgeBaseFullCoverage:
    def test_success_no_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"recordId": "r1"}],
                "eventType": "DELETE", "topic": "test-topic"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_success_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"recordId": "r1"}],
                "eventType": "DELETE", "topic": "test-topic"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka down"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_knowledge_base = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1")
        assert resp.status_code == 500


class TestCreateFolderInKbRootFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": True, "id": "f1", "name": "Folder", "webUrl": "/"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "Folder"})
        assert resp.status_code == 200

    def test_foldername_field(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": True, "id": "f1", "name": "Folder", "webUrl": "/"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"folderName": "Folder"})
        assert resp.status_code == 200

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(return_value={
            "success": False, "code": 409, "reason": "Conflict"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "F"})
        assert resp.status_code == 409

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_folder_in_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder", json={"name": "F"})
        assert resp.status_code == 500


class TestCreateNestedFolderFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(return_value={
            "success": True, "id": "f2", "name": "Sub", "webUrl": "/sub"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={"name": "Sub"})
        assert resp.status_code == 200

    def test_missing_name(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_nested_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/p1/subfolder", json={"name": "Sub"})
        assert resp.status_code == 500


class TestUpdateFolderFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "New"})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "No permission"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "N"})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.updateFolder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/folder/f1", json={"name": "N"})
        assert resp.status_code == 500


class TestDeleteFolderFullCoverage:
    def test_success_no_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "DELETE", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "DELETE", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_folder = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.delete("/api/v1/kb/kb1/folder/f1")
        assert resp.status_code == 500


class TestUploadRecordsToKbFullCoverage:
    def _files_body(self):
        return {"files": [{"record": {}, "fileRecord": {}, "filePath": "/a.txt", "lastModified": 100}]}

    def test_success_no_events(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_success_with_events(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "UPLOAD", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_no_files(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json={"files": []})
        assert resp.status_code == 400

    def test_missing_files_key(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json={})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 500

    def test_event_publish_fails(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.upload_records_to_kb = AsyncMock(return_value={
            "success": True, "eventData": {
                "payloads": [{"id": "r1"}], "eventType": "UPLOAD", "topic": "t"
            }
        })
        kafka.publish_event = AsyncMock(side_effect=Exception("kafka err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/upload", json=self._files_body())
        assert resp.status_code == 200


class TestUploadRecordsToFolderFullCoverage:
    def _files_body(self):
        return {"files": [{"record": {}, "fileRecord": {}, "filePath": "/a.txt", "lastModified": 100}]}

    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 200

    def test_no_files(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json={"files": []})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "KB not found"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.upload_records_to_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/folder/f1/upload", json=self._files_body())
        assert resp.status_code == 500


class TestGetKbChildrenFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(return_value={
            "success": True, "children": [], "counts": {"folders": 0, "records": 0}
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_kb_children = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/children")
        assert resp.status_code == 500


class TestGetFolderChildrenFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(return_value={
            "success": True, "children": []
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.get_folder_children = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/folder/f1/children")
        assert resp.status_code == 500


class TestCreateKbPermissionsFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(return_value={
            "success": True, "grantedCount": 1, "grantedUsers": ["u1"],
            "grantedTeams": [], "role": "READER", "kbId": "kb1", "details": {}
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "READER"
        })
        assert resp.status_code == 200

    def test_users_without_role(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"]})
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(return_value={
            "success": False, "code": 400, "reason": "Bad"
        })
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"teamIds": ["t1"]})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.create_kb_permissions = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.post("/api/v1/kb/kb1/permissions", json={"teamIds": ["t1"]})
        assert resp.status_code == 500


class TestUpdateKbPermissionFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(return_value={
            "success": True, "userIds": ["u1"], "teamIds": [],
            "newRole": "WRITER", "kbId": "kb1"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 200

    def test_missing_role(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={"userIds": ["u1"]})
        assert resp.status_code == 400

    def test_teams_rejected(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": [], "teamIds": ["t1"], "role": "READER"
        })
        assert resp.status_code == 400

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_kb_permission = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "role": "WRITER"
        })
        assert resp.status_code == 500


class TestRemoveKbPermissionFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(return_value={
            "success": True, "userIds": ["u1"], "teamIds": [], "kbId": "kb1"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Not owner"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.remove_kb_permission = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/permissions", json={
            "userIds": ["u1"], "teamIds": []
        })
        assert resp.status_code == 500


class TestListKbPermissionsFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(return_value={
            "success": True, "permissions": [], "kbId": "kb1", "totalCount": 0
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 200

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.list_kb_permissions = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.get("/api/v1/kb/kb1/permissions")
        assert resp.status_code == 500


class TestUpdateRecordFullCoverage:
    def test_success(self):
        app, kb_svc, kafka = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": True, "recordId": "r1",
            "updatedRecord": {"id": "r1", "name": "new"},
            "timestamp": 1234567890,
        })
        gp = app.state.graph_provider
        gp._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1", "kb_name": "KB"})
        gp.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        gp.get_user_kb_permission = AsyncMock(return_value="OWNER")
        gp.get_knowledge_base = AsyncMock(return_value={"id": "kb1", "name": "KB"})
        gp.get_knowledge_hub_parent_node = AsyncMock(return_value=None)

        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {"name": "new"}})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_service_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(return_value={
            "success": False, "code": 404, "reason": "Not found"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {}})
        assert resp.status_code == 404

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.update_record = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/record/r1", json={"updates": {}})
        assert resp.status_code == 500


class TestDeleteRecordsInKbFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(return_value={
            "success": True, "message": "Deleted", "deleteType": "bulk"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_kb = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 500


class TestDeleteRecordsInFolderFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_folder = AsyncMock(return_value={
            "success": True, "message": "Deleted", "deleteType": "bulk"
        })
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.delete_records_in_folder = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.request("DELETE", "/api/v1/kb/kb1/folder/f1/records", json={"recordIds": ["r1"]})
        assert resp.status_code == 500


class TestMoveRecordFullCoverage:
    def test_success(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 200

    def test_move_to_root(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={"success": True})
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": None})
        assert resp.status_code == 200

    def test_invalid_body(self):
        app, kb_svc, _ = _make_app()
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", content="bad", headers={"content-type": "application/json"})
        assert resp.status_code == 400

    def test_failure(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(return_value={
            "success": False, "code": 403, "reason": "Forbidden"
        })
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 403

    def test_unexpected_exception(self):
        app, kb_svc, _ = _make_app()
        kb_svc.move_record = AsyncMock(side_effect=RuntimeError("err"))
        client = TestClient(app)
        resp = client.put("/api/v1/kb/kb1/record/r1/move", json={"newParentId": "f1"})
        assert resp.status_code == 500


def test_router_only_calls_methods_the_kb_service_has() -> None:
    # The route tests hand the router a bare AsyncMock, which answers any method name, so a
    # route calling a method the real service lacks passes them and answers 500 when run.
    called = set(re.findall(r"\bkb_service\.(\w+)\(", inspect.getsource(kb_router_module)))
    assert len(called) >= 20, f"Only {len(called)} service calls were found; the pattern has stopped matching."
    missing = sorted(name for name in called if not hasattr(KnowledgeBaseService, name))
    assert not missing, f"kb_router.py calls methods KnowledgeBaseService does not have: {missing}"
