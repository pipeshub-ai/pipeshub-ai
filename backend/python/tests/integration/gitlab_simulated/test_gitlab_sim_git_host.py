"""The simulated GitLab's git host: what the connector's git code sees from gitlab.com, in CI.

The contract the git slices rely on: the repositories are served at ``/<full path>.git``; any Basic user is accepted with the
account's token (the connector sends ``oauth2``); ``--filter=blob:none`` and ``blob:limit`` are honoured; a repository the
account cannot read is a 404 and one it may not clone a 403; each recorded refusal reaches git as the text the connector
classifies. Needs no graph store.
"""

from __future__ import annotations

import asyncio
import ssl
import subprocess
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache.git_host import classify_git_failure
from app.connectors.core.base.content_cache.git_spawn import (
    fetch_config,
    fetch_env,
    run_git,
)
from app.connectors.sources.github_teams.git_source import GitFetchRunner
from tests.integration.gitlab_simulated.glsim.git_host import (
    RECORDED,
    GitLabGitHost,
    GitLabMirror,
)
from tests.integration.gitlab_simulated.glsim.model import GUEST, REPORTER, World
from tests.support.git_host import https_pki
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [needs_setpriv]

BIG = b"B" * 6000


class Rig:
    def __init__(self, tmp: Path, world: World, host: GitLabGitHost, ca: str) -> None:
        self.tmp, self.world, self.host, self.ca = tmp, world, host, ca
        self.home = tmp / "home"
        self.home.mkdir()

    def url(self, project) -> str:
        return f"https://localhost:{self.host.port}/{project.path_with_namespace}.git"

    def runner(self, project, token: str | None, *, user: str = "oauth2") -> GitFetchRunner:
        return GitFetchRunner(
            "git", self.url(project), lambda: token, self.home, ca_file=self.ca, user=user, classify=classify_git_failure,
        )

    async def stage(self, name: str) -> Path:
        repo = self.tmp / name
        done = await asyncio.create_subprocess_exec("git", "init", "--bare", "-q", str(repo), env={"PATH": "/usr/bin:/bin"})
        await done.wait()
        return repo

    async def fetch(self, project, token: str | None, *extra: str, user: str = "oauth2", name: str = "stage"):  # noqa: ANN201
        """One ``git fetch`` of the project's head with extra arguments, through the shared spawn chain."""
        repo = await self.stage(name)
        url = self.url(project)
        args = [
            *fetch_config(repo, url, threads=1, ca_file=self.ca), f"--git-dir={repo}", "fetch", "--depth=1", "--no-tags",
            *extra, "origin", project.head().sha,
        ]
        run = await run_git(args, env=fetch_env(self.home, url, token, user))
        return repo, run


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    world = World()
    world.git_mirror = GitLabMirror(tmp_path / "srv")
    host = GitLabGitHost(tmp_path / "srv", world)
    await host.start("127.0.0.1", tls=tls)
    try:
        yield Rig(tmp_path, world, host, str(tmp_path / "ca.pem"))
    finally:
        await host.stop()


def _project(world: World):  # noqa: ANN202
    owner = world.add_user("maya", "maya@example.test")
    group = world.add_group("acme", members={owner: REPORTER})
    project = world.add_project(group, "widgets", files={"small.py": "x = 1\n", "big.bin": BIG, "src/a.py": "a\n"})
    return owner, project


def _missing_blobs(repo: Path, head: str) -> int:
    done = subprocess.run(
        ["git", f"--git-dir={repo}", "rev-list", "--objects", head, "--missing=print"],
        capture_output=True, text=True, check=False, env={"PATH": "/usr/bin:/bin", "GIT_NO_LAZY_FETCH": "1"},
    )
    return sum(1 for line in done.stdout.splitlines() if line.startswith("?"))


async def test_host_contract(rig: Rig) -> None:
    owner, project = _project(rig.world)
    token = rig.world.add_token(owner).value
    head = project.head().sha
    assert len(head) == 40, "the simulator's commit id is a real git id"

    # a tree-only shallow fetch, as the listing makes it: the head is found by its id, and no blob arrives
    repo, run = await rig.fetch(project, token, "--filter=blob:none")
    assert run.returncode == 0, run.stderr
    assert _missing_blobs(repo, head) == 3
    assert "oauth2" in rig.host.users and set(rig.host.users) == {"oauth2"}
    # any Basic user is taken with the account's token, as gitlab.com takes it
    _repo, other = await rig.fetch(project, token, "--filter=blob:none", user="x", name="stage-x")
    assert other.returncode == 0 and "x" in rig.host.users

    # blob:limit: the file over the limit is left out, the small ones arrive
    repo, run = await rig.fetch(project, token, "--filter=blob:limit=1000", name="stage-limit")
    assert run.returncode == 0, run.stderr
    assert _missing_blobs(repo, head) == 1

    # the runner of the connector's listing over the same host: a plain success, with the host's class on each refusal
    ok = await rig.runner(project, token)(await rig.stage("stage-runner"), head, stop=_NeverStop())
    assert ok.failure is None, ok


class _NeverStop:
    def reason(self) -> None:
        return None


@pytest.mark.parametrize(
    ("fault", "kind", "detail"),
    [
        ("no_credentials", "auth", "401"),
        ("unauthorized", "auth", "401"),
        ("not_found", "not_found", None),
        ("forbidden", "auth", "403"),
        ("rate_limited", "http_status", "429"),
    ],
)
async def test_each_recorded_refusal_reaches_the_connector_as_its_class(rig: Rig, fault: str, kind: str, detail: str | None) -> None:
    owner, project = _project(rig.world)
    token: str | None = rig.world.add_token(owner).value
    if fault == "no_credentials":
        token = None
    elif fault == "unauthorized":
        token = "glpat-revoked"
    elif fault == "not_found":
        project = rig.world.add_project(rig.world.add_group("other", members={}), "private-one", files={"a": "a"})
    elif fault == "forbidden":
        guest = rig.world.add_user("gus", "gus@example.test")
        project.members[guest.id] = __import__("tests.integration.gitlab_simulated.glsim.model", fromlist=["Membership"]).Membership(GUEST)
        token = rig.world.add_token(guest).value
    elif fault == "rate_limited":
        rig.host.rate_limit_after = 0
    _repo, run = await rig.fetch(project, token, "--filter=blob:none", name=f"stage-{fault}")
    assert run.returncode != 0
    assert RECORDED[fault][2] in run.stderr, run.stderr
    got = classify_git_failure(run.stderr, run.returncode)
    assert (got.kind, got.detail) == (kind, detail), run.stderr


async def test_a_host_without_allow_filter_sends_the_blobs_and_says_so(rig: Rig) -> None:
    owner, project = _project(rig.world)
    token = rig.world.add_token(owner).value
    subprocess.run(["git", f"--git-dir={rig.host.root / (project.path_with_namespace + '.git')}", "config", "uploadpack.allowFilter", "false"], check=True)
    repo, run = await rig.fetch(project, token, "--filter=blob:none", name="stage-nofilter")
    assert "filtering not recognized by server" in run.stderr
    assert _missing_blobs(repo, project.head().sha) == 0, "the control: without the option the blobs arrive"


def test_graphql_spelling_contract(world) -> None:
    """GitLab's GraphQL spells a file name that is not valid UTF-8 through Latin-1 and drops the invalid byte of a folder name (recorded
    on gitlab.com); the connector's name matching rests on exactly this, so the simulator must say it the same way."""
    from tests.integration.gitlab_simulated.glsim.gql import spell

    assert spell("latin1-\udce9.py", blob=True) == "latin1-é.py"
    assert spell("caf\udce9/x.py", blob=True) == "caf/x.py"
    assert spell("caf\udce9", blob=False) == "caf"
    assert spell("plain/é.py", blob=True) == "plain/é.py"
