"""MEM-V2-CIT-3b: Node's internal route to the citation verifier. The org is the service token's; a source that cannot be
read is a result, not a failed request; a fault of ours is a 503 with no partial answer."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.middlewares.auth import AuthRejected
from app.api.routes import citation_verification as route
from app.api.routes.citation_verification import (
    MAX_CITATIONS_PER_REQUEST,
    VerifyRequest,
    verify,
)
from tests.support.bound_org import authed
from tests.support.log_capture import failure_line


class _Graph:
    def __init__(self, nodes: dict[str, dict[str, Any]], *, failing: bool = False) -> None:
        self.nodes, self.failing = nodes, failing

    async def get_document(self, key: str, collection: str, *_: object, raise_on_error: bool = False) -> dict | None:
        assert raise_on_error
        if self.failing:
            raise ConnectionError("graph down")
        return self.nodes.get(key)


class _Reader:
    def __init__(self, stored: dict[str, dict[str, Any]]) -> None:
        self.stored = stored

    async def read_record(self, vrid: str, org_id: str, **_: object) -> dict | None:
        return self.stored.get(vrid)


def _node(org: str) -> dict[str, Any]:
    return {"orgId": org, "indexingStatus": "COMPLETED", "virtualRecordId": "v1", "connectorName": "GMAIL"}


STORED = {"v1": {"block_containers": {"blocks": [{"id": "b1", "type": "text", "data": "The sky is blue.", "content_hash": "h1"}]}}}
CITATION = {"citationId": "c1", "recordId": "r1", "blockId": "b1", "quote": {"exact": "The sky is blue."}}


async def _call(citations: list[dict[str, Any]], graph: _Graph, claims: dict[str, Any]) -> dict[str, Any]:
    with patch.object(route, "record_artifact_reader", lambda _blob: _Reader(STORED)):
        return await authed(verify)(
            VerifyRequest(citations=citations), claims=claims, graph=graph,  # type: ignore[arg-type]
            retrieval=SimpleNamespace(blob_store=object()),  # type: ignore[arg-type]
        )


async def test_the_tokens_org_is_the_one_checked_another_orgs_record_is_gone_to_it() -> None:
    mine = await _call([CITATION], _Graph({"r1": _node("org-1")}), {"orgId": "org-1"})
    assert [(r["citationId"], r["status"]) for r in mine["results"]] == [("c1", "verified")]
    theirs = await _call([CITATION], _Graph({"r1": _node("org-2")}), {"orgId": "org-1"})
    assert [(r["citationId"], r["status"]) for r in theirs["results"]] == [("c1", "source_gone")]


async def test_a_source_that_cannot_be_read_is_an_unreachable_result_not_a_failed_request() -> None:
    answer = await _call([CITATION], _Graph({}, failing=True), {"orgId": "org-1"})
    assert [(r["citationId"], r["status"]) for r in answer["results"]] == [("c1", "unreachable")]


async def test_a_fault_of_ours_is_a_503_with_one_text_free_line(caplog: pytest.LogCaptureFixture) -> None:
    detail = "-".join(("secret", "detail"))  # built here, so no stack line spells it

    async def broken(*_: object, **__: object) -> list:
        raise RuntimeError(detail)

    with patch.object(route, "verify_citations", broken), caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as failed:
        await _call([CITATION], _Graph({"r1": _node("org-1")}), {"orgId": "org-1"})
    assert failed.value.status_code == 503
    failure_line(caplog.records, "citation_verify.request_failed", "internal", logging.ERROR, detail)


async def test_a_token_without_an_org_is_refused() -> None:
    with pytest.raises(AuthRejected) as refused:
        await _call([CITATION], _Graph({"r1": _node("org-1")}), {})
    assert refused.value.status_code == 401


def test_a_request_holds_at_most_the_bound() -> None:
    VerifyRequest(citations=[CITATION] * MAX_CITATIONS_PER_REQUEST)
    with pytest.raises(ValidationError):
        VerifyRequest(citations=[CITATION] * (MAX_CITATIONS_PER_REQUEST + 1))
