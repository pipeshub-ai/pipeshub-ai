"""The Confluence OAuth app keeps its "Grant Jira user access" setting.

The connector and the agent toolset both register an OAuth config named
"Confluence", and the registry keeps each side's. Saving a connector OAuth app
stores only the fields the connector's registration lists, and each side's form
shows its own registration's fields, so both must declare includeJiraScope.
"""

import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

JIRA_USER_SCOPE = "read:jira-user"
TOOLSET_SCOPES = ["read:confluence-content.all", "write:confluence-content"]

_BACKEND_ROOT = Path(__file__).resolve().parents[4]
_STARTUP_ORDER_SCRIPT = """
import asyncio, json, logging
from unittest.mock import AsyncMock
logging.disable(logging.CRITICAL)
import app.connectors.sources.atlassian.confluence_cloud.connector  # startup registers connectors first
from app.agents.registry.toolset_registry import get_toolset_registry
get_toolset_registry().discover_toolsets(["app.agents.actions.confluence.confluence"])  # then the toolsets
from tests.support.config_double import bridge_cas
from app.connectors.api.router import _create_or_update_oauth_config
from app.connectors.core.registry.auth_utils import auth_field_to_dict
from app.connectors.core.registry.oauth_config_registry import get_oauth_config_registry
from app.connectors.sources.atlassian.confluence_cloud.connector import ConfluenceConnector

registry = get_oauth_config_registry()
registered = {f.name: auth_field_to_dict(f) for f in registry.get_config("Confluence").auth_fields}
toolset_registered = {
    f.name: auth_field_to_dict(f) for f in registry.get_config("Confluence", source="toolset").auth_fields
}
registry_endpoint = {f["name"]: f for f in registry.get_connector_registry_info("Confluence")["authFields"]}
connector_fields = {
    f["name"]: f
    for f in ConfluenceConnector._connector_metadata["config"]["auth"]["schemas"]["OAUTH"]["fields"]
}

async def save(oauth_app_id, existing):
    service = AsyncMock()
    service.get_config = AsyncMock(return_value=existing)
    service.set_config = AsyncMock(return_value=True)
    bridge_cas(service)
    await _create_or_update_oauth_config(
        connector_type="Confluence",
        auth_config={"clientId": "c", "clientSecret": "s", "includeJiraScope": "yes"},
        instance_name="Confluence", user_id="u1", org_id="org-1", is_admin=True,
        config_service=service, base_url="https://pipeshub.example", oauth_app_id=oauth_app_id,
    )
    return service.set_config.call_args.args[1][-1]["config"].get("includeJiraScope")

existing = [{"_id": "app-1", "orgId": "org-1", "createdBy": "u1", "config": {"clientId": "c", "clientSecret": "s"}}]
toolset_schema = get_toolset_registry().get_toolset_metadata("confluence")["config"]["auth"]["schemas"]["OAUTH"]
print(json.dumps({
    "registered": registered.get("includeJiraScope"),
    "toolset_registered": toolset_registered.get("includeJiraScope"),
    "registry_endpoint": registry_endpoint.get("includeJiraScope"),
    "connector": connector_fields.get("includeJiraScope"),
    "saved_on_create": asyncio.run(save(None, [])),
    "saved_on_update": asyncio.run(save("app-1", existing)),
    "toolset_form": {f["name"]: f.get("defaultValue") for f in toolset_schema["fields"]},
}))
"""


@pytest.fixture(scope="module")
def after_startup() -> dict:
    run = subprocess.run(
        [sys.executable, "-c", _STARTUP_ORDER_SCRIPT],
        cwd=_BACKEND_ROOT,
        capture_output=True,
        text=True,
        timeout=170,
        check=False,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.timeout(180)
class TestTheToolsetDoesNotDropTheSetting:
    """Imports in startup order in a fresh process: the connector, then the toolset."""

    def test_the_registry_still_lists_it(self, after_startup: dict) -> None:
        assert after_startup["registered"] is not None

    def test_the_toolset_registers_the_connectors_definition(self, after_startup: dict) -> None:
        assert {**after_startup["toolset_registered"], "defaultValue": None} == {
            **after_startup["connector"],
            "defaultValue": None,
        }

    def test_creating_the_oauth_app_saves_it(self, after_startup: dict) -> None:
        assert after_startup["saved_on_create"] == "yes"

    def test_updating_the_oauth_app_saves_it(self, after_startup: dict) -> None:
        assert after_startup["saved_on_update"] == "yes"

    def test_the_toolset_form_offers_it_pre_filled_with_no(self, after_startup: dict) -> None:
        assert after_startup["toolset_form"].get("includeJiraScope", "missing") == "no"

    def test_a_connector_oauth_app_pre_fills_yes_like_the_connector_form(self, after_startup: dict) -> None:
        # GET /api/v1/oauth/registry/Confluence and connector app saves read the connector's entry.
        assert after_startup["registered"]["defaultValue"] == "yes"
        assert after_startup["registry_endpoint"]["defaultValue"] == "yes"

    def test_a_toolset_oauth_app_pre_fills_no(self, after_startup: dict) -> None:
        # No reads the same as a toolset app saved before the setting existed.
        assert after_startup["toolset_registered"]["defaultValue"] == "no"

    def test_the_connector_still_pre_fills_yes(self, after_startup: dict) -> None:
        assert after_startup["connector"]["defaultValue"] == "yes"


class TestToolsetSignIn:
    """The toolset's own consent request honours the setting saved on its OAuth app."""

    def _registry_oauth(self) -> MagicMock:
        oauth = MagicMock()
        oauth.redirect_uri = "toolsets/oauth/callback/confluence"
        oauth.authorize_url = "https://auth.atlassian.com/authorize"
        oauth.token_url = "https://auth.atlassian.com/oauth/token"
        oauth.additional_params = {}
        oauth.token_access_type = None
        oauth.scope_parameter_name = "scope"
        oauth.token_response_path = None
        oauth.scopes.get_scopes_for_type = MagicMock(return_value=list(TOOLSET_SCOPES))
        return oauth

    async def _scopes(self, toolset_type: str = "confluence", **app_settings: object) -> list[str]:
        import_module("app.connectors.api.router")  # first: toolsets imported alone hits an import cycle
        from app.api.routes import toolsets

        app_config = {"type": "OAUTH", "clientId": "c", "clientSecret": "s", **app_settings}
        with patch.object(toolsets, "_get_oauth_config_from_registry", return_value=self._registry_oauth()):
            flow = await toolsets._build_oauth_config(app_config, toolset_type, MagicMock(), "https://pipeshub.example")
        return flow["scopes"]

    async def test_yes_asks_for_the_jira_user_scope(self) -> None:
        assert await self._scopes(includeJiraScope="yes") == [*TOOLSET_SCOPES, JIRA_USER_SCOPE]

    async def test_yes_also_applies_to_saved_scopes(self) -> None:
        scopes = await self._scopes(includeJiraScope="yes", scopes=list(TOOLSET_SCOPES))
        assert scopes == [*TOOLSET_SCOPES, JIRA_USER_SCOPE]

    async def test_no_leaves_it_out(self) -> None:
        assert await self._scopes(includeJiraScope="no") == TOOLSET_SCOPES

    async def test_an_app_saved_before_the_setting_asks_for_what_it_did_before(self) -> None:
        assert await self._scopes() == TOOLSET_SCOPES

    @pytest.mark.timeout(180)
    async def test_an_app_saved_with_the_forms_defaults_asks_for_what_it_did_before(self, after_startup: dict) -> None:
        defaults = {name: value for name, value in after_startup["toolset_form"].items() if value}
        assert await self._scopes(**defaults) == TOOLSET_SCOPES

    async def test_other_toolsets_ignore_it(self) -> None:
        assert await self._scopes("jira", includeJiraScope="yes") == TOOLSET_SCOPES


class TestTheConnectorsFallbackToItsOAuthApp:
    """A connector without its own value reads the app's; existing apps hold none."""

    async def _enabled(self, own: object, app_value: object) -> bool:
        from app.connectors.core.registry.auth_utils import include_jira_scope_enabled
        from app.connectors.sources.atlassian.confluence_cloud.connector import (
            ConfluenceConnector,
        )

        app_config = {} if app_value is None else {"includeJiraScope": app_value}
        auth = {"oauthConfigId": "app-1"} if own is None else {"oauthConfigId": "app-1", "includeJiraScope": own}
        connector = MagicMock(config_service=MagicMock(), logger=MagicMock())
        with patch(
            "app.edition_config.fetch_oauth_config_by_id", new_callable=AsyncMock, return_value={"config": app_config}
        ):
            setting = await ConfluenceConnector._include_jira_scope_setting(connector, auth)
        return include_jira_scope_enabled(setting)

    async def test_an_app_saved_before_this_fix_still_reads_as_no(self) -> None:
        assert await self._enabled(None, None) is False

    async def test_an_app_saved_with_the_pre_filled_no_reads_as_no(self) -> None:
        assert await self._enabled(None, "no") is False

    async def test_an_app_saved_with_yes_reads_as_yes(self) -> None:
        assert await self._enabled(None, "yes") is True

    async def test_the_connectors_own_value_still_wins(self) -> None:
        assert await self._enabled("yes", "no") is True
        assert await self._enabled("no", "yes") is False
