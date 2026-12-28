"""A synced project's code files get their dates from the project's history, through the real connector on the simulator.

The simulator mirrors every commit into a real bare repository and serves it over smart HTTP (``glsim/git_host.py``); the
connector's file dates are read from that history: no per-file commit-list call reaches the REST API.
"""

from __future__ import annotations

import ssl
from typing import TYPE_CHECKING

import pytest

from app.connectors.sources.gitlab.git_dates import GitLabDates
from app.connectors.sources.gitlab.repos import ReposSync
from tests.integration.gitlab_simulated.glsim.git_host import (
    GitLabGitHost,
    GitLabMirror,
)
from tests.integration.gitlab_simulated.helpers import (
    GIT_HOST_NAME,
    allow_the_git_host,
    git_host_url,
)
from tests.integration.gitlab_simulated.world import acme
from tests.support.git_host import https_pki
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv]


@pytest.fixture
async def git_host(world, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GitLabGitHost]:
    """Every commit the simulator makes from here on is in a git repository the host serves; the connector's date machinery reads it."""
    ca, cert, key = https_pki([GIT_HOST_NAME])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    world.gl.git_mirror = GitLabMirror(tmp_path / "srv")
    host = GitLabGitHost(tmp_path / "srv", world.gl)
    await host.start("127.0.0.1", tls=tls)
    allow_the_git_host(monkeypatch, host.port)

    def dates(self: ReposSync) -> GitLabDates:
        if self._dates is None:
            self._dates = GitLabDates(
                self, cache_root=tmp_path / "cache", ca_file=str(tmp_path / "ca.pem"),
                base_url=git_host_url(host.port), environ={"GITLAB_GIT_MODE": "git"},
            )
        return self._dates

    monkeypatch.setattr(ReposSync, "dates", property(dates))
    try:
        yield host
    finally:
        await host.stop()


@pytest.fixture
async def org(world, git_host) -> dict:
    """The standard instance, created after the mirror is on so its first commit is in git too."""
    people = acme(world.gl, world.domain)
    for name in ("maya", "dev", "rita", "pat", "gus", "olga"):
        await world.add_pipeshub_user(people[name].email)
    world.configure(people["project"])
    return people


def _ms(commit) -> int:
    return int(commit.date) * 1000


def _commit_list_calls(world) -> int:
    return sum(1 for c in world.gl.calls if c.method == "GET" and c.path.endswith("/repository/commits"))


async def test_code_file_dates_come_from_the_history(world, org) -> None:
    gl, p = world.gl, org["project"]
    first = p.head()
    changed = gl.commit(p, {"src/app.py": "print('v2')\n", "src/new.py": "x = 1\n"}, message="second")
    third = gl.commit(p, {"src/app.py": "print('v3')\n"}, message="third")

    await world.sync()

    docs = {d["externalRecordId"].rsplit("/HEAD/", 1)[-1]: d for d in await world.record_docs(recordType="CODE_FILE")}
    assert {"README.md", "src/app.py", "src/new.py", "src/util/helpers.py"} <= set(docs)
    expected = {
        "README.md": (_ms(first), _ms(first)),
        "src/util/helpers.py": (_ms(first), _ms(first)),
        "src/app.py": (_ms(first), _ms(third)),
        "src/new.py": (_ms(changed), _ms(changed)),
    }
    got = {path: (docs[path].get("sourceCreatedAtTimestamp"), docs[path].get("sourceLastModifiedTimestamp")) for path in expected}
    assert got == expected
    assert _commit_list_calls(world) == 0, "a git run makes no per-file date call"
    statistics = [c for c in world.gl.calls if c.query.get("statistics")]
    assert len(statistics) == 1, "one size call for the project"


async def test_a_push_rewrites_the_dates_of_files_that_changed_and_leaves_the_rest(world, org) -> None:
    gl, p = world.gl, org["project"]
    first = p.head()
    await world.sync()

    later = gl.commit(p, {"README.md": "# widgets v2\n"}, message="readme")
    await world.sync()

    docs = {d["externalRecordId"].rsplit("/HEAD/", 1)[-1]: d for d in await world.record_docs(recordType="CODE_FILE")}
    assert docs["README.md"]["sourceLastModifiedTimestamp"] == _ms(later)
    assert docs["README.md"]["sourceCreatedAtTimestamp"] == _ms(first)
    assert docs["src/app.py"]["sourceLastModifiedTimestamp"] == _ms(first)
    assert _commit_list_calls(world) == 0
