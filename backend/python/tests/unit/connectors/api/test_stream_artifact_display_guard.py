"""User-facing stream hides STAGING / temporary / TOOL_RESULT artifacts."""

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors, OriginTypes
from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.api.router import (
    _authorize_link_read,
    _authorize_record_read,
    download_file,
    get_signed_url,
    stream_record,
    stream_record_internal,
)
from app.models.entities import (
    ArtifactRecord,
    ArtifactType,
    ArtifactVisibility,
    LifecycleStatus,
    RecordType,
)
from tests.support.record_access import InMemoryRecordAccess


def _artifact_record(**overrides) -> ArtifactRecord:
    defaults = dict(
        id="art-1",
        org_id="org-1",
        record_name="chart.png",
        record_type=RecordType.ARTIFACT,
        external_record_id="doc-1",
        mime_type="image/png",
        version=1,
        origin=OriginTypes.UPLOAD,
        connector_name=Connectors.CODING_SANDBOX,
        connector_id="c1",
        artifact_type=ArtifactType.CHART,
        visibility=ArtifactVisibility.VISIBLE,
        is_temporary=False,
    )
    defaults.update(overrides)
    return ArtifactRecord(**defaults)


def _request():
    req = MagicMock()
    req.state.user = {"userId": "u1", "orgId": "org-1", "role": "member"}
    req.app.container = MagicMock()
    return req


async def _call_stream(record, graph_provider):
    return await stream_record(
        _request(),
        record.id,
        convertTo=None,
        version=None,
        graph_provider=graph_provider,
        config_service=AsyncMock(),
    )


def _graph_with_record(record):
    # u1 streams its own chart: the owner always may (SS0); anyone else needs its provenance.
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"_key": "org-1"})
    gp.get_record_by_id = AsyncMock(return_value=record)
    gp.get_user_by_user_id = AsyncMock(return_value={"_key": "u1-key", "userId": "u1"})
    gp.get_edge = AsyncMock(return_value={"role": "OWNER"})
    InMemoryRecordAccess().readable("u1", "org-1", record.id, connectorId="c1").serve(gp)
    return gp


@pytest.mark.asyncio
async def test_user_stream_staging_returns_404():
    with pytest.raises(HTTPException) as exc:
        await _call_stream(
            _artifact_record(visibility=ArtifactVisibility.STAGING),
            _graph_with_record(_artifact_record(visibility=ArtifactVisibility.STAGING)),
        )
    assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value


@pytest.mark.asyncio
async def test_user_stream_tool_result_returns_404():
    record = _artifact_record(artifact_type=ArtifactType.TOOL_RESULT)
    with pytest.raises(HTTPException) as exc:
        await _call_stream(record, _graph_with_record(record))
    assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value


@pytest.mark.asyncio
async def test_user_stream_temporary_returns_404():
    record = _artifact_record(is_temporary=True)
    with pytest.raises(HTTPException) as exc:
        await _call_stream(record, _graph_with_record(record))
    assert exc.value.status_code == HttpStatusCode.NOT_FOUND.value


@pytest.mark.asyncio
async def test_user_stream_visible_artifact_continues():
    record = _artifact_record()
    gp = _graph_with_record(record)
    with patch("app.connectors.api.router._resolve_record_content_response", new_callable=AsyncMock) as resolve:
        resolve.return_value = SimpleNamespace(status_code=200)
        result = await _call_stream(record, gp)
        resolve.assert_awaited_once()
        assert result is resolve.return_value


@pytest.mark.asyncio
async def test_user_stream_non_artifact_skips_display_policy():
    record = SimpleNamespace(
        id="rec-1",
        org_id="org-1",
        record_type=RecordType.FILE,
        connector_id="c1",
        connector_name="DRIVE",
    )
    gp = _graph_with_record(record)
    with patch("app.connectors.api.router._resolve_record_content_response", new_callable=AsyncMock) as resolve:
        resolve.return_value = SimpleNamespace(status_code=200)
        await _call_stream(record, gp)
        resolve.assert_awaited_once()


def test_internal_stream_source_does_not_apply_display_policy():
    """STAGING artifacts remain readable on the agent-internal path."""
    # The user-facing gate is shared by the stream and the download link.
    assert "_authorize_record_read(" in inspect.getsource(stream_record)
    assert "_refuse_artifact_not_served(" in inspect.getsource(_authorize_record_read)
    assert "_refuse_artifact_not_served(" in inspect.getsource(_authorize_link_read)
    assert "_refuse_artifact_not_served(" not in inspect.getsource(stream_record_internal)
    assert "ArtifactDisplayPolicy" not in inspect.getsource(stream_record_internal)
    assert "_authorize_record_read(" not in inspect.getsource(stream_record_internal)


@pytest.mark.asyncio
async def test_user_stream_of_an_artifact_whose_source_was_deleted_is_gone_and_reads_no_bytes() -> None:
    from app.models.entities import LifecycleStatus

    record = _artifact_record(lifecycle_status=LifecycleStatus.SOURCE_REMOVED)
    with patch("app.connectors.api.router._resolve_record_content_response", new_callable=AsyncMock) as resolve:
        with pytest.raises(HTTPException) as exc:
            await _call_stream(record, _graph_with_record(record))
        resolve.assert_not_awaited()
    assert exc.value.status_code == HttpStatusCode.GONE.value
    assert exc.value.detail["code"] == "ARTIFACT_SOURCE_REMOVED"


async def _mint(record: ArtifactRecord, graph_provider: AsyncMock) -> object:
    handler = MagicMock(get_signed_url=AsyncMock(return_value="https://files.example/x"))
    with patch("app.connectors.api.router.refuse_outside_connection", AsyncMock()):
        return await get_signed_url(
            _request(), "org-1", "u1", "drive", record.id, signed_url_handler=handler, graph_provider=graph_provider)


async def _follow(record: ArtifactRecord, graph_provider: AsyncMock) -> object:
    token = SimpleNamespace(user_id="u1", record_id=record.id, additional_claims={"org_id": "org-1"})
    return await download_file(
        _request(), "org-1", record.id, "drive", "tok",
        signed_url_handler=MagicMock(validate_token=MagicMock(return_value=token)), graph_provider=graph_provider)


@pytest.mark.parametrize("route", [_mint, _follow])
@pytest.mark.parametrize(("over", "status"), [
    ({"visibility": ArtifactVisibility.STAGING}, 404), ({"is_temporary": True}, 404),
    ({"lifecycle_status": LifecycleStatus.SOURCE_REMOVED}, 410),
])
async def test_a_signed_link_opens_no_artifact_the_stream_does_not_serve(route, over: dict, status: int) -> None:  # noqa: ANN001
    record = _artifact_record(**over)
    graph = AsyncMock()
    graph.get_record_by_id = AsyncMock(return_value=record)
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
    graph.get_edge = AsyncMock(return_value={"role": "OWNER"})
    InMemoryRecordAccess().user("u1", "org-1").record(record.id, "org-1").grant(record.id, user="u1", role="OWNER").serve(graph)
    with pytest.raises(HTTPException) as refused:
        await route(record, graph)
    assert refused.value.status_code == status
