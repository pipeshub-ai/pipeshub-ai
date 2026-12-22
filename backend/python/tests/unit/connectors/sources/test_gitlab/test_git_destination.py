"""Git reaches only the addresses the connector's REST client may reach: the host is checked before any git fetch, a refused or
unresolvable one leaves the project to the API path, and every fetch is held to the checked addresses."""
from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.content_cache.types import RepoKey
from app.connectors.sources.gitlab import git_destination as gd
from app.connectors.sources.gitlab.git_dates import GitLabDates
from app.connectors.sources.gitlab.git_sync import GitApi, GitLabGit, _Beat
from app.connectors.sources.gitlab.repos import ReposSync
from app.utils import url_fetcher

from .conftest import make_mock_connector

if TYPE_CHECKING:
    from pathlib import Path

HOST = "gitlab.example.test"
URL = f"https://{HOST}"
KEY = RepoKey("org-1", "conn", "7")


@pytest.fixture
def dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The real check, with the name answered from this table (a missing name does not resolve)."""
    table: dict[str, list[str]] = {}

    def getaddrinfo(host: str, *_: object, **__: object) -> list[tuple]:
        if host not in table:
            raise socket.gaierror(socket.EAI_NONAME, "unknown")
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in table[host]]

    monkeypatch.setattr(gd, "resolve_public_http_target", url_fetcher.resolve_public_http_target)
    monkeypatch.setattr(url_fetcher.socket, "getaddrinfo", getaddrinfo)
    return table


@pytest.mark.parametrize(("addresses", "allow_private", "cause"), [
    (["127.0.0.1"], None, gd.REFUSED),
    (["169.254.169.254"], None, gd.REFUSED),
    (["::1"], True, gd.REFUSED),
    (["10.0.0.5"], False, gd.REFUSED),
    (["93.184.216.34", "10.0.0.5"], False, gd.REFUSED),
    ([], None, gd.UNRESOLVED),
], ids=["loopback", "metadata", "loopback-v6-even-with-private-allowed", "private-for-public-only", "one-private-answer", "no-answer"])
def test_an_address_the_rest_client_refuses_is_refused_to_git(
    dns: dict[str, list[str]], addresses: list[str], allow_private: bool | None, cause: str,
) -> None:
    if addresses:
        dns[HOST] = addresses
    with pytest.raises(gd.GitDestinationRefused) as refused:
        gd.resolve_entries(URL, allow_private=allow_private)
    assert refused.value.cause == cause


def test_every_checked_address_is_pinned_and_a_literal_needs_no_pin(dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]
    assert gd.resolve_entries(f"{URL}:8443/", allow_private=False) == (f"{HOST}:8443:93.184.216.34,[2606:2800:220:1:248:1893:25c8:1946]",)
    dns[HOST] = ["10.0.0.5"]
    assert gd.resolve_entries(URL, allow_private=True) == (f"{HOST}:443:10.0.0.5",), "a team connector on a deployment that allows private addresses"
    assert gd.resolve_entries("https://93.184.216.34", allow_private=False) == ()


def test_the_rule_is_the_rest_clients() -> None:
    assert gd.client_rule(SimpleNamespace(external_client=SimpleNamespace(allow_private=False))) is False
    assert gd.client_rule(SimpleNamespace(external_client=None, data_source=SimpleNamespace(_allow_private=False))) is False
    assert gd.client_rule(MagicMock()) is None, "no rule given: the deployment's, as the REST client then holds"


async def test_a_check_is_kept_for_a_while_and_a_refusal_is_not(dns: dict[str, list[str]]) -> None:
    dest = gd.GitDestination(lambda: URL, lambda: None)
    with pytest.raises(gd.GitDestinationRefused):
        dest.pinned()
    dns[HOST] = ["93.184.216.34"]
    assert await dest.check() == (f"{HOST}:443:93.184.216.34",)
    dns[HOST] = ["127.0.0.1"]
    assert await dest.check() == (f"{HOST}:443:93.184.216.34",), "the kept answer, as the REST client keeps its pin"
    assert dest.pinned() == (f"{HOST}:443:93.184.216.34",)
    dest._checked = (URL, 0.0, dest._checked[2])  # type: ignore[index]  # aged past the time it is kept
    with pytest.raises(gd.GitDestinationRefused):
        await dest.check()
    with pytest.raises(gd.GitDestinationRefused):
        dest.pinned()


def _git(tmp_path: Path) -> GitLabGit:
    c = make_mock_connector()
    c._gitlab_base_url = URL
    c.data_entities_processor.org_id = "org-1"
    c.external_client = SimpleNamespace(allow_private=False)
    return GitLabGit(ReposSync(c), cache_root=tmp_path)


async def test_git_never_fetches_from_a_refused_host_and_the_api_lists(tmp_path: Path, dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["10.1.2.3"]  # a personal connector's GitLab that resolves inside the deployment's network
    git = _git(tmp_path)
    git._scheme = AsyncMock(return_value={})  # type: ignore[method-assign]
    git._refresh = AsyncMock()  # type: ignore[method-assign]

    opened = await git._open(7, "g/p", "a" * 40, KEY)

    assert opened == GitApi(gd.REFUSED, lasting=True)
    git._refresh.assert_not_awaited()


async def test_every_git_fetch_is_held_to_the_checked_addresses(tmp_path: Path, dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["93.184.216.34"]
    git = _git(tmp_path)
    await git.destination.check()
    pin = f"http.curloptResolve={HOST}:443:93.184.216.34"
    repo = tmp_path / "repo"

    assert pin in git._listing_repo("g/p", _Beat()).runner.git_args(repo, "a" * 40)
    assert pin in git.content_runner("g/p", _Beat(), filter_spec="blob:none", tip=None).git_args(repo, "a" * 40)
    git.remember_path(KEY, "g/p")
    assert (await git.content._remote_for(KEY)).resolve == (f"{HOST}:443:93.184.216.34",)


async def test_an_index_read_from_a_refused_host_is_the_raw_read(tmp_path: Path, dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["127.0.0.1"]
    git = _git(tmp_path)
    git.mode = "auto"
    git.enabled = AsyncMock(return_value=True)  # type: ignore[method-assign]
    git.lease = AsyncMock()  # type: ignore[method-assign]
    git.remember_path(git.key_of(7), "g/p")
    git.r.git = git

    assert await git.r._code_from_git(SimpleNamespace(file_hash="b" * 40, size_in_bytes=10), "7") is None
    git.lease.assert_not_awaited()


async def test_dates_from_a_refused_host_take_the_per_file_path(dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["169.254.169.254"]
    c = MagicMock(_gitlab_base_url=URL, external_client=SimpleNamespace(allow_private=None))
    history = SimpleNamespace(commit_dates=AsyncMock())
    dates = GitLabDates(SimpleNamespace(c=c), git=SimpleNamespace(key_of=lambda _pid: KEY))  # type: ignore[arg-type]
    dates._history = history  # type: ignore[assignment]
    dates._token = lambda: "tok"  # type: ignore[method-assign]

    outcome = await dates.dates_for(7, "g/p", "a" * 40, ["a.py"])

    assert (outcome.action, outcome.reason) == ("api", gd.REFUSED)
    history.commit_dates.assert_not_awaited()


async def test_pins_cleared_after_the_check_leave_the_listing_to_the_api(tmp_path: Path, dns: dict[str, list[str]]) -> None:
    dns[HOST] = ["93.184.216.34"]
    git = _git(tmp_path)
    git._scheme = AsyncMock(return_value={})  # type: ignore[method-assign]

    async def walk_commits(_project_id: int) -> list[str]:
        git.destination._checked = None  # another request started checking the host again
        return []

    git._walk_commits = walk_commits  # type: ignore[method-assign]

    assert await git._open(7, "g/p", "a" * 40, KEY) == GitApi(gd.UNCHECKED, lasting=False)


async def test_content_with_no_checked_address_is_unavailable_not_an_error(tmp_path: Path) -> None:
    from app.connectors.sources.gitlab import git_content as gc

    git = _git(tmp_path)  # nothing checked: no pins to hold a fetch to
    req = gc.ContentRequest(KEY, "g/p", "a" * 40, frozenset({"b" * 40}), 1000)

    fetched = await gc.GitContent(git)._fetch(req, None)

    assert fetched.failure is not None and fetched.failure.kind == "other"
