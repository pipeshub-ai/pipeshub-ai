"""A shared world for the tests of unstamped connectors, empty organisations and users of another org (both graph engines).

Two organisations (OA, OB) with their users, teams and apps: apps the orgId backfill has not reached (no ``orgId``, or ``""``) linked
to one organisation, to another, to none and to both; an org-B user related directly to an org-A app; unstamped groups of connectors
of each organisation holding records; an app that stores "" and links to no organisation; and a team and a collection that both
store "".
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import (
    KB,
    _node,
    app,
    authenticated_as,
    bt,
    perm,
    rec,
    user_app,
)
from .test_kh_root_one_row_per_app import PREFIX, _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

P = f"{PREFIX}cr-"
OA, OB = f"{P}oa", f"{P}ob"                       # the two organisations (their nodes carry these ids)
UA, UA_M = f"{P}ua", f"{P}ua-m"                   # a user of org A, in the team TA
UB, UB_M = f"{P}ub", f"{P}ub-m"                   # a user of org B, forged to org A's apps
TA, TB, TE = f"{P}ta", f"{P}tb", f"{P}te"          # a team of org A, one of org B, one that stores ""
SRC = f"{P}src"                                   # the source account the org-B user authenticated an org-A app as
APP_A = f"{P}app-a"                               # stamped org A
APP_U_A = f"{P}app-u-a"                           # unstamped, linked to org A
APP_E_A = f"{P}app-e-a"                           # orgId "", linked to org A
APP_U_B = f"{P}app-u-b"                           # unstamped, linked to org B
APP_U_NONE = f"{P}app-u-none"                     # unstamped, linked to no org
APP_U_AB = f"{P}app-u-ab"                         # unstamped, linked to both orgs
APP_B = f"{P}app-b"                               # stamped org B
APP_B_L_A = f"{P}app-b-l-a"                       # stamped org B but linked to org A
GRP_B, GRP_A = f"{P}grp-b", f"{P}grp-a"           # unstamped groups of an org-B / org-A connector
APP_G_B = f"{P}app-g-b"                           # orgId "", linked to org B: the connector of GRP_B
REC_U = f"{P}rec-u"                               # record of APP_U_A held through GRP_B / GRP_A (see the world)
REC_U_B, REC_U_A, REC_E_B = f"{P}rec-ub", f"{P}rec-ua", f"{P}rec-eb"
PRINC_A, PRINC_B = f"{P}princ-a", f"{P}princ-b"   # collaborators holding only GRP_A / only GRP_B
APP_E_ONLY, GRP_E, PRINC_E, REC_E2 = f"{P}app-e-only", f"{P}grp-e", f"{P}princ-e", f"{P}rec-e2"   # an app that stores "" and links to no org, and what the reaper reads
KB_E, REC_E = f"{P}kb-e", f"{P}rec-e"             # a collection that stores "" and its record
T_E2, U_E = f"{P}te2", f"{P}ue"                   # a team that stores "", and a user in it


def _org_link(org: str, app_id: str) -> dict:
    return {"type": "ORG_APP_RELATION", "from": org, "to": app_id, "props": {"createdAtTimestamp": 1_700_000_000_000}}


def world() -> tuple[list[dict], list[dict]]:
    n = [_node("Organization", OA, with_org=False, name="a", accountType="enterprise", isActive=True),
         _node("Organization", OB, with_org=False, name="b", accountType="enterprise", isActive=True),
         _node("User", UA, orgId=OA, userId=UA_M, email="ua@example.com", fullName="Ua", isActive=True),
         _node("User", UB, orgId=OB, userId=UB_M, email="ub@example.com", fullName="Ub", isActive=True),
         _node("User", SRC, orgId=OA, userId=f"{SRC}-m", email="src@example.com", fullName="Src", isActive=True),
         _node("Teams", TA, orgId=OA, name="ta"), _node("Teams", TB, orgId=OB, name="tb")]
    n += [_node("App", a, with_org=False, name=a, type="ONEDRIVE", appGroup="OneDrive", scope="team", isActive=True, createdAtTimestamp=1)
          for a in (APP_U_A, APP_U_B, APP_U_NONE, APP_U_AB)]
    n += [app(APP_A, APP_A, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=OA),
          app(APP_E_A, APP_E_A, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=""),
          app(APP_G_B, APP_G_B, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=""),
          app(APP_B, APP_B, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=OB),
          app(APP_B_L_A, APP_B_L_A, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=OB)]
    e = [perm(UA, TA, role="READER"), perm(UB, TB, role="READER")]
    e += [user_app(TA, a) for a in (APP_A, APP_U_A, APP_E_A, APP_U_B, APP_U_NONE, APP_U_AB, APP_B, APP_B_L_A)]
    e.append(user_app(TB, APP_B))
    e += [_org_link(OA, APP_A), _org_link(OA, APP_U_A), _org_link(OA, APP_E_A), _org_link(OB, APP_U_B), _org_link(OA, APP_U_AB),
          _org_link(OB, APP_U_AB), _org_link(OB, APP_B), _org_link(OA, APP_B_L_A), _org_link(OB, APP_G_B)]
    # the org-B user holds a direct relation to, and a source account of, an org-A app
    e += [user_app(UB, APP_A), authenticated_as(UB, SRC, APP_A)]
    # grants through groups of a connector that has no stamp: one linked to org B, one to org A (APP_U_A itself)
    n += [_node("Group", GRP_B, with_org=False, groupName="gb", externalGroupId="gb", connectorName="ONEDRIVE", connectorId=APP_G_B),
          _node("Group", GRP_A, with_org=False, groupName="ga", externalGroupId="ga", connectorName="ONEDRIVE", connectorId=APP_U_A),
          _node("User", PRINC_A, orgId=OA, userId=f"{PRINC_A}-m", email="pa@example.com", fullName="Pa", isActive=True),
          _node("User", PRINC_B, orgId=OA, userId=f"{PRINC_B}-m", email="pb@example.com", fullName="Pb", isActive=True)]
    n += [rec(r, r, connector_id=APP_U_A) for r in (REC_U_B, REC_U_A)] + [rec(REC_E_B, REC_E_B, connector_id=APP_E_A)]
    e += [perm(PRINC_B, GRP_B, role="WRITER"), perm(PRINC_A, GRP_A, role="WRITER"),
          perm(GRP_B, REC_U_B, grant_type="GROUP", role="WRITER"), perm(GRP_B, REC_E_B, grant_type="GROUP", role="WRITER"), perm(GRP_A, REC_U_A, grant_type="GROUP", role="WRITER")]
    # an app that stores "" and links to no org: its external collaborator holds a group's grant (the reaper must not remove the edge)
    n += [app(APP_E_ONLY, APP_E_ONLY, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=""),
          _node("Group", GRP_E, with_org=False, groupName="ge", externalGroupId="ge", connectorName="ONEDRIVE", connectorId=APP_E_ONLY),
          _node("User", PRINC_E, orgId=OA, userId=f"{PRINC_E}-m", email="pe@example.com", fullName="Pe", isActive=True),
          rec(REC_E2, REC_E2, connector_id=APP_E_ONLY)]
    e += [{**user_app(PRINC_E, APP_E_ONLY), "props": {**user_app(PRINC_E, APP_E_ONLY)["props"], "isExternalUser": True, "reapMarkedAt": 1}},
          perm(PRINC_E, GRP_E, role="WRITER"), perm(GRP_E, REC_E2, grant_type="GROUP", role="WRITER")]
    # a world where the team and the collection both store "" (no organisation)
    n += [_node("Teams", T_E2, orgId="", name="te2"), _node("User", U_E, orgId=OA, userId=f"{U_E}-m", email="ue@example.com", fullName="Ue", isActive=True),
          app(KB_E, KB_E, connector=KB, app_group="Local Storage", scope="personal", orgId=""),
          rec(REC_E, "rec e", connector_id=KB_E, origin="UPLOAD", orgId="", virtualRecordId=f"{REC_E}-v", indexingStatus="COMPLETED")]
    e += [perm(U_E, T_E2, role="READER"), perm(T_E2, KB_E, grant_type="TEAM", role="WRITER"), perm(U_E, KB_E, role="WRITER"), bt(REC_E, KB_E)]
    return n, e


def store_fixture() -> Callable[..., AsyncIterator]:
    """A fixture of the world loaded into each engine in turn (bound to ``be`` in a test file)."""

    @pytest.fixture(params=["neo4j", "arango"])
    async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
        store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
        store.name = request.param
        await store.drop()
        await store.load(*world())
        yield store
        await store.drop()

    return be
