"""OpenSearch over TLS: the certificate is checked unless somebody said not to."""

from __future__ import annotations

import logging

import pytest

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
