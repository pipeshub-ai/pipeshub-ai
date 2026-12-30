"""A store outage behind a route's catch-all is answered 503 + Retry-After; a bug of ours there stays the route's 500.

The real route runs with its collaborators stubbed. Whatever it raises is answered by an app carrying the real
``install_request_logging``, whose hand-over maps a raised 500 whose cause is retry-later (request_log.py). So each row
measures the status the client gets for one representative catch-all of each route family.
"""

import base64
import json
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.middlewares.request_log import install_request_logging
from app.core import org_context

OUTAGE = ConnectionError("store down")
BUG = KeyError("orgId")

Call = Callable[[BaseException, pytest.MonkeyPatch], Awaitable[object]]


async def _answer(call: Awaitable[object]) -> tuple[int, dict[str, str], object]:
    """The status, headers and body the client gets for a route call, through the real request layer."""
    try:
        result = await call
    except Exception as exc:
        raised = exc
    else:
        return 200, {}, result

    app = FastAPI()
    install_request_logging(app)

    @app.get("/probe")
    async def probe() -> None:
        raise raised

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/probe")
    try:
        body = response.json()
    except json.JSONDecodeError:
        body = response.text
    return response.status_code, dict(response.headers), body


def _raising(exc: BaseException) -> AsyncMock:
    return AsyncMock(side_effect=exc)


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "o1", "role": "admin"}
    request.json = AsyncMock(return_value={})
    request.scope = {}
    return request


async def _list_connectors(failure: BaseException, _: pytest.MonkeyPatch) -> object:
    from app.connectors.api import router

    request = _request()
    request.app.state.connector_registry.get_all_connector_instances = _raising(failure)
    return await router.get_connector_instances(
        request, scope=None, page=1, limit=20, search=None, is_authenticated=None, is_active=None, connector_type=None,
    )


async def _reindex(failure: BaseException, _: pytest.MonkeyPatch) -> object:
    from app.connectors.api import router

    request = _request()
    request.app.state.connector_registry.get_connector_instance = AsyncMock(
        return_value={"type": "Google Drive", "isActive": True, "name": "Drive"},
    )
    kafka = MagicMock()
    kafka.publish_event = _raising(failure)
    return await router.reindex_connector("c1", request, kafka)


async def _delete_connector(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.connectors.api import router

    request = _request()
    request.app.state.connector_registry.get_connector_instance_for_deletion = AsyncMock(
        return_value={"type": "Google Drive", "createdBy": "u1", "scope": "team", "status": "ACTIVE"},
    )
    monkeypatch.setattr(router, "check_beta_connector_access", AsyncMock())
    monkeypatch.setattr(router, "_validate_connector_deletion_permissions", MagicMock())
    graph = MagicMock()
    graph.check_connector_in_use = _raising(failure)
    return await router.delete_connector_instance("c1", request, graph)


async def _agent_templates(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import agent

    monkeypatch.setattr(agent, "get_services", _raising(failure))
    return await agent.get_agent_templates(_request())


async def _agent_versions(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import agent

    monkeypatch.setattr(agent, "_agent_access", _raising(failure))
    return await agent.list_agent_versions(_request(), "a1")


async def _record_access(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import records

    monkeypatch.setattr(records, "accessible_node_ids", _raising(failure))
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={})
    return await records._check_access(_request(), graph, "r1")


async def _read_thread(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import records

    request = _request()
    request.app.container.graph_provider = AsyncMock(return_value=MagicMock())
    request.app.container.blob_store = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(records, "_check_access", AsyncMock(return_value={"r1"}))
    monkeypatch.setattr(records, "_resolve_thread_record_group", _raising(failure))
    return await records.read_record_content(
        "r1", request, mode="thread", query=None, start_block=None, start_record=0, max_chars=8000, extract=False,
    )


async def _get_team(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    """``get_team`` raises its 500 inside ``except`` without ``from``: the implicit ``__context__`` is read too."""
    from app.api.routes import entity

    request = _request()
    graph = MagicMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "u1", "userId": "u1"})
    graph.get_team_with_users = _raising(failure)
    request.app.state.graph_provider = graph
    monkeypatch.setattr(entity, "_caller_is_an_administrator", AsyncMock(return_value=True))
    return await entity.get_team(request, "t1")


async def _grep(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import knowledge_search

    monkeypatch.setattr(knowledge_search, "_user", lambda _request: ("o1", "u1"))
    monkeypatch.setattr(knowledge_search, "check_pattern_match_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(knowledge_search, "_reachable_scope", _raising(failure))
    return await knowledge_search.grep(_request(), knowledge_search.GrepQuery(pattern="needle"), MagicMock(), MagicMock())


# ---- routes that had no catch-all, so an outage reached the request log's crash path (API1-P5a2) ----

GRANTOR = {"orgId": "o1", "userId": "u1"}  # the service token's claims


def _body(body: object) -> MagicMock:
    request = _request()
    request.json = AsyncMock(return_value=body)
    return request


async def _in_org(call: Awaitable[object]) -> object:
    """Awaits the route with the org its token binds (the routes read ``bound_org_id``/``current_org_id``)."""
    with org_context.for_org("o1", job="test"):
        return await call


def _stub_class(method: str, failure: BaseException) -> type:
    """A stand-in for an eraser or copier class whose ``method`` raises ``failure``."""
    return type("Stub", (), {"__init__": lambda self, *a, **k: None, method: _raising(failure)})


async def _upload(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "_upload_chat_attachments", _raising(failure))
    request = _request()
    # The route reads and checks its body before the catch-all: a malformed one is the caller's 400, not a failure.
    request.json = AsyncMock(return_value={"attachments": [
        {"fileName": "notes.txt", "mimeType": "text/plain", "size": 2, "contentBase64": base64.b64encode(b"hi").decode()},
    ]})
    return await chatbot.upload_chat_attachments(request, MagicMock(), MagicMock())


async def _share_attachments(failure: BaseException, monkeypatch: pytest.MonkeyPatch, *, grant: bool = True) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "_grantor_chat_attachments", AsyncMock(return_value=["r1"]))
    monkeypatch.setattr(chatbot, "_grant_reader_permissions" if grant else "_revoke_reader_permissions", _raising(failure))
    route = chatbot.grant_attachment_permissions if grant else chatbot.revoke_attachment_permissions
    return await route(_body({"userIds": ["u2"], "recordIds": ["r1"]}), MagicMock(), GRANTOR)


async def _unshare_attachments(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    return await _share_attachments(failure, monkeypatch, grant=False)


async def _share_artifacts(failure: BaseException, monkeypatch: pytest.MonkeyPatch, *, grant: bool = True) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "_get_artifact_record_ids_for_conversation", _raising(failure))
    route = chatbot.grant_artifact_permissions if grant else chatbot.revoke_artifact_permissions
    return await route(_body({"conversationId": "c1", "userIds": ["u2"]}), MagicMock(), GRANTOR)


async def _unshare_artifacts(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    return await _share_artifacts(failure, monkeypatch, grant=False)


async def _erase_artifacts(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock())
    monkeypatch.setattr(chatbot, "ArtifactEraser", _stub_class("collect_discarded", failure))
    return await _in_org(chatbot.erase_artifacts(_body({"discardedBefore": 1}), MagicMock(), MagicMock(), GRANTOR))


async def _erase_org(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock())
    monkeypatch.setattr(chatbot, "erase_org_page", _raising(failure))
    return await _in_org(chatbot.erase_org(_body({}), MagicMock(), MagicMock(), GRANTOR))


async def _mark_sent(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "mark_sent", _raising(failure))
    return await _in_org(chatbot.mark_attachments_sent(_body({"recordIds": ["r1"]}), MagicMock(), GRANTOR))


async def _list_unsent(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "list_unsent", _raising(failure))
    return await _in_org(chatbot.list_unsent_attachments(_body({"before": 1, "limit": 10}), MagicMock(), GRANTOR))


async def _erase_attachments(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock())
    monkeypatch.setattr(chatbot, "AttachmentEraser", _stub_class("erase", failure))
    body = {"attachments": [{"recordId": "r1", "ownerId": "u1"}]}
    return await _in_org(chatbot.erase_attachments(_body(body), MagicMock(), MagicMock(), GRANTOR))


async def _delete_attachment(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    """The caller's own attachment, found: its erase raises (a real graph outage answers 404 earlier, see the PR)."""
    from app.api.routes import chatbot
    from app.config.constants.arangodb import Connectors

    monkeypatch.setattr(chatbot, "_attachment_caller", AsyncMock(return_value=("o1", "uk1", False)))
    monkeypatch.setattr(chatbot, "is_chat_attachment", lambda *_: True)
    monkeypatch.setattr(chatbot, "_owned_chat_attachments", AsyncMock(return_value=["r1"]))
    monkeypatch.setattr(chatbot, "NodeCarriedLookup", MagicMock(return_value=AsyncMock(return_value=set())))  # no message carries it
    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock())
    monkeypatch.setattr(chatbot, "AttachmentEraser", _stub_class("erase_record", failure))
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "r1", "connectorName": Connectors.ATTACHMENTS.value})
    return await chatbot.delete_chat_attachment("r1", _request(), graph, MagicMock())


async def _copy_artifacts(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    from app.api.routes import chatbot

    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock())
    monkeypatch.setattr(chatbot, "ArtifactRegistryService", MagicMock())
    monkeypatch.setattr(chatbot, "ArtifactCopier", _stub_class("copy", failure))
    body = {"fromConversationId": "c1", "toConversationId": "c2", "artifacts": [{"artifactId": "a1"}]}
    return await chatbot.copy_artifacts(_body(body), MagicMock(), MagicMock(), GRANTOR)


async def _vector_store_job(failure: BaseException, monkeypatch: pytest.MonkeyPatch, *, cleanup: bool = True,
                            lock_failure: BaseException | None = None) -> object:
    """The job lock is taken, then the org's apps are listed from the graph: that listing raises ``failure``."""
    from app.connectors.api import router

    lock = AsyncMock(side_effect=lock_failure) if lock_failure else AsyncMock(return_value=(MagicMock(), MagicMock()))
    monkeypatch.setattr(router, "acquire_rebuild_lock", lock)
    monkeypatch.setattr(router, "release_rebuild_lock", AsyncMock())
    monkeypatch.setattr(router, "get_cleanup_phase", AsyncMock(return_value=None))
    monkeypatch.setattr(router, "list_rebuild_apps", _raising(failure))
    route = router.cleanup_vector_store if cleanup else router.reindex_vector_store
    return await route(_request(), MagicMock())


async def _vector_store_reindex(failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> object:
    return await _vector_store_job(failure, monkeypatch, cleanup=False)


def _connector_admin(registry_read: AsyncMock) -> tuple[MagicMock, MagicMock]:
    """An admin's request and a graph holding the connector's app document; ``registry_read`` is the registry's check."""
    request = _request()
    request.app.state.connector_registry.get_connector_instance = registry_read
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"_key": "c1", "orgId": "o1"})
    return request, graph


async def _permission_status(failure: BaseException, _: pytest.MonkeyPatch) -> object:
    from app.connectors.api import router

    request, graph = _connector_admin(_raising(failure))
    return await _in_org(router.get_permission_status("c1", request, graph))


async def _permission_filter(failure: BaseException, _: pytest.MonkeyPatch) -> object:
    """The mode is written to the app document: that write raises."""
    from app.connectors.api import router

    request, graph = _connector_admin(AsyncMock(return_value={"_key": "c1"}))
    graph.update_node = _raising(failure)
    body = router.PermissionFilterRequest(mode="legacy")
    return await _in_org(router.set_permission_filter("c1", body, request, graph))


# (route call, a phrase of its catch-all's detail)
ROUTES: dict[str, tuple[Call, str]] = {
    "connectors list": (_list_connectors, "load your connectors"),
    "connector reindex, event bus down": (_reindex, "start reindexing this connector"),
    "connector delete, in-use check": (_delete_connector, "Unable to verify"),
    "agent templates (_route_failure)": (_agent_templates, "load agent templates"),
    "agent versions": (_agent_versions, "load this agent's versions"),
    "record access check": (_record_access, "Failed to check record access"),
    "record thread read": (_read_thread, "Failed to read the thread"),
    "team read (implicit chain)": (_get_team, "Failed to fetch team"),
    "grep": (_grep, "run this search"),
    "chat upload": (_upload, "attach these files"),
    "chat attachments share": (_share_attachments, "couldn't share these attachments"),
    "chat attachments unshare": (_unshare_attachments, "unshare these attachments"),
    "chat artifacts share": (_share_artifacts, "couldn't share this conversation's artifacts"),
    "chat artifacts unshare": (_unshare_artifacts, "unshare this conversation's artifacts"),
    "chat artifacts erase": (_erase_artifacts, "erase these artifacts"),
    "chat org erase": (_erase_org, "erase this organization's chat data"),
    "chat uploads sent": (_mark_sent, "mark these uploads as sent"),
    "chat uploads unsent": (_list_unsent, "list the uploads waiting for a message"),
    "chat attachments erase": (_erase_attachments, "erase these attachments"),
    "chat attachment delete": (_delete_attachment, "remove this attachment"),
    "vector-store cleanup": (_vector_store_job, "start the search index cleanup"),
    "vector-store reindex": (_vector_store_reindex, "start the search index rebuild"),
    "connector permission status": (_permission_status, "load this connector's permission status"),
    "connector permission filter": (_permission_filter, "change this connector's permission filter"),
}


@pytest.mark.parametrize("row", sorted(ROUTES))
@pytest.mark.parametrize("outage", [OUTAGE, TimeoutError()], ids=["connection", "timeout"])
async def test_an_outage_behind_the_catch_all_is_answered_503_with_the_routes_detail(
        row: str, outage: BaseException, monkeypatch: pytest.MonkeyPatch) -> None:
    call, detail = ROUTES[row]

    status, headers, body = await _answer(call(outage, monkeypatch))

    assert (status, headers.get("retry-after")) == (503, "5"), body
    assert detail in str(body)


@pytest.mark.parametrize("row", sorted(ROUTES))
async def test_a_bug_behind_the_same_catch_all_stays_its_500(row: str, monkeypatch: pytest.MonkeyPatch) -> None:
    call, detail = ROUTES[row]

    status, headers, body = await _answer(call(BUG, monkeypatch))

    assert status == 500, body
    assert "retry-after" not in headers
    assert detail in str(body), f"the bug reached another branch: {body!r}"


async def test_the_kafka_clients_own_error_behind_reindex_is_answered_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """aiokafka's error derives from neither ``ConnectionError`` nor ``TimeoutError``: the classifier names it."""
    from aiokafka.errors import KafkaConnectionError

    status, headers, body = await _answer(_reindex(KafkaConnectionError("broker down"), monkeypatch))

    assert (status, headers.get("retry-after")) == (503, "5"), body
    assert "start reindexing this connector" in str(body)


@pytest.mark.parametrize("failure", [OUTAGE, TimeoutError(), BUG], ids=["connection", "timeout", "bug"])
async def test_a_failed_artifact_copy_stays_500_since_a_retry_would_answer_a_partial_copy_as_made(
        failure: BaseException, monkeypatch: pytest.MonkeyPatch) -> None:
    status, headers, body = await _answer(_copy_artifacts(failure, monkeypatch))

    assert status == 500, body
    assert "retry-after" not in headers
    assert "copy these artifacts" in str(body)


@pytest.mark.parametrize("cleanup", [True, False], ids=["cleanup", "reindex"])
async def test_a_vector_store_job_whose_app_listing_fails_releases_its_lock(
        cleanup: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Why a 503 is honest there: the retry it invites finds the lock free, not a 409 until the lock's TTL."""
    from app.connectors.api import router

    status, _, _ = await _answer(_vector_store_job(OUTAGE, monkeypatch, cleanup=cleanup))

    assert status == 503
    router.release_rebuild_lock.assert_awaited_once()


@pytest.mark.parametrize("cleanup", [True, False], ids=["cleanup", "reindex"])
async def test_a_busy_vector_store_job_keeps_its_409(cleanup: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.services.vector_store_rebuild import VectorStoreRebuildBusyError

    busy = VectorStoreRebuildBusyError("A search index cleanup is already running.")
    status, _, body = await _answer(_vector_store_job(OUTAGE, monkeypatch, cleanup=cleanup, lock_failure=busy))

    assert (status, body) == (409, {"detail": "A search index cleanup is already running."})


async def test_an_upload_whose_graph_write_fails_purges_the_stored_file_and_is_answered_503(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Why a 503 is honest there: the retry it invites stores the file again, and nothing keeps the first copy."""
    from app.api.routes import chatbot

    blob = AsyncMock()
    blob.save_binary_to_storage = AsyncMock(return_value=("stored-1", None))
    monkeypatch.setattr(chatbot, "BlobStorage", MagicMock(return_value=blob))
    monkeypatch.setattr(chatbot, "GraphDBTransformer", MagicMock())
    monkeypatch.setattr(chatbot, "uploads_tracked", AsyncMock(return_value=False))
    monkeypatch.setattr(chatbot, "_build_text_blocks", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(chatbot, "write_attachment_graph", _raising(OUTAGE))
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
    text = b"hello"
    upload = {"fileName": "notes.txt", "mimeType": "text/plain", "size": len(text),
              "contentBase64": base64.b64encode(text).decode()}

    status, headers, body = await _answer(
        chatbot.upload_chat_attachments(_body({"attachments": [upload]}), graph, AsyncMock()))

    assert (status, headers.get("retry-after")) == (503, "5"), body
    assert "attach these files" in str(body)
    blob.purge_document.assert_awaited_once_with("o1", "stored-1")
