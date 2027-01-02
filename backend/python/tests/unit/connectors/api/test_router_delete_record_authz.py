"""DELETE /api/v1/records/{record_id} must be scoped to the caller's org and to
records the caller can access, must refuse records synced from a connector, and
must hold KB records additionally to the caller's role on the KB.

The route is driven end to end against a real Neo4jProvider whose I/O is
mocked, so the tests exercise the actual authorization decision rather than a
stubbed provider result.
"""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request

from app.config.constants.arangodb import CollectionNames
from app.connectors.api.router import (
    delete_record,
    get_graph_provider,
    get_kafka_service,
    router,
)
from app.core.org_context import OrgContext, bind
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.record_access import InMemoryRecordAccess

pytestmark = pytest.mark.usefixtures("hard_delete_by_default")  # these cover the hard delete

ORG_A = "org-A"
ORG_B = "org-B"
RECORD_ID = "rec-1"

CONNECTOR = {"connectorName": "DRIVE", "origin": "CONNECTOR"}
KB = {"connectorName": "KB", "origin": "UPLOAD"}


@pytest.fixture(autouse=True)
def _caller_org_bound() -> Iterator[None]:
    """The auth middleware binds the caller's verified org before the route runs; every request here is ORG_A's."""
    with bind(OrgContext(ORG_A, "user-a", "user", "jwt", "t")):
        yield


def _request(user_id: str = "user-a", org_id: str | None = ORG_A) -> MagicMock:
    user = {"userId": user_id, "orgId": org_id}
    req = MagicMock()
    req.state.user.get = lambda k, default=None: user.get(k, default)
    req.app.container.logger.return_value = MagicMock()
    # Platform settings never saved (soft delete off). A config service that cannot be read refuses the delete.
    req.app.container.config_service.return_value.get_config = AsyncMock(return_value={})
    return req


def _provider(
    record_org: str,
    kind: dict,
    kb_role: str | None = "OWNER",
    has_access: bool = True,
    access: InMemoryRecordAccess | None = None,
) -> Neo4jProvider:
    record = {
        "id": RECORD_ID,
        "orgId": record_org,
        "connectorId": "conn-1",
        "virtualRecordId": "vr-1",
        **kind,
    }

    async def get_document(
        key: str, collection: str, transaction: str | None = None, *, raise_on_error: bool = False
    ) -> dict | None:
        return dict(record) if collection == CollectionNames.RECORDS.value else None

    provider = Neo4jProvider(MagicMock(), MagicMock())
    provider.client = AsyncMock()
    provider.get_document = AsyncMock(side_effect=get_document)
    # The ACL world is the caller's org even when the stored record is not, so a cross-org case
    # reaches the provider's own org check with the access check open.
    access = (access or InMemoryRecordAccess()).user("user-a", ORG_A).record(RECORD_ID, ORG_A, **kind)
    if has_access:
        access.grant(RECORD_ID, user="user-a")
    access.serve(provider)
    provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb-1"})
    provider.get_user_by_user_id = AsyncMock(return_value={"id": "ukey-a"})
    provider.get_user_kb_permission = AsyncMock(return_value=kb_role)
    provider._delete_records_with_their_types = AsyncMock()
    provider._create_deleted_record_event_payload = AsyncMock(
        return_value={"recordId": RECORD_ID, "virtualRecordId": "vr-1"}
    )
    # An upload is deleted with what it contains, through the cascade.
    provider.delete_records_recursive = AsyncMock(
        return_value={
            "success": True,
            "successfully_deleted": 1,
            "eventData": {
                "eventType": "deleteRecord",
                "topic": "record-events",
                "payloads": [{"recordId": RECORD_ID, "virtualRecordId": "vr-1", **kind}],
            },
        }
    )
    return provider


def _assert_untouched(provider: Neo4jProvider, kafka: AsyncMock) -> None:
    provider.delete_records_recursive.assert_not_awaited()
    provider._delete_records_with_their_types.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "status"), [(CONNECTOR, 403), (KB, 404)], ids=["connector", "kb"])
async def test_cross_org_delete_is_refused_and_leaves_graph_and_vectors(kind: dict, status: int) -> None:
    # The access check is mocked open here; a synced record is refused before the provider's org check.
    provider = _provider(record_org=ORG_B, kind=kind, kb_role="OWNER")
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(org_id=ORG_A), provider, kafka)

    assert exc.value.status_code == status
    _assert_untouched(provider, kafka)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [CONNECTOR, KB], ids=["connector", "kb"])
async def test_same_org_user_without_access_gets_404(kind: dict) -> None:
    access = InMemoryRecordAccess()
    provider = _provider(record_org=ORG_A, kind=kind, kb_role="OWNER", has_access=False, access=access)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(user_id="user-a", org_id=ORG_A), provider, kafka)

    assert exc.value.status_code == 404
    _assert_untouched(provider, kafka)
    assert access.asked_about == [("user-a", ORG_A, RECORD_ID)]


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_role", ["READER", "COMMENTER", None])
async def test_kb_record_without_write_role_gets_403(kb_role: str | None) -> None:
    provider = _provider(record_org=ORG_A, kind=KB, kb_role=kb_role)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(org_id=ORG_A), provider, kafka)

    assert exc.value.status_code == 403
    _assert_untouched(provider, kafka)


@pytest.mark.asyncio
async def test_synced_record_is_refused_and_left_in_place() -> None:
    provider = _provider(record_org=ORG_A, kind=CONNECTOR)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(org_id=ORG_A), provider, kafka)

    assert exc.value.status_code == 403
    assert "source app" in exc.value.detail
    _assert_untouched(provider, kafka)


@pytest.mark.asyncio
async def test_access_result_without_record_details_is_refused() -> None:
    provider = _provider(record_org=ORG_A, kind=KB, kb_role="OWNER")
    # A details dict with no record is a provider shape no world seeded into the shared fake produces.
    provider.check_record_access_with_details = AsyncMock(return_value={"permissions": []})
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(org_id=ORG_A), provider, kafka)

    assert exc.value.status_code == 403
    _assert_untouched(provider, kafka)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [KB, {"connectorName": "KB", "origin": "CONNECTOR"}, {"connectorName": "DRIVE", "origin": "UPLOAD"}],
    ids=["kb", "kb-connector-name-only", "upload-origin-only"],
)
async def test_same_org_delete_removes_record_and_publishes_vector_cleanup(kind: dict) -> None:
    provider = _provider(record_org=ORG_A, kind=kind, kb_role="WRITER")
    kafka = AsyncMock()

    result = await delete_record(RECORD_ID, _request(org_id=ORG_A), provider, kafka)

    assert result["success"] is True
    provider.delete_records_recursive.assert_awaited_once()
    assert provider.delete_records_recursive.await_args.args == ([RECORD_ID], "conn-1")
    kafka.publish_event.assert_awaited_once()
    topic, event = kafka.publish_event.await_args.args
    assert topic == "record-events"
    assert event["eventType"] == "deleteRecord"


@pytest.mark.asyncio
async def test_missing_org_in_auth_state_is_rejected_before_touching_the_graph() -> None:
    provider = _provider(record_org=ORG_A, kind=CONNECTOR)
    kafka = AsyncMock()

    with pytest.raises(HTTPException) as exc:
        await delete_record(RECORD_ID, _request(org_id=None), provider, kafka)

    assert exc.value.status_code == 401
    _assert_untouched(provider, kafka)
    provider.get_document.assert_not_awaited()


async def _delete_over_http(provider: Neo4jProvider, kafka: AsyncMock, token: dict) -> httpx.Response:
    """The mounted route with its dependencies, called by a token of ``user-a`` with these claims."""
    [route] = [r for r in router.routes if getattr(r, "endpoint", None) is delete_record]
    app = FastAPI()
    app.container = _request().app.container
    app.state.graph_provider = provider
    app.dependency_overrides[get_graph_provider] = lambda: provider
    app.dependency_overrides[get_kafka_service] = lambda: kafka

    @app.middleware("http")
    async def _signed_in(request: Request, call_next):  # noqa: ANN202
        request.state.user = {"userId": "user-a", "orgId": ORG_A, **token}
        return await call_next(request)

    # Through the app, so the overrides above reach the route's dependencies.
    app.add_api_route(route.path, route.endpoint, methods=list(route.methods), dependencies=route.dependencies)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.delete(f"/api/v1/records/{RECORD_ID}")


@pytest.mark.asyncio
async def test_a_token_without_kb_delete_deletes_no_collection_file() -> None:
    provider = _provider(record_org=ORG_A, kind=KB, kb_role="WRITER")
    kafka = AsyncMock()

    response = await _delete_over_http(provider, kafka, {"isOAuth": True, "oauthScopes": ["connector:delete"]})

    assert response.status_code == 403
    assert response.json()["detail"] == "Insufficient scope. Required: kb:delete"
    _assert_untouched(provider, kafka)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token", [{"isOAuth": True, "oauthScopes": ["kb:delete"]}, {}], ids=["kb-delete-token", "session"]
)
async def test_a_kb_delete_token_or_a_session_deletes_a_collection_file(token: dict) -> None:
    provider = _provider(record_org=ORG_A, kind=KB, kb_role="WRITER")
    kafka = AsyncMock()

    response = await _delete_over_http(provider, kafka, token)

    assert response.status_code == 200
    provider.delete_records_recursive.assert_awaited_once()
