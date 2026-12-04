"""S3_CONNECTOR_ENDPOINT_URL: the S3 connector's S3 and STS calls go to one S3-compatible endpoint.

Unset (every production deployment), the clients must be built exactly as before:
no endpoint, no addressing style, AWS's own hosts. Set (the integration tests'
simulator), every client the connector creates points at it, path-style, and
AssumeRole goes there too. Client creation and presigning need no network, so the
real aiobotocore stack is checked end to end.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, _Call, patch
from urllib.parse import parse_qs, urlparse

import pytest
from botocore.config import Config

from app.sources.client.s3.s3 import (
    S3_ENDPOINT_URL_ENV,
    S3AccessKeyConfig,
    S3Client,
    S3RESTClientViaAccessKey,
    s3_client_kwargs,
    s3_endpoint_url,
    sts_client_kwargs,
)
from app.sources.external.s3.s3 import S3DataSource

SIM = "http://s3-sim:5000"


@pytest.fixture
def override(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv(S3_ENDPOINT_URL_ENV, SIM)
    return SIM


@pytest.fixture(autouse=True)
def no_override_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(S3_ENDPOINT_URL_ENV, raising=False)


def _access_key_client(region: str = "us-east-1") -> S3Client:
    return S3Client.build_with_config(
        S3AccessKeyConfig(access_key_id="AKIDEXAMPLE", secret_access_key="SECRET", region_name=region)
    )


class TestKwargs:
    def test_unset_adds_nothing(self) -> None:
        assert s3_endpoint_url() is None
        assert s3_client_kwargs() == {}
        assert sts_client_kwargs() == {}

    def test_unset_passes_the_callers_config_through_untouched(self) -> None:
        config = Config(signature_version="s3v4")
        assert s3_client_kwargs(config) == {"config": config}
        assert s3_client_kwargs(config)["config"] is config

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_blank_is_unset(self, monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
        monkeypatch.setenv(S3_ENDPOINT_URL_ENV, blank)
        assert s3_endpoint_url() is None
        assert s3_client_kwargs() == {}
        assert sts_client_kwargs() == {}

    def test_set_points_s3_at_the_endpoint_path_style(self, override: str) -> None:
        kwargs = s3_client_kwargs()
        assert kwargs["endpoint_url"] == override
        assert kwargs["config"].s3 == {"addressing_style": "path"}

    def test_set_keeps_the_callers_config(self, override: str) -> None:
        kwargs = s3_client_kwargs(Config(signature_version="s3v4"))
        assert kwargs["endpoint_url"] == override
        assert kwargs["config"].signature_version == "s3v4"
        assert kwargs["config"].s3 == {"addressing_style": "path"}

    def test_set_points_sts_at_the_same_endpoint(self, override: str) -> None:
        assert sts_client_kwargs() == {"endpoint_url": override}

    def test_surrounding_whitespace_is_dropped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(S3_ENDPOINT_URL_ENV, f"  {SIM}\n")
        assert s3_endpoint_url() == SIM


class TestRealClients:
    """The aiobotocore client each path builds, inspected without a request."""

    @pytest.mark.asyncio
    async def test_unset_client_talks_to_aws_virtual_hosted(self) -> None:
        async with await _access_key_client().get_s3_client() as s3:
            assert urlparse(s3.meta.endpoint_url).hostname.endswith("amazonaws.com")
            assert (s3.meta.config.s3 or {}).get("addressing_style") is None

    @pytest.mark.asyncio
    async def test_set_client_talks_to_the_endpoint_path_style(self, override: str) -> None:
        async with await _access_key_client().get_s3_client() as s3:
            assert s3.meta.endpoint_url == override
            assert s3.meta.config.s3["addressing_style"] == "path"

    @pytest.mark.asyncio
    async def test_override_beats_aws_endpoint_url_s3(self, monkeypatch: pytest.MonkeyPatch, override: str) -> None:
        # The storage service reads AWS_ENDPOINT_URL_S3, and botocore does too; the connector's own setting wins.
        monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://storage-minio:9000")
        async with await _access_key_client().get_s3_client() as s3:
            assert s3.meta.endpoint_url == override

    @pytest.mark.asyncio
    async def test_data_source_clients_follow_the_override(self, override: str) -> None:
        source = S3DataSource(_access_key_client())
        async with source._client() as s3:
            assert s3.meta.endpoint_url == override
            assert s3.meta.config.s3["addressing_style"] == "path"
        async with source.shared_client():
            async with source._client() as s3:
                assert s3.meta.endpoint_url == override
                assert s3.meta.config.s3["addressing_style"] == "path"

    @pytest.mark.asyncio
    async def test_data_source_keeps_the_retry_budget_the_connector_sets(self, override: str) -> None:
        from aiobotocore.config import AioConfig

        client = _access_key_client()
        client.get_session().set_default_client_config(
            AioConfig(retries={"mode": "standard", "total_max_attempts": 4})
        )
        async with S3DataSource(client)._client() as s3:
            assert s3.meta.endpoint_url == override
            assert s3.meta.config.retries["total_max_attempts"] == 4


class TestPresign:
    @pytest.mark.asyncio
    async def test_unset_presigned_url_is_aws_virtual_hosted_sigv4(self) -> None:
        response = await S3DataSource(_access_key_client()).generate_presigned_url(
            ClientMethod="get_object", Params={"Bucket": "docs", "Key": "a/b.pdf"}, ExpiresIn=60,
            region_name="eu-west-1",
        )
        assert response.success, response.error
        url = urlparse(response.data)
        assert url.hostname.startswith("docs.s3.") and url.hostname.endswith(".amazonaws.com")
        assert url.path == "/a/b.pdf"

    @pytest.mark.asyncio
    async def test_set_presigned_url_is_on_the_endpoint_path_style_sigv4_for_the_bucket_region(
        self, override: str,
    ) -> None:
        response = await S3DataSource(_access_key_client()).generate_presigned_url(
            ClientMethod="get_object", Params={"Bucket": "docs", "Key": "a/b c.pdf"}, ExpiresIn=60,
            region_name="eu-west-1",
        )
        assert response.success, response.error
        url = urlparse(response.data)
        query = parse_qs(url.query)
        assert f"{url.scheme}://{url.netloc}" == override
        assert url.path == "/docs/a/b%20c.pdf"
        assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
        assert "/eu-west-1/s3/aws4_request" in query["X-Amz-Credential"][0]


class _FakeSTS:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def __aenter__(self) -> "_FakeSTS":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def assume_role(self, **kwargs: str) -> dict:
        self.calls.append(kwargs)
        return {
            "Credentials": {
                "AccessKeyId": "ASIATEMP",
                "SecretAccessKey": "TMPSECRET",
                "SessionToken": "TOKEN",
                "Expiration": datetime.now(timezone.utc) + timedelta(hours=1),
            }
        }


class TestAssumeRole:
    ROLE_CONFIG = {
        "auth": {
            "authType": "IAM_ROLE",
            "accessKey": "AKIDBASE",
            "secretKey": "BASESECRET",
            "roleArn": "arn:aws:iam::123456789012:role/pipeshub-reader",
            "region": "us-east-1",
        }
    }

    async def _sts_create_client_call(self) -> _Call:
        """Build the IAM_ROLE client, resolve its credentials, and return how the STS client was created."""
        from app.sources.client.s3 import s3 as s3_module

        real_create = s3_module.create_aio_session
        base_sessions: list[MagicMock] = []
        fake_sts = _FakeSTS()

        def factory(access_key_id: str | None, secret_access_key: str | None, region_name: str | None) -> object:
            if not access_key_id:
                return real_create(access_key_id, secret_access_key, region_name)
            base = MagicMock()
            base.create_client.return_value = fake_sts
            base_sessions.append(base)
            return base

        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=self.ROLE_CONFIG)
        with patch("app.sources.client.s3.s3.create_aio_session", side_effect=factory):
            client = await S3Client.build_from_services(MagicMock(), config_service, "conn-42")
            await (await client.get_session().get_credentials()).get_frozen_credentials()
        assert len(fake_sts.calls) == 1
        return base_sessions[0].create_client.call_args

    @pytest.mark.asyncio
    async def test_unset_sts_client_is_built_as_before(self) -> None:
        call = await self._sts_create_client_call()
        assert call.args == ("sts",)
        assert call.kwargs == {}

    @pytest.mark.asyncio
    async def test_set_sts_client_goes_to_the_endpoint(self, override: str) -> None:
        call = await self._sts_create_client_call()
        assert call.args == ("sts",)
        assert call.kwargs == {"endpoint_url": override}

    @pytest.mark.asyncio
    async def test_set_s3_client_signs_with_the_assumed_credentials_at_the_endpoint(self, override: str) -> None:
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value=self.ROLE_CONFIG)
        client = await S3Client.build_from_services(MagicMock(), config_service, "conn-42")
        assert isinstance(client.get_client(), S3RESTClientViaAccessKey)
        async with await client.get_s3_client() as s3:
            assert s3.meta.endpoint_url == override
            assert s3.meta.config.s3["addressing_style"] == "path"
