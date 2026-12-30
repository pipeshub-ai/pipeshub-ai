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

    async def lookup_many(self, vrids: list[str]) -> dict[str, dict[str, Any]]:
        return {}  # no stored revision recorded: the graph node alone binds the blocks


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


async def test_a_malformed_entry_costs_only_its_own_result() -> None:
    entries = ["not a citation", 5, None, {"citationId": "bad", "recordId": 7}, CITATION]
    answer = await _call(entries, _Graph({"r1": _node("org-1")}), {"orgId": "org-1"})
    assert [(r["citationId"], r["status"]) for r in answer["results"]] == [("bad", "unverifiable"), ("c1", "verified")]


def test_the_bound_is_the_one_the_node_client_batches_by() -> None:
    """Node splits a set into requests of `CITATIONS_PER_REQUEST`; a larger batch would be refused whole."""
    import re
    from pathlib import Path

    client = Path(__file__).resolve().parents[5] / "nodejs/apps/src/modules/enterprise_search/adapters/query-citation-verifier.ts"
    node_bound = re.search(r"export const CITATIONS_PER_REQUEST = (\d+);", client.read_text(encoding="utf-8"))
    assert node_bound is not None
    assert int(node_bound.group(1)) == MAX_CITATIONS_PER_REQUEST


def test_the_route_is_mounted_only_with_the_harness_switched_on() -> None:
    """ADR-OPS-06: switched off, no harness route exists. The include sits under the switch's `if` in query_main."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[4] / "app/query_main.py").read_text(encoding="utf-8"))
    guarded: list[bool] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and "AGENT_HARNESS_WORKER_ENABLED" in ast.unparse(node.test):
            guarded += ["citation_verification_router" in ast.unparse(stmt) for stmt in node.body]
    mounts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and "citation_verification_router" in ast.unparse(n)
              and ast.unparse(n.func).endswith("include_router")]
    assert len(mounts) == 1 and any(guarded)


# -- MEM-V2-CIT-5: the backfill's block references ---------------------------------------------------------------------

LEGACY = {"citationId": "c1", "recordId": "r1", "blockNum": [1], "blockType": "text", "blockText": "The sky is blue."}
STORED_AT = {"v1": {"block_containers": {"blocks": [
    {"id": "b1", "index": 0, "type": "text", "data": "The sky is blue.", "content_hash": "a" * 64},
]}}}


async def _locate(citations: list[dict[str, Any]], graph: _Graph, claims: dict[str, Any]) -> dict[str, Any]:
    with patch.object(route, "record_artifact_reader", lambda _blob: _Reader(STORED_AT)):
        return await authed(route.locate)(
            VerifyRequest(citations=citations), claims=claims, graph=graph,  # type: ignore[arg-type]
            retrieval=SimpleNamespace(blob_store=object()),  # type: ignore[arg-type]
        )


async def test_cit5_locate_reads_the_tokens_org_only() -> None:
    mine = await _locate([LEGACY], _Graph({"r1": _node("org-1")}), {"orgId": "org-1"})
    assert [(f["citationId"], f["blockId"]) for f in mine["found"]] == [("c1", "b1")]
    assert mine["found"][0]["blockHash"].startswith("sha256-")
    theirs = await _locate([LEGACY], _Graph({"r1": _node("org-2")}), {"orgId": "org-1"})
    assert theirs == {"found": []}


async def test_cit5_a_read_that_fails_is_a_503_with_one_text_free_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as failed:
        await _locate([LEGACY], _Graph({}, failing=True), {"orgId": "org-1"})
    assert failed.value.status_code == 503
    failure_line(caplog.records, "citation_backfill.request_failed", "unavailable", logging.WARNING, "graph down")


async def test_cit5_locate_refuses_a_token_without_an_org() -> None:
    with pytest.raises(AuthRejected):
        await _locate([LEGACY], _Graph({"r1": _node("org-1")}), {})
