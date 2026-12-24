"""Every Azure Files client keeps a trailing dot in names: without it Azure reads "report." as "report"."""

import pytest

from app.sources.client.azure.azure_files import (
    AzureFilesAccountKeyConfig,
    AzureFilesConnectionStringConfig,
    AzureFilesEntraIdConfig,
)

CONFIGS = [
    AzureFilesConnectionStringConfig(
        connectionString=(
            "DefaultEndpointsProtocol=https;AccountName=teststorage;"
            "AccountKey=dGVzdGtleQ==;EndpointSuffix=core.windows.net"
        )
    ),
    AzureFilesAccountKeyConfig(accountName="teststorage", accountKey="dGVzdGtleQ=="),
    AzureFilesEntraIdConfig(
        accountUrl="https://teststorage.file.core.windows.net",
        tenantId="tenant",
        clientId="client",
        clientSecret="secret",
    ),
]


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: type(c).__name__)
def test_sync_client_keeps_trailing_dots(config: object) -> None:
    client = config.create_share_service_client()
    file_client = client.get_share_client("share").get_file_client("ends with dot.")
    assert client.allow_trailing_dot is True
    assert file_client.allow_trailing_dot is True


@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: type(c).__name__)
async def test_async_client_keeps_trailing_dots(config: object) -> None:
    client = await config.create_async_share_service_client()
    try:
        file_client = client.get_share_client("share").get_file_client("ends with dot.")
        assert client.allow_trailing_dot is True
        assert file_client.allow_trailing_dot is True
    finally:
        await client.close()


@pytest.mark.parametrize("allow_trailing_dot", [True, False])
@pytest.mark.parametrize("config", CONFIGS, ids=lambda c: type(c).__name__)
async def test_async_client_accepts_the_option_from_the_caller(config: object, allow_trailing_dot: bool) -> None:
    client = await config.create_async_share_service_client(allow_trailing_dot=allow_trailing_dot)
    try:
        assert client.allow_trailing_dot is True
    finally:
        await client.close()
