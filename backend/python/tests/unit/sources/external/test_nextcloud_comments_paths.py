"""Nextcloud serves comments under /remote.php/dav/comments/, not /remote.php/comments/."""

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.sources.external.nextcloud.nextcloud import NextcloudDataSource

BASE = "https://cloud.example.com"


@pytest.fixture
def data_source() -> NextcloudDataSource:
    client = MagicMock()
    client.get_base_url.return_value = f"{BASE}/"
    client.execute = AsyncMock(return_value=MagicMock())
    inner = MagicMock()
    inner.get_client.return_value = client
    return NextcloudDataSource(inner)


def _sent(ds: NextcloudDataSource) -> MagicMock:
    return ds._client.execute.await_args.args[0]


@pytest.mark.parametrize(
    ("call", "method", "path"),
    [
        (lambda ds: ds.create_comment("2156", "hi"), "POST", "/remote.php/dav/comments/files/2156"),
        (lambda ds: ds.list_comments("2156"), "PROPFIND", "/remote.php/dav/comments/files/2156"),
        (lambda ds: ds.search_comments("2156"), "REPORT", "/remote.php/dav/comments/files/2156"),
        (lambda ds: ds.update_comment("2156", "7", "edited"), "PROPPATCH", "/remote.php/dav/comments/files/2156/7"),
        (lambda ds: ds.delete_comment("2156", "7"), "DELETE", "/remote.php/dav/comments/files/2156/7"),
        (
            lambda ds: ds.set_read_marker("2156", "2016-01-20T14:01:24+00:00"),
            "PROPPATCH",
            "/remote.php/dav/comments/files/2156",
        ),
    ],
)
async def test_comment_calls_use_the_dav_comments_endpoint(
    data_source: NextcloudDataSource,
    call: Callable[[NextcloudDataSource], Awaitable[object]],
    method: str,
    path: str,
) -> None:
    await call(data_source)
    req = _sent(data_source)
    assert req.method == method
    assert req.url == f"{BASE}{path}"


async def test_search_comments_sends_a_filter_comments_report(data_source: NextcloudDataSource) -> None:
    await data_source.search_comments("2156", limit=5, offset=10)
    body = _sent(data_source).body
    body = body.decode() if isinstance(body, bytes) else body
    assert "<oc:filter-comments " in body and "</oc:filter-comments>" in body
    assert "<oc:limit>5</oc:limit>" in body and "<oc:offset>10</oc:offset>" in body
