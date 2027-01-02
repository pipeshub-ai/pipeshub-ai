"""Every admin-only route, and how to call it as a member and as an admin.

``unit/test_admin_route_inventory.py`` compares this table with the routes
``helper/admin_routes.py`` finds in the source, so a route that gains an admin
check without a row here fails a test on every pull request. The live suite,
``permissions/test_admin_routes.py``, then calls each row as a signed-in member
(who must be refused) and as the admin (who must get past the check).

How the requests are shaped:

* Path parameters are filled with a well-formed id that exists nowhere, so a
  member's request is valid and reaches the admin check even on routes that
  validate before it.
* ``invalid`` admin requests replace every path parameter with ``not-an-id``
  and send ``[]`` as the body. Only used where a validator runs *after* the
  admin check, so the admin gets past the check and is then stopped by the
  validator before anything is written.
* ``same`` admin requests are the member's request unchanged: reads, and
  writes aimed at an id that does not exist.
* A row with ``admin=None`` says why the admin side is not called: passing the
  check there would change the shared test org (delete it, wipe the vector
  store, rewrite its sign-in settings). The member side still runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from helper import suite_extensions
from helper.admin_route_conditional_table import HARNESS_OFF, HARNESS_OFF_FOR_ORG

# A well-formed Mongo ObjectId that no document has.
ABSENT_ID = "65f0c0ffee00000000000000"
INVALID_ID = "not-an-id"

# userAdminCheck throws ForbiddenError with
# ADMIN_ACCESS_REQUIRED_MESSAGE (user_management/services/user-admin.service.ts).
NODE_REFUSAL_STATUS = 403
NODE_REFUSAL_MESSAGE = "You need admin access to do this. Ask an admin in your organisation."
# The wording Node used before #3696 (with HTTP 400); seeing it means that refusal is back.
OLD_NODE_REFUSAL_MESSAGE = "Admin access required"


@dataclass(frozen=True)
class AdminRoute:
    method: str
    path: str
    member_body: Any = field(default_factory=dict)
    # "same", "invalid", or None with ``why_no_admin`` filled in.
    admin: str | None = "same"
    why_no_admin: str = ""
    # Multipart upload instead of JSON (the org logo route checks the file first).
    upload: bool = False
    # For Python routes: the handler in backend/python/app this row covers,
    # and the words its refusal carries.
    handler: str = ""
    refusal_status: int = NODE_REFUSAL_STATUS
    refusal_words: str = NODE_REFUSAL_MESSAGE

    @property
    def key(self) -> tuple[str, str]:
        return self.method, self.path

    @property
    def id(self) -> str:
        return f"{self.method} {self.path}"

    def url_path(self, value: str) -> str:
        return re.sub(r":\w+|\{\w+\}", value, self.path)


@dataclass(frozen=True)
class NotServed:
    """A row's route that this build does not serve at all, and why.

    The row is taken out of ``NODE_ADMIN_ROUTES``, so no test calls it.
    ``unit/test_admin_route_inventory.py`` fails while the route inventory lists a route
    that answers it, admin-gated or not, so an entry cannot hide a dropped admin check.
    """

    method: str
    path: str
    why: str

    @property
    def key(self) -> tuple[str, str]:
        return self.method, self.path

    @property
    def id(self) -> str:
        return f"{self.method} {self.path}"


def _no_admin(method: str, path: str, why: str, **kw: Any) -> AdminRoute:
    return AdminRoute(method, path, admin=None, why_no_admin=why, **kw)


_CM = "/api/v1/configurationManager"
_HARNESS = "/api/v1/agent-harness"
_HARNESS_ADMIN = f"{_HARNESS}/admin"

NODE_ADMIN_ROUTES: tuple[AdminRoute, ...] = (
    # orgAuthConfig.routes.ts (router-level userAdminCheck)
    AdminRoute("GET", "/api/v1/orgAuthConfig/authMethods"),
    AdminRoute("GET", "/api/v1/orgAuthConfig/signInRemoval"),
    _no_admin("POST", "/api/v1/orgAuthConfig",
              "sets the org's sign-in methods; nothing after the check stops a write"),
    AdminRoute("POST", "/api/v1/orgAuthConfig/updateAuthMethod", admin="invalid"),
    # configuration_manager/routes/cm_routes.ts
    AdminRoute("POST", f"{_CM}/storageConfig", admin="invalid"),
    AdminRoute("GET", f"{_CM}/storageConfig"),
    AdminRoute("POST", f"{_CM}/smtpConfig", admin="invalid"),
    AdminRoute("GET", f"{_CM}/connectors/atlassian/config"),
    AdminRoute("POST", f"{_CM}/connectors/atlassian/config", admin="invalid"),
    AdminRoute("GET", f"{_CM}/connectors/onedrive/config"),
    AdminRoute("GET", f"{_CM}/connectors/sharepoint/config"),
    AdminRoute("POST", f"{_CM}/connectors/sharepoint/config", admin="invalid"),
    AdminRoute("POST", f"{_CM}/connectors/onedrive/config", admin="invalid"),
    AdminRoute("GET", f"{_CM}/smtpConfig"),
    _no_admin("DELETE", f"{_CM}/smtpConfig",
              "deletes the org's SMTP settings; nothing after the check stops it"),
    AdminRoute("PUT", f"{_CM}/smtpConfig/enabled", member_body={"enabled": True}, admin="invalid"),
    AdminRoute("GET", f"{_CM}/authConfig/microsoft"),
    AdminRoute("POST", f"{_CM}/authConfig/microsoft", admin="invalid"),
    AdminRoute("GET", f"{_CM}/authConfig/google"),
    AdminRoute("POST", f"{_CM}/authConfig/google", admin="invalid"),
    # ee/modules/auth/routes/saml.routes.ts (mounted under configurationManager)
    AdminRoute("GET", f"{_CM}/authConfig/sso"),
    AdminRoute("POST", f"{_CM}/authConfig/sso", admin="invalid"),
    AdminRoute("POST", f"{_CM}/platform/settings", admin="invalid"),
    AdminRoute("GET", f"{_CM}/platform/settings"),
    AdminRoute("GET", f"{_CM}/platform/janitor"),
    AdminRoute("GET", f"{_CM}/platform/feature-flags/available"),
    AdminRoute("GET", f"{_CM}/secretReveal"),
    AdminRoute("GET", f"{_CM}/slack-bot"),
    AdminRoute("POST", f"{_CM}/slack-bot", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/slack-bot/:configId", admin="invalid"),
    AdminRoute("DELETE", f"{_CM}/slack-bot/:configId", admin="invalid"),
    AdminRoute("GET", f"{_CM}/prompts/system"),
    # mcp/routes/mcp-access.routes.ts
    AdminRoute("GET", f"{_CM}/mcp/access"),
    AdminRoute("PUT", f"{_CM}/mcp/access", admin="invalid"),
    AdminRoute("GET", f"{_CM}/mcp/access/tools"),
    _no_admin("PUT", f"{_CM}/prompts/system",
              "replaces the org's system prompt; nothing after the check stops a write"),
    _no_admin("POST", f"{_CM}/connectors/googleWorkspaceCredentials",
              "stores an uploaded credentials file for the org"),
    AdminRoute("GET", f"{_CM}/connectors/googleWorkspaceCredentials"),
    AdminRoute("GET", f"{_CM}/connectors/googleWorkspaceOauthConfig"),
    AdminRoute("POST", f"{_CM}/connectors/googleWorkspaceOauthConfig", admin="invalid"),
    AdminRoute("POST", f"{_CM}/aiModelsConfig", admin="invalid"),
    AdminRoute("GET", f"{_CM}/aiModelsConfig"),
    AdminRoute("GET", f"{_CM}/ai-models/registry/capabilities"),
    AdminRoute("GET", f"{_CM}/ai-models/registry/:providerId/schema"),
    AdminRoute("GET", f"{_CM}/ai-models/registry"),
    AdminRoute("GET", f"{_CM}/ai-models"),
    AdminRoute("GET", f"{_CM}/ai-models/roles"),
    _no_admin("PUT", f"{_CM}/ai-models/roles",
              "reassigns which model plays each role for the org; no validator follows the check"),
    AdminRoute("GET", f"{_CM}/ai-models/download-progress"),
    AdminRoute("GET", f"{_CM}/ai-mode"),
    AdminRoute("POST", f"{_CM}/ai-mode/preview", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/ai-mode", admin="invalid"),
    AdminRoute("GET", f"{_CM}/ai-models/:modelType", admin="invalid"),
    AdminRoute("POST", f"{_CM}/ai-models/providers", admin="invalid"),
    AdminRoute("POST", f"{_CM}/ai-models/discover", admin="invalid"),
    AdminRoute("POST", f"{_CM}/ai-models/providers/batch", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/ai-models/connections/:connectionId/credentials", admin="invalid"),
    _no_admin("POST", f"{_CM}/ai-models/prepare-model",
              "starts preparing a local model; no validator follows the check"),
    AdminRoute("PUT", f"{_CM}/ai-models/connections/:connectionId/identity-forwarding", admin="invalid"),
    AdminRoute("GET", f"{_CM}/ai-models/identity-policy"),
    AdminRoute("PUT", f"{_CM}/ai-models/identity-policy", admin="invalid"),
    AdminRoute("POST", f"{_CM}/ai-models/identity/preview", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/ai-models/providers/:modelType/:modelKey", admin="invalid"),
    AdminRoute("DELETE", f"{_CM}/ai-models/providers/:modelType/:modelKey", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/ai-models/default/:modelType/:modelKey", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/web-search/settings", admin="invalid"),
    AdminRoute("POST", f"{_CM}/web-search/providers", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/web-search/providers/:providerKey", admin="invalid"),
    AdminRoute("DELETE", f"{_CM}/web-search/providers/:providerKey", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/web-search/default/:providerKey", admin="invalid"),
    AdminRoute("POST", f"{_CM}/frontendPublicUrl", admin="invalid"),
    AdminRoute("POST", f"{_CM}/connectorPublicUrl", admin="invalid"),
    AdminRoute("PUT", f"{_CM}/metricsCollection/toggle", admin="invalid"),
    AdminRoute("GET", f"{_CM}/metricsCollection"),
    AdminRoute("PATCH", f"{_CM}/metricsCollection/pushInterval", admin="invalid"),
    AdminRoute("PATCH", f"{_CM}/metricsCollection/serverUrl", admin="invalid"),
    # crawling_manager/routes/cm_routes.ts
    AdminRoute("GET", "/api/v1/crawlingManager/schedule/all"),
    _no_admin("DELETE", "/api/v1/crawlingManager/schedule/all",
              "removes every sync schedule in the org"),
    # enterprise_search/routes/es.routes.ts (agent router): which agents use a model or a web search provider
    AdminRoute("GET", "/api/v1/agents/model-usage/:model_key"),
    AdminRoute("GET", "/api/v1/agents/web-search-usage/:provider"),
    # oauth_provider routes
    AdminRoute("PUT", "/api/v1/oauth-clients/:appId/token-identity", admin="invalid"),
    AdminRoute("GET", "/api/v1/personal-access-tokens/admin"),
    AdminRoute("DELETE", "/api/v1/personal-access-tokens/admin/:tokenId", admin="invalid"),
    # Publishing is an admin's; a member is refused before the prompt is looked up.
    AdminRoute("POST", "/api/v1/prompt-library/:promptId/publish"),
    AdminRoute("POST", "/api/v1/prompt-library/:promptId/unpublish"),
    # dashboards/routes/dashboards.routes.ts. An administrator's list names whose dashboards it is about: without that the
    # validator after the check refuses it.
    AdminRoute("GET", "/api/v1/dashboards/admin/shared"),
    AdminRoute("POST", "/api/v1/dashboards/:dashboardId/admin-unshare", admin="invalid"),
    # data_explorer/routes/data-explorer.routes.ts (router-level access check, userAdminCheck in this build); mounted
    # only when the install sets DATA_EXPLORER_ENABLED. Node validates no body and relays every request to the query
    # service, so only the read is called as the admin.
    AdminRoute("GET", "/api/v1/data-explorer/status"),
    _no_admin("POST", "/api/v1/data-explorer/session",
              "starts an explorer session for the admin; nothing in Node after the check stops it"),
    *(_no_admin("POST", f"/api/v1/data-explorer/graph/{op}",
                "relayed to the query service with no Node validator after the check and no id to aim at")
      for op in ("schema", "search", "node", "expand")),
    AdminRoute("GET", "/api/v1/service-tokens"),
    AdminRoute("POST", "/api/v1/service-tokens", admin="invalid"),
    AdminRoute("GET", "/api/v1/service-tokens/scopes"),
    AdminRoute("DELETE", "/api/v1/service-tokens/:tokenId", admin="invalid"),
    # No rows for /api/v1/service-account-delegations, deliberately. Letting a
    # service account act as a named person is an Enterprise capability; this
    # build mounts a stub that answers the capability probe and 501s the rest
    # (oauth_provider/routes/delegation.routes.ts), with no admin check to
    # test. The Enterprise overlay carries the admin-gated router, so the rows
    # belong in whatever inventory covers that build, not this one.
    # tokens_manager/routes/connectors.routes.ts
    _no_admin("POST", "/api/v1/connectors/vector-store/cleanup",
              "drops and recreates the org's vector collection"),
    _no_admin("POST", "/api/v1/connectors/vector-store/reindex",
              "re-embeds every connector in the org"),
    _no_admin("POST", "/api/v1/connectors/getTokenFromCode",
              "exchanges an OAuth code and stores the result; no validator follows the check"),
    # tokens_manager/routes/health.routes.ts (read-only: estimates index memory)
    AdminRoute("GET", "/api/v1/health/vector-db/memory"),
    # Same file (read-only: status of the health checks that are not critical)
    AdminRoute("GET", "/api/v1/health/services/extra"),
    # Same file (read-only: whether a newer release is out)
    AdminRoute("GET", "/api/v1/health/updates"),
    # Same file. The admin's request names no offered release, so it is refused before anything is written.
    AdminRoute("POST", "/api/v1/health/updates/upgrade", admin="invalid", member_body={"version": "0.0.0"}),
    # tokens_manager/routes/build-info.routes.ts (read-only: the version and commit settings show)
    AdminRoute("GET", "/api/v1/build-info"),
    # ee/modules/license/license-boot.ts (ORG_ADMIN scope, then userAdminCheck)
    AdminRoute("GET", "/api/v1/license"),
    # The admin's body is not a licence file, so the licence check refuses it (400) before anything is stored.
    AdminRoute("POST", "/api/v1/license", admin="admin_body"),
    # Trial, development key, purchase and subscription: an admin's request goes on to the billing service.
    AdminRoute("POST", "/api/v1/license/trial/start",
        admin=None, why_no_admin="registers with the billing service and asks it to email a trial code"),
    AdminRoute("POST", "/api/v1/license/trial/verify",
        admin=None, why_no_admin="asks the billing service for the trial key and installs it"),
    AdminRoute("POST", "/api/v1/license/email/start",
        admin=None, why_no_admin="registers with the billing service and asks it to email a code"),
    AdminRoute("POST", "/api/v1/license/email/verify",
        admin=None, why_no_admin="asks the billing service to check the emailed code"),
    AdminRoute("POST", "/api/v1/license/development",
        admin=None, why_no_admin="asks the billing service for a development key and installs it"),
    AdminRoute("GET", "/api/v1/license/plans",
        admin=None, why_no_admin="asks the billing service for its prices and launch offer"),
    AdminRoute("POST", "/api/v1/license/checkout",
        admin=None, why_no_admin="opens a checkout on the billing service and stores its poll token"),
    AdminRoute("POST", "/api/v1/license/checkout/poll",
        admin=None, why_no_admin="asks the billing service for a checkout's status and installs a paid key"),
    AdminRoute("POST", "/api/v1/license/checkout/returned",
        admin=None, why_no_admin="tells the billing service a checkout was left unpaid"),
    AdminRoute("GET", "/api/v1/license/subscription",
        admin=None, why_no_admin="asks the billing service for the subscription and installs a newer key"),
    AdminRoute("POST", "/api/v1/license/subscription/seats",
        admin=None, why_no_admin="changes the seats on the billing service, which charges the card on file"),
    AdminRoute("POST", "/api/v1/license/subscription/portal",
        admin=None, why_no_admin="asks the billing service for a billing portal link"),
    # No row for GET /api/v1/license/notice: any signed-in user reads it (ORG_READ, no admin check).
    # No row for GET /api/v1/license/grace: public on purpose, no sign-in; it answers only when the upgrade grace ends.
    # user_management/routes/org.routes.ts
    AdminRoute("PUT", "/api/v1/org", admin="invalid"),
    _no_admin("DELETE", "/api/v1/org", "deletes the test org"),
    _no_admin("PUT", "/api/v1/org/logo",
              "replaces the org's logo (the file is checked before the admin check)",
              upload=True),
    _no_admin("DELETE", "/api/v1/org/logo", "removes the org's logo"),
    AdminRoute("PUT", "/api/v1/org/onboarding-status", admin="invalid"),
    # user_management/routes/service-accounts.routes.ts
    AdminRoute("GET", "/api/v1/service-accounts"),
    AdminRoute("POST", "/api/v1/service-accounts", admin="invalid"),
    AdminRoute("GET", "/api/v1/service-accounts/:id"),
    AdminRoute("PATCH", "/api/v1/service-accounts/:id", admin="invalid"),
    AdminRoute("DELETE", "/api/v1/service-accounts/:id", admin="invalid"),
    # user_management/routes/userGroups.routes.ts
    _no_admin("POST", "/api/v1/userGroups",
              "the body is validated before the admin check, so an admin request that "
              "reaches the check creates a group",
              member_body={"type": "custom", "name": "it-admin-probe"}),
    AdminRoute("GET", "/api/v1/userGroups"),
    AdminRoute("PUT", "/api/v1/userGroups/:groupId", admin="invalid"),
    AdminRoute("DELETE", "/api/v1/userGroups/:groupId", admin="invalid"),
    AdminRoute("POST", "/api/v1/userGroups/add-users", admin="invalid"),
    AdminRoute("POST", "/api/v1/userGroups/remove-users", admin="invalid"),
    # user_management/routes/users.routes.ts
    AdminRoute("GET", "/api/v1/users/:id/email"),
    AdminRoute("PUT", "/api/v1/users/:id/unblock"),
    AdminRoute("PUT", "/api/v1/users/:id/deactivate"),
    AdminRoute("PUT", "/api/v1/users/:id/reactivate"),
    _no_admin("POST", "/api/v1/users",
              "creates a user; every member in these suites is created through it as the admin",
              member_body={"fullName": "IT Admin Probe", "email": "it-admin-probe@test-pipeshub.com"}),
    AdminRoute("DELETE", "/api/v1/users/:id"),
    AdminRoute("GET", "/api/v1/users/:id/adminCheck"),
    # configuration_manager/routes/cm_routes.ts (Slack identity links)
    AdminRoute("GET", f"{_CM}/slack-bot/identity-links"),
    AdminRoute("DELETE", f"{_CM}/slack-bot/identity-links/:teamId/:slackUserId"),
    # agent-harness/transport/admin-routes.ts. The write is validated after the admin check, so
    # the admin's malformed request stores nothing.
    AdminRoute("GET", f"{_HARNESS_ADMIN}/dependencies"),
    AdminRoute("PUT", f"{_HARNESS_ADMIN}/coding-engine", admin="invalid"),
)


def _py(method: str, path: str, handler: str, **kw: Any) -> AdminRoute:
    kw.setdefault("refusal_status", 403)
    kw.setdefault("refusal_words", "admin")
    return AdminRoute(method, path, handler=handler, **kw)


_MCP = "/api/v1/mcp-servers"
_API_TOOLSETS = "/api/v1/api-toolsets"
_API_TOOLSET_BODY = {"name": "it-admin-probe", "baseUrl": "https://it-admin-probe.invalid", "operations": []}
_TOOLSETS = "/api/v1/toolsets"
_OAUTH_BODY = {"oauthInstanceName": "it-admin-probe", "config": {"clientId": "x"},
               "baseUrl": "http://localhost"}

# Python handlers that refuse every member, called through the Node gateway the
# way the web app calls them. Python answers 403; Node passes it through.
PYTHON_ADMIN_ROUTES: tuple[AdminRoute, ...] = (
    # A member gets the 404 of a route that does not exist, not a 403, so the route does not confirm it is there.
    _py("GET", "/api/v1/connectors/:connectorId/permissions/explain",
        "connectors/api/permission_explain_router.py::explain_permission",
        refusal_status=404, refusal_words="not found"),
    # Python checks the admin before it reads the body, so an admin sending an
    # empty config gets "config is required" and nothing is written.
    _py("POST", "/api/v1/oauth/:connectorType", "connectors/api/router.py::create_oauth_config",
        member_body=_OAUTH_BODY, admin="admin_body"),
    _py("PUT", "/api/v1/oauth/:connectorType/:configId",
        "connectors/api/router.py::update_oauth_config", member_body=_OAUTH_BODY),
    _py("DELETE", "/api/v1/oauth/:connectorType/:configId",
        "connectors/api/router.py::delete_oauth_config"),
    # Node refuses this one itself, with its own message, before proxying.
    _py("PUT", "/api/v1/knowledgeBase/demo-data/workspace",
        "modules/demo_data/router.py::set_demo_data_workspace",
        member_body={"enabled": False}, refusal_words="Only admins",
        admin=None, why_no_admin="turns the sample workspace on or off for the whole org"),
    _py("GET", f"{_MCP}/instances", "api/routes/mcp_servers.py::list_instances"),
    # An admin's request carries no usable spec, so the compiler stops it and nothing is saved.
    _py("POST", f"{_API_TOOLSETS}/validate", "api/routes/api_toolsets.py::validate_api_toolset_spec",
        member_body={"spec": "not a spec"}, admin="admin_body"),
    _py("POST", f"{_API_TOOLSETS}/instances", "api/routes/api_toolsets.py::create_api_toolset",
        member_body=_API_TOOLSET_BODY, admin="admin_body"),
    _py("GET", f"{_API_TOOLSETS}/instances/:instanceId/config", "api/routes/api_toolsets.py::get_api_toolset_config"),
    _py("PUT", f"{_API_TOOLSETS}/instances/:instanceId", "api/routes/api_toolsets.py::update_api_toolset",
        member_body=_API_TOOLSET_BODY),
    _py("DELETE", f"{_API_TOOLSETS}/instances/:instanceId", "api/routes/api_toolsets.py::delete_api_toolset"),
    _py("PUT", f"{_API_TOOLSETS}/instances/:instanceId/shared-credentials",
        "api/routes/api_toolsets.py::save_api_toolset_shared_credentials", member_body={"apiKey": "it-admin-probe"}),
    _py("DELETE", f"{_API_TOOLSETS}/instances/:instanceId/shared-credentials",
        "api/routes/api_toolsets.py::delete_api_toolset_shared_credentials"),
    _py("GET", f"{_API_TOOLSETS}/instances/:instanceId/shared-credentials/oauth/authorize",
        "api/routes/api_toolsets.py::start_api_toolset_shared_oauth"),
    _py("PUT", f"{_TOOLSETS}/oauth-configs/:toolsetType/:oauthConfigId",
        "api/routes/toolsets.py::update_toolset_oauth_config",
        member_body={"clientId": "x"}),
    _py("DELETE", f"{_TOOLSETS}/oauth-configs/:toolsetType/:oauthConfigId",
        "api/routes/toolsets.py::delete_toolset_oauth_config"),
    _py("GET", f"{_TOOLSETS}/agents-awaiting-confirmation",
        "api/routes/toolsets.py::list_agents_awaiting_confirmation"),
    # A member gets the 404 of a missing connector, so the route does not confirm the connector exists.
    _py("GET", "/api/v1/connectors/:connectorId/permissions/status",
        "connectors/api/router.py::get_permission_status", refusal_status=404, refusal_words="removed"),
    # The same 404 for a member; an admin's request names a connector that does not exist, so nothing is written.
    _py("PATCH", "/api/v1/connectors/:connectorId/permissions/filter",
        "connectors/api/router.py::set_permission_filter", member_body={"mode": "legacy"}, refusal_status=404, refusal_words="removed"),
    # Per-user access: Node answers a member with the 404 of a route that does not exist. The admin's
    # request names no connector, so the connector service answers 404 and nothing is sent or removed.
    _py("GET", "/api/v1/connectors/:connectorId/user-access/roster",
        "connectors/api/user_access_router.py::get_roster", refusal_status=404, refusal_words="not found"),
    _py("POST", "/api/v1/connectors/:connectorId/user-access/invites",
        "connectors/api/user_access_router.py::send_invites", member_body={"all": True},
        refusal_status=404, refusal_words="not found"),
    _py("GET", "/api/v1/connectors/:connectorId/user-access/users",
        "connectors/api/user_access_router.py::list_connected_users", refusal_status=404, refusal_words="not found"),
    _py("DELETE", "/api/v1/connectors/:connectorId/user-access/users/:userId",
        "connectors/api/user_access_router.py::remove_connected_user", refusal_status=404, refusal_words="not found"),
    # A custom source, for a signed-in admin of its organization: anyone else, its creator included, gets the 404 of
    # a source that does not exist, before the body is read. The admin's request names no source, so it gets the same
    # 404 and nothing is written: here a member and an admin look alike. The two are told apart on a source that exists
    # in backend/python/tests/unit/connectors/sources/custom_source/test_admin_router.py.
    *(_py(method, f"/api/v1/connectors/:connectorId/ingest-admin{path}",
          f"connectors/sources/custom_source/admin_router.py::{handler}",
          refusal_status=404, refusal_words="There is no such source")
      for method, path, handler in (
          ("GET", "/settings", "read_settings"),
          ("PUT", "/settings", "save_settings"),
          ("POST", "/readers", "read_readers"),
          ("POST", "/explain", "explain_access"),
          ("GET", "/held-emails", "list_held_emails"),
          ("POST", "/held-emails/confirm", "confirm_held_email"),
          ("GET", "/problems", "list_problems"),
          ("POST", "/credentials/:clientId/revoke-and-close", "revoke_and_close"),
          ("POST", "/reopen", "reopen"),
          ("GET", "/full-sync", "read_full_sync"),
          ("POST", "/full-sync/:holdId/decision", "decide_full_sync"),
      )),
    # Moves every skill of one user to another. The admin's request names users that do not exist, so it is
    # answered 404 and nothing moves.
    _py("POST", "/api/v1/skills/_transfer", "api/routes/skills.py::transfer_skills",
        member_body={"fromUserId": ABSENT_ID, "toUserId": ABSENT_ID}, admin="admin_body"),
)

# The admin body for rows marked ``admin="admin_body"``: past the admin check,
# each is refused by the handler's own input check before anything is stored.
ADMIN_BODIES: dict[tuple[str, str], Any] = {
    ("POST", "/api/v1/oauth/:connectorType"): {
        "oauthInstanceName": "it-admin-probe", "config": {}, "baseUrl": "http://localhost",
    },
    ("POST", f"{_API_TOOLSETS}/validate"): {"spec": "not a spec"},
    ("POST", "/api/v1/skills/_transfer"): {"fromUserId": ABSENT_ID, "toUserId": ABSENT_ID},
    ("POST", "/api/v1/license"): {"license": "not a licence file"},
    ("POST", f"{_API_TOOLSETS}/instances"): _API_TOOLSET_BODY,
}

# Python handlers that reach an admin check but sit behind Node's
# userAdminCheck, so the Node rows above already cover them.
PYTHON_BEHIND_NODE_ADMIN = frozenset({
    "connectors/api/router.py::cleanup_vector_store",
    "connectors/api/router.py::reindex_vector_store",
    "connectors_main.py::vector_db_memory_check",
})

_AGENT_CREDENTIALS = "admin-only where agent credentials are (an edition setting); otherwise any editor of the agent"

# Python handlers that ask whether the caller is an admin but let members
# through for some inputs, so there is no single "member is refused" request.
# helper/admin_route_conditional_table.py holds the live cases for each one.
PYTHON_CONDITIONAL_ADMIN = {
    # Team-scoped connectors need an admin; a personal one is its creator's alone.
    "connectors/api/router.py::create_connector_instance": "team scope needs admin",
    "connectors/api/router.py::delete_connector_instance": "creator or admin",
    "connectors/api/router.py::get_connector_deletion_status": "creator or admin, the delete's gate",
    "connectors/api/router.py::get_connector_instance": "team connectors need admin",
    "connectors/api/router.py::get_connector_instance_config": "team connectors need admin",
    "connectors/api/router.py::get_connector_instance_filters": "team connectors need admin",
    "connectors/api/router.py::get_filter_field_options": "team connectors need admin",
    "connectors/api/router.py::save_connector_instance_filters": "team connectors need admin",
    "connectors/api/router.py::toggle_connector_instance": "team connectors need admin",
    "connectors/api/router.py::update_connector_records_when_off": "team connectors need admin",
    "connectors/api/router.py::update_connector_instance_auth_config": "team connectors need admin",
    # Only when the check is for an instance being edited; a new connector's has no admin check.
    "connectors/api/router.py::check_connector_connection": "team connectors need admin",
    "connectors/api/router.py::update_connector_instance_config": "team connectors need admin",
    "connectors/api/router.py::update_connector_instance_filters_sync_config": "team connectors need admin",
    "connectors/api/router.py::update_connector_instance_name": "team connectors need admin",
    "connectors/api/router.py::get_oauth_authorization_url": "team connectors need admin",
    "connectors/api/router.py::handle_oauth_callback": "team connectors need admin",
    "connectors/api/router.py::reindex_connector": "team connectors need admin",
    "connectors/api/router.py::stop_connector_sync": "team connectors need admin",
    # Admin changes what is returned (all instances, unmasked secrets), never refuses.
    "connectors/api/router.py::get_connector_instances": "admin widens the listing",
    "connectors/api/router.py::get_configured_connector_instances": "admin widens the listing",
    "connectors/api/router.py::get_connector_registry": "same types for every caller",
    "connectors/api/router.py::get_active_agent_instances": "admin widens the listing",
    "connectors/api/router.py::get_all_oauth_configs": "no caller gets secrets",
    "connectors/api/router.py::list_oauth_configs": "secrets are masked for members",
    "connectors/api/router.py::get_oauth_config_by_id": "secrets are masked for members",
    "api/routes/toolsets.py::get_toolset_instances": "secrets are masked for members",
    "api/routes/toolsets.py::get_toolset_instance": "secrets are masked for members",
    "api/routes/toolsets.py::list_toolset_oauth_configs": "secrets are masked for members",
    # Everyone reads an org toolset's tool approvals; the admin flag says who may change them.
    # A personal toolset's are its owner's alone.
    "api/routes/toolsets.py::get_toolset_tool_rules": "members read, admins edit",
    # The listing is the same for an admin; the flag only labels the root `permissions` block.
    "connectors/sources/localKB/api/knowledge_hub_router.py::get_knowledge_hub_root_nodes":
        "admin flag fills the root permissions block",
    "connectors/sources/localKB/api/knowledge_hub_router.py::get_knowledge_hub_children_nodes":
        "admin flag is read but unused below a parent",
    # Members add toolsets of their own: an org toolset is the admins', a personal one its
    # owner's, and nobody else (the admin included) finds a personal one.
    "api/routes/toolsets.py::create_toolset_instance": "a member's new toolset is personal",
    "api/routes/toolsets.py::update_toolset_instance": "a personal toolset is its owner's",
    "api/routes/toolsets.py::delete_toolset_instance": "a personal toolset is its owner's",
    "api/routes/toolsets.py::update_toolset_tool_rules": "a personal toolset's rules are its owner's",
    # A service account agent's own credentials answer for everyone who uses the agent. Where the edition
    # says so (`agent_credentials_admin_only`), only an org admin sets them; otherwise any editor of it does.
    "api/routes/toolsets.py::authenticate_agent_toolset": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::get_agent_toolset_oauth_url": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::handle_toolset_oauth_callback": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::reauthenticate_agent_toolset": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::remove_agent_toolset_credentials": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::update_agent_toolset_credentials": _AGENT_CREDENTIALS,
    "api/routes/toolsets.py::confirm_agent_tools":
        "an ordinary agent has nothing to confirm; a service account agent's tools need admin",
    # Record reads: the caller's own access to the record decides, admin or not.
    # The admin flag only reaches the connector loader, which refuses nobody on it.
    "connectors/api/router.py::stream_record": "record permission, admin or not",
    # Only built-in skills need an admin to switch on or off; a member's own
    # skill is theirs alone.
    "api/routes/skills.py::disable_skill": "built-in skills need admin",
    "api/routes/skills.py::enable_skill": "built-in skills need admin",
    # A custom skill is deleted by its owner alone, whoever it is shared with; a built-in skill by nobody,
    # though only an admin gets past the availability check to be told so.
    "api/routes/skills.py::delete_skill": "its owner deletes a skill; built-in skills need admin",
    # A learned proposal is decided by the person it was learned for, or an admin.
    "api/routes/skills.py::approve_candidate": "the learner or an admin decides",
    "api/routes/skills.py::reject_candidate": "the learner or an admin decides",
    "api/routes/skills.py::get_pending_candidates": "an admin sees every proposal",
    # Only instances that use the shared admin credential need an admin.
    "api/routes/mcp_servers.py::authenticate_instance": "shared admin credential needs admin",
    "api/routes/mcp_servers.py::update_credentials": "shared admin credential needs admin",
    "api/routes/mcp_servers.py::remove_credentials": "shared admin credential needs admin",
    "api/routes/mcp_servers.py::reauthenticate_instance": "shared admin credential needs admin",
    # Members add MCP servers of their own: an org server is the admins', a personal one
    # its owner's. The server is looked up before anyone is asked, so a missing id is a 404.
    "api/routes/mcp_servers.py::create_instance": "a member's new server is personal",
    "api/routes/mcp_servers.py::get_instance": "a personal server is its owner's",
    "api/routes/mcp_servers.py::update_instance": "a personal server is its owner's",
    "api/routes/mcp_servers.py::get_oauth_config": "a personal server is its owner's",
    "api/routes/mcp_servers.py::update_oauth_config": "a personal server is its owner's",
    "api/routes/mcp_servers.py::delete_instance": "a personal server is its owner's",
    "api/routes/mcp_servers.py::set_instance_logo": "a personal server is its owner's",
    "api/routes/mcp_servers.py::remove_instance_logo": "a personal server is its owner's",
    # A member checks the URL of a server they could add: a personal one, public only.
    "api/routes/mcp_servers.py::discover_oauth_metadata_endpoint": "a member's URL must be public",
    # Everyone gets the listing; only admins see how an org server is reached.
    "api/routes/mcp_servers.py::get_my_mcp_servers": "connection details for admins",
    "api/routes/mcp_servers.py::get_agent_mcp_servers": "connection details for admins",
    # Members make and edit their own agents, and nothing here refuses them.
    # One field needs an admin: the service account the agent searches as,
    # because binding spends the access an administrator granted that account.
    "api/routes/agent.py::create_agent": "only a service-account binding needs admin",
    "api/routes/agent.py::update_agent": "only a service-account binding needs admin",
    # A connector limited to some people (accessLimit) is named only by its id
    # among an agent's sources for a member the limit refuses; an admin sees its
    # name. Nobody is refused the agent itself.
    "api/routes/agent.py::get_agent": "a limited source's name is hidden from members it refuses",
    "api/routes/agent.py::get_agents": "a limited source's name is hidden from members it refuses",
    "api/routes/agent.py::export_agent": "a limited source is left out for members it refuses",
    # Every team connector is listed for a member, except one whose access limit
    # refuses them; an admin is shown every one.
    "connectors/api/router.py::get_inactive_connector_instances":
        "a limited connector is hidden from members it refuses",
    "connectors/api/router.py::get_active_connector_instances":
        "a limited connector is hidden from members it refuses",
    "api/routes/agent.py::import_agent": "an import never binds a service account",
    "api/routes/agent.py::rollback_agent_version": "only a service agent's binding needs admin",
    # The directory of people. Everyone gets it; an administrator asking for
    # service accounts gets those too, and nobody else does.
    "api/routes/entity.py::get_users": "admin widens the directory",
    # Every account joins the All team when it is created, service accounts
    # included, so these answer a member a shorter member list than an
    # administrator. An administrator also sees every team in the org; a member
    # sees, and can read, only the teams they belong to.
    "api/routes/entity.py::get_team": "admin widens the member list",
    "api/routes/entity.py::get_user_teams": "admin widens the member list",
    "api/routes/entity.py::get_team_users": "admin widens the member list",
    # A team's OWNER may change or delete it, admin or not; an administrator may
    # also change or delete any team in their org.
    "api/routes/entity.py::update_team": "owner or admin",
    "api/routes/entity.py::delete_team": "owner or admin",
    # A knowledge base is published, and its publications listed or revoked, by an owner of it
    # or an org admin. Served through the gateway's harness routes.
    "api/routes/knowledge_publications.py::create_publication": "container owner or admin",
    "api/routes/knowledge_publications.py::list_publications": "container owner or admin",
    "api/routes/knowledge_publications.py::revoke_publication": "container owner or admin",
    # The knowledge graph shows an org admin every team in the org, a member only their own.
    "api/routes/graph_view.py::expand": "admin may open any team",
    "api/routes/graph_view.py::revalidate": "admin may open any team",
    "api/routes/graph_view.py::access_path": "admin may open any team",
    "api/routes/graph_view.py::search": "admin finds any team",
    # These share the service the four above build, and admin changes nothing in their answers.
    "api/routes/graph_view.py::resolve": "same answer for every caller",
    "api/routes/graph_view.py::path": "same answer for every caller",
}

# Routes with no admin check whose live cases sit in admin_route_conditional_table.py all the same: the
# caller's own right to the record decides, and those cases are the only live check of it. Each must stay
# free of an admin check; one that gains one belongs in PYTHON_CONDITIONAL_ADMIN.
PYTHON_LIVE_ACCESS_ONLY: dict[str, str] = {
    "connectors/api/router.py::download_file": "signed link and record permission",
    "connectors/api/router.py::stream_record_internal": "service token only",
    "connectors/api/router.py::get_record_content_internal": "service token only",
}


# Checked by unit test only: handlers whose admin check is conditional, like
# those above, but whose member-vs-admin difference cannot be seen honestly on a
# running stack. A last resort: a handler goes here only when no live case could
# tell the two callers apart, and never to save writing one.
# handler -> (why it is conditional, why it cannot be checked live, the pytest
# node id, from the repository root, of the unit test that checks the difference).
_AGENT_NAMES_TEST = "backend/python/tests/unit/api/routes/test_agent_knowledge_names.py"
_CHAT_IS_A_PROMPT = (
    "it only changes what the model is told, and the gateway reaches it only under "
    "/api/v1/agents/:agentKey/conversations, not at the route it serves"
)
_PER_USER_NEEDS_NOTION = (
    "it answers only for a team connector in per-user mode, which only Notion has, "
    "and switching one on needs a Notion account"
)
_PER_USER_BY_ID_TEST = (
    "backend/python/tests/unit/connectors/api/test_connector_names_under_access_limit.py"
    "::test_by_id_those_the_limit_admits_and_an_admin_are_answered"
)
PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY: dict[str, tuple[str, str, str]] = {
    # A limited source a member cannot open reaches the model by its id only,
    # with no connector config; an admin's turn names it.
    "api/routes/agent.py::chat_stream": (
        "a limited source's name is hidden from members it refuses",
        _CHAT_IS_A_PROMPT,
        f"{_AGENT_NAMES_TEST}::test_a_chat_turn_names_to_the_model_only_the_sources_the_caller_may_open",
    ),
    # Runs chat_stream on its own request.
    "api/routes/agent.py::chat": (
        "a limited source's name is hidden from members it refuses",
        _CHAT_IS_A_PROMPT,
        f"{_AGENT_NAMES_TEST}::test_a_chat_turn_without_streaming_names_to_the_model_only_the_sources_the_caller_may_open",
    ),
    # A published version's limited source a member cannot open is named by its id,
    # weighed by its connector's limit as it is now; an admin sees its name.
    "api/routes/agent.py::get_agent_version": (
        "a limited source's name is hidden from members it refuses",
        "a version exists only once the agent is published or its versions are first read, "
        "which the world does neither",
        f"{_AGENT_NAMES_TEST}::test_a_published_version_names_only_the_sources_the_viewer_may_open",
    ),
    # A member is not shown a per-user connector whose access limit refuses them;
    # an admin is shown every one.
    "connectors/api/user_access_router.py::list_my_per_user_connectors": (
        "a limited connector is hidden from members it refuses",
        "it lists only active team connectors in per-user mode, which only Notion has, "
        "and switching one on needs a Notion account",
        "backend/python/tests/unit/connectors/api/test_connector_names_under_access_limit.py"
        "::test_the_per_user_connector_list_follows_the_same_rule",
    ),
    # The same connector asked for by id is not found for a member its limit refuses.
    **{
        f"connectors/api/user_access_router.py::{handler}": (
            "a limited connector is not found for members it refuses", _PER_USER_NEEDS_NOTION, _PER_USER_BY_ID_TEST,
        )
        for handler in (
            "get_my_connection", "connect_my_account", "start_my_sign_in", "disconnect_my_account", "set_my_reminders",
        )
    },
}


# A toolset's tool-rules routes answer 404 with this when the edition has no organization tool
# rules (`edition_config.organization_toolset_tool_rules`); their admin check is never reached.
ORG_TOOL_RULES_OFF = "Organization tool approvals aren't available here"
TOOL_RULES_HANDLERS = frozenset({
    "api/routes/toolsets.py::get_toolset_tool_rules",
    "api/routes/toolsets.py::update_toolset_tool_rules",
})


@dataclass(frozen=True)
class SwitchedOff:
    """A part of the product a stack may run without. While it is off, its
    routes give this answer before any admin check, so the live suite skips
    them on that stack instead of failing."""

    path_prefix: str
    status: int
    words: str
    why: str

    def applies(self, route: AdminRoute, status: int, text: str) -> bool:
        return (
            route.path.startswith(self.path_prefix)
            and status == self.status
            and self.words.lower() in text.lower()
        )


SWITCHED_OFF: tuple[SwitchedOff, ...] = (
    # agent-harness/transport/harness-switch.ts: off unless the install sets AGENT_HARNESS_WORKER_ENABLED,
    # and then off for an org until its admin turns on the Labs flag (the test org does not).
    SwitchedOff(_HARNESS, 404, HARNESS_OFF,
                "the agent harness is off on this stack"),
    SwitchedOff(_HARNESS, 404, HARNESS_OFF_FOR_ORG,
                "the agent harness is off for the test org"),
    # app.ts mounts the data explorer only when the install sets DATA_EXPLORER_ENABLED; off, its paths are unknown.
    SwitchedOff("/api/v1/data-explorer", 404, "Cannot",
                "the data explorer is off on this stack"),
    # prompt_library/utils/prompt-library-feature.ts: off until an admin turns on its Labs flag.
    SwitchedOff("/api/v1/prompt-library", 403, "The prompt library is turned off",
                "the prompt library is off for the test org"),
    # dashboards/feature.ts: where the build or the org has none, their paths are unknown.
    SwitchedOff("/api/v1/dashboards", 404, "Cannot",
                "dashboards are off on this stack"),
    # ee/modules/auth/routes/saml.routes.ts (SAML_NOT_AVAILABLE): after the admin check, while the
    # licence key does not cover SSO. A member is still refused by the admin check first.
    SwitchedOff(f"{_CM}/authConfig/sso", 403, "SAML single sign-on is not available",
                "SAML single sign-on is not licensed on this stack"),
)

# Rows a downstream build adds (helper/suite_extensions.py). Last, so the
# extension can build its rows with everything above.
_extensions = suite_extensions.modules("admin_route_table")
NODE_ADMIN_ROUTES = suite_extensions.add_rows(
    NODE_ADMIN_ROUTES, "NODE_ADMIN_ROUTES", _extensions, key=lambda row: row.key)
PYTHON_ADMIN_ROUTES = suite_extensions.add_rows(
    PYTHON_ADMIN_ROUTES, "PYTHON_ADMIN_ROUTES", _extensions, key=lambda row: row.key)
ADMIN_BODIES = suite_extensions.add_items(ADMIN_BODIES, "ADMIN_BODIES", _extensions)
PYTHON_CONDITIONAL_ADMIN = suite_extensions.add_items(
    PYTHON_CONDITIONAL_ADMIN, "PYTHON_CONDITIONAL_ADMIN", _extensions)
PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY = suite_extensions.add_items(
    PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY, "PYTHON_CONDITIONAL_ADMIN_UNIT_ONLY", _extensions)
SWITCHED_OFF = suite_extensions.add_rows(
    SWITCHED_OFF, "SWITCHED_OFF", _extensions, key=lambda rule: rule.path_prefix)
# This tree serves every row; a downstream build that replaces a router lists the routes it no longer serves.
NOT_SERVED: tuple[NotServed, ...] = suite_extensions.add_rows(
    (), "NOT_SERVED", _extensions, key=lambda entry: entry.key)
# Every row, served or not: the inventory checks each NOT_SERVED entry against these.
LISTED_NODE_ADMIN_ROUTES = NODE_ADMIN_ROUTES
NODE_ADMIN_ROUTES = tuple(row for row in NODE_ADMIN_ROUTES if row.key not in {entry.key for entry in NOT_SERVED})


def served(calls: tuple[tuple[Any, ...], ...]) -> tuple[tuple[Any, ...], ...]:
    """The (method, path, ...) calls a live test makes, without the routes NOT_SERVED lists."""
    unserved = {entry.key for entry in NOT_SERVED}
    return tuple(call for call in calls if (call[0], call[1]) not in unserved)
PYTHON_BEHIND_NODE_ADMIN = frozenset(suite_extensions.add_rows(
    PYTHON_BEHIND_NODE_ADMIN, "PYTHON_BEHIND_NODE_ADMIN", _extensions, key=lambda handler: handler))


# Custom sources are not supported on ArangoDB yet: their Labs flag cannot be turned on there, and every signed-in
# caller of a route that would change one is told so, whether the source exists or not.
_CUSTOM_SOURCE = "/api/v1/connectors/:connectorId/ingest-admin"
CUSTOM_SOURCE_CHANGES = frozenset({
    ("PUT", f"{_CUSTOM_SOURCE}/settings"),
    ("POST", f"{_CUSTOM_SOURCE}/reopen"),
    ("POST", f"{_CUSTOM_SOURCE}/held-emails/confirm"),
    ("POST", f"{_CUSTOM_SOURCE}/full-sync/:holdId/decision"),
})


def member_refusal(route: AdminRoute, graph_db: str) -> tuple[int, str]:
    """The status and the words a member is refused with on this graph store (``neo4j`` or ``arango``)."""
    if graph_db == "arango" and route.key in CUSTOM_SOURCE_CHANGES:
        return 409, "not supported on ArangoDB yet"
    return route.refusal_status, route.refusal_words
