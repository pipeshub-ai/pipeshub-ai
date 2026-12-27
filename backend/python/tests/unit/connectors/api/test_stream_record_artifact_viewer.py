"""`GET /api/v1/stream/record/{id}` on an artifact (SS0, AV-11, AV-12).

Sharing a conversation used to give every reader a READER edge on every
artifact in it, and this route served the bytes to any edge holder. An artifact
now streams to its owner, or to a reader whose access to its sources is
established by its provenance; a READER edge alone is not enough.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import Response

from app.config.constants.arangodb import Connectors
from app.models.entities import RecordType
from tests.support.record_access import InMemoryRecordAccess
from tests.unit.services.artifact_registry.fakes import stored_provenance

pytestmark = pytest.mark.asyncio


def _record(record_type: RecordType = RecordType.ARTIFACT) -> SimpleNamespace:
    return SimpleNamespace(
        id="art-1",
        org_id="org-1",
        record_name="report.pdf",
        record_type=record_type,
        mime_type="application/pdf",
        connector_name=Connectors.CODING_SANDBOX if record_type == RecordType.ARTIFACT else Connectors.GOOGLE_DRIVE,
        connector_id="conn-1",
        external_record_id="ext-1",
    )


def _request(user_id: str) -> MagicMock:
    req = MagicMock()
    user = {"userId": user_id, "orgId": "org-1", "role": "member"}
    req.state.user.get = lambda key, default=None: user.get(key, default)
    return req


def _graph(
    record: SimpleNamespace, edges: dict[tuple[str, str], str], *, provenance: str | None = None,
) -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value={"_key": "org-1"})
    gp.get_record_by_id = AsyncMock(return_value=record)
    # Every org member passes the record check, so only the artifact's own rule can refuse the viewer.
    access = InMemoryRecordAccess().user("owner", "org-1").user("viewer", "org-1").record(record.id, "org-1")
    access.grant(record.id, org="org-1").serve(gp)
    gp.get_user_by_user_id = AsyncMock(side_effect=lambda user_id, **_: {"_key": f"key-{user_id}"})

    async def get_edge(**kw: str) -> dict[str, str] | None:
        role = edges.get((kw["from_id"], kw["to_id"]))
        return {"role": role} if role else None

    gp.get_edge = AsyncMock(side_effect=get_edge)
    gp.get_typed_records_batch = AsyncMock(side_effect=lambda ids, **_: {rid: record for rid in ids if rid == record.id})
    gp.get_nodes_by_field_in = AsyncMock(return_value=[{"id": record.id, "provenance": provenance}])
    return gp


async def _stream(user_id: str, gp: AsyncMock) -> Any:  # noqa: ANN401 - the route's response
    from app.connectors.api.router import stream_record

    with patch(
        "app.connectors.api.router._resolve_record_content_response",
        AsyncMock(return_value=Response(content=b"bytes")),
    ), patch("app.modules.demo_data.access.is_hidden_demo_record", AsyncMock(return_value=False)):
        return await stream_record(
            _request(user_id), "art-1", convertTo=None, version=None, graph_provider=gp, config_service=AsyncMock()
        )


async def test_a_reader_edge_alone_does_not_stream_an_artifact() -> None:
    """AV-11: before SS0 this answered 200 with the bytes."""
    gp = _graph(_record(), {("key-owner", "art-1"): "OWNER", ("key-viewer", "art-1"): "READER"})

    with pytest.raises(HTTPException) as refused:
        await _stream("viewer", gp)

    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")


async def test_the_owner_streams_their_artifact() -> None:
    """AV-12."""
    gp = _graph(_record(), {("key-owner", "art-1"): "OWNER"})
    assert (await _stream("owner", gp)).body == b"bytes"


async def test_a_reader_streams_when_provenance_allows() -> None:
    """AV-12: provenance known and every source readable by the reader."""
    gp = _graph(_record(), {("key-viewer", "art-1"): "READER"}, provenance=stored_provenance([]))
    assert (await _stream("viewer", gp)).body == b"bytes"


async def test_a_publication_opens_no_artifact() -> None:
    """A chat's file is in no collection: once its own check has refused it, no other is asked."""
    gp = _graph(_record(), {("key-viewer", "art-1"): "READER"})
    published = AsyncMock(return_value=None)
    with patch("app.connectors.api.router._publication_raw_read", published), pytest.raises(HTTPException) as refused:
        await _stream("viewer", gp)
    assert refused.value.status_code == 404
    published.assert_not_awaited()


async def test_a_record_that_is_not_an_artifact_is_unchanged() -> None:
    """AV-12: no provenance check for connector records."""
    gp = _graph(_record(RecordType.FILE), {})
    assert (await _stream("viewer", gp)).body == b"bytes"
    gp.get_edge.assert_not_awaited()


async def _mint(user_id: str, gp: AsyncMock) -> Any:  # noqa: ANN401 - the route's response
    from app.connectors.api.router import get_signed_url

    handler = MagicMock(get_signed_url=AsyncMock(return_value="https://files.example/x"))
    with patch("app.connectors.api.router.refuse_outside_connection", AsyncMock()):
        return await get_signed_url(
            _request(user_id), "org-1", user_id, "drive", "art-1", signed_url_handler=handler, graph_provider=gp)


async def _follow(user_id: str, gp: AsyncMock) -> Any:  # noqa: ANN401 - the route's response
    from app.connectors.api.router import download_file

    handler = MagicMock(validate_token=MagicMock(
        return_value=SimpleNamespace(user_id=user_id, record_id="art-1", additional_claims={"org_id": "org-1"})))
    return await download_file(
        _request(user_id), "org-1", "art-1", "drive", "tok", signed_url_handler=handler, graph_provider=gp)


@pytest.mark.parametrize("route", [_mint, _follow])
async def test_a_reader_edge_alone_opens_no_link_to_an_artifact(route: Any) -> None:  # noqa: ANN401
    """A signed link answers as the stream does: minting it and following it are both refused."""
    gp = _graph(_record(), {("key-owner", "art-1"): "OWNER", ("key-viewer", "art-1"): "READER"})
    with pytest.raises(HTTPException) as refused:
        await route("viewer", gp)
    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")


@pytest.mark.parametrize("route", [_mint, _follow])
@pytest.mark.parametrize(("reader", "role"), [("viewer", "READER"), ("owner", "OWNER")])
async def test_a_link_is_refused_while_the_version_it_serves_is_closed(route: Any, reader: str, role: str) -> None:  # noqa: ANN401
    """A link serves the current version. An older one that is open doesn't open it, for its owner either."""
    record = _record()
    record.version = 2
    gp = _graph(record, {(f"key-{reader}", "art-1"): role}, provenance=stored_provenance([], ["closed-1"]))
    with patch("app.connectors.api.router._resolve_record_content_response", AsyncMock()) as serve, \
            patch("app.harness.knowledge.service.KnowledgePublications.disclosed", AsyncMock(return_value=set())), \
            pytest.raises(HTTPException) as refused:
        await route(reader, gp)
    assert (refused.value.status_code, refused.value.detail) == (404, "Record not found")
    serve.assert_not_awaited()


async def test_a_followed_link_serves_the_version_it_was_checked_for() -> None:
    record = _record()
    record.version = 2
    gp = _graph(record, {("key-viewer", "art-1"): "READER"}, provenance=stored_provenance(["closed-1"], []))
    gp.get_document = AsyncMock(return_value={"_key": "conn-1", "type": "Coding sandbox"})
    with patch("app.connectors.api.router._resolve_record_content_response", AsyncMock(return_value=Response())) as serve, \
            patch("app.connectors.api.router.refuse_hidden_demo_record", AsyncMock()):
        await _follow("viewer", gp)
    assert serve.await_args is not None and serve.await_args.kwargs["version"] == 2


async def test_the_owner_still_gets_a_link_to_their_artifact() -> None:
    gp = _graph(_record(), {("key-owner", "art-1"): "OWNER"})
    assert await _mint("owner", gp) == {"signedUrl": "https://files.example/x"}
