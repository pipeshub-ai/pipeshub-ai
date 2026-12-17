"""The gcs suite's emulator lane (connectors/gcs/gcs_sim.py): which source it picks and the key it hands the connector."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from connectors.gcs import gcs_sim
from connectors.gcs.gcs_storage_helper import GCSStorageHelper
from google.auth.credentials import AnonymousCredentials
from google.oauth2 import service_account

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _fresh_key(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(gcs_sim.ENV_SIM_URL, raising=False)
    monkeypatch.delenv(gcs_sim.ENV_SIM_CONNECTOR_URL, raising=False)
    gcs_sim.service_account_json.cache_clear()
    yield
    gcs_sim.service_account_json.cache_clear()


def test_without_the_emulator_url_the_suite_uses_the_real_bucket() -> None:
    assert not gcs_sim.sim_mode()


def test_the_emulator_url_selects_the_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gcs_sim.ENV_SIM_URL, " http://localhost:8113/ ")
    assert gcs_sim.sim_mode()
    assert gcs_sim.sim_url() == "http://localhost:8113"


def test_the_key_signs_in_at_the_front_inside_the_stack() -> None:
    info = json.loads(gcs_sim.service_account_json())
    assert info["token_uri"] == "http://gcs-sim/token"


def test_the_key_follows_the_connector_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(gcs_sim.ENV_SIM_CONNECTOR_URL, "http://gcs-front:8080/")
    assert json.loads(gcs_sim.service_account_json())["token_uri"] == "http://gcs-front:8080/token"


def test_the_key_is_one_the_connector_and_google_auth_accept() -> None:
    info = json.loads(gcs_sim.service_account_json())
    # GCSClient.build_from_services refuses a key without these; the connector's upload check wants client_id too.
    for field in ("type", "project_id", "private_key", "client_email", "client_id"):
        assert info[field]
    assert info["type"] == "service_account"
    credentials = service_account.Credentials.from_service_account_info(info)
    assert credentials.sign_bytes(b"signed url payload")


def test_one_key_per_run() -> None:
    assert gcs_sim.service_account_json() == gcs_sim.service_account_json()


def test_the_helper_talks_to_the_emulator_without_credentials() -> None:
    helper = GCSStorageHelper(emulator_url="http://localhost:8113")
    assert helper._client.api_endpoint == "http://localhost:8113"
    assert isinstance(helper._client._credentials, AnonymousCredentials)
