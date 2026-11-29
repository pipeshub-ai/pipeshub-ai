"""One definition of "this principal belongs to that organisation", for the Cypher and AQL graph walks.

A user reaches content through principals: a team, a group, a role. Such a hop counts only when the principal is of the organisation
of what it grants (or of the request), so a principal of another organisation that a user was forged into gives nothing.

- A team always carries its ``orgId`` (the writers stamp it): it must equal the organisation. A missing or empty one fails closed.
- A group or a role normally carries it too (the connector sync and the PostgreSQL writer stamp it), but the documents of an older
  sync, and any writer that skipped the stamp, hold none (the model defaults it to ``""``). Such a group or role counts when its
  ``connectorId`` names an app of the organisation, and never otherwise.

Every walk uses these fragments instead of writing the comparison itself. On ArangoDB the comparison reads documents bound to a ``LET``
variable (``DOCUMENT(x).orgId == y.orgId`` written in place is rewritten wrongly by the optimizer's ``propagate-constant-attributes``
rule once ``y.orgId`` is pinned by another filter), and the app of a connector is read by a subquery for the same reason.
"""
from __future__ import annotations

from app.core.org_context import peek


def request_org(org_id: str | None = None) -> str | None:
    """The organisation of the request: the one passed, else the bound one. None when there is none (a caller fails closed)."""
    if org_id:
        return org_id
    ctx = peek()
    return ctx.org_id if ctx is not None and ctx.kind != "system" and ctx.org_id else None


def cypher_team_of_org(var: str, org: str) -> str:
    return f"{var}.orgId = {org}"


def cypher_group_or_role_of_org(var: str, org: str) -> str:
    """The group or role ``var`` is of ``org``: stamped with it, or unstamped and of a connector (an app) of ``org``."""
    return (f"({var}.orgId = {org} OR (coalesce({var}.orgId, '') = '' AND "
            f"EXISTS {{ MATCH (kh_pa:App {{id: {var}.connectorId}}) WHERE kh_pa.orgId = {org} }}))")


def cypher_principal_of_org(var: str, org: str) -> str:
    """``var`` is a Teams, Group or Role node of ``org``; any other label is not a principal and fails."""
    return (f"(({var}:Teams AND {cypher_team_of_org(var, org)}) OR "
            f"(({var}:Group OR {var}:Role) AND {cypher_group_or_role_of_org(var, org)}))")


def aql_team_of_org(doc: str, org: str) -> str:
    return f"({org} != null AND {doc}.orgId == {org})"


def aql_group_or_role_of_org(doc: str, org: str) -> str:
    """As the Cypher one; ``doc`` is a variable bound to the group or role document, ``org`` an expression."""
    return (f"({org} != null AND ({doc}.orgId == {org} OR (NOT_NULL({doc}.orgId, \"\") == \"\" AND "
            f"FIRST(FOR kh_pa IN apps FILTER kh_pa._key == {doc}.connectorId RETURN kh_pa.orgId) == {org})))")


def aql_principal_of_org(doc: str, org: str) -> str:
    """``doc`` is a team, group or role document of ``org``; a document of any other collection is not a principal and fails."""
    return (f"((IS_SAME_COLLECTION(\"teams\", {doc}) AND {aql_team_of_org(doc, org)}) OR "
            f"((IS_SAME_COLLECTION(\"groups\", {doc}) OR IS_SAME_COLLECTION(\"roles\", {doc})) AND {aql_group_or_role_of_org(doc, org)}))")
