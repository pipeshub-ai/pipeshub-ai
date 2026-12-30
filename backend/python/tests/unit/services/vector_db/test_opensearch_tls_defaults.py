"""OpenSearch over TLS: the certificate is checked unless somebody said not to."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
import yaml

from app.config.configuration_service import ConfigurationService
from app.config.constants.service import config_node_constants
from app.services.vector_db.opensearch.config import OpenSearchConfig
from app.services.vector_db.opensearch.opensearch import OpenSearchService
from app.utils.security_profile import reset_compat_warnings_for_tests


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PIPESHUB_HARDENED", "OPENSEARCH_USE_SSL", "OPENSEARCH_VERIFY_CERTS", "OPENSEARCH_CA_CERTS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENSEARCH_HOST", "search.internal")
    reset_compat_warnings_for_tests()


def _from_env() -> OpenSearchConfig:
    service = object.__new__(ConfigurationService)
    service.logger = logging.getLogger(__name__)
    return OpenSearchConfig.from_dict(service._get_env_fallback(config_node_constants.OPENSEARCH.value))


def test_the_hardened_profile_checks_the_certificate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIPESHUB_HARDENED", "true")
    monkeypatch.setenv("OPENSEARCH_USE_SSL", "true")
    assert _from_env().verify_certs is True
    assert OpenSearchConfig.from_dict({"useSsl": True}).verify_certs is True


def test_an_upgraded_install_keeps_connecting_and_is_told(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("OPENSEARCH_USE_SSL", "true")
    with caplog.at_level(logging.WARNING):
        assert _from_env().verify_certs is False
    assert "without checking its certificate" in caplog.text


@pytest.mark.parametrize(("said", "expected"), [("true", True), ("false", False)])
def test_what_is_said_counts_on_either_profile(monkeypatch: pytest.MonkeyPatch, said: str, expected: bool) -> None:
    monkeypatch.setenv("OPENSEARCH_USE_SSL", "true")
    monkeypatch.setenv("OPENSEARCH_VERIFY_CERTS", said)
    for profile in ("true", "false"):
        monkeypatch.setenv("PIPESHUB_HARDENED", profile)
        assert _from_env().verify_certs is expected


def test_without_tls_nothing_is_checked_or_said(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("PIPESHUB_HARDENED", "true")
    assert _from_env().verify_certs is False
    assert "certificate" not in caplog.text


def test_a_private_authority_reaches_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENSEARCH_USE_SSL", "true")
    monkeypatch.setenv("OPENSEARCH_CA_CERTS", "/etc/ssl/own-ca.pem")
    config = _from_env()
    assert config.opensearch_config["caCerts"] == "/etc/ssl/own-ca.pem"
    given: dict[str, object] = {}
    monkeypatch.setattr("app.services.vector_db.opensearch.opensearch.AsyncOpenSearch", lambda **kwargs: given.update(kwargs))
    OpenSearchService._build_client(config)
    assert given["ca_certs"] == "/etc/ssl/own-ca.pem"


def test_a_stored_configuration_uses_the_environment_authority_unless_it_names_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"host": "search.internal", "useSsl": True, "verifyCerts": True}
    assert OpenSearchConfig.from_dict(stored).ca_certs is None
    monkeypatch.setenv("OPENSEARCH_CA_CERTS", "/etc/ssl/own-ca.pem")
    assert OpenSearchConfig.from_dict(stored).ca_certs == "/etc/ssl/own-ca.pem"
    assert OpenSearchConfig.from_dict({**stored, "caCerts": ""}).ca_certs == "/etc/ssl/own-ca.pem"
    assert OpenSearchConfig.from_dict({**stored, "caCerts": "/stored.pem"}).ca_certs == "/stored.pem"
    assert "caCerts" not in stored


COMPOSE_DIR = Path(__file__).resolve().parents[6] / "deployment" / "docker-compose"
OPENSEARCH_COMPOSE = COMPOSE_DIR / "beta" / "docker-compose.build.opensearch.neo4j.yml"


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's `!reset` and `!override` tags as nothing: no app setting uses them."""


_ComposeLoader.add_multi_constructor("!", lambda _loader, _suffix, _node: None)


def _compose_app_env() -> dict[str, str]:
    services = yaml.load(OPENSEARCH_COMPOSE.read_text(encoding="utf-8"), Loader=_ComposeLoader)["services"]
    return dict(item.split("=", 1) for item in services["pipeshub-ai"]["environment"] if "=" in item)


def _rendered(value: str, dotenv: dict[str, str]) -> str:
    """What Compose passes for `${NAME:-default}`, given the operator's .env."""
    match = re.fullmatch(r"\$\{(\w+):-(.*)\}", value)
    return (dotenv.get(match.group(1)) or match.group(2)) if match else value


@pytest.mark.parametrize(
    ("dotenv", "checked"),
    [
        ({"PIPESHUB_HARDENED": "true"}, True),
        ({"PIPESHUB_HARDENED": "true", "OPENSEARCH_VERIFY_CERTS": "false"}, False),
        ({"PIPESHUB_HARDENED": "false"}, False),
        ({}, False),
    ],
    ids=["hardened", "hardened-but-said-no", "compatibility", "no-profile"],
)
def test_the_opensearch_compose_file_hands_the_profile_to_the_app(
    monkeypatch: pytest.MonkeyPatch, dotenv: dict[str, str], checked: bool
) -> None:
    for name, value in _compose_app_env().items():
        if name == "PIPESHUB_HARDENED" or name.startswith("OPENSEARCH_"):
            monkeypatch.setenv(name, _rendered(value, {"OPENSEARCH_USE_SSL": "true", **dotenv}))
    config = _from_env()
    assert config.use_ssl is True
    assert config.verify_certs is checked


@pytest.mark.parametrize(
    "name",
    ["STORE_AUTH_CHECK", "CSP_FRAME_ANCESTORS", "CSP_REPORT_ONLY", "CSP_CONNECT_SRCS",
     "CSP_SCRIPT_SRCS", "CSP_FRAME_SRCS", "SECRET_KEY_PREVIOUS", "SECRET_KEY_NEXT"],
)
def test_the_opensearch_compose_file_passes_what_an_operator_may_set_apart_from_the_profile(name: str) -> None:
    assert _compose_app_env()[name] == f"${{{name}:-}}"
