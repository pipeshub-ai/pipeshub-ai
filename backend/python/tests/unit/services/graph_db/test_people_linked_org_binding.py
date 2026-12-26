"""PostgreSQL ``find_people_linked_to_records`` reads only the bound org, and a read for any other org raises.

A different or missing org is a caller fault (configuration, a lost bind), never an answer of "no one": the people
lookup and the agent people argument turn the raise into "the check is unavailable" and never into an empty list.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.core.org_context import MissingOrgContext, OrgMismatch, for_org
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.people_filter import readable_people_named
from app.services.graph_db.postgres.identity import IdentityMixin

ORG, OTHER_ORG = "org-a", "org-b"
ROW = {"collection": "users", "id": "u-1", "fullName": "Priya Shah", "firstName": None, "lastName": None,
       "email": "priya@acme.test"}


def _postgres() -> IdentityMixin:
    p = object.__new__(IdentityMixin)
    p.logger = logging.getLogger("t")
    p._id_rows = AsyncMock(return_value=[ROW])  # pyright: ignore[reportAttributeAccessIssue]
    return p


async def _read(p: IdentityMixin, org_id: str) -> list[dict]:
    return await p.find_people_linked_to_records(org_id, "pri", record_ids=["r1"], edge_types=["AUTHORED_BY"])


async def test_the_bound_org_is_read() -> None:
    p = _postgres()
    with for_org(ORG, job="t"):
        assert await _read(p, ORG) == [ROW]
    assert p._id_rows.await_args.args[1][0] == ORG


async def test_another_org_raises_and_reads_nothing() -> None:
    p = _postgres()
    with for_org(OTHER_ORG, job="t"), pytest.raises(OrgMismatch):
        await _read(p, ORG)
    p._id_rows.assert_not_awaited()


async def test_no_bound_org_raises_and_reads_nothing() -> None:
    p = _postgres()
    with pytest.raises(MissingOrgContext):
        await _read(p, ORG)
    p._id_rows.assert_not_awaited()


async def test_nothing_to_match_reads_nothing() -> None:
    p = _postgres()
    for args in (("", ["r1"]), (ORG, [])):
        assert await p.find_people_linked_to_records(args[0], "pri", record_ids=args[1], edge_types=["AUTHORED_BY"]) == []
    p._id_rows.assert_not_awaited()


async def test_the_lookup_reads_another_org_as_unavailable_never_as_no_one() -> None:
    p = _postgres()
    with for_org(OTHER_ORG, job="t"), pytest.raises(PermissionVerificationUnavailableError):
        await readable_people_named(p, org_id=ORG, query="priya", edge_types=("AUTHORED_BY",), accessible={"v1": "r1"})
