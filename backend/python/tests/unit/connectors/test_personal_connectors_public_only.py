"""A personal connector never reaches a private-network, loopback or metadata address.

A personal connector is created by any user, and the address it dials is typed by that user.
Two things are pinned here:

* the saved-instance path (what the turn-on and test-connection route runs: ``init()`` then
  ``test_connection_and_access()``) opens no socket to an inward address for the Data Center
  Confluence and Jira personal connectors, which build their own HTTP client;
* every connector that can be created with personal scope is accounted for: a new one has to be
  classified below, with the reason its address is safe or a test that shows it.

A team connector is created by an administrator and keeps the deployment rule
(PIPESHUB_BLOCK_PRIVATE_ADDRESSES).
"""

from __future__ import annotations

import ast
import logging
import re
import socket
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api import router as router_module
from app.connectors.sources.atlassian.confluence_datacenter_personal.connector import (
    ConfluenceDataCenterPersonalConnector,
)
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.atlassian.jira_data_center_personal.connector import (
    JiraDataCenterPersonalConnector,
)
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import Iterator

_SOURCES = Path(__file__).resolve().parents[3] / "app" / "connectors" / "sources"

# Where a person could aim it: this machine, the cloud metadata address, a LAN host, a local name.
_INWARD_BASE_URLS = [
    "http://127.0.0.1:8080",
    "http://169.254.169.254",
    "http://10.0.0.7:8090",
    "http://localhost:8080",
]

# ---------------------------------------------------------------------------
# Every connector that can be created with personal scope, and why its address is safe.
# ---------------------------------------------------------------------------

# The connector builds its own HTTP client from an address the person typed; the saved-instance
# tests below drive it.
_BUILDS_ITS_OWN_CLIENT = {
    "atlassian/confluence_datacenter_personal",
    "atlassian/jira_data_center_personal",
}
# Public addresses only, pinned by their own tests (see the module named).
_PUBLIC_ONLY_ELSEWHERE = {
    "cifs": "tests/unit/connectors/test_personal_connector_address_policy.py",
    "mariadb": "tests/unit/connectors/test_personal_mariadb_address_policy.py",
    "postgres": "tests/unit/connectors/test_personal_connector_address_policy.py",
    "smb": "tests/unit/connectors/test_personal_connector_address_policy.py",
    "snowflake": "tests/unit/connectors/test_snowflake_address_policy.py",
    "gitlab_personal": "app/utils/oauth_config.py::oauth_app_public_only (client holds the call to public addresses)",
    "rss": "app/connectors/sources/web/address_guard.py::create_guarded_session (public only by default)",
    "web": "app/connectors/sources/web/address_guard.py::create_guarded_session (public only by default)",
}
# Only the vendor's own hosts, or a host the operator named: the person types no address.
_FIXED_VENDOR_HOST = {
    "cloudflare_r2": "r2.cloudflarestorage.com built from a validated account id",
    "atlassian/jira_cloud_personal": "atlassian_cloud_site_root accepts *.atlassian.net or an operator-allowed host",
    "box_personal": "api.box.com; downloads follow the link Box returns, fetched public-only",
    "dropbox_individual": "api.dropboxapi.com",
    "github": "api.github.com",
    "google/drive/individual": "googleapis.com",
    "google/gmail/individual": "googleapis.com",
    "google_cloud_storage": "storage.googleapis.com",
    "microsoft/outlook_individual": "graph.microsoft.com",
    "notion_personal": "api.notion.com",
    "s3": "AWS endpoints chosen by the SDK; no endpoint field",
    "registry:Slack": "slack.com",
    "registry:Calendar": "googleapis.com",
    "registry:Meet": "googleapis.com",
    "registry:Docs": "googleapis.com",
    "registry:Sheets": "googleapis.com",
    "registry:Forms": "googleapis.com",
    "registry:Slides": "googleapis.com",
    "registry:Airtable": "api.airtable.com",
    "registry:Linear": "api.linear.app",
    "slack/individual": "slack.com",
    "taskade": "www.taskade.com; no endpoint field",
}
# No network address at all.
_NO_NETWORK_ADDRESS = {"local_fs", "local_repo"}
# A person types the address and only the deployment rule applies today. Listed so this test
# knows about them; each one is a gap to close, not a verdict that it is fine.
_STILL_FOLLOWS_THE_DEPLOYMENT_RULE = {
    "azure_blob": "connection string host, checked with check_url_allowed (deployment rule)",
    "azure_files": "connection string host, checked with check_url_allowed (deployment rule)",
    "minio": "endpointUrl, checked with check_endpoint_address (deployment rule)",
    "nextcloud": "baseUrl, checked with check_nextcloud_base_url (deployment rule)",
}

_CLASSIFIED = (
    _BUILDS_ITS_OWN_CLIENT
    | set(_PUBLIC_ONLY_ELSEWHERE)
    | set(_FIXED_VENDOR_HOST)
    | _NO_NETWORK_ADDRESS
    | set(_STILL_FOLLOWS_THE_DEPLOYMENT_RULE)
)


def _is_personal(declaration: str) -> bool:
    """Whether a builder declaration can make a personal connector. Without ``.with_scopes(...)``
    the registry makes it personal-only (``connector_registry``'s default)."""
    scopes = re.search(r"\.with_scopes\(\s*\[(.*?)\]", declaration, re.S)
    return scopes is None or "PERSONAL" in scopes.group(1)


def _personal_connectors() -> set[str]:
    """Names of the connectors that can be created with personal scope.

    A connector's directory under ``app/connectors/sources``, or ``registry:<name>`` for one
    declared in ``app/connectors/core/registry/connector.py``.
    """
    found = set()
    for path in _SOURCES.rglob("connector.py"):
        text = path.read_text(encoding="utf-8")
        if "ConnectorBuilder(" in text and _is_personal(text):
            found.add(path.parent.relative_to(_SOURCES).as_posix())
    registry = _SOURCES.parent / "core" / "registry" / "connector.py"
    text = registry.read_text(encoding="utf-8")
    for declaration in re.finditer(r'ConnectorBuilder\(\s*"([^"]+)"\)(.*?)\.build_decorator\(\)', text, re.S):
        if _is_personal(declaration.group(2)):
            found.add(f"registry:{declaration.group(1)}")
    return found


class TestEveryPersonalConnectorIsAccountedFor:
    def test_the_scan_finds_the_known_ones(self) -> None:
        assert {
            "atlassian/confluence_datacenter_personal",
            "atlassian/jira_data_center_personal",
            "registry:Slack",
        } <= _personal_connectors()

    def test_a_new_personal_connector_must_be_classified(self) -> None:
        unclassified = sorted(_personal_connectors() - _CLASSIFIED)
        assert not unclassified, (
            f"{unclassified} can be created with personal scope but is not classified in this test. "
            "If a person types its address, build its client public-only "
            "(public_only_for_scope(self.scope)) and add a test; otherwise say why it is safe."
        )

    def test_a_connector_is_in_one_class_only(self) -> None:
        classes = [
            _BUILDS_ITS_OWN_CLIENT,
            set(_PUBLIC_ONLY_ELSEWHERE),
            set(_FIXED_VENDOR_HOST),
            _NO_NETWORK_ADDRESS,
            set(_STILL_FOLLOWS_THE_DEPLOYMENT_RULE),
        ]
        assert sum(len(c) for c in classes) == len(_CLASSIFIED)

    @pytest.mark.parametrize("name", sorted(_PUBLIC_ONLY_ELSEWHERE))
    def test_the_guard_a_connector_leans_on_is_still_there(self, name: str) -> None:
        # Cheap tripwire: the named module exists. The behaviour is pinned in that module.
        target = _PUBLIC_ONLY_ELSEWHERE[name].split("::")[0].split(" ")[0]
        root = Path(__file__).resolve().parents[3]
        assert (root / target).exists(), target


# ---------------------------------------------------------------------------
# The saved-instance path of the two Data Center connectors
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _deployment_allows_private(monkeypatch) -> None:
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)


@pytest.fixture
def no_socket() -> Iterator[MagicMock]:
    """Counts every TCP connect attempt; the test asserts the count is zero."""
    attempts = MagicMock(side_effect=ConnectionRefusedError("test: no real connection"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(socket.socket, "connect", attempts)
        mp.setattr(socket.socket, "connect_ex", attempts)
        yield attempts


def _deps(config: dict) -> tuple[logging.Logger, MagicMock, MagicMock, MagicMock]:
    logger = logging.getLogger("test.personal.public.only")
    logger.setLevel(logging.CRITICAL)
    processor = MagicMock()
    processor.org_id = "org-1"
    processor.initialize = AsyncMock()
    processor.get_user_by_user_id = AsyncMock(return_value=None)
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value=config)
    return logger, processor, MagicMock(), config_service


def _auth(auth_type: str, base_url: str) -> dict:
    if auth_type == "BASIC_AUTH":
        return {"auth": {"authType": "BASIC_AUTH", "baseUrl": base_url, "username": "u", "password": "p"}}
    return {"auth": {"authType": "API_TOKEN", "baseUrl": base_url, "apiToken": "pat"}}


def _confluence(config: dict, scope: str = "personal") -> ConfluenceDataCenterPersonalConnector:
    return ConfluenceDataCenterPersonalConnector(*_deps(config), "conn-c", scope, "user-1")


def _jira_personal(config: dict) -> JiraDataCenterPersonalConnector:
    return JiraDataCenterPersonalConnector(*_deps(config), "conn-j", "personal", "user-1")


_BUILDERS = {"confluence_dc_personal": _confluence, "jira_dc_personal": _jira_personal}
_AUTH_TYPES = ["API_TOKEN", "BASIC_AUTH"]


class TestSavedInstanceRefusesInwardAddresses:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url", _INWARD_BASE_URLS)
    @pytest.mark.parametrize("auth_type", _AUTH_TYPES)
    @pytest.mark.parametrize("kind", sorted(_BUILDERS))
    async def test_init_and_connection_test_open_no_socket(self, no_socket, kind, auth_type, base_url) -> None:
        connector = _BUILDERS[kind](_auth(auth_type, base_url))
        try:
            await connector.init()
            assert await connector.test_connection_and_access() is False
        finally:
            await connector.cleanup()
        assert no_socket.call_count == 0, "a connect to an inward address was attempted"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url", _INWARD_BASE_URLS)
    @pytest.mark.parametrize("kind", sorted(_BUILDERS))
    async def test_the_turn_on_route_refuses_and_opens_no_socket(self, no_socket, kind, base_url) -> None:
        connector = _BUILDERS[kind](_auth("API_TOKEN", base_url))
        graph_provider = MagicMock()
        graph_provider.get_document = AsyncMock(
            return_value={"scope": "personal", "createdBy": "user-1", "orgId": "org-1", "name": "mine"}
        )
        container = MagicMock()
        container.connectors_map = {}
        with patch.object(router_module, "resolve_config_service", return_value=MagicMock()), \
             patch.object(router_module, "build_graph_data_store", return_value=MagicMock()), \
             patch.object(router_module, "get_data_entities_processor_cls", return_value=MagicMock()), \
             patch.object(router_module.ConnectorFactory, "create_connector", AsyncMock(return_value=connector)):
            with pytest.raises(HTTPException) as refused:
                await router_module._build_and_store_connector(
                    container, "conn-1", "Jira Data Center Personal", MagicMock(), graph_provider,
                    "user-1", "org-1", is_admin=False, logger=logging.getLogger("test.route"),
                )
        assert refused.value.status_code == 400
        assert no_socket.call_count == 0, "a connect to an inward address was attempted"
        assert container.connectors_map == {}, "a refused connector must not be stored"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", sorted(_BUILDERS))
    async def test_the_client_is_held_to_public_addresses(self, no_socket, kind) -> None:
        connector = _BUILDERS[kind](_auth("API_TOKEN", "https://wiki.example.com"))
        try:
            await connector.init()
            assert connector.external_client.get_client()._public_only is True
        finally:
            await connector.cleanup()

    @pytest.mark.asyncio
    async def test_a_missing_or_unknown_scope_gets_the_strict_rule(self, no_socket) -> None:
        connector = _confluence(_auth("API_TOKEN", "http://127.0.0.1:8080"), scope="")
        try:
            await connector.init()
            assert await connector.test_connection_and_access() is False
        finally:
            await connector.cleanup()
        assert no_socket.call_count == 0


class TestTeamConnectorKeepsTheDeploymentRule:
    @pytest.mark.asyncio
    async def test_a_team_jira_dc_client_is_not_public_only(self, no_socket) -> None:
        connector = JiraDataCenterConnector(
            *_deps(_auth("API_TOKEN", "https://jira.corp.example.com")), "conn-t", "team", "admin-1"
        )
        try:
            await connector.init()
            assert connector.external_client.get_client()._public_only is False
        finally:
            await connector.cleanup()


# ---------------------------------------------------------------------------
# The Atlassian clients are strict unless a team connector says otherwise
# ---------------------------------------------------------------------------

_APP = _SOURCES.parent.parent
_SCOPE_RULES = ("public_only_for_scope", "connector_public_only")


def _sources_of_client_modules() -> list[Path]:
    return [p for p in sorted(_APP.rglob("*.py")) if "/sources/client/" not in p.as_posix() and not p.name.startswith("example")]


def _may_name(name: str, source: str) -> bool:
    """Whether a parse of ``source`` can hold an identifier with ``name`` in it: parsing every file takes most of the time limit.
    An identifier is one unbroken token, and Python reads it in its NFKC form, so the text is searched in that form."""
    return name in (source if source.isascii() else unicodedata.normalize("NFKC", source))


def _passes_public_only(call: ast.Call) -> list[ast.keyword]:
    return [k for k in call.keywords if k.arg == "public_only" or k.arg is None]


class TestAtlassianClientsAreStrictByDefault:
    @pytest.mark.parametrize("module", ["jira.jira", "confluence.confluence"])
    def test_public_only_defaults_to_true(self, module: str) -> None:
        import importlib
        import inspect

        mod = importlib.import_module(f"app.sources.client.{module}")
        builder = getattr(mod, "JiraClient" if module.startswith("jira") else "ConfluenceClient").build_from_services
        assert inspect.signature(builder).parameters["public_only"].default is True

    @pytest.mark.parametrize("module", ["jira.jira", "confluence.confluence"])
    @pytest.mark.asyncio
    async def test_a_build_that_says_nothing_is_public_only(self, module: str) -> None:
        import importlib

        mod = importlib.import_module(f"app.sources.client.{module}")
        cls = getattr(mod, "JiraClient" if module.startswith("jira") else "ConfluenceClient")
        _, _, _, config_service = _deps(_auth("API_TOKEN", "http://10.0.0.7:8080"))
        client = await cls.build_from_services(logging.getLogger("t"), config_service, connector_instance_id="c")
        assert client.get_client()._public_only is True

    @pytest.mark.parametrize("module", ["jira.jira", "confluence.confluence"])
    @pytest.mark.asyncio
    async def test_only_an_explicit_false_relaxes_it(self, module: str) -> None:
        import importlib

        mod = importlib.import_module(f"app.sources.client.{module}")
        cls = getattr(mod, "JiraClient" if module.startswith("jira") else "ConfluenceClient")
        _, _, _, config_service = _deps(_auth("API_TOKEN", "http://10.0.0.7:8080"))
        client = await cls.build_from_services(
            logging.getLogger("t"), config_service, connector_instance_id="c", public_only=False
        )
        assert client.get_client()._public_only is False


def _relaxing_calls() -> list[tuple[str, int, ast.Call]]:
    """Calls, whatever they are called on, that pass ``public_only`` or ``**kwargs`` to a ``build_from_services``."""
    found = []
    for path in _sources_of_client_modules():
        text = path.read_text(encoding="utf-8-sig")
        if "sources.client.jira" not in text and "sources.client.confluence" not in text:
            continue
        found += [
            (path.relative_to(_APP).as_posix(), node.lineno, node)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "build_from_services"
            and _passes_public_only(node)
        ]
    return found


def _is_scope_rule(value: ast.expr) -> bool:
    """``public_only_for_scope(self.scope)``, or the record's connector looked up through the
    ``public_only_for`` callback (strict when there is none), as the enrichment service does."""
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "public_only_for_scope":
        return [ast.unparse(a) for a in value.args] == ["self.scope"] and not value.keywords
    return ast.unparse(value) == "True if public_only_for is None else await public_only_for(connector_id)"


def _assigned_value(where: str, name: str, call: ast.Call) -> ast.expr:
    """The one value ``name`` is assigned in the function that makes ``call``."""
    path = _APP / where.rsplit(":", 1)[0]
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    functions = [
        f for f in ast.walk(tree)
        if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.lineno <= call.lineno <= (f.end_lineno or 0)
    ]
    assert functions, f"{where}: {name} is not assigned in a function"
    innermost = max(functions, key=lambda f: f.lineno)
    values = [
        node.value for node in ast.walk(innermost)
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
    ]
    assert len(values) == 1, f"{where}: {name} must be assigned exactly once, found {len(values)}"
    return values[0]


class TestNoCallerRelaxesItWithoutTheScopeRule:
    """Second line: the default already makes a forgotten argument strict, so what is checked
    here is the way out of it. Passing ``public_only`` is allowed only as the connector's scope
    rule (or a variable a wrapper forwards); a literal, ``**kwargs`` or other expression is not."""

    def test_the_scan_finds_the_team_capable_callers(self) -> None:
        files = {name for name, _, _ in _relaxing_calls()}
        assert "connectors/sources/atlassian/jira_data_center/connector.py" in files
        assert "connectors/sources/atlassian/jira/enrichment/service.py" in files

    @pytest.mark.parametrize(
        ("where", "call"), [pytest.param(f"{n}:{line}", c, id=f"{n}:{line}") for n, line, c in _relaxing_calls()]
    )
    def test_the_value_is_the_scope_rule(self, where: str, call: ast.Call) -> None:
        for keyword in _passes_public_only(call):
            assert keyword.arg == "public_only", f"{where}: **kwargs can carry public_only=False"
            value = keyword.value
            if isinstance(value, ast.Name):
                value = _assigned_value(where, value.id, call)
            assert _is_scope_rule(value), (
                f"{where}: public_only must be the instance's scope rule, got {ast.unparse(value)!r}"
            )


    def test_no_literal_false_is_passed_anywhere(self) -> None:
        offenders = [
            f"{path.relative_to(_APP).as_posix()}:{node.value.lineno}"
            for path in _sources_of_client_modules()
            if _may_name("public_only", source := path.read_text(encoding="utf-8-sig"))
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.keyword)
            and node.arg == "public_only"
            and isinstance(node.value, ast.Constant)
            and node.value.value is not True
        ]
        assert offenders == [], f"public_only=<constant> outside the client modules: {offenders}"

    def test_no_rest_client_is_built_outside_the_client_module(self) -> None:
        offenders = []
        for path in _sources_of_client_modules():
            source = path.read_text(encoding="utf-8-sig")
            if not _may_name("RESTClientVia", source):
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call):
                    name = getattr(node.func, "id", getattr(node.func, "attr", ""))
                    if re.fullmatch(r"(Jira|Confluence)RESTClientVia\w+", name):
                        offenders.append(f"{path.relative_to(_APP).as_posix()}:{node.lineno}")
        assert offenders == [], f"build through the client's build_from_* so public-only applies: {offenders}"
