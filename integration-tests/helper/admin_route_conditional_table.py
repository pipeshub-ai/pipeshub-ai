"""Live cases for the routes whose admin check depends on what is asked for.

``helper/admin_route_table.py`` lists these handlers in
``PYTHON_CONDITIONAL_ADMIN`` with the rule each follows. A member is not simply
refused on them, so one "member is refused" request cannot test them. Each
handler gets a row here instead: the route as the web app calls it, and one
case per (thing asked for, caller) pair that the rule tells apart.

``permissions/test_conditional_admin_routes.py`` sends every case to the
running stack. ``unit/test_admin_route_inventory.py`` fails until every handler
in ``PYTHON_CONDITIONAL_ADMIN`` has a row, so a new conditional route cannot be
added without live cases.

How a case reads:

* ``target`` names what the request is aimed at. It is a key of the test
  world (``WORLD_GROUPS`` below): a connector, a record, a skill.
* ``caller`` is the admin, the member who created the target, another member,
  or a service token.
* ``allowed`` says which side of the rule the caller is on. A refused caller
  gets the pinned refusal, or a 200 that leaves out what they may not see. An
  allowed caller gets past the check; where passing it for real would change
  something, the request is shaped so a later validator stops it, and that
  validator's answer is what is pinned.
* ``words`` must be in the reply, ``absent`` must not be.

A refusal on these routes is often a 404, the same answer a missing id gets, or
a list that simply lacks the thing. Each such case is paired with an allowed
case on the same target: that one proves the target exists and the route
works, which is what makes the 404 mean "not for you".

Placeholders in a path, query, body, ``words`` or ``absent`` are written
``{key}``. ``{target}`` is the case's own target, ``{target_name}`` its name and
``{target_state}`` the OAuth ``state`` value that carries its id.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from helper import suite_extensions
from helper.admin_routes import PYTHON_APP

ADMIN = "admin"
# The member who created the target.
CREATOR = "creator"
MEMBER = "member"
# Service tokens, signed with the stack's scoped secret as the services sign them.
INDEXING_SERVICE = "indexing-service"
SERVICE_FOR_ADMIN = "service-for-admin"
SERVICE_FOR_MEMBER = "service-for-member"
CALLERS = frozenset({ADMIN, CREATOR, MEMBER, INDEXING_SERVICE, SERVICE_FOR_ADMIN, SERVICE_FOR_MEMBER})

# Where a route is served. The web app only ever calls the gateway; the
# connector service's own routes are reached the way its sibling services do.
GATEWAY = "gateway"
CONNECTOR_SERVICE = "connector-service"

# What the test world holds, by the group that is created together.
WORLD_GROUPS: dict[str, tuple[str, ...]] = {
    # The org every caller belongs to.
    "identity": ("org",),
    # A team connector the admin created and a personal one a member created.
    # Neither has ever synced.
    "connectors": ("team", "personal"),
    # The same pair with agents switched on, so every listing route returns them.
    "listed": ("listed_team", "listed_team_name", "listed_personal", "listed_personal_name"),
    # A sign-in app (OAuth client) for a connector type, with a known id and secret.
    "oauth": ("oauth_config", "oauth_name", "oauth_client_id", "oauth_secret"),
    # A toolset with a stored API key, and one with its own sign-in app.
    "toolsets": (
        "toolset", "toolset_name", "toolset_key",
        "toolset_oauth_name", "toolset_client_id", "toolset_secret",
    ),
    # The creator's personal toolset.
    "personal_toolsets": ("personal_toolset", "personal_toolset_name"),
    # A note in the admin's private knowledge base, and one in a member's.
    "records": ("admin_record", "admin_record_text", "member_record", "member_record_text", "member_kb"),
    # A download link for the admin's note, made out to the admin.
    "signed_link": ("signed_token",),
    # A built-in skill, and a member's own skills: one switched on, one off.
    "skills": ("builtin_skill", "custom_skill", "disabled_skill"),
    # MCP servers: two of the admin's, one every user shares the admin's
    # credential on and one each user signs in to themselves, and the creator's
    # personal one. All at MCP_SERVER_URL.
    "mcp": ("shared_mcp", "own_mcp", "personal_mcp"),
    # An agent of the admin's, which nobody else can see, and one a member
    # made and may edit.
    "agents": ("admin_agent", "member_agent"),
    # Service account agents, which carry credentials of their own: the admin's, shared with the org so
    # a member who may not edit it still opens it, and one the creator made. With an agent sign-in's
    # OAuth `state` for the admin's agent and the keyed `toolset`.
    "service_agents": ("admin_service_agent", "member_service_agent", "admin_service_agent_state"),
    # A service account, waited for until it reaches the graph the directory
    # reads. Its address is what a listing is searched for, and `all_team` is
    # the organisation's All team, which it joins on the way in.
    "service_accounts": ("service_account", "service_account_email", "all_team"),
    # A team the creator made and owns; the other member has no role on it.
    "teams": ("creator_team", "creator_team_name"),
    # A team connector of the admin's, limited to its creator (the admin) by the
    # backend's own `set_access_limit`, since no route sets a limit; and an agent
    # shared with the whole org that searches it.
    "limited": ("limited_connector", "limited_connector_name", "limited_agent", "limited_agent_name"),
    # Two team Web connectors of the admin's with sync switched on, crawling one
    # page of the stack's web-fixtures site: one limited to its creator as in
    # "limited", one not. Web is an open type, so a sync never sets or lifts the limit.
    "active": ("active_limited", "active_team"),
    # /commands: the creator's own, and one the admin made and shared with the whole org.
    "commands": ("member_command", "org_command"),
    # The creator's knowledge base above, with knowledge publications switched on.
    "publications": ("published_kb",),
}
# Made new each time they are asked for: a connector, or an MCP server (the
# admin's, or the creator's personal one) for a case that deletes it.
FRESH_KEYS = frozenset({
    "fresh_team", "fresh_personal", "fresh_mcp", "fresh_personal_mcp",
    "fresh_toolset", "fresh_personal_toolset", "fresh_creator_team", "unique_name",
    # The admin's own /command, one the admin shared with the org, and a publication of the
    # creator's knowledge base, for a case that changes or revokes it.
    "fresh_admin_command", "fresh_org_command", "fresh_publication",
    # An org /command the admin changed once after sharing it, so it has a past version.
    "fresh_edited_org_command",
})
DERIVED_KEYS = frozenset({"target", "target_name", "target_state"})

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


@dataclass(frozen=True)
class Case:
    target: str
    caller: str
    allowed: bool
    status: int
    words: str = ""
    absent: tuple[str, ...] = ()
    # Further text the reply must hold, beside ``words``.
    also: tuple[str, ...] = ()
    # Replace the route's own query or body for this case.
    params: dict[str, str] | None = None
    body: Any = None

    @property
    def id(self) -> str:
        return f"{self.target}/{self.caller}"


@dataclass(frozen=True)
class ConditionalRoute:
    handler: str
    method: str
    path: str
    cases: tuple[Case, ...]
    params: dict[str, str] = field(default_factory=dict)
    body: Any = None
    # A multipart upload, as `requests` takes it ({field: (filename, bytes, content type)}).
    files: dict[str, tuple[str, bytes, str]] | None = None
    service: str = GATEWAY
    # Filled in when the handler asks who is calling but answers everyone the
    # same way. Such a route needs a member case and an admin case that match.
    same_for_everyone: str = ""
    # The handler's own path, when the gateway serves it under another one and
    # forwards the call there (the publications routes).
    forwards_to: str = ""
    # Served only while the agent harness is switched on; a stack without it skips the row.
    needs_harness: bool = False

    @property
    def id(self) -> str:
        return f"{self.method} {self.path}"


def placeholders(value: Any) -> set[str]:
    """Every ``{key}`` in a string, or anywhere inside a dict, list or tuple."""
    if isinstance(value, str):
        return set(_PLACEHOLDER.findall(value))
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, (list, tuple)):
        return set().union(*(placeholders(item) for item in value))
    return set()


def fill(value: Any, lookup: Callable[[str], str]) -> Any:
    """``value`` with each ``{key}`` replaced by ``lookup(key)``."""
    if isinstance(value, str):
        return _PLACEHOLDER.sub(lambda match: lookup(match.group(1)), value)
    if isinstance(value, dict):
        return {key: fill(item, lookup) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(fill(item, lookup) for item in value)
    return value


# not_found("This connector") in app/utils/user_messages.py: the registry
# answers the same way for a connector that is not there and one that is not yours.
NOT_YOURS = "This connector was removed, or you no longer have access"
_CONNECTORS = "/api/v1/connectors"
_NO_GRAPH_NODE = "No readable node matches the request."
_NO_GRAPH_PATHS = "Paths are not available for the knowledge graph."
_ROUTER = "connectors/api/router.py"


def _on_a_connector(
    name: str,
    method: str,
    suffix: str,
    status: int,
    words: str = "",
    *,
    body: Any = None,
    params: dict[str, str] | None = None,
    refusal: tuple[int, str] = (404, NOT_YOURS),
) -> ConditionalRoute:
    """A route aimed at one connector: open to the admin on a team connector and
    to the creator on a personal one, and to nobody else, the admin included."""
    refused_status, refused_words = refusal

    def case(target: str, caller: str, *, allowed: bool) -> Case:
        if allowed:
            return Case(target, caller, True, status, words, absent=(refused_words,))
        return Case(target, caller, False, refused_status, refused_words)

    return ConditionalRoute(
        f"{_ROUTER}::{name}", method, f"{_CONNECTORS}{suffix}",
        cases=(
            case("team", MEMBER, allowed=False),
            case("team", ADMIN, allowed=True),
            case("personal", CREATOR, allowed=True),
            case("personal", MEMBER, allowed=False),
            case("personal", ADMIN, allowed=False),
        ),
        params=params or {}, body=body,
    )


def _listing(name: str, suffix: str) -> ConditionalRoute:
    """A connector list: an unshared team connector is shown to the admin only,
    a personal one to its creator only."""

    def case(target: str, caller: str, shown: bool) -> Case:
        scope = "team" if target == "listed_team" else "personal"
        return Case(
            target, caller, shown, 200,
            words="{target}" if shown else "",
            absent=() if shown else ("{target}",),
            params={"scope": scope, "search": "{target_name}", "limit": "50"},
        )

    return ConditionalRoute(
        f"{_ROUTER}::{name}", "GET", f"{_CONNECTORS}{suffix}",
        cases=(
            case("listed_team", ADMIN, True),
            case("listed_team", MEMBER, False),
            case("listed_personal", CREATOR, True),
            case("listed_personal", MEMBER, False),
            case("listed_personal", ADMIN, False),
        ),
    )


# A connector type that needs no account anywhere to create.
PLAIN_CONNECTOR_TYPE = "Web"
# One that agents can use, for the list of connectors agents may use. It is
# created without credentials and never synced.
AGENT_CONNECTOR_TYPE = "S3"
AGENT_CONNECTOR_AUTH = "ACCESS_KEY"
# Connector and toolset types no other suite makes sign-in apps for.
OAUTH_CONNECTOR_TYPE = "Zoom"
KEYED_TOOLSET_TYPE = "lumos"
KEYED_TOOLSET_FIELD = "apiKey"
OAUTH_TOOLSET_TYPE = "clickup"

# The create route checks the scope before the sign-in type, so this request is
# refused by scope alone, and past that check nothing is created.
_NO_SUCH_AUTH = "IT_NO_SUCH_AUTH"
_UNSUPPORTED_AUTH = f"Auth type '{_NO_SUCH_AUTH}' is not supported"


def _create_body(scope: str) -> dict[str, str]:
    return {
        "connectorType": PLAIN_CONNECTOR_TYPE, "instanceName": "{unique_name}",
        "scope": scope, "authType": _NO_SUCH_AUTH,
    }


_MALFORMED_FILTERS = {"filters": {"sync": "it-not-an-object"}}
_FILTERS_REFUSED = "filters.sync must be an object"
_DELETING = "Connector deletion initiated"
# A record the caller can't open gets the answer an id that names no record gets.
_RECORD_NOT_FOUND = "Record not found"
_SERVICE_TOKEN_ONLY = "This route requires a service token"
_ADMIN_ONLY_SKILL = "only an organization admin can change its availability"
_WRONG_SKILL_STATE = "cannot transition"
_SHARED_CREDENTIAL = "shared admin credential; only administrators can manage it"
# Saved as is (no lookup at save time) and never resolves, so nothing is ever reached.
MCP_SERVER_URL = "https://it-mcp.invalid/mcp"
_MCP_NOT_FOUND = "MCP server instance not found"
_MCP_SUCCESS = '"success":true'
_TOKEN_REQUIRED = "apiToken is required for this instance"
_SKILLS = "/api/v1/skills"
_MCP_ROOT = "/api/v1/mcp-servers"
_MCP = f"{_MCP_ROOT}/instances"
_TOOLSETS = "/api/v1/toolsets"
_TOOLSET_NOT_FOUND = "This toolset was removed, or you no longer have access"
_TOOLSET_UPDATED = "Toolset instance updated successfully"
_AGENTS = "/api/v1/agents"
# A well-formed userId no account has, so the admin's request is stopped by the
# lookup instead of binding anything. A member never gets that far.
ABSENT_SERVICE_ACCOUNT = "65f0c0ffee00000000000001"
_NOT_YOURS_TO_BIND = "Only an administrator can choose the service account"
_NO_SUCH_ACCOUNT = "was not found in this organisation"
_NOT_A_SERVICE_AGENT = "Only a service agent searches as a service account"
_TOOLSET_DELETED = "Toolset instance deleted successfully"
_OAUTH = f"/api/v1/oauth/{OAUTH_CONNECTOR_TYPE}"
# agent-harness/transport/harness-switch.ts: every harness path answers one of these while the harness
# is off, for the whole install (the switch) or for the org (its Labs flag, off by default).
HARNESS_OFF = "The agent harness is not enabled on this install."
HARNESS_OFF_FOR_ORG = "The agent harness is not turned on for this organization."
_SHARED_ORG_COMMAND = "This command is shared; only an organization admin can change it."
_NOT_YOURS_TO_CHANGE = "You cannot change this skill."
_NOT_YOUR_CANDIDATE = "Only the person it was learned for or an admin can decide this."
# A well-formed id no proposal has.
ABSENT_CANDIDATE = "65f0c0ffee00000000000002"
_PUBLICATIONS = "/api/v1/agent-harness/publications"
_KNOWLEDGE_PUBLICATIONS = "/api/v1/knowledge/publications"
_NOT_THE_OWNER = "only an owner of the container or an org admin"


# Masked unless the stack sets HIDE_SECRET_CONFIG=false, as the product defaults.
_HIDE_SECRETS = os.getenv("HIDE_SECRET_CONFIG") != "false"


def _secrets(name: str, module: str, path: str, shown: str, hidden: tuple[str, ...], *,
             admin_sees: str, admin_hidden: tuple[str, ...] = (), admin_also: tuple[str, ...] = (),
             params: dict[str, str] | None = None) -> ConditionalRoute:
    """A read that every member may make, with the secrets left out for them."""
    return ConditionalRoute(
        f"{module}::{name}", "GET", path,
        cases=(
            Case("secrets", MEMBER, False, 200, words=shown, absent=hidden),
            Case("secrets", ADMIN, True, 200, words=admin_sees, absent=admin_hidden, also=admin_also),
        ),
        params=params or {},
    )


def _mcp(name: str, method: str, suffix: str, status: int, words: str) -> ConditionalRoute:
    refused = (403, _SHARED_CREDENTIAL)
    return ConditionalRoute(
        f"api/routes/mcp_servers.py::{name}", method, f"{_MCP}/{{target}}{suffix}",
        cases=(
            Case("shared_mcp", MEMBER, False, *refused),
            Case("shared_mcp", ADMIN, True, status, words),
            Case("own_mcp", MEMBER, True, status, words),
        ),
        body=None if method == "DELETE" else {},
    )


def _mcp_owned(name: str, method: str, suffix: str, action: str, status: int, words: str,
               **kw: Any) -> ConditionalRoute:
    """An org server is the admins' to manage; a personal one its owner's, and nobody else
    even finds it."""
    return ConditionalRoute(
        f"api/routes/mcp_servers.py::{name}", method, f"{_MCP}/{{target}}{suffix}",
        cases=(
            Case("shared_mcp", MEMBER, False, 403, f"Only administrators can {action} this MCP server"),
            Case("shared_mcp", ADMIN, True, status, words),
            Case("personal_mcp", CREATOR, True, status, words),
            Case("personal_mcp", MEMBER, False, 404, _MCP_NOT_FOUND),
        ),
        **kw,
    )


def _mcp_listing(name: str, path: str, target: str, refused: Case) -> ConditionalRoute:
    return ConditionalRoute(
        f"api/routes/mcp_servers.py::{name}", "GET", path,
        cases=(refused, Case(target, ADMIN, True, 200, MCP_SERVER_URL)),
        params={"includeTools": "false"},
    )


def _agent_credentials_admin_only() -> bool:
    """`agent_credentials_admin_only` as this tree's edition config sets it, which the stack under test runs."""
    text = (PYTHON_APP / "edition_config.py").read_text(encoding="utf-8")
    match = re.search(r"^agent_credentials_admin_only\s*=\s*(True|False)\b", text, re.MULTILINE)
    return match is not None and match.group(1) == "True"


# Whether only an org admin sets a service account agent's own credentials, or any editor of the agent.
AGENT_CREDENTIALS_ADMIN_ONLY = _agent_credentials_admin_only()
_NOT_AN_EDITOR = "You do not have permission to manage toolsets for this agent"
_ADMIN_SETS_THEM = "Only an organization admin can manage toolsets credentials for a service account agent"
_AGENT_SIGN_IN_REFUSED = "agent_permission_denied"
_AGENT_TOOLSET = f"{_TOOLSETS}/agents/{{target}}/instances/{{toolset}}"


def _agent_credentials(name: str, method: str, suffix: str, status: int, words: str,
                       body: Any = None) -> ConditionalRoute:
    """A service account agent's own credentials for the keyed toolset. The admin, who edits their
    agent, gets past the check; another member, who may only open it, is no editor; and the creator
    of their own agent is let through, or refused as no admin where the edition says so."""
    creator = (
        Case("member_service_agent", CREATOR, False, 403, _ADMIN_SETS_THEM, absent=(words,))
        if AGENT_CREDENTIALS_ADMIN_ONLY
        else Case("member_service_agent", CREATOR, True, status, words, absent=(_ADMIN_SETS_THEM,))
    )
    return ConditionalRoute(
        f"api/routes/toolsets.py::{name}", method, f"{_AGENT_TOOLSET}{suffix}",
        cases=(
            Case("admin_service_agent", ADMIN, True, status, words, absent=(_ADMIN_SETS_THEM, _NOT_AN_EDITOR)),
            Case("admin_service_agent", MEMBER, False, 403, _NOT_AN_EDITOR, absent=(words,)),
            creator,
        ),
        body=body,
    )


CONDITIONAL_ROUTES: tuple[ConditionalRoute, ...] = (
    # The test world creates the admin's team connector and the member's
    # personal one for real, which is the full proof that they may. Here the
    # allowed callers only show that they get past the scope check.
    ConditionalRoute(
        f"{_ROUTER}::create_connector_instance", "POST", f"{_CONNECTORS}/",
        cases=(
            Case("team", MEMBER, False, 403, "Only administrators can create team connectors",
                 body=_create_body("team")),
            Case("team", ADMIN, True, 400, _UNSUPPORTED_AUTH, body=_create_body("team")),
            Case("personal", MEMBER, True, 400, _UNSUPPORTED_AUTH, body=_create_body("personal")),
        ),
    ),
    # Deleting is the one thing an admin may do to someone else's personal
    # connector. Each case gets a connector of its own to delete.
    ConditionalRoute(
        f"{_ROUTER}::delete_connector_instance", "DELETE", f"{_CONNECTORS}/{{target}}",
        cases=(
            Case("fresh_team", MEMBER, False, 404, NOT_YOURS),
            Case("fresh_team", ADMIN, True, 202, _DELETING),
            Case("fresh_personal", CREATOR, True, 202, _DELETING),
            Case("fresh_personal", MEMBER, False, 404, NOT_YOURS),
            Case("fresh_personal", ADMIN, True, 202, _DELETING),
        ),
    ),
    # Following a deletion has the delete's gate: the admin also on someone else's personal connector.
    ConditionalRoute(
        f"{_ROUTER}::get_connector_deletion_status", "GET", f"{_CONNECTORS}/{{target}}/deletion",
        cases=(
            Case("team", MEMBER, False, 404, NOT_YOURS),
            Case("team", ADMIN, True, 200, "recordsLeft"),
            Case("personal", CREATOR, True, 200, "recordsLeft"),
            Case("personal", MEMBER, False, 404, NOT_YOURS),
            Case("personal", ADMIN, True, 200, "recordsLeft"),
        ),
    ),
    _on_a_connector("get_connector_instance", "GET", "/{target}", 200),
    _on_a_connector("get_connector_instance_config", "GET", "/{target}/config", 200),
    # The plain connector has no saved settings, which this route lists filters from.
    _on_a_connector("get_connector_instance_filters", "GET", "/{target}/filters", 400,
                    "Configuration not found"),
    _on_a_connector("get_filter_field_options", "GET",
                    "/{target}/filters/it-no-such-filter/options", 404,
                    "Filter field not found for connector"),
    _on_a_connector("save_connector_instance_filters", "POST", "/{target}/filters", 200,
                    "Filter selections saved",
                    body={"filters": {"it_probe": {"operator": "in", "value": ["x"]}}}),
    # Asked to switch agents on, which the plain connector does not support.
    # Asked to switch sync on, the gateway answers a refused caller 500 before
    # the connector service is asked, and an allowed caller would start a crawl.
    _on_a_connector("toggle_connector_instance", "POST", "/{target}/toggle", 400,
                    "does not support agent functionality", body={"type": "agent"}),
    # "keep" is what a connector made before the setting already reads as, so an allowed caller changes nothing.
    _on_a_connector("update_connector_records_when_off", "PUT", "/{target}/records-when-off", 200,
                    '"recordsWhenOff":"keep"', body={"recordsWhenOff": "keep"}),
    _on_a_connector("update_connector_instance_auth_config", "PUT", "/{target}/config/auth", 200,
                    "Authentication configuration saved", body={"auth": {}}),
    # The connector being edited goes in the body. The test world's connectors are
    # not PostgreSQL, so a caller allowed to use one is stopped by the type check
    # that follows, before any connection is tried.
    _on_a_connector("check_connector_connection", "POST", "/registry/PostgreSQL/test-connection", 400,
                    "connectorId is not a connector of this type",
                    body={"auth": {}, "connectorId": "{target}"}),
    _on_a_connector("update_connector_instance_config", "PUT", "/{target}/config", 400,
                    _FILTERS_REFUSED, body=_MALFORMED_FILTERS),
    _on_a_connector("update_connector_instance_filters_sync_config", "PUT",
                    "/{target}/config/filters-sync", 400, _FILTERS_REFUSED, body=_MALFORMED_FILTERS),
    _on_a_connector("update_connector_instance_name", "PUT", "/{target}/name", 200,
                    body={"instanceName": "{unique_name}"}),
    _on_a_connector("get_oauth_authorization_url", "GET", "/{target}/oauth/authorize", 400,
                    "does not support OAuth"),
    # The connector's id travels in ``state``. A failed sign-in answers an error
    # status with an error name, and the name is what tells the two apart.
    _on_a_connector("handle_oauth_callback", "GET", "/oauth/callback", 400, '"success":false',
                    params={"code": "it-code", "state": "{target_state}"},
                    refusal=(400, "instance_not_found")),
    _on_a_connector("reindex_connector", "POST", "/{target}/reindex", 409, "currently disabled",
                    body={}),
    _on_a_connector("stop_connector_sync", "POST", "/{target}/sync/stop", 200,
                    "No sync is currently running", body={}),
    _listing("get_connector_instances", "/"),
    _listing("get_configured_connector_instances", "/configured"),
    _listing("get_active_agent_instances", "/agents/active"),
    ConditionalRoute(
        f"{_ROUTER}::get_connector_registry", "GET", f"{_CONNECTORS}/registry",
        cases=(
            Case("types", MEMBER, True, 200, f'"type":"{PLAIN_CONNECTOR_TYPE}"'),
            Case("types", ADMIN, True, 200, f'"type":"{PLAIN_CONNECTOR_TYPE}"'),
        ),
        params={"search": PLAIN_CONNECTOR_TYPE, "limit": "50"},
        same_for_everyone="the admin flag is passed to the registry, which does not use it",
    ),
    ConditionalRoute(
        f"{_ROUTER}::get_all_oauth_configs", "GET", "/api/v1/oauth",
        cases=(
            Case("secrets", MEMBER, True, 200, "{oauth_name}",
                 absent=("{oauth_client_id}", "{oauth_secret}")),
            Case("secrets", ADMIN, True, 200, "{oauth_name}",
                 absent=("{oauth_client_id}", "{oauth_secret}")),
        ),
        params={"search": "{oauth_name}"},
        same_for_everyone="this list carries names only; the per-type routes hold the secrets",
    ),
    _secrets("list_oauth_configs", _ROUTER, _OAUTH, "{oauth_name}",
             ("{oauth_client_id}", "{oauth_secret}"), admin_sees="{oauth_client_id}",
             params={"search": "{oauth_name}"}),
    _secrets("get_oauth_config_by_id", _ROUTER, f"{_OAUTH}/{{oauth_config}}", "{oauth_name}",
             ("{oauth_client_id}", "{oauth_secret}"), admin_sees="{oauth_client_id}"),
    # ``"auth":`` is the stored credentials; ``"authType":`` is in every reply.
    _secrets("get_toolset_instances", "api/routes/toolsets.py", f"{_TOOLSETS}/instances",
             "{toolset_name}", ('"auth":', "{toolset_key}"), admin_sees='"auth":',
             params={"search": "{toolset_name}"}),
    _secrets("get_toolset_instance", "api/routes/toolsets.py", f"{_TOOLSETS}/instances/{{toolset}}",
             "{toolset_name}", ('"auth":', "{toolset_key}"), admin_sees='"auth":'),
    # The admin is shown the client id, and the secret too only when HIDE_SECRET_CONFIG=false.
    # Compose passes the same shell variable to the stack, and no test dotenv file sets it.
    _secrets("list_toolset_oauth_configs", "api/routes/toolsets.py",
             f"{_TOOLSETS}/oauth-configs/{OAUTH_TOOLSET_TYPE}", "{toolset_oauth_name}",
             ("{toolset_client_id}", "{toolset_secret}"), admin_sees="{toolset_client_id}",
             admin_hidden=("{toolset_secret}",) if _HIDE_SECRETS else (),
             admin_also=() if _HIDE_SECRETS else ("{toolset_secret}",)),
    ConditionalRoute(
        "api/routes/toolsets.py::get_toolset_tool_rules", "GET", f"{_TOOLSETS}/instances/{{target}}/tool-rules",
        cases=(
            Case("toolset", MEMBER, False, 200, words='"canEdit":false', absent=('"canEdit":true',)),
            Case("toolset", ADMIN, True, 200, words='"canEdit":true', absent=('"canEdit":false',)),
            Case("personal_toolset", CREATOR, True, 200, words='"canEdit":true'),
            Case("personal_toolset", MEMBER, False, 404, _TOOLSET_NOT_FOUND),
            Case("personal_toolset", ADMIN, False, 404, _TOOLSET_NOT_FOUND),
        ),
    ),
    # The knowledge hub lists what the caller may open; the admin flag only labels the
    # root's `permissions` block and is unused below a parent.
    ConditionalRoute(
        "connectors/sources/localKB/api/knowledge_hub_router.py::get_knowledge_hub_root_nodes",
        "GET", "/api/v1/knowledgeBase/knowledge-hub/nodes",
        cases=(
            Case("hub", MEMBER, True, 200, '"items"'),
            Case("hub", ADMIN, True, 200, '"items"'),
        ),
        params={"limit": "50"},
        same_for_everyone="the admin flag fills only the root permissions block",
    ),
    ConditionalRoute(
        "connectors/sources/localKB/api/knowledge_hub_router.py::get_knowledge_hub_children_nodes",
        "GET", "/api/v1/knowledgeBase/knowledge-hub/nodes/app/{target}",
        # The member's own collection: its owner opens it, and being an admin opens nothing.
        cases=(
            Case("published_kb", CREATOR, True, 200, '"items"'),
            Case("published_kb", ADMIN, False, 404, "Node not found"),
        ),
        params={"limit": "50"},
    ),
    # A member gets no org toolset: theirs is personal, which keeps only its setup fields, so a sign-in
    # endpoint is refused for it. The admin's is the org's, refused for the name the org's own
    # toolset already has. Nothing is made either way.
    ConditionalRoute(
        "api/routes/toolsets.py::create_toolset_instance", "POST", f"{_TOOLSETS}/instances",
        cases=(
            Case("toolset", MEMBER, False, 400, "Unexpected settings for this action", absent=("already exists",)),
            Case("toolset", ADMIN, True, 409, "already exists"),
        ),
        body={
            "instanceName": "{toolset_name}", "toolsetType": KEYED_TOOLSET_TYPE, "authType": "API_TOKEN",
            "authConfig": {"tokenUrl": "http://127.0.0.1:1/token"},
        },
    ),
    # Renamed to the name it has, so nothing changes once past the check.
    ConditionalRoute(
        "api/routes/toolsets.py::update_toolset_instance", "PUT", f"{_TOOLSETS}/instances/{{target}}",
        cases=(
            Case("toolset", MEMBER, False, 403, "Only administrators can update toolset instances"),
            Case("toolset", ADMIN, True, 200, _TOOLSET_UPDATED),
            Case("personal_toolset", CREATOR, True, 200, _TOOLSET_UPDATED),
            Case("personal_toolset", MEMBER, False, 403, "Only administrators can update toolset instances"),
            Case("personal_toolset", ADMIN, False, 404, _TOOLSET_NOT_FOUND),
        ),
        body={"instanceName": "{target_name}"},
    ),
    # Each case deletes a toolset made for it; an admin doesn't find a user's personal one.
    ConditionalRoute(
        "api/routes/toolsets.py::delete_toolset_instance", "DELETE", f"{_TOOLSETS}/instances/{{target}}",
        cases=(
            Case("fresh_toolset", MEMBER, False, 403, "Only administrators can delete toolset instances"),
            Case("fresh_toolset", ADMIN, True, 200, _TOOLSET_DELETED),
            Case("fresh_personal_toolset", CREATOR, True, 200, _TOOLSET_DELETED),
            Case("fresh_personal_toolset", MEMBER, False, 403, "Only administrators can delete toolset instances"),
            Case("fresh_personal_toolset", ADMIN, False, 404, _TOOLSET_NOT_FOUND),
        ),
    ),
    # No rules: saving that changes nothing anyone sees.
    ConditionalRoute(
        "api/routes/toolsets.py::update_toolset_tool_rules", "PUT", f"{_TOOLSETS}/instances/{{target}}/tool-rules",
        cases=(
            Case("toolset", MEMBER, False, 403, "Only administrators can change a toolset's tool approvals"),
            Case("toolset", ADMIN, True, 200, '"canEdit":true'),
            Case("personal_toolset", CREATOR, True, 200, '"canEdit":true'),
            Case("personal_toolset", MEMBER, False, 404, _TOOLSET_NOT_FOUND),
            Case("personal_toolset", ADMIN, False, 404, _TOOLSET_NOT_FOUND),
        ),
        body={"tools": {}},
    ),
    # Nothing is stored past the check: no credentials go with a save, the agents hold none to remove
    # or clear, and the keyed toolset has no sign-in.
    _agent_credentials("authenticate_agent_toolset", "POST", "/authenticate", 400, "Credentials are required",
                       body={"auth": {}}),
    _agent_credentials("update_agent_toolset_credentials", "PUT", "/credentials", 400, "Credentials are required",
                       body={"auth": {}}),
    _agent_credentials("remove_agent_toolset_credentials", "DELETE", "/credentials", 200,
                       "Agent credentials removed successfully"),
    _agent_credentials("reauthenticate_agent_toolset", "POST", "/reauthenticate", 200, "Agent credentials cleared",
                       body={}),
    _agent_credentials("get_agent_toolset_oauth_url", "GET", "/oauth/authorize", 400, "authentication, not OAuth"),
    # The agent travels in `state`, and the handler answers 200 with an error name either way. Past the
    # check the keyed toolset has no sign-in app. It refuses a creator who is no admin with the same name
    # as a member who is no editor, so the rows above are where the edition's admin rule shows.
    ConditionalRoute(
        "api/routes/toolsets.py::handle_toolset_oauth_callback", "GET", f"{_TOOLSETS}/oauth/callback",
        cases=(
            Case("admin_service_agent", ADMIN, True, 200, '"success":false', absent=(_AGENT_SIGN_IN_REFUSED,)),
            Case("admin_service_agent", MEMBER, False, 200, _AGENT_SIGN_IN_REFUSED),
        ),
        params={"code": "it-code", "state": "{admin_service_agent_state}"},
    ),
    # Being an admin opens no record: the admin is refused a member's private
    # note exactly as a member is refused the admin's, and both get the answer an
    # id that names no record gets (response-validation pins that the two match).
    ConditionalRoute(
        f"{_ROUTER}::stream_record", "GET", "/api/v1/knowledgeBase/stream/record/{target}",
        cases=(
            Case("admin_record", MEMBER, False, 404, _RECORD_NOT_FOUND),
            Case("admin_record", ADMIN, True, 200, "{admin_record_text}"),
            Case("member_record", CREATOR, True, 200, "{member_record_text}"),
            Case("member_record", ADMIN, False, 404, _RECORD_NOT_FOUND),
        ),
    ),
    # A download link works only for the person it was made out to.
    ConditionalRoute(
        f"{_ROUTER}::download_file", "GET", "/api/v1/index/{org}/knowledgebase/record/{target}",
        cases=(
            Case("admin_record", ADMIN, True, 200, "{admin_record_text}"),
            Case("admin_record", MEMBER, False, 404, _RECORD_NOT_FOUND),
        ),
        params={"token": "{signed_token}"}, service=CONNECTOR_SERVICE,
    ),
    # The indexing service's read. No signed-in person may use it, admin or not.
    ConditionalRoute(
        f"{_ROUTER}::stream_record_internal", "GET", "/api/v1/internal/stream/record/{target}/",
        cases=(
            Case("admin_record", ADMIN, False, 403, _SERVICE_TOKEN_ONLY),
            Case("admin_record", MEMBER, False, 403, _SERVICE_TOKEN_ONLY),
            Case("admin_record", INDEXING_SERVICE, True, 200, "{admin_record_text}"),
        ),
        service=CONNECTOR_SERVICE,
    ),
    # The agent's read. A service token names the person it acts for, and that
    # person's access to the record is what decides.
    ConditionalRoute(
        f"{_ROUTER}::get_record_content_internal", "GET",
        "/api/v1/internal/records/{target}/content",
        cases=(
            Case("admin_record", ADMIN, False, 403, _SERVICE_TOKEN_ONLY),
            Case("admin_record", MEMBER, False, 403, _SERVICE_TOKEN_ONLY),
            Case("admin_record", SERVICE_FOR_ADMIN, True, 200, "{admin_record_text}"),
            Case("admin_record", SERVICE_FOR_MEMBER, False, 404, _RECORD_NOT_FOUND),
        ),
        service=CONNECTOR_SERVICE,
    ),
    # A member's own skill is theirs alone to switch, and nobody else can find
    # it. The allowed callers ask for the state the skill is already in, which
    # is refused after the check and changes nothing. The admin is not asked to
    # switch a built-in skill off: that would mute it for the whole org.
    ConditionalRoute(
        "api/routes/skills.py::disable_skill", "POST", f"{_SKILLS}/{{target}}/disable",
        cases=(
            Case("builtin_skill", MEMBER, False, 403, _ADMIN_ONLY_SKILL),
            Case("disabled_skill", CREATOR, True, 409, _WRONG_SKILL_STATE),
            Case("disabled_skill", MEMBER, False, 404, "not found"),
            Case("disabled_skill", ADMIN, False, 404, "not found"),
        ),
        body={},
    ),
    ConditionalRoute(
        "api/routes/skills.py::enable_skill", "POST", f"{_SKILLS}/{{target}}/enable",
        cases=(
            Case("builtin_skill", MEMBER, False, 403, _ADMIN_ONLY_SKILL),
            Case("builtin_skill", ADMIN, True, 409, _WRONG_SKILL_STATE),
            Case("custom_skill", CREATOR, True, 409, _WRONG_SKILL_STATE),
            Case("custom_skill", MEMBER, False, 404, "not found"),
            Case("custom_skill", ADMIN, False, 404, "not found"),
        ),
        body={},
    ),
    # No token is sent, so past the check the request is refused for lacking one.
    _mcp("authenticate_instance", "POST", "/authenticate", 400, _TOKEN_REQUIRED),
    _mcp("update_credentials", "PUT", "/credentials", 400, _TOKEN_REQUIRED),
    # Removes the caller's own stored credential, of which there is none.
    _mcp("remove_credentials", "DELETE", "/credentials", 200, _MCP_SUCCESS),
    _mcp("reauthenticate_instance", "POST", "/reauthenticate", 200, _MCP_SUCCESS),
    # A member's new server is personal, and a personal server can't share an admin
    # credential. Past that, the admin's is refused for its loopback URL: nothing is made.
    ConditionalRoute(
        "api/routes/mcp_servers.py::create_instance", "POST", _MCP,
        cases=(
            Case("org", MEMBER, False, 400, "can't share an administrator credential", absent=("loopback",)),
            Case("org", ADMIN, True, 400, "loopback"),
        ),
        body={
            "name": "it-admin-probe", "transport": "streamable_http", "authMode": "api_token",
            "useAdminAuth": True, "url": "http://127.0.0.1:1/mcp",
        },
    ),
    _mcp_owned("get_instance", "GET", "", "view", 200, "{target}"),
    # No url: refused for that once past the check, so nothing changes.
    _mcp_owned("update_instance", "PUT", "", "update", 400, "requires a url",
               body={"name": "it-admin-probe", "transport": "streamable_http", "authMode": "none"}),
    _mcp_owned("get_oauth_config", "GET", "/oauth-config", "view the OAuth app of", 200, '"redirectUri"'),
    _mcp_owned("update_oauth_config", "PUT", "/oauth-config", "configure the OAuth app of", 200, _MCP_SUCCESS,
               body={"clientId": "it-admin-probe", "clientSecret": "it-admin-probe"}),
    # Not a data URL: refused for that once past the check, so no logo is stored.
    _mcp_owned("set_instance_logo", "PUT", "/logo", "change the logo of", 400, "Send the logo as a base64 data URL",
               body={"logo": "it-admin-probe"}),
    # None of these servers has a logo, so removing it changes nothing.
    _mcp_owned("remove_instance_logo", "DELETE", "/logo", "change the logo of", 200, _MCP_SUCCESS),
    # Each case deletes a server made for it. A user's personal server is theirs alone: an admin
    # doesn't find it (and it is removed by its creator afterwards).
    ConditionalRoute(
        "api/routes/mcp_servers.py::delete_instance", "DELETE", f"{_MCP}/{{target}}",
        cases=(
            Case("fresh_mcp", MEMBER, False, 403, "Only administrators can delete this MCP server"),
            Case("fresh_mcp", ADMIN, True, 200, _MCP_SUCCESS),
            Case("fresh_personal_mcp", CREATOR, True, 200, _MCP_SUCCESS),
            Case("fresh_personal_mcp", MEMBER, False, 404, _MCP_NOT_FOUND),
            Case("fresh_personal_mcp", ADMIN, False, 404, _MCP_NOT_FOUND),
        ),
    ),
    # A private address: past a member's guard only for an admin, whose lookups then find
    # nothing (the address has no route here).
    ConditionalRoute(
        "api/routes/mcp_servers.py::discover_oauth_metadata_endpoint", "POST", f"{_MCP_ROOT}/oauth/discover",
        cases=(
            Case("org", MEMBER, False, 400, "must be a public http(s) URL"),
            Case("org", ADMIN, True, 200, '"metadataFound":false'),
        ),
        body={"url": "http://[fd00::1]:1/"},
    ),
    _mcp_listing("get_my_mcp_servers", f"{_MCP_ROOT}/my-mcp-servers", "shared_mcp",
                 Case("shared_mcp", MEMBER, False, 200, "{target}", absent=(MCP_SERVER_URL,))),
    # Nobody else can see the admin's agent; the member side of the rule is the listing above.
    _mcp_listing("get_agent_mcp_servers", f"{_MCP_ROOT}/agents/{{target}}", "admin_agent",
                 Case("admin_agent", MEMBER, False, 404, "not found")),
    # Making and editing an agent needs only a session. Naming the service
    # account it searches as needs an administrator, because that spends the
    # access an administrator granted the account — so these two routes refuse
    # a member on one field and on nothing else.
    #
    # Both allowed cases are stopped by the next check instead of writing
    # anything: the admin's create names an account that is not there, and the
    # admin's agent is not a service agent, so it cannot carry a binding. A
    # member never reaches either message, which is the point.
    ConditionalRoute(
        "api/routes/agent.py::create_agent", "POST", f"{_AGENTS}/create",
        cases=(
            Case("org", MEMBER, False, 403, _NOT_YOURS_TO_BIND, absent=(_NO_SUCH_ACCOUNT,)),
            Case("org", ADMIN, True, 400, _NO_SUCH_ACCOUNT, absent=(_NOT_YOURS_TO_BIND,)),
        ),
        body={
            "name": "it-admin-probe", "isServiceAccount": True,
            "serviceAccountUserId": ABSENT_SERVICE_ACCOUNT,
        },
    ),
    ConditionalRoute(
        "api/routes/agent.py::update_agent", "PUT", f"{_AGENTS}/{{target}}",
        cases=(
            # The member owns this one, so nothing but the binding can refuse them.
            Case("member_agent", CREATOR, False, 403, _NOT_YOURS_TO_BIND, absent=(_NOT_A_SERVICE_AGENT,)),
            Case("admin_agent", ADMIN, True, 400, _NOT_A_SERVICE_AGENT, absent=(_NOT_YOURS_TO_BIND,)),
        ),
        body={"serviceAccountUserId": ABSENT_SERVICE_ACCOUNT},
    ),
    # A connector limited to its creator (accessLimit) is kept from a member the
    # limit refuses: named by its id among an agent's sources, and left out of the
    # connector list. The admin sees it either way. The agent is shared with the
    # org, so the member is shown the agent and its source, only not the name.
    ConditionalRoute(
        "api/routes/agent.py::get_agent", "GET", f"{_AGENTS}/{{target}}",
        cases=(
            Case("limited_agent", MEMBER, False, 200, "{limited_connector}",
                 absent=("{limited_connector_name}",)),
            Case("limited_agent", ADMIN, True, 200, "{limited_connector_name}"),
        ),
    ),
    # An export names each source by its connector: one the limit refuses the member is
    # left out, as a source that is gone. The draft is exported, so no version is needed.
    ConditionalRoute(
        "api/routes/agent.py::export_agent", "GET", f"{_AGENTS}/{{target}}/export",
        cases=(
            Case("limited_agent", MEMBER, False, 200, "{limited_agent_name}",
                 absent=("{limited_connector_name}",)),
            Case("limited_agent", ADMIN, True, 200, "{limited_connector_name}"),
        ),
        params={"version": "draft"},
        needs_harness=True,
    ),
    ConditionalRoute(
        "api/routes/agent.py::get_agents", "GET", f"{_AGENTS}/",
        cases=(
            Case("limited_agent", MEMBER, False, 200, "{limited_connector}",
                 absent=("{limited_connector_name}",)),
            Case("limited_agent", ADMIN, True, 200, "{limited_connector_name}"),
        ),
        params={"search": "{limited_agent_name}", "limit": "50"},
    ),
    # Never synced, so both connectors are on the inactive list. The unlimited
    # team connector is the control: a member is shown every team connector but
    # the limited one.
    ConditionalRoute(
        f"{_ROUTER}::get_inactive_connector_instances", "GET", f"{_CONNECTORS}/inactive",
        cases=(
            Case("limited_connector", MEMBER, False, 200, '"connectors":', absent=("{target}",)),
            Case("limited_connector", ADMIN, True, 200, "{target}"),
            Case("team", MEMBER, True, 200, "{target}"),
        ),
    ),
    # The same rule on the active list. The unlimited active team connector is
    # the control.
    ConditionalRoute(
        f"{_ROUTER}::get_active_connector_instances", "GET", f"{_CONNECTORS}/active",
        cases=(
            Case("active_limited", MEMBER, False, 200, '"connectors":', absent=("{target}",)),
            Case("active_limited", ADMIN, True, 200, "{target}"),
            Case("active_team", MEMBER, True, 200, "{target}"),
        ),
    ),
    # The directory behind the people screen. Every row carries the `userId`
    # that binds an agent to a service account, and the gateway attaches the
    # groups each one belongs to, so a member asking for machine identities is
    # answered as though they had not asked. Nobody is refused: asking is
    # allowed, it just does not widen the listing.
    # Called where it is served. The gateway's `GET /users/graph/list` proxies
    # here and only forwards the flag; the rule itself lives on this route.
    ConditionalRoute(
        "api/routes/entity.py::get_users", "GET", "/api/v1/entity/user/list",
        cases=(
            Case("service_account", MEMBER, False, 200, "",
                 absent=("{service_account_email}",)),
            Case("service_account", ADMIN, True, 200, "{service_account_email}"),
        ),
        # Searched for by address, not just asked for: the listing is paged,
        # and a new account sorts by name among everyone else, so on a busy org
        # it would not be on the first page either way round.
        params={
            "includeServiceAccounts": "true", "limit": "100",
            "search": "{service_account_email}",
        },
        service=CONNECTOR_SERVICE,
    ),
    # The All team is the second copy of the same membership: every account is
    # put in it when it is created, and a member row carries the `userId` that
    # binds an agent to a service account, next to the address that gives it
    # away. `GET /team/{id}` has no membership check of its own, and
    # `GET /user/teams` embeds the same list per team. Nobody is refused; the
    # list is simply shorter for a member.
    ConditionalRoute(
        "api/routes/entity.py::get_team", "GET", "/api/v1/entity/team/{target}",
        cases=(
            Case("all_team", MEMBER, False, 200, "", absent=("{service_account_email}",)),
            Case("all_team", ADMIN, True, 200, "{service_account_email}"),
        ),
        service=CONNECTOR_SERVICE,
    ),
    # The member page the team screen actually loads.
    ConditionalRoute(
        "api/routes/entity.py::get_team_users", "GET", "/api/v1/entity/team/{target}/users",
        cases=(
            Case("all_team", MEMBER, False, 200, "", absent=("{service_account_email}",)),
            Case("all_team", ADMIN, True, 200, "{service_account_email}"),
        ),
        # Searched for, because the page is cut at 100 and sorted by nobody in
        # particular; and the filter runs before the cut, so a member's page
        # for this search is empty rather than short.
        params={"limit": "100", "search": "{service_account_email}"},
        service=CONNECTOR_SERVICE,
    ),
    ConditionalRoute(
        "api/routes/entity.py::get_user_teams", "GET", "/api/v1/entity/user/teams",
        cases=(
            Case("all_team", MEMBER, False, 200, "", absent=("{service_account_email}",)),
            Case("all_team", ADMIN, True, 200, "{service_account_email}"),
        ),
        params={"limit": "100"},
        service=CONNECTOR_SERVICE,
    ),
    # A team's OWNER may change or delete it, and so may any org admin; a member
    # with no role on the team gets the same 404 a missing team gets. The update
    # sends a blank name, so a caller who passes the check is stopped by the
    # name rule and nothing changes.
    ConditionalRoute(
        "api/routes/entity.py::update_team", "PUT", "/api/v1/entity/team/{target}",
        cases=(
            Case("creator_team", MEMBER, False, 404, "This team was removed"),
            Case("creator_team", CREATOR, True, 400, "Give the team a name."),
            Case("creator_team", ADMIN, True, 400, "Give the team a name."),
        ),
        body={"name": ""},
        service=CONNECTOR_SERVICE,
    ),
    ConditionalRoute(
        "api/routes/entity.py::delete_team", "DELETE", "/api/v1/entity/team/{target}",
        cases=(
            Case("fresh_creator_team", MEMBER, False, 404, "This team was removed"),
            Case("fresh_creator_team", CREATOR, True, 200, "Team deleted successfully"),
            Case("fresh_creator_team", ADMIN, True, 200, "Team deleted successfully"),
        ),
        service=CONNECTOR_SERVICE,
    ),
    # A shared /command is changed by those who govern it: an org command by an org admin only.
    # The member sees the org command, so a refusal is the rule and not a missing skill. The
    # admin changes one made for the case; the patch, whose text is not in the body, changes nothing.
    *(
        ConditionalRoute(
            f"api/routes/skills.py::{name}", method, f"{_SKILLS}/{{target}}{suffix}",
            cases=(
                Case(target, MEMBER, False, 403, _SHARED_ORG_COMMAND),
                Case(target, ADMIN, True, status, words, absent=(_SHARED_ORG_COMMAND,)),
            ),
            body=body, params=params or {},
        )
        for name, method, suffix, target, status, words, body, params in (
            ("update_skill", "PUT", "", "fresh_org_command", 200, "{target}",
             {"description": "Changed by the conditional-admin tests.", "body": "Say hello again.",
              "invocation": {"user": True, "model": False}}, None),
            ("patch_skill_body", "PATCH", "/body", "org_command", 400, "Patch failed",
             {"old_string": "it-cond-not-in-the-body", "new_string": "x"}, None),
            ("rename_skill", "POST", "/rename", "fresh_org_command", 200, "{target}",
             {"displayName": "{unique_name}"}, None),
            ("deprecate_skill", "POST", "/deprecate", "fresh_org_command", 200, '"status":"success"',
             {"reason": "Made by the conditional-admin tests."}, None),
            ("delete_skill", "DELETE", "", "fresh_org_command", 200, '"status":"success"', None, None),
            # No such version: past the check the rollback finds nothing to restore.
            ("rollback_skill", "POST", "/rollback", "org_command", 404, "not found",
             {"version": "999"}, None),
            ("write_resource", "PUT", "/resource", "fresh_org_command", 200, '"status":"success"',
             {"path": "notes.md", "content": "Made by the conditional-admin tests."}, None),
            ("remove_resource", "DELETE", "/resource", "org_command", 404, "Resource not found for this skill",
             None, {"path": "it-cond-absent.md"}),
        )
    ),
    ConditionalRoute(
        "api/routes/skills.py::upload_resource", "PUT", f"{_SKILLS}/{{target}}/resource/file",
        cases=(
            Case("fresh_org_command", MEMBER, False, 403, _SHARED_ORG_COMMAND),
            Case("fresh_org_command", ADMIN, True, 200, '"status":"success"', absent=(_SHARED_ORG_COMMAND,)),
        ),
        params={"path": "notes.md"},
        files={"file": ("notes.md", b"Made by the conditional-admin tests.", "text/plain")},
    ),
    # A skill's past versions are read by those who work on it. A member who only uses the org
    # command gets its current version alone; its first version answers as one that is not there.
    ConditionalRoute(
        "api/routes/skills.py::list_versions", "GET", f"{_SKILLS}/{{target}}/versions",
        cases=(
            Case("fresh_edited_org_command", MEMBER, False, 200, '"current":true', absent=('"version":"1.0.0"',)),
            Case("fresh_edited_org_command", ADMIN, True, 200, '"version":"1.0.0"'),
        ),
    ),
    ConditionalRoute(
        "api/routes/skills.py::get_version", "GET", f"{_SKILLS}/{{target}}/versions/1.0.0",
        cases=(
            Case("fresh_edited_org_command", MEMBER, False, 404, "Skill version not found."),
            Case("fresh_edited_org_command", ADMIN, True, 200, '"version":"1.0.0"'),
        ),
    ),
    # Only an org admin shares a /command with the whole org. The creator's own command is
    # refused; the admin's is shared.
    ConditionalRoute(
        "api/routes/skills.py::publish_command", "POST", f"{_SKILLS}/{{target}}/publish",
        cases=(
            Case("member_command", CREATOR, False, 403, _NOT_YOURS_TO_CHANGE),
            Case("fresh_admin_command", ADMIN, True, 200, "{target}", absent=(_NOT_YOURS_TO_CHANGE,)),
        ),
        body={"scope": "org"},
    ),
    # Where a /command may be shared: the org is offered to an org admin only.
    ConditionalRoute(
        "api/routes/skills.py::command_share_targets", "GET", f"{_SKILLS}/commands/share-targets",
        cases=(
            Case("org", MEMBER, False, 200, '"org":false', absent=('"org":true',)),
            Case("org", ADMIN, True, 200, '"org":true', absent=('"org":false',)),
        ),
    ),
    # The editor lists what the caller may change: an org command is left out for a member,
    # who still finds it in the / menu. (The admin also authored it; the member side is the rule.)
    ConditionalRoute(
        "api/routes/skills.py::list_skills", "GET", f"{_SKILLS}/",
        cases=(
            Case("org_command", MEMBER, False, 200, "", absent=("{target}",)),
            Case("org_command", ADMIN, True, 200, "{target}"),
        ),
        params={"q": "{target}"},
    ),
    # A learned proposal is decided by the person it was learned for or an org admin. A
    # proposal comes from a run, which the test world cannot make, so these aim at one that
    # is not there. The lookup comes first and is the org's own (skills.py _require_decider),
    # so an id no proposal of the org has is a 404 whoever asks, before the decider check.
    *(
        ConditionalRoute(
            f"api/routes/skills.py::{name}", "POST", f"{_SKILLS}/candidates/{ABSENT_CANDIDATE}/{step}",
            cases=(
                Case("org", MEMBER, True, 404, "Candidate not found", absent=(_NOT_YOUR_CANDIDATE,)),
                Case("org", ADMIN, True, 404, "Candidate not found", absent=(_NOT_YOUR_CANDIDATE,)),
            ),
            body={},
            same_for_everyone="a proposal comes from a run, which the test world cannot make, and an id "
                              "the org has no proposal for is not found whoever asks",
        )
        for name, step in (("approve_candidate", "approve"), ("reject_candidate", "reject"))
    ),
    ConditionalRoute(
        "api/routes/skills.py::get_pending_candidates", "GET", f"{_SKILLS}/candidates/pending",
        cases=(
            Case("org", MEMBER, True, 200, '"candidates"'),
            Case("org", ADMIN, True, 200, '"candidates"'),
        ),
        same_for_everyone="an admin also sees others' proposals, which come from runs the test world cannot make",
    ),
    # An import never binds a service account (the portable form leaves it out), so nobody
    # is refused for one; a document that is not an export is refused alike, and nothing is made.
    ConditionalRoute(
        "api/routes/agent.py::import_agent", "POST", f"{_AGENTS}/import",
        cases=(
            Case("org", MEMBER, True, 400, "not an agent export"),
            Case("org", ADMIN, True, 400, "not an agent export"),
        ),
        body={"agent": {}},
        same_for_everyone="an import never binds a service account",
        needs_harness=True,
    ),
    # A rollback rewrites the draft, whose binding check needs an admin only for a service
    # agent, which these tests do not make; an agent that is not there is not found alike.
    ConditionalRoute(
        "api/routes/agent.py::rollback_agent_version", "POST", f"{_AGENTS}/{{target}}/versions/1/rollback",
        cases=(
            Case("org", MEMBER, True, 404, "not found"),
            Case("org", ADMIN, True, 404, "not found"),
        ),
        body={},
        same_for_everyone="only a service agent's binding needs an admin, and these tests make none",
    ),
    # A knowledge base is published, and its publications listed or revoked, by an owner of
    # it or an org admin. The gateway serves these under the harness and forwards them to
    # the query service. The create's expiry is past, so whoever passes the check is
    # refused for that and nothing is published.
    ConditionalRoute(
        "api/routes/knowledge_publications.py::create_publication", "POST", _PUBLICATIONS,
        cases=(
            Case("published_kb", MEMBER, False, 403, _NOT_THE_OWNER),
            Case("published_kb", CREATOR, True, 422, "not in the future", absent=(_NOT_THE_OWNER,)),
            Case("published_kb", ADMIN, True, 422, "not in the future", absent=(_NOT_THE_OWNER,)),
        ),
        body={"containerKind": "kb", "containerId": "{target}", "audience": {"org": True},
              "mode": "answer_only", "expiresAt": 1},
        forwards_to=_KNOWLEDGE_PUBLICATIONS, needs_harness=True,
    ),
    ConditionalRoute(
        "api/routes/knowledge_publications.py::list_publications", "GET", _PUBLICATIONS,
        cases=(
            Case("published_kb", MEMBER, False, 403, _NOT_THE_OWNER),
            Case("published_kb", CREATOR, True, 200, '"publications"', absent=(_NOT_THE_OWNER,)),
            Case("published_kb", ADMIN, True, 200, '"publications"', absent=(_NOT_THE_OWNER,)),
        ),
        params={"containerKind": "kb", "containerId": "{target}"},
        forwards_to=_KNOWLEDGE_PUBLICATIONS, needs_harness=True,
    ),
    ConditionalRoute(
        "api/routes/knowledge_publications.py::revoke_publication", "DELETE", f"{_PUBLICATIONS}/{{target}}",
        cases=(
            Case("fresh_publication", MEMBER, False, 403, _NOT_THE_OWNER),
            Case("fresh_publication", CREATOR, True, 200, "{target}"),
            Case("fresh_publication", ADMIN, True, 200, "{target}"),
        ),
        forwards_to=f"{_KNOWLEDGE_PUBLICATIONS}/{{target}}", needs_harness=True,
    ),
    # The knowledge graph's team nodes: a member opens only their own teams, an admin any.
    ConditionalRoute(
        "api/routes/graph_view.py::expand", "POST", "/api/v1/graph/expand",
        cases=(
            Case("creator_team", MEMBER, False, 404, _NO_GRAPH_NODE),
            Case("creator_team", ADMIN, True, 200, "team:{target}"),
        ),
        body={"source": "knowledge", "nodeIds": ["team:{target}"]},
    ),
    ConditionalRoute(
        "api/routes/graph_view.py::revalidate", "POST", "/api/v1/graph/revalidate",
        cases=(
            Case("creator_team", MEMBER, False, 200, '"visible"', absent=("team:{target}",)),
            Case("creator_team", ADMIN, True, 200, "team:{target}"),
        ),
        body={"source": "knowledge", "nodeIds": ["team:{target}"]},
    ),
    ConditionalRoute(
        "api/routes/graph_view.py::access_path", "POST", "/api/v1/graph/access-path",
        cases=(
            Case("creator_team", MEMBER, False, 404, _NO_GRAPH_NODE),
            Case("creator_team", ADMIN, True, 200, "team:{target}"),
        ),
        body={"source": "knowledge", "nodeId": "team:{target}"},
    ),
    ConditionalRoute(
        "api/routes/graph_view.py::search", "POST", "/api/v1/graph/search",
        cases=(
            Case("creator_team", MEMBER, False, 200, '"nodes"', absent=("team:{target}",)),
            Case("creator_team", ADMIN, True, 200, "team:{target}"),
        ),
        body={"source": "knowledge", "query": "{target_name}"},
    ),
    # A team's id is no record's, and the knowledge graph has no paths.
    ConditionalRoute(
        "api/routes/graph_view.py::resolve", "POST", "/api/v1/graph/resolve",
        cases=(
            Case("creator_team", MEMBER, True, 404, _NO_GRAPH_NODE),
            Case("creator_team", ADMIN, True, 404, _NO_GRAPH_NODE),
        ),
        body={"source": "knowledge", "recordId": "{target}"},
        same_for_everyone="no role reaches a record it holds no permission on",
    ),
    ConditionalRoute(
        "api/routes/graph_view.py::path", "POST", "/api/v1/graph/path",
        cases=(
            Case("creator_team", MEMBER, True, 400, _NO_GRAPH_PATHS),
            Case("creator_team", ADMIN, True, 400, _NO_GRAPH_PATHS),
        ),
        body={"source": "knowledge", "fromId": "team:{target}", "toId": "team:{target}"},
        same_for_everyone="refused for every caller",
    ),
)

# The (target, caller, allowed) cases a connector rule must cover, by the rule's
# name in PYTHON_CONDITIONAL_ADMIN. A target's ``fresh_`` or ``listed_`` prefix
# is left off: it says how the connector is made, not whose it is.
REQUIRED_CASES: dict[str, frozenset[tuple[str, str, bool]]] = {
    "team connectors need admin": frozenset({
        ("team", MEMBER, False), ("team", ADMIN, True),
        ("personal", CREATOR, True), ("personal", MEMBER, False), ("personal", ADMIN, False),
    }),
    "creator or admin": frozenset({
        ("team", MEMBER, False), ("team", ADMIN, True),
        ("personal", CREATOR, True), ("personal", MEMBER, False), ("personal", ADMIN, True),
    }),
    "team scope needs admin": frozenset({
        ("team", MEMBER, False), ("team", ADMIN, True), ("personal", MEMBER, True),
    }),
    "admin widens the listing": frozenset({
        ("team", ADMIN, True), ("team", MEMBER, False),
        ("personal", CREATOR, True), ("personal", MEMBER, False), ("personal", ADMIN, False),
    }),
}


def whose(target: str) -> str:
    return target.removeprefix("fresh_").removeprefix("listed_")


# Rows and groups a downstream build adds (helper/suite_extensions.py). Last, so
# the extension can build its rows with everything above.
_extensions = suite_extensions.modules("admin_route_conditional_table")
CONDITIONAL_ROUTES = suite_extensions.add_rows(
    CONDITIONAL_ROUTES, "CONDITIONAL_ROUTES", _extensions, key=lambda route: route.handler)
WORLD_GROUPS = suite_extensions.add_groups(
    WORLD_GROUPS, "WORLD_GROUPS", _extensions, reserved=FRESH_KEYS | DERIVED_KEYS)
WORLD_KEYS = frozenset(key for keys in WORLD_GROUPS.values() for key in keys)
