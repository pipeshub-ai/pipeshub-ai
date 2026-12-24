"""One definition of "this principal belongs to that organisation", for the Cypher and AQL graph walks.

A user reaches content through principals: a team, a group, a role. Such a hop counts only when the principal is of the organisation
of what it grants (or of the request), so a principal of another organisation that a user was forged into gives nothing.

- A team always carries its ``orgId`` (the writers stamp it): it must equal the organisation. A missing or empty one fails closed.
- A group or a role normally carries it too (the connector sync and the PostgreSQL writer stamp it), but the documents of an older
  sync, and any writer that skipped the stamp, hold none (the model defaults it to ``""``). Such a group or role counts when its
  ``connectorId`` names an app of the organisation, and never otherwise.
- An app normally carries it as well; one the orgId backfill has not reached holds none (null or ""). Its organisation is then the one
  organisation linked to it by ``ORG_APP_RELATION``, and none when it is linked to no organisation or to several.
- Every predicate fails closed: an organisation that is null or empty is the organisation of nothing, whatever a principal stores.
- Every Cypher predicate reads true or false, never null. Cypher compares a missing property to null and ``NOT null`` is null, so a
  walk that negates a predicate (``WHEN NOT <in org> THEN null``) would let a node that stores no ``orgId`` through.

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


def cypher_has_org(org: str) -> str:
    """``org`` (a parameter or expression) is a real organisation: null and "" are not, so nothing is of it."""
    return f"coalesce({org}, '') <> ''"


def cypher_app_org(app: str) -> str:
    """The organisation of the app ``app``: its ``orgId``, or, for an app the backfill left unstamped (null or ""), the one
    organisation linked to it by ``ORG_APP_RELATION``. Null when it is unstamped and linked to none or to several. Organisations
    are counted by id, so two links from one organisation still name it."""
    return (f"CASE WHEN coalesce({app}.orgId, '') <> '' THEN {app}.orgId "
            f"WHEN EXISTS {{ MATCH (:Organization)-[:ORG_APP_RELATION]->({app}) }} AND NOT EXISTS {{ "
            f"MATCH (kh_a1:Organization)-[:ORG_APP_RELATION]->({app})<-[:ORG_APP_RELATION]-(kh_a2:Organization) WHERE kh_a1.id <> kh_a2.id }} "
            f"THEN head([(kh_ao:Organization)-[:ORG_APP_RELATION]->({app}) | kh_ao.id]) ELSE null END")


def cypher_app_in_org(app: str, org: str) -> str:
    """The app ``app`` is of ``org`` (see ``cypher_app_org``); false when ``org`` is null or empty."""
    return f"coalesce({cypher_has_org(org)} AND {cypher_app_org(app)} = {org}, false)"


def cypher_app_of_no_other_org(app: str, org: str) -> str:
    """The app ``app``, which ``org`` links, does not name another organisation: its ``orgId`` is ``org``, or it has none. Read
    beside the link by every read that starts from one: a link alone does not make an app of another organisation this one's."""
    return f"coalesce({app}.orgId, '') IN ['', {org}]"


def cypher_team_of_org(var: str, org: str) -> str:
    return f"coalesce({cypher_has_org(org)} AND {var}.orgId = {org}, false)"


def cypher_agent_in_org(agent: str, org: str) -> str:
    """The agent ``agent`` is of ``org``. An agent stores no organisation: it is of the organisation of the user that created it
    (``createdBy``, a user id). False when ``org`` is null or empty, or when the agent has no creator or its creator is gone."""
    return (f"coalesce({cypher_has_org(org)} AND EXISTS {{ MATCH (kh_ac:User {{id: {agent}.createdBy}}) WHERE kh_ac.orgId = {org} }}, false)")


def cypher_user_in_org(user: str, org: str) -> str:
    """The user node ``user`` is of ``org``; false when ``org`` is null or empty."""
    return f"coalesce({cypher_has_org(org)} AND {user}.orgId = {org}, false)"


def cypher_group_or_role_of_org(var: str, org: str) -> str:
    """The group or role ``var`` is of ``org``: stamped with it, or unstamped and of a connector (an app) of ``org``."""
    return (f"coalesce({cypher_has_org(org)} AND ({var}.orgId = {org} OR (coalesce({var}.orgId, '') = '' AND "
            f"EXISTS {{ MATCH (kh_pa:App {{id: {var}.connectorId}}) WHERE {cypher_app_in_org('kh_pa', org)} }})), false)")


def cypher_principal_of_org(var: str, org: str) -> str:
    """``var`` is a Teams, Group or Role node of ``org``; any other label is not a principal and fails."""
    return (f"(({var}:Teams AND {cypher_team_of_org(var, org)}) OR "
            f"(({var}:Group OR {var}:Role) AND {cypher_group_or_role_of_org(var, org)}))")


def aql_has_org(org: str) -> str:
    return f'NOT_NULL({org}, "") != ""'


def aql_app_org(app: str) -> str:
    """The organisation of the app document ``app`` (a variable bound by ``LET`` or ``FOR``): its ``orgId``, or, when that is null or
    "", the one organisation linked to it by ``orgAppRelation``. Null when unstamped and linked to none or to several,
    counted by organisation id, so two links from one organisation still name it."""
    linked = f"UNIQUE(FOR kh_oe IN orgAppRelation FILTER kh_oe._to == {app}._id RETURN PARSE_IDENTIFIER(kh_oe._from).key)"
    return f'(NOT_NULL({app}.orgId, "") != "" ? {app}.orgId : (LENGTH({linked}) == 1 ? FIRST({linked}) : null))'


def aql_app_in_org(app: str, org: str) -> str:
    return f"({aql_has_org(org)} AND {aql_app_org(app)} == {org})"


def aql_app_of_no_other_org(app: str, org: str) -> str:
    """As the Cypher one."""
    return f'NOT_NULL({app}.orgId, "") IN ["", {org}]'


def aql_user_in_org(user: str, org: str) -> str:
    """The user document ``user`` (a bound variable) is of ``org``; false when ``org`` is null or empty."""
    return f"({aql_has_org(org)} AND {user}.orgId == {org})"


def aql_team_of_org(doc: str, org: str) -> str:
    return f"({aql_has_org(org)} AND {doc}.orgId == {org})"


def aql_group_or_role_of_org(doc: str, org: str) -> str:
    """As the Cypher one; ``doc`` is a variable bound to the group or role document, ``org`` an expression."""
    return (f"({aql_has_org(org)} AND ({doc}.orgId == {org} OR (NOT_NULL({doc}.orgId, \"\") == \"\" AND "
            f"FIRST(FOR kh_pa IN apps FILTER kh_pa._key == {doc}.connectorId RETURN {aql_app_org('kh_pa')}) == {org})))")


def aql_principal_of_org(doc: str, org: str) -> str:
    """``doc`` is a team, group or role document of ``org``; a document of any other collection is not a principal and fails."""
    return (f"((IS_SAME_COLLECTION(\"teams\", {doc}) AND {aql_team_of_org(doc, org)}) OR "
            f"((IS_SAME_COLLECTION(\"groups\", {doc}) OR IS_SAME_COLLECTION(\"roles\", {doc})) AND {aql_group_or_role_of_org(doc, org)}))")
