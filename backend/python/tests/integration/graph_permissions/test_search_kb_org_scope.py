"""Search reaches the records of a collection only through a team of the request's organization (both graph engines).

An org-A user forged into a team of org B must not get, through that team's grant, the records of an org-B collection or of an org-A
collection only that team holds; the records of a collection a same-org team holds stay.
"""

from __future__ import annotations

import pytest

from .fixture_graph import ORG
from .org_scope_support import (
    A_OK,
    REC_B,
    REC_CF,
    REC_CG,
    REC_CK,
    REC_KF,
    REC_KM,
    REC_OWN,
    UA_M,
    store_fixture,
)
from .test_kh_root_one_row_per_app import _Neo4j

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_the_accessible_virtual_ids_leave_out_a_foreign_teams_collections(be) -> None:
    vids = await be.provider.get_accessible_virtual_record_ids(UA_M, ORG)
    got = set(vids)
    assert f"{REC_KM}-v" in got and f"{REC_OWN}-v" in got                      # same-org team and direct grants still reach
    assert f"{REC_B}-v" not in got and f"{REC_KF}-v" not in got


async def test_the_uncached_collection_read_leaves_them_out_too(be) -> None:
    got = set(await be.provider._get_kb_virtual_ids(UA_M, ORG, raise_on_error=True))
    assert f"{REC_KM}-v" in got and f"{REC_B}-v" not in got and f"{REC_KF}-v" not in got


async def test_the_accessible_collection_ids_of_the_cached_read_leave_them_out(be) -> None:
    """Neo4j caches each collection's records org-wide and resolves which collections a user reaches live; that live check is the gate."""
    if not isinstance(be, _Neo4j):
        got = set(await be.provider._get_kb_virtual_ids(UA_M, ORG, raise_on_error=True))
        assert f"{REC_B}-v" not in got
        return
    from .org_scope_support import B_KB, KB_FORGED, KB_MIX, KB_OWN
    ids = set(await be.provider._get_accessible_kb_ids(UA_M, ORG))
    assert {KB_MIX, KB_OWN} <= ids and not ids & {B_KB, KB_FORGED}


async def test_the_connector_read_leaves_out_records_a_foreign_principal_holds(be) -> None:
    """A record of a connector the user reaches, granted only to a team or a group of another org, is not the user's."""
    got = set(await be.provider._get_virtual_ids_for_connector(UA_M, ORG, A_OK, raise_on_error=True))
    assert f"{REC_CK}-v" in got                                              # the same-org team's grant still reaches
    assert f"{REC_CF}-v" not in got and f"{REC_CG}-v" not in got
