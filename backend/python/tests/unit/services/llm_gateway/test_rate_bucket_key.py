"""The provider key a stored configuration maps to: one key per (provider, selected model, endpoint, deployment, project, region,
credential), the same in every process and path, with no credential text in it."""

from __future__ import annotations

import pytest

from app.services.llm_gateway import embed_rate as er
from tests.support.embed_rate_state import (
    isolated_embed_rate_state,  # noqa: F401 - fixture
)

BASE = {"apiKey": "sk-secret-1", "model": "text-embedding-3-small", "endpoint": "https://api.provider.test/v1"}


@pytest.fixture(autouse=True)
def _embed_rate_state(isolated_embed_rate_state: None) -> None:  # noqa: F811 - a fixture argument
    """The install secret, its bound flag, the registry and the refreshers are put back after each test."""



def key(provider: str = "openAI", **changes: object) -> str:
    return er.bucket_key_for(provider, {**BASE, **changes}).pk


def test_one_configuration_gives_one_key_whoever_asks() -> None:
    assert key() == key()
    assert er.bucket_key_for("openAI", dict(BASE)) == er.bucket_key_for("openAI", {**BASE, "isDefault": True, "dimensions": 256})


@pytest.mark.parametrize(
    "changes",
    [
        {"apiKey": "sk-secret-2"},
        {"model": "text-embedding-3-large"},
        {"endpoint": "https://other.provider.test/v1"},
        {"deploymentName": "prod"},
        {"project": "p-1"},
        {"region": "eu-west-1"},
        {"organizationId": "org-9"},
        {"awsAccessKeyId": "AKIA1", "awsAccessSecretKey": "s"},
        {"serviceAccountJson": '{"client_email": "a@b"}'},
    ],
)
def test_every_part_of_the_provider_key_changes_the_key(changes: dict[str, object]) -> None:
    assert key(**changes) != key()


def test_the_provider_and_the_vertex_location_change_the_key() -> None:
    assert key("azureOpenAI") != key("openAI")
    assert key("vertexAI", location="us-central1") != key("vertexAI", location="europe-west4")
    assert key("bedrock", region="us-east-1") != key("bedrock", region="eu-west-1")


def test_the_selected_model_is_the_first_name_or_the_one_asked_for() -> None:
    both = {"apiKey": "k", "model": "a, b"}
    assert er.bucket_key_for("openAI", both) == er.bucket_key_for("openAI", {"apiKey": "k", "model": "a"})
    assert er.bucket_key_for("openAI", both, "b") == er.bucket_key_for("openAI", {"apiKey": "k", "model": "b"})


def test_a_trailing_slash_on_the_endpoint_is_the_same_endpoint() -> None:
    assert key(endpoint="https://api.provider.test/v1/") == key()


def test_no_credential_text_is_in_the_key() -> None:
    cfg = {**BASE, "awsAccessSecretKey": "super-secret-value", "serviceAccountJson": "private-key-material"}
    pk = er.bucket_key_for("openAI", cfg).pk
    for secret in ("sk-secret-1", "super-secret-value", "private-key-material"):
        assert secret not in pk
    assert len(pk) == 24 and all(c in "0123456789abcdef" for c in pk)


def test_the_key_depends_on_the_install_secret() -> None:
    from app.services.llm_gateway import fleet_breaker as fb

    before = key()
    old = fb._install_secret
    try:
        fb.bind_install_secret("another-install")
        assert key() != before
    finally:
        fb.bind_install_secret(old)
