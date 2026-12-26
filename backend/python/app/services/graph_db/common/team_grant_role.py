"""The role a user holds on a target (a knowledge base, record group or record) through a team.

The team -> target PERMISSION edge is the grant. Its role, when it has one, is what every
member gets: a member's role inside the team is about managing the team, not the target.
The share dialog writes team grants without a role ("teams do not have share roles"), so
such a grant gives each member their team role. Either way a team never makes anyone an
owner: a team OWNER (the oldest user of every org owns its "All" team) would otherwise own
every knowledge base shared with the team and could share it on or delete it, and the
owner guards count direct grants only. Any other role reads as no role: the hub's role
maps rank ADMIN and EDITOR above WRITER, and nothing validates a member role written
straight to the team edge.

A project's file collection (``isHidden``) is the exception: the project says for each team whether it may
change the files or only read them, and stores that as the grant's role. There a grant without a role means
READER, never the member's role in the team. A flag that is neither missing nor false counts as set. No grant is no
role: a query that looks for the grant with an optional match asks with a null one.

Every backend builds the rule from here so it has one definition.
"""

from app.models.permission import RETIRED_ROLES

TEAM_GRANT_ROLE_CAP = "WRITER"
TEAM_GRANT_ROLES = ("OWNER", "WRITER", "READER")
# What a team's grant on a project's file collection gives when it names no role.
PROJECT_FILES_TEAM_ROLE = "READER"

_RETIRED_CYPHER = "[" + ", ".join(f"'{r}'" for r in sorted(RETIRED_ROLES)) + "]"
_RETIRED_AQL = "[" + ", ".join(f'"{r}"' for r in sorted(RETIRED_ROLES)) + "]"
_GRANT_ROLES_CYPHER = "[" + ", ".join(f"'{r}'" for r in TEAM_GRANT_ROLES) + "]"
_GRANT_ROLES_AQL = "[" + ", ".join(f'"{r}"' for r in TEAM_GRANT_ROLES) + "]"


def team_level(stored: str | None) -> str | None:
    """The level a team's stored grant role gives; None when it names none."""
    if not stored:
        return None
    if stored == "OWNER":
        return TEAM_GRANT_ROLE_CAP
    if stored in RETIRED_ROLES:
        return "READER"
    return stored if stored in TEAM_GRANT_ROLES else None


def sql_is_project_files(app_doc: str) -> str:
    """PostgreSQL condition: ``app_doc`` (the jsonb document of an app) is a project's file collection."""
    return f"(coalesce({app_doc}->'isHidden', 'false'::jsonb) NOT IN ('false'::jsonb, 'null'::jsonb))"


def cypher_team_grant_role(grant_var: str, member_var: str, target_var: str) -> str:
    """Cypher expression for the role a team member gets from a team's grant.

    ``grant_var`` is the team -> target PERMISSION edge, ``member_var`` the user -> team one, ``target_var`` the target.
    """
    base = (
        f"(CASE WHEN {grant_var}.role IS NOT NULL AND {grant_var}.role <> '' "
        f"THEN {grant_var}.role "
        f"WHEN {grant_var} IS NOT NULL AND coalesce({target_var}.isHidden, false) <> false THEN '{PROJECT_FILES_TEAM_ROLE}' "
        f"ELSE {member_var}.role END)"
    )
    return (
        f"(CASE WHEN {base} = 'OWNER' THEN '{TEAM_GRANT_ROLE_CAP}' "
        f"WHEN {base} IN {_RETIRED_CYPHER} THEN 'READER' "
        f"WHEN {base} IN {_GRANT_ROLES_CYPHER} THEN {base} ELSE null END)"
    )


def aql_team_grant_role(grant_var: str, member_var: str, target_var: str) -> str:
    """AQL equivalent of :func:`cypher_team_grant_role`."""
    base = (
        f'(({grant_var}.role != null AND {grant_var}.role != "") '
        f"? {grant_var}.role "
        f': (({grant_var} != null AND {target_var}.isHidden != null AND {target_var}.isHidden != false) ? "{PROJECT_FILES_TEAM_ROLE}" '
        f": {member_var}.role))"
    )
    return (
        f'({base} == "OWNER" ? "{TEAM_GRANT_ROLE_CAP}" '
        f': ({base} IN {_RETIRED_AQL} ? "READER" '
        f": ({base} IN {_GRANT_ROLES_AQL} ? {base} : null)))"
    )
