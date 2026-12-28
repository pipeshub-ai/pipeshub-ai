"""The SharePoint permission reader follows next-page links on the host it was asked for only."""
from unittest.mock import patch

import httpx
import pytest
from aiolimiter import AsyncLimiter

from app.connectors.sources.microsoft.common.sharepoint_permission_scope import (
    SharePointPermissionScopeReader,
    SharePointRestError,
    SharePointToken,
)

HTTPX = "app.connectors.sources.microsoft.common.sharepoint_permission_scope.httpx.AsyncClient"
URL = "https://contoso.sharepoint.com/_api/web/lists(guid'1')/items"


async def _read(next_link: str, asked: list[str]) -> None:
    async def token(_resource: str) -> SharePointToken:
        return SharePointToken(token="app-only", expires_on=2**40)

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, json={"d": {"__next": next_link} if len(asked) == 1 else {}})

    reader = SharePointPermissionScopeReader(token, AsyncLimiter(100, 1))
    with patch(HTTPX, return_value=httpx.AsyncClient(transport=httpx.MockTransport(answer))):
        async for _ in reader._pages(URL, follow_next=True):
            pass


@pytest.mark.parametrize("link", [
    "https://elsewhere.example/_api/items?p=2",
    "http://contoso.sharepoint.com/_api/items?p=2",
    "https://contoso.sharepoint.com@elsewhere.example/x",
    "https://someone@contoso.sharepoint.com/_api/items?p=2",
    "https://contoso.sharepoint.com:8443/_api/items?p=2",
    "https://contoso.sharepoint.com:x/_api/items?p=2",
])
async def test_the_token_goes_to_no_other_host(link: str) -> None:
    asked: list[str] = []
    with pytest.raises(SharePointRestError, match="another host"):
        await _read(link, asked)
    assert len(asked) == 1


@pytest.mark.parametrize("host", ["contoso.sharepoint.com", "CONTOSO.sharepoint.com", "contoso.sharepoint.com:443"])
async def test_the_next_page_on_the_same_host_is_read(host: str) -> None:
    asked: list[str] = []
    await _read(f"https://{host}/_api/items?p=2", asked)
    assert len(asked) == 2
