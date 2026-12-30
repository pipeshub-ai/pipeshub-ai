ensure_org_context = None
oauth_apps_router = None
knowledge_hub_service_factory = None
sharing_router = None 
agent_sharing_router = None
# Who a connector is shared with, for the notice of its removal. None: connectors are not shared by name.
connector_share_user_ids = None
# Routes mounted ahead of the shared query routers / beside the entity router.
query_extension_router = None
entity_extension_router = None
allowed_connector_list_scopes: set[str] = {"personal", "team"}
# Organization-wide rules for toolset tools (the "Tool approvals" editor). Off: a toolset tool
# starts from what it does to data, and the person in the chat answers its approval card.
organization_toolset_tool_rules = False
# D-MCP-5: an edition's McpToolAdmission (app/harness/mcp_hub/tool_admission.py). None: no admin approval of MCP tools.
mcp_tool_admission = None
# An edition's OrgNetworkLayers (app/harness/org_network_layers.py). None: no org or agent list of websites or git
# hosts; a run reaches no website and clones from the release's public presets on a run with web access.
org_network_layers = None
# An edition's rule layers in the approvals document (app/harness/approvals.py OrgApprovalRules). None: the
# deployment's rules alone.
org_approval_rules = None
# An edition's SkillAdmission (app/harness/supply_chain/skills.py). None: an imported skill is used unless the
# content scanner flags it.
skill_admission = None
# An edition's per-server MCP runner settings (app/agents/mcp/runner_fields.py McpRunnerSettings). None: a STDIO
# server's runner reaches the hosts it declares, in the deployment's runner image.
mcp_runner_settings = None
# An edition's LayerAskAnswers (app/harness/approvals.py): which rule layers' asks hold the platform's web tools and which
# a person may answer for the conversation or for good. None: no layer governs web search or page opening, and every
# other layer's ask is answered once, as each card asks it.
layer_ask_answers = None
# An McpToolRuleLayer (app/agents/agent_loop/tool_approvals.py): rules for an MCP server's tools beyond each person's
# own. The stricter of the layer's and the person's rule wins; where the person set none, the layer's replaces the
# tool's starting rule (a layer Allow pre-approves even a deleting tool). None: the person's own rules (or the tool's
# starting rule) decide.
mcp_tool_rule_layer = None
# Conditions and aggregates added to find_records, as "package.module:ATTRIBUTE"
# paths: an internal extension hook, subject to change
# (``app.modules.retrieval.record_query.extensions``). The default adds
# ``inside``, the records within a folder or page, and ``attached_to``, the files a record carries.
record_query_extensions: tuple[str, ...] = (
    "app.modules.retrieval.record_query.inside:INSIDE",
    "app.modules.retrieval.record_query.attached:ATTACHED_TO",
)
# A service account agent's own credentials and its tool list: only an org admin sets them, since everyone who
# uses the agent acts with them. An edition may set False to let any editor of the agent set them.
agent_credentials_admin_only = True
from app.config.redaction import can_reveal_secrets, hide_secrets_by_default
from app.api.routes.search_llm_resolver import resolve_llm_for_search
from app.api.routes.toolset_resolvers import (
    REDACTED_PLACEHOLDER,
    check_user_is_admin,
    get_oauth_credentials_for_toolset,
    get_toolset_by_id,
    is_redacted_placeholder,
    load_instances_for_mutation,
    mask_oauth_secrets,
    resolve_inherited_from_org_id,
)
from app.api.routes.mcp_resolvers import (
    build_schedule_refresh_kwargs,
    forbid_inherited_mcp_mutation,
    get_mcp_instance as get_mcp_instance_resolved,
    keeps_attached_mcp_servers_on_edit,  # noqa: F401
    load_mcp_instances,
    mask_mcp_instance_for_response,
    mcp_instance_visible_to_org,  # noqa: F401 - edition seam, read at call time by app.agents.mcp.instance_scope
    resolve_instance_owner_config_service,
    resolve_mcp_instances_with_inheritance,
    unusable_agent_mcp_server_ids,  # noqa: F401
)
from app.utils.oauth_config import fetch_oauth_config_by_id
# A user lookup's org binding: none, since a user id names one user.
from app.utils.user_lookup import user_lookup_scope  # noqa: E402, F401
from app.api.middlewares.auth import (
    authMiddleware,
    deny_service_tokens,
    extract_bearer_token,
    get_config_service,
    isJwtTokenValid,
    require_scopes,
    require_service_token,
)
# Resolvers must be bound before importing connector_router: the router module
# imports these symbols from edition_config (circular). Bind first so a
# mid-load re-entry finds them on this partially initialized module.
from app.connectors.api.connector_resolvers import (
    authorize_connector_stats,
    build_graph_data_store,
    default_connector_scope,
    annotate_oauth_inheritance,
    ensure_oauth_default,
    filter_oauth_configs_for_list,
    forbid_inherited_oauth_mutation,
    mask_oauth_config_for_response,
    oauth_create_extra_fields,
    prepare_oauth_app_delete,  # noqa: F401  (re-exported for the router)
    resolve_config_service,
    resolve_job_config_service,  # noqa: F401  (re-exported for the router)
    resolve_oauth_config,
    resolve_oauth_configs,
    resolve_shared_oauth_config_for_flow,
    schedule_token_refresh_kwargs,
    strip_redacted_fields,
)
vector_store_rebuild_available = True
# Extension hook for domain packs (app.modules.record_index.packs): None, a callable returning packs, or a
# "module:attr" path to one, imported on first use so this module never imports a pack.
domain_packs = None
# Low-level service classes (token refresh, OAuth registry, EventService):

from app.edition_services import TokenRefreshService, ToolsetTokenRefreshService
from app.edition_services import get_data_entities_processor_cls


# Who may use the data explorer (app/api/routes/data_explorer.py) once signed in with its scope: an admin of the request's org.
check_data_explorer_access = check_user_is_admin


def check_knowledge_hub_listing() -> None:
    """Called where a process mounts the Knowledge Hub router, before it serves: raises to refuse to start when a
    required listing extension is not installed as it must be. This build has no extension to check."""

# Routers served by one service each. They are read on attribute access, so a service
# that never mounts one does not load its module (the connector service would otherwise
# load the whole chat and agent layer, and with it the parsers). Several also import this
# module at load, which a module-level import here would turn into a cycle.
# ``tests/unit/test_import_boundaries.py`` reads this table.
_LAZY_ATTRS: dict[str, str] = {
    "connector_router": "app.connectors.api.router",
    "search_router": "app.api.routes.search",
    "toolsets_router": "app.api.routes.toolsets",
    "ai_models_registry_router": "app.api.routes.ai_models_registry",
    "agent_router": "app.api.routes.agent",
    "chatbot_router": "app.api.routes.chatbot",
    "entity_router": "app.api.routes.entity",
}


def __getattr__(name: str):
    """Re-export the routers in ``_LAZY_ATTRS`` without importing them at module load.

    `app.connectors.api.router` imports the resolvers above from this module,
    so importing it here made the two modules mutually dependent. That held
    together only when `edition_config` was imported first: entering through
    the router instead — as `pytest tests/unit/connectors` does — reached this
    line while `router` was still partially initialized and raised ImportError.

    Deferring to attribute access removes the cycle at import time while
    keeping `from app.edition_config import connector_router` working, and the
    ordering the resolvers need is then satisfied for free: by the time anyone
    can read this attribute, the module is fully bound.
    """
    module = _LAZY_ATTRS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    try:
        return importlib.import_module(module).router
    except AttributeError as exc:
        # `from app.edition_config import <name>` reports an AttributeError raised here as "cannot import
        # name" and drops it, hiding which import in the router actually failed.
        raise ImportError(f"{name}: importing {module} failed: {exc!r}") from exc
