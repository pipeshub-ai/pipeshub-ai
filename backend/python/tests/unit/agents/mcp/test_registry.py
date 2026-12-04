"""Unit tests for app.agents.mcp.mcp_server_decorator, registry, and catalog."""
import importlib
import pkgutil
import re
from pathlib import Path
from unittest.mock import patch

import pytest

import app.agents.mcp.mcp_server_decorator as decorator_module
from app.agents.mcp import servers as servers_pkg
from app.agents.mcp.catalog import paginate, rank_templates, search_templates
from app.agents.mcp.mcp_server_decorator import get_registered_templates, mcp_server
from app.agents.mcp.models import (
    MCPAuthMode,
    MCPCategory,
    MCPServerTemplate,
    MCPTransport,
)
from app.agents.mcp.registry import MCPRegistry, get_mcp_registry


def _template(type_id: str, **overrides) -> MCPServerTemplate:
    defaults = dict(
        type_id=type_id,
        display_name=type_id.title(),
        description=f"{type_id} description",
        transport=MCPTransport.STDIO,
        default_auth_mode=MCPAuthMode.API_TOKEN,
        tags=["search"],
    )
    defaults.update(overrides)
    return MCPServerTemplate(**defaults)


# Each decorator test scopes the module-level registry dict with `patch.dict` so it
# never leaks state into other tests (in particular `TestMCPRegistry`, which relies on
# the real `github`/`notion`/etc. templates having been registered once at import
# time — Python's module cache means a plain `clear_registered_templates()` would wipe
# them for good, since re-importing an already-imported server module is a no-op).
class TestMcpServerDecorator:
    def test_registers_template_by_normalized_type_id(self) -> None:
        with patch.dict(decorator_module._MCP_SERVER_TEMPLATES, {}, clear=True):
            @mcp_server(_template("Brave Search"))
            class BraveServer:
                pass

            templates = get_registered_templates()
            assert "brave_search" in templates
            assert BraveServer.mcp_template.type_id == "Brave Search"

    def test_duplicate_type_id_raises(self) -> None:
        with patch.dict(decorator_module._MCP_SERVER_TEMPLATES, {}, clear=True):
            @mcp_server(_template("dup"))
            class First:
                pass

            with pytest.raises(ValueError, match="Duplicate"):
                @mcp_server(_template("dup"))
                class Second:
                    pass

    def test_clear_registered_templates(self) -> None:
        with patch.dict(decorator_module._MCP_SERVER_TEMPLATES, {}, clear=True):
            @mcp_server(_template("temp"))
            class TempServer:
                pass

            assert get_registered_templates()
            decorator_module.clear_registered_templates()
            assert get_registered_templates() == {}


class TestMCPRegistry:
    def test_auto_discover_templates_loads_builtin_servers(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        templates = registry.list_templates()
        type_ids = {t.type_id for t in templates}
        # Active catalog representatives — one per transport/auth combination among
        # currently enabled servers (others are temporarily commented out).
        assert "github" in type_ids
        assert "microsoft_learn" in type_ids
        assert "atlassian_rovo" in type_ids
        assert "linear" in type_ids
        assert "notion" in type_ids
        assert "todoist" in type_ids
        assert "monday" in type_ids
        assert "airtable" in type_ids
        assert "slack" in type_ids
        assert "exa" in type_ids
        assert "box" in type_ids
        assert "clickup" in type_ids
        assert "stripe" in type_ids
        assert "context7" in type_ids
        assert "huggingface" in type_ids
        assert "vercel" in type_ids
        assert "zapier" in type_ids
        assert "docusign" in type_ids
        assert "okta" in type_ids
        assert "zoom" in type_ids
        assert "trello" in type_ids
        assert "hubspot" in type_ids
        assert "cloudflare" in type_ids
        assert "paypal" in type_ids
        assert "gitlab" in type_ids
        assert "posthog" in type_ids
        assert "egnyte" in type_ids
        assert "lucid" in type_ids
        assert "intercom" in type_ids
        assert "granola" in type_ids
        assert "fireflies" in type_ids
        assert "fathom" in type_ids
        assert "miro" in type_ids
        assert "canva" in type_ids
        assert "instantly" in type_ids
        assert "smartlead" in type_ids
        assert "apollo" in type_ids
        assert "zapmail" in type_ids
        assert "clay" in type_ids
        assert "greenhouse" in type_ids

    def test_apollo_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        apollo = registry.get_template("apollo")

        assert apollo is not None
        assert apollo.default_url == "https://mcp.apollo.io/mcp"
        assert apollo.transport == MCPTransport.STREAMABLE_HTTP
        assert apollo.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert apollo.supports_dcr
        assert not apollo.require_oauth_client
        assert not apollo.url_editable
        assert apollo.default_scopes == [
            "read_user_profile",
            "mcp_scope",
            "mixed_people_api_search",
            "mixed_companies_search",
        ]
        assert apollo.icon == "/icons/connectors/apollo.svg"

    def test_zapmail_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        zapmail = registry.get_template("zapmail")

        assert zapmail is not None
        assert zapmail.default_url == "https://mcp.zapmail.ai/mcp"
        assert zapmail.transport == MCPTransport.STREAMABLE_HTTP
        assert zapmail.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert zapmail.supports_dcr
        assert not zapmail.require_oauth_client
        assert zapmail.default_scopes == ["mailboxes", "inbox"]
        assert zapmail.icon == "/icons/connectors/zapmail.svg"

    def test_miro_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        miro = registry.get_template("miro")

        assert miro is not None
        assert miro.display_name == "Miro"
        assert miro.transport == MCPTransport.STREAMABLE_HTTP
        assert miro.default_url == "https://mcp.miro.com/"
        assert miro.default_auth_mode == MCPAuthMode.OAUTH
        assert miro.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert miro.supports_dcr is True
        assert miro.require_oauth_client is False
        assert miro.url_editable is False
        assert miro.authorization_url == "https://mcp.miro.com/authorize"
        assert miro.token_url == "https://mcp.miro.com/token"
        assert miro.default_scopes == []
        assert miro.icon == "/icons/connectors/miro.svg"
        assert miro.documentation_url == "https://developers.miro.com/docs/mcp-intro"

    def test_canva_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        canva = registry.get_template("canva")

        assert canva is not None
        assert canva.display_name == "Canva"
        assert canva.transport == MCPTransport.STREAMABLE_HTTP
        assert canva.default_url == "https://mcp.canva.com/mcp"
        assert canva.default_auth_mode == MCPAuthMode.OAUTH
        assert canva.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert canva.supports_dcr is True
        assert canva.require_oauth_client is False
        assert canva.url_editable is False
        assert canva.authorization_url == "https://mcp.canva.com/authorize"
        assert canva.token_url == "https://mcp.canva.com/token"
        assert canva.default_scopes == []
        assert canva.icon == "/icons/connectors/canva.svg"
        assert canva.documentation_url == "https://www.canva.dev/docs/apps/mcp/"
    def test_instantly_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        instantly = registry.get_template("instantly")

        assert instantly is not None
        assert instantly.display_name == "Instantly"
        assert instantly.transport == MCPTransport.STREAMABLE_HTTP
        assert instantly.default_url == "https://mcp.instantly.ai/mcp"
        assert instantly.default_auth_mode == MCPAuthMode.OAUTH
        assert instantly.supported_auth_modes == [MCPAuthMode.OAUTH, MCPAuthMode.API_TOKEN]
        assert instantly.supports_dcr is True
        assert instantly.require_oauth_client is False
        assert instantly.url_editable is False
        assert instantly.authorization_url == "https://api.instantly.ai/oauth/authorize"
        assert instantly.token_url == "https://api.instantly.ai/oauth/token"
        assert instantly.default_scopes == []
        assert instantly.icon == "/icons/connectors/instantly.svg"
        assert instantly.documentation_url == "https://developer.instantly.ai/mcp/introduction"

    def test_smartlead_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        smartlead = registry.get_template("smartlead")

        assert smartlead is not None
        assert smartlead.display_name == "Smartlead"
        assert smartlead.transport == MCPTransport.STREAMABLE_HTTP
        assert smartlead.default_url == "https://mcp.smartlead.ai/mcp"
        assert smartlead.default_auth_mode == MCPAuthMode.OAUTH
        assert smartlead.supported_auth_modes == [MCPAuthMode.OAUTH, MCPAuthMode.API_TOKEN]
        assert smartlead.supports_dcr is True
        assert smartlead.require_oauth_client is False
        assert smartlead.url_editable is False
        assert smartlead.authorization_url == "https://app.smartlead.ai/oauth/authorize"
        assert smartlead.token_url == "https://server.smartlead.ai/api/mcp-oauth/token"
        assert smartlead.default_scopes == []
        assert smartlead.icon == "/icons/connectors/smartlead.png"
        assert smartlead.documentation_url == "https://api.smartlead.ai/mcp/overview"

    def test_lucid_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        lucid = registry.get_template("lucid")

        assert lucid is not None
        assert lucid.display_name == "Lucid"
        assert lucid.transport == MCPTransport.STREAMABLE_HTTP
        assert lucid.default_url == "https://mcp.lucid.app/mcp"
        assert lucid.default_auth_mode == MCPAuthMode.OAUTH
        assert lucid.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert lucid.supports_dcr is True
        assert lucid.require_oauth_client is False
        assert lucid.url_editable is False
        assert lucid.authorization_url == "https://mcp.lucid.app/oauth/authorize"
        assert lucid.token_url == "https://mcp.lucid.app/oauth/token"
        assert lucid.default_scopes == []
        assert lucid.icon == "/icons/connectors/lucid.svg"
        assert lucid.documentation_url == (
            "https://help.lucid.co/hc/en-us/articles/42578801807508"
        )

    def test_monday_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        monday = registry.get_template("monday")

        assert monday is not None
        assert monday.display_name == "monday.com"
        assert monday.transport == MCPTransport.STREAMABLE_HTTP
        assert monday.default_url == "https://mcp.monday.com/mcp"
        assert monday.default_auth_mode == MCPAuthMode.OAUTH
        assert monday.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert monday.supports_dcr is True
        assert monday.require_oauth_client is False
        assert monday.url_editable is False
        assert monday.authorization_url == "https://auth.monday.com/oauth2/authorize"
        assert monday.token_url == "https://auth.monday.com/oauth_ms/oauth/token"
        assert monday.default_scopes == []
        assert monday.icon == "/icons/connectors/monday.svg"
        assert monday.documentation_url == (
            "https://developer.monday.com/api-reference/docs/mondaycom-mcp"
        )

    def test_airtable_catalog_entry(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        airtable = registry.get_template("airtable")

        assert airtable is not None
        assert airtable.display_name == "Airtable"
        assert airtable.transport == MCPTransport.STREAMABLE_HTTP
        assert airtable.default_url == "https://mcp.airtable.com/mcp"
        assert airtable.default_auth_mode == MCPAuthMode.OAUTH
        assert airtable.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert airtable.supports_dcr is True
        assert airtable.require_oauth_client is False
        assert airtable.url_editable is False
        assert airtable.authorization_url == "https://airtable.com/oauth2/v1/authorize"
        assert airtable.token_url == "https://airtable.com/oauth2/v1/token"
        assert airtable.default_scopes == []
        assert airtable.icon == "/icons/connectors/airtable.svg"
        assert airtable.documentation_url == (
            "https://airtable.com/developers/agents/mcp/getting-started"
        )

    def test_okta_and_docusign_catalog_entries(self) -> None:
        """Okta's address is per org, so it has no fixed URL and always asks for an OAuth app.
        DocuSign is one production host, and its scopes are the ones that host publishes."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        okta = registry.get_template("okta")
        assert okta is not None
        assert okta.url_editable is True
        assert okta.require_oauth_client is True
        assert okta.default_url is None
        assert okta.supports_dcr is False
        assert okta.default_scopes == ["okta.users.read", "okta.groups.read"]

        docusign = registry.get_template("docusign")
        assert docusign is not None
        assert docusign.url_editable is False
        assert docusign.default_url == "https://mcp.docusign.com/mcp"
        assert docusign.supports_dcr is False
        assert docusign.authorization_url == "https://account.docusign.com/oauth/auth"
        assert docusign.token_url == "https://account.docusign.com/oauth/token"
        assert set(docusign.default_scopes) == {
            "signature",
            "aow_manage",
            "adm_store_unified_repo_read",
            "spring_read",
            "spring_write",
            "cors",
        }

    def test_hubspot_catalog_entry(self) -> None:
        """HubSpot is one official CRM host; no DCR — admin pastes an MCP connector app."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        hubspot = registry.get_template("hubspot")
        assert hubspot is not None
        assert hubspot.display_name == "HubSpot"
        assert hubspot.transport == MCPTransport.STREAMABLE_HTTP
        assert hubspot.default_url == "https://mcp.hubspot.com"
        assert hubspot.default_auth_mode == MCPAuthMode.OAUTH
        assert hubspot.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert hubspot.supports_dcr is False
        assert hubspot.require_oauth_client is True
        assert hubspot.url_editable is False
        assert hubspot.authorization_url == "https://mcp.hubspot.com/oauth/authorize/user"
        assert hubspot.token_url == "https://mcp.hubspot.com/oauth/v3/token"
        assert hubspot.default_scopes == []
        assert hubspot.icon == "/icons/connectors/hubspot.svg"
        assert hubspot.documentation_url == "https://developers.hubspot.com/ai-tools/mcp"

    def test_zoom_catalog_entry(self) -> None:
        """Zoom is one official host, no DCR, and the admin pastes a Marketplace app."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        zoom = registry.get_template("zoom")
        assert zoom is not None
        assert zoom.default_url == "https://mcp.zoom.us/mcp/zoom/streamable"
        assert zoom.supports_dcr is False
        assert zoom.authorization_url == "https://zoom.us/oauth/authorize"
        assert zoom.token_url == "https://zoom.us/oauth/token"
        assert set(zoom.default_scopes) == {
            "meeting:read:search",
            "meeting:read:assets",
            "agentic_search:read:search",
            "cloud_recording:read:list_user_recordings",
            "cloud_recording:read:content",
            "docs:read:export",
            "docs:write:import",
            "hub:read:content",
            "hub:write:content",
        }

    def test_paypal_catalog_entry(self) -> None:
        """PayPal is the official production host, Streamable HTTP, and it registers clients itself."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        paypal = registry.get_template("paypal")
        assert paypal is not None
        assert paypal.display_name == "PayPal"
        assert paypal.transport == MCPTransport.STREAMABLE_HTTP
        assert paypal.default_auth_mode == MCPAuthMode.OAUTH
        assert paypal.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert paypal.default_url == "https://mcp.paypal.com/mcp"
        assert paypal.url_editable is False
        assert paypal.supports_dcr is True
        assert paypal.authorization_url == "https://mcp.paypal.com/authorize"
        assert paypal.token_url == "https://mcp.paypal.com/token"
        assert paypal.default_scopes == []
        assert paypal.icon == "/icons/connectors/paypal.svg"
        assert paypal.documentation_url == "https://developer.paypal.com/tools/mcp-server/"

    def test_gitlab_catalog_entry(self) -> None:
        """GitLab targets GitLab.com over Streamable HTTP with OAuth + DCR."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        gitlab = registry.get_template("gitlab")
        assert gitlab is not None
        assert gitlab.display_name == "GitLab"
        assert gitlab.transport == MCPTransport.STREAMABLE_HTTP
        assert gitlab.default_auth_mode == MCPAuthMode.OAUTH
        assert gitlab.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert gitlab.default_url == "https://gitlab.com/api/v4/mcp"
        assert gitlab.url_editable is False
        assert gitlab.supports_dcr is True
        assert gitlab.authorization_url == "https://gitlab.com/oauth/authorize"
        assert gitlab.token_url == "https://gitlab.com/oauth/token"
        assert gitlab.default_scopes == ["mcp"]
        assert gitlab.icon == "/icons/connectors/gitlab.svg"
        assert gitlab.documentation_url == "https://docs.gitlab.com/user/model_context_protocol/mcp_server/"

    def test_egnyte_catalog_entry(self) -> None:
        """Egnyte is one official host that registers PipesHub itself, so the admin only signs in."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        egnyte = registry.get_template("egnyte")
        assert egnyte is not None
        assert egnyte.default_url == "https://mcp-server.egnyte.com/mcp"
        assert egnyte.transport == MCPTransport.STREAMABLE_HTTP
        assert egnyte.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert egnyte.supports_dcr is True
        assert egnyte.url_editable is False
        assert egnyte.require_oauth_client is False
        assert egnyte.authorization_url == "https://mcp-oauth.egnyte.com/external/oauth2/authorize/egnyte-connect"
        assert egnyte.token_url == "https://mcp-oauth.egnyte.com/egnyte-connect/oauth2/token"
        assert egnyte.default_scopes == []
        assert egnyte.icon == "/icons/connectors/egnyte.svg"

    @pytest.mark.parametrize(
        ("type_id", "display_name", "url", "authorization_url", "token_url", "icon", "docs"),
        [
            (
                "intercom", "Intercom", "https://mcp.intercom.com/mcp",
                "https://mcp.intercom.com/authorize", "https://mcp.intercom.com/token",
                "/icons/connectors/intercom.svg", "https://developers.intercom.com/docs/guides/mcp",
            ),
            (
                "granola", "Granola", "https://mcp.granola.ai/mcp",
                "https://mcp-auth.granola.ai/oauth2/authorize", "https://mcp-auth.granola.ai/oauth2/token",
                "/icons/connectors/granola.svg",
                "https://docs.granola.ai/help-center/sharing/integrations/mcp",
            ),
            (
                "fireflies", "Fireflies", "https://api.fireflies.ai/mcp",
                "https://api.fireflies.ai/authorize", "https://api.fireflies.ai/token",
                "/icons/connectors/fireflies.png",
                "https://docs.fireflies.ai/getting-started/mcp-configuration",
            ),
            (
                "fathom", "Fathom", "https://api.fathom.ai/mcp",
                "https://fathom.video/mcp/oauth/authorize", "https://api.fathom.ai/mcp/oauth/token",
                "/icons/connectors/fathom.svg", "https://developers.fathom.ai/mcp-docs",
            ),
            (
                "clay", "Clay", "https://api.clay.com/v3/mcp",
                "https://app.clay.com/oauth/authorize", "https://api.clay.com/oauth/token",
                "/icons/connectors/clay.png", "https://university.clay.com/docs/connect-to-clay-mcp",
            ),
        ],
    )
    def test_hosted_oauth_catalog_entries(
        self, type_id: str, display_name: str, url: str, authorization_url: str,
        token_url: str, icon: str, docs: str,
    ) -> None:
        """Each of these vendors' own hosted server registers PipesHub by DCR, so users only sign in."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        template = registry.get_template(type_id)

        assert template is not None
        assert template.display_name == display_name
        assert template.transport == MCPTransport.STREAMABLE_HTTP
        assert template.default_url == url
        assert template.default_auth_mode == MCPAuthMode.OAUTH
        assert template.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert template.supports_dcr is True
        assert template.require_oauth_client is False
        assert template.url_editable is False
        assert template.authorization_url == authorization_url
        assert template.token_url == token_url
        assert template.default_scopes == []
        assert template.icon == icon
        assert template.documentation_url == docs

    def test_greenhouse_catalog_entry(self) -> None:
        """Greenhouse's official hosted server registers PipesHub by DCR, so users only sign in."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        greenhouse = registry.get_template("greenhouse")

        assert greenhouse is not None
        assert greenhouse.display_name == "Greenhouse"
        assert greenhouse.transport == MCPTransport.STREAMABLE_HTTP
        assert greenhouse.default_url == "https://mcp.us.greenhouse.io/mcp"
        assert greenhouse.default_auth_mode == MCPAuthMode.OAUTH
        assert greenhouse.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert greenhouse.supports_dcr is True
        assert greenhouse.require_oauth_client is False
        assert greenhouse.url_editable is False
        assert greenhouse.authorization_url == "https://auth.greenhouse.io/authorize"
        assert greenhouse.token_url == "https://auth.greenhouse.io/token"
        assert greenhouse.default_scopes == ["greenhouse:mcp_client"]
        assert greenhouse.icon == "/icons/connectors/greenhouse.svg"
        assert greenhouse.documentation_url == (
            "https://support.greenhouse.io/hc/en-us/articles/52090956642075-Greenhouse-MCP"
        )

    @pytest.mark.parametrize(
        "type_id", ["intercom", "granola", "fireflies", "fathom", "instantly", "smartlead", "clay", "greenhouse"]
    )
    def test_new_catalog_entry_logo_file_exists(self, type_id: str) -> None:
        """The template's `icon` path must point at a file the frontend actually serves."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        template = registry.get_template(type_id)
        assert template is not None and template.icon is not None

        frontend_public = Path(__file__).parents[6] / "frontend" / "public"
        if not frontend_public.is_dir():
            pytest.skip("the frontend is not part of this checkout")
        assert (frontend_public / template.icon.lstrip("/")).is_file()

    def test_intercom_and_fireflies_do_not_cover_the_other_hosts(self) -> None:
        """Intercom's entry is the US host only; Fireflies' is the account server, not its docs search."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        intercom = registry.get_template("intercom")
        fireflies = registry.get_template("fireflies")
        assert intercom is not None and fireflies is not None
        assert "/sse" not in (intercom.default_url or "")
        assert ".eu." not in (intercom.default_url or "")
        assert "docs.fireflies.ai" not in (fireflies.default_url or "")

    def test_todoist_uses_official_hosted_oauth_server(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        template = registry.get_template("todoist")

        assert template is not None
        assert template.type_id == "todoist"
        assert template.display_name == "Todoist"
        assert template.transport == MCPTransport.STREAMABLE_HTTP
        assert template.default_auth_mode == MCPAuthMode.OAUTH
        assert template.supported_auth_modes == [MCPAuthMode.OAUTH]
        assert template.default_url == "https://ai.todoist.net/mcp"
        assert template.authorization_url == "https://todoist.com/oauth/authorize"
        assert template.token_url == "https://todoist.com/oauth/access_token"
        assert template.supports_dcr is True
        assert template.default_scopes == []
        assert template.icon == "/icons/connectors/todoist.svg"
        assert template.documentation_url == "https://github.com/Doist/todoist-mcp"
        assert template.authorization_params == {}
        assert template.category == MCPCategory.PROJECTS
        assert "Find tasks" in template.capabilities

    def test_todoist_is_found_by_its_task_capability(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        matches = rank_templates(
            registry.list_templates(), "find tasks", MCPCategory.PROJECTS.value,
        )

        assert any(
            match.template.type_id == "todoist" and match.capability == "Find tasks"
            for match in matches
        )

    def test_auto_discover_templates_are_well_formed(self) -> None:
        """Every registered template must carry the fields its own transport/auth mode
        needs — catches a copy-paste mistake in a new `@mcp_server` module (e.g. an HTTP
        template missing `default_url`) at test time instead of at first-use in the UI."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        templates = registry.list_templates()
        assert len(templates) >= 8

        seen_type_ids: set[str] = set()
        for template in templates:
            assert template.type_id not in seen_type_ids, f"duplicate type_id: {template.type_id}"
            seen_type_ids.add(template.type_id)
            assert template.display_name
            assert template.description
            assert template.default_auth_mode in template.supported_auth_modes

            if template.transport == MCPTransport.STDIO:
                assert template.command, f"{template.type_id}: STDIO template missing command"
                if template.default_auth_mode == MCPAuthMode.API_TOKEN:
                    assert template.required_env, f"{template.type_id}: API_TOKEN template missing required_env"
            elif template.url_editable:
                assert not template.default_url, f"{template.type_id}: a per-customer URL must not be fixed on the template"
            else:
                assert template.default_url, f"{template.type_id}: HTTP/SSE template missing default_url"

            if template.default_auth_mode == MCPAuthMode.OAUTH and not template.url_editable:
                assert template.authorization_url, f"{template.type_id}: OAuth template missing authorization_url"
                assert template.token_url, f"{template.type_id}: OAuth template missing token_url"

    def test_the_google_templates_say_how_their_client_secrets_start(self) -> None:
        """A secret pasted without `GOCSPX-` failed every sign-in with `invalid_client`."""
        registry = MCPRegistry()
        registry.auto_discover_templates()
        for type_id in ("google_drive", "gmail", "google_calendar"):
            template = registry.get_template(type_id)
            assert template is not None and template.client_secret_prefix == "GOCSPX-"
            assert template.model_dump(by_alias=True)["clientSecretPrefix"] == "GOCSPX-"
        assert registry.get_template("linear").client_secret_prefix is None

    def test_auto_discover_is_idempotent(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        count_first = len(registry.list_templates())
        registry.auto_discover_templates()
        assert len(registry.list_templates()) == count_first

    def test_get_template_normalizes_lookup(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        assert registry.get_template("Atlassian-Rovo") is not None
        assert registry.get_template("ATLASSIAN_ROVO") is not None

    def test_get_template_missing_returns_none(self) -> None:
        registry = MCPRegistry()
        registry.auto_discover_templates()
        assert registry.get_template("does_not_exist") is None

    def test_get_template_empty_type_id_returns_none(self) -> None:
        registry = MCPRegistry()
        assert registry.get_template("") is None

    def test_get_mcp_registry_singleton(self) -> None:
        reg1 = get_mcp_registry()
        reg2 = get_mcp_registry()
        assert reg1 is reg2

    def test_auto_discover_skips_modules_that_fail_to_import(self) -> None:
        """A broken server module must not abort catalog discovery for the rest."""
        import importlib

        import app.agents.mcp.registry as registry_module

        registry = MCPRegistry()
        broken = type("ModuleInfo", (), {"name": "broken_server"})()
        real_import_module = importlib.import_module

        def import_module_side_effect(name, package=None):
            # registry.importlib is the stdlib module — a blanket raise breaks
            # unittest.mock's own importlib.import_module-based target resolution.
            if name.endswith(".broken_server"):
                raise RuntimeError("simulated import failure")
            return real_import_module(name, package)

        with patch.object(registry_module.pkgutil, "iter_modules", return_value=[broken]), \
             patch.object(
                 registry_module.importlib,
                 "import_module",
                 side_effect=import_module_side_effect,
             ), \
             patch.object(registry_module, "get_registered_templates", return_value={}):
            registry.auto_discover_templates()

        assert registry.list_templates() == []
        assert registry._discovered is True


class TestSearchTemplates:
    def test_no_search_returns_all(self) -> None:
        templates = [_template("a"), _template("b")]
        assert search_templates(templates, None) == templates

    def test_blank_search_returns_all(self) -> None:
        templates = [_template("a")]
        assert search_templates(templates, "   ") == templates

    def test_matches_type_id(self) -> None:
        templates = [_template("brave_search"), _template("exa")]
        result = search_templates(templates, "brave")
        assert len(result) == 1
        assert result[0].type_id == "brave_search"

    def test_matches_display_name_case_insensitive(self) -> None:
        # type_id must not contain the query, otherwise the type_id branch short-circuits
        # before the display_name return is exercised.
        templates = [_template("exa", display_name="Brave Search")]
        result = search_templates(templates, "BRAVE")
        assert len(result) == 1
        assert result[0].type_id == "exa"

    def test_matches_description(self) -> None:
        templates = [
            _template("exa", display_name="Exa", description="AI web search engine"),
            _template("github", display_name="GitHub", description="code hosting"),
        ]
        result = search_templates(templates, "web search")
        assert len(result) == 1
        assert result[0].type_id == "exa"

    def test_matches_tags(self) -> None:
        templates = [_template("brave_search", tags=["search", "web"])]
        result = search_templates(templates, "web")
        assert len(result) == 1

    def test_no_match_returns_empty(self) -> None:
        templates = [_template("brave_search")]
        assert search_templates(templates, "nonexistent") == []


class TestPaginate:
    def test_default_page_and_limit(self) -> None:
        items = list(range(10))
        page_items, total = paginate(items, None, None)
        assert total == 10
        assert page_items == items

    def test_second_page(self) -> None:
        items = list(range(10))
        page_items, total = paginate(items, 2, 3)
        assert page_items == [3, 4, 5]
        assert total == 10

    def test_limit_clamped_to_max(self) -> None:
        items = list(range(500))
        page_items, _ = paginate(items, 1, 10_000)
        assert len(page_items) == 200

    def test_page_below_one_clamped(self) -> None:
        items = list(range(5))
        page_items, _ = paginate(items, 0, 2)
        assert page_items == items[:2]

    def test_out_of_range_page_returns_empty(self) -> None:
        items = list(range(3))
        page_items, total = paginate(items, 5, 2)
        assert page_items == []
        assert total == 3


class TestCatalogPackagesArePinned:
    """`npx -y pkg` and `uvx pkg` run whatever was published last, so a compromised release
    would reach every deployment on its next start."""

    def test_every_stdio_template_names_an_exact_version(self) -> None:
        # Read from the modules, not the registry, which other tests clear.
        templates = [
            value.mcp_template
            for info in pkgutil.iter_modules(servers_pkg.__path__)
            for value in vars(importlib.import_module(f"{servers_pkg.__name__}.{info.name}")).values()
            if isinstance(getattr(value, "mcp_template", None), MCPServerTemplate)
        ]
        stdio = [t for t in templates if t.transport == MCPTransport.STDIO]
        assert stdio, "expected at least one STDIO catalog server"
        exact = {"npx": re.compile(r"^(@[^/]+/)?[^@]+@\d+(\.\d+)*$"), "uvx": re.compile(r"^[^=@]+(==|@)\d+(\.\d+)*$")}
        for template in stdio:
            pattern = exact[template.command]
            package = next(arg for arg in template.args if not arg.startswith("-"))
            assert pattern.match(package), f"{template.type_id} runs an unpinned package: {package}"
