"""A real git history served by the simulated GitLab's git host, and a connector stub, for the file-date tests.

The history is written into the project's bare repository with ``git fast-import`` so that merges, an ``-s ours`` merge, an evil
merge, a rename, a delete and re-add, an emoji name and a name that is not UTF-8 exist for real, each with explicit times.
"""

from __future__ import annotations

import ssl
import subprocess
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING

from app.connectors.sources.gitlab.git_dates import GitLabDates
from tests.integration.gitlab_simulated.glsim.git_host import (
    GitLabGitHost,
    GitLabMirror,
)
from tests.integration.gitlab_simulated.glsim.model import REPORTER, World
from tests.integration.gitlab_simulated.helpers import (
    GIT_HOST_NAME,
    allow_the_git_host,
    git_host_url,
)
from tests.support.git_host import https_pki

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def quote(path: bytes) -> bytes:
    """A path in fast-import's quoted form (C escapes): any byte, any name."""
    out = bytearray(b'"')
    for b in path:
        if b in b'"\\' or b < 0x20 or b >= 0x7F:
            out += b"\\" + f"{b:03o}".encode()
        else:
            out.append(b)
    return bytes(out + b'"')


@dataclass
class C:
    """One commit of the history: ``ops`` are ``(path, content)`` writes, ``(path, None)`` deletes."""

    mark: int
    when: int
    ref: str = "refs/heads/main"
    parent: int | str | None = None  # a mark, or a ref/revision already in the repository
    merge: list[int] = field(default_factory=list)
    ops: list[tuple[bytes | str, bytes | None]] = field(default_factory=list)
    skew: int = 500  # the author time is this much earlier than the committer time: ``%at`` and ``%ct`` differ


def stream(commits: list[C]) -> bytes:
    out = bytearray()
    for c in commits:
        msg = f"c{c.mark}".encode()
        out += f"commit {c.ref}\nmark :{c.mark}\n".encode()
        out += f"author a <a@example.test> {c.when - c.skew} +0000\ncommitter c <c@example.test> {c.when} +0000\n".encode()
        out += f"data {len(msg)}\n".encode() + msg + b"\n"
        if c.parent is not None:
            out += (f"from :{c.parent}\n" if isinstance(c.parent, int) else f"from {c.parent}\n").encode()
        for m in c.merge:
            out += f"merge :{m}\n".encode()
        for path, content in c.ops:
            raw = path.encode() if isinstance(path, str) else path
            if content is None:
                out += b"D " + quote(raw) + b"\n"
            else:
                out += b"M 100644 inline " + quote(raw) + b"\n" + f"data {len(content)}\n".encode() + content + b"\n"
        out += b"\n"
    return bytes(out)


def import_history(bare: Path, commits: list[C], *, head_ref: str = "refs/heads/main") -> str:
    done = subprocess.run(
        ["git", f"--git-dir={bare}", "fast-import", "--quiet", "--force", "--export-marks=" + str(bare / "marks")],
        input=stream(commits), capture_output=True, env=_ENV, check=False,
    )
    if done.returncode:
        raise RuntimeError(done.stderr.decode(errors="replace"))
    return subprocess.run(
        ["git", f"--git-dir={bare}", "rev-parse", head_ref], capture_output=True, env=_ENV, check=True, text=True,
    ).stdout.strip()


class _AuthOnlyConfig:
    """The connector's config as the cache gate reads it (its auth type); every other key is unset."""

    async def get_config(self, key: str, *args: object, **kwargs: object) -> dict | None:
        return {"auth": {"authType": "API_TOKEN"}} if key.endswith("/config") else None

    async def set_config(self, key: str, value: object, *args: object, **kwargs: object) -> bool:
        return True  # what the fetches learn is not kept between tests


class DatesRig:
    def __init__(self, tmp: Path, world: World, host: GitLabGitHost, ca: str) -> None:
        self.tmp, self.world, self.host, self.ca = tmp, world, host, ca
        self._base_override: str | None = None  # a test names the host another way
        self.owner = world.add_user("maya", "maya@example.test")
        self.group = world.add_group("acme", members={self.owner: REPORTER})
        self.project = world.add_project(self.group, "widgets", files={"README.md": "x\n"})
        self.token = world.add_token(self.owner).value

    @property
    def bare(self) -> Path:
        return self.world.git_mirror.bare(self.project)

    @property
    def base_url(self) -> str:
        return self._base_override or git_host_url(self.host.port)

    def connector(self, token: str | None = None, *, runtime: object | None = None) -> SimpleNamespace:
        secret = token if token is not None else self.token
        return SimpleNamespace(
            connector_id="gitlab-dates", logger=None, _gitlab_base_url=self.base_url,
            data_entities_processor=SimpleNamespace(org_id="org-1", data_store_provider=SimpleNamespace()),
            external_client=SimpleNamespace(get_client=lambda: SimpleNamespace(get_token=lambda: secret)),
            data_source=SimpleNamespace(token=secret), runtime=runtime or SimpleNamespace(),
            config_service=_AuthOnlyConfig(), _token_account_id="1000",  # the account and auth type the cache stamp is made of
        )

    def dates(self, *, runtime: object | None = None, token: str | None = None) -> GitLabDates:
        c = self.connector(token, runtime=runtime)
        return GitLabDates(SimpleNamespace(c=c), cache_root=self.tmp / "cache", ca_file=self.ca, base_url=self.base_url,
                           environ={"GITLAB_GIT_MODE": "git"})

    def put(self, commits: list[C]) -> str:
        return import_history(self.bare, commits)


async def make_rig(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[DatesRig, GitLabGitHost]:
    ca, cert, key = https_pki([GIT_HOST_NAME])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp / "cert.pem"), str(tmp / "key.pem"))
    world = World()
    world.git_mirror = GitLabMirror(tmp / "srv")
    host = GitLabGitHost(tmp / "srv", world)
    await host.start("127.0.0.1", tls=tls)
    allow_the_git_host(monkeypatch, host.port)
    return DatesRig(tmp, world, host, str(tmp / "ca.pem")), host
