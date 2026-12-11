"""The region a Bedrock client is built for: the model's own, else the one the server's AWS setup names."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from app.utils import aimodels

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def no_server_region(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("AWS_DEFAULT_REGION", "AWS_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "absent-config"))


@pytest.mark.parametrize(("saved", "server", "expected"), [
    ("eu-west-1", "us-east-2", "eu-west-1"),
    ("  eu-west-1 ", None, "eu-west-1"),
    ("", "us-east-2", "us-east-2"),
    ("   ", "us-east-2", "us-east-2"),
    (None, " us-east-2 ", "us-east-2"),
    ("", None, None),
    ("  ", "", None),
    (None, "   ", None),
])
def test_the_region_is_the_models_own_else_the_servers(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch, saved: str | None, server: str | None, expected: str | None,
) -> None:
    if server is not None:
        monkeypatch.setenv("AWS_DEFAULT_REGION", server)
    assert aimodels.bedrock_region({"region": saved}) == expected


def test_the_aws_config_file_counts_as_the_servers_region(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    config_file = tmp_path / "config"
    config_file.write_text("[default]\nregion = ap-south-1\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config_file))
    assert aimodels.bedrock_region({"region": ""}) == "ap-south-1"


@pytest.mark.parametrize("saved", ["", "   "])
def test_a_blank_saved_region_never_reaches_boto3(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch, saved: str,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    with patch("boto3.Session") as session:
        session.return_value.client.return_value = MagicMock()
        aimodels._create_bedrock_client(
            {"region": saved, "awsAccessKeyId": "k", "awsAccessSecretKey": "s"}, allow_ambient=False,
        )
    assert session.call_args.kwargs["region_name"] == "us-west-2"


@pytest.mark.parametrize(("provider", "saved", "expected"), [
    ("bedrock", "", "us-east-2"),
    ("bedrock", "  ", "us-east-2"),
    ("bedrock", " eu-west-1 ", "eu-west-1"),
    ("vertexAI", "  ", None),
    ("vertexAI", " europe-west4 ", "europe-west4"),
])
def test_an_image_embedding_model_gets_the_same_region_as_a_text_one(
    no_server_region: None, monkeypatch: pytest.MonkeyPatch, provider: str, saved: str, expected: str | None,
) -> None:
    monkeypatch.setenv("AWS_DEFAULT_REGION", " us-east-2 ")
    assert aimodels.configured_region(provider, {"region": saved}) == expected
