"""The simulated GitLab's repositories as real git repositories, served over smart HTTP the way gitlab.com serves them.

``GitLabMirror`` (``World.git_mirror``) makes every simulator commit in a bare repository with ``git fast-import`` and
points the branch at it, so the commit id the REST API answers is one a git fetch finds. ``GitLabGitHost`` serves them with
``git http-backend`` through ``tests/support/git_host.GitHttpHost`` and adds what is GitLab's:

- the URL is ``/<full path>.git`` (a sub-group is part of the path);
- every request needs Basic credentials, whatever the user name (gitlab.com takes ``oauth2``, ``x`` or the account's own):
  the password is the account's token, a missing or revoked one is a 401 with ``WWW-Authenticate``;
- a project the account cannot read is a 404; one it can read but not clone (repository off, a Guest) a 403;
- ``uploadpack.allowFilter`` is on, as on gitlab.com (``--filter=blob:none`` and ``blob:limit`` are honoured);
- ``rate_limit_after`` answers 429 once that many requests have been served, with the text of gitlab.com's limit.

Nothing here is GitLab's own code: it is the git half the connector's git mode reads, built from the tree the REST half
serves. The statuses and texts are the ones recorded on gitlab.com (``RECORDED``).
"""

from __future__ import annotations

import base64
import itertools
import os
import subprocess
from typing import TYPE_CHECKING

from aiohttp import web

from tests.support.git_host import GitHttpHost

if TYPE_CHECKING:
    from pathlib import Path

    from tests.integration.gitlab_simulated.glsim.model import Project, World

_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

# What gitlab.com answers a git client and what git prints for it (recorded 16 Dec 2026): ``fault -> (HTTP status, body,
# the line git prints, with the URL left out)``. The classes the connector reads them as are asserted in the contract test.
RECORDED: dict[str, tuple[int, bytes, str]] = {
    # a refused token is a 401 with a Basic challenge, and git, having sent the header already, asks for a user name
    "unauthorized": (401, b"HTTP Basic: Access denied", "fatal: could not read Username for"),
    "no_credentials": (401, b"", "fatal: could not read Username for"),
    "not_found": (404, b"The project you were looking for could not be found or you don't have permission to view it.",
                  "fatal: repository"),
    "forbidden": (403, b"You are not allowed to download code from this project.",
                  "fatal: unable to access"),
    "rate_limited": (429, b"Rate limit exceeded; see https://docs.gitlab.com/user/gitlab_com/rate_limits/ for more details",
                     "fatal: unable to access"),
}


class GitLabMirror:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._n = itertools.count(1)

    def bare(self, project: Project) -> Path:
        return self.root / f"{project.path_with_namespace}.git"

    def _git(self, bare: Path, *args: str, data: bytes | None = None) -> str:
        done = subprocess.run(["git", f"--git-dir={bare}", *args], input=data, capture_output=True, env=_ENV, check=False)
        if done.returncode:
            raise RuntimeError(f"git {' '.join(args)}: {done.stderr.decode(errors='replace')}")
        return done.stdout.decode().strip()

    def commit(self, project: Project, tree: dict[str, bytes], parent: str | None, when: float, message: str) -> str:
        bare = self.bare(project)
        if not bare.exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=_ENV, check=True)
            for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
                self._git(bare, "config", key, "true")
        ref = f"refs/mirror/{next(self._n)}"
        text = message.encode()
        stream = bytearray(
            f"commit {ref}\ncommitter sim <sim@example.test> {int(when)} +0000\ndata {len(text)}\n".encode() + text + b"\n"
        )
        if parent:
            stream += f"from {parent}\n".encode()
        stream += b"deleteall\n"
        for path, data in tree.items():
            # a name that is not valid UTF-8 is kept in the model as a surrogate escape and goes to git as its bytes
            stream += b"M 100644 inline " + path.encode("utf-8", "surrogateescape") + f"\ndata {len(data)}\n".encode() + data + b"\n"
        stream += b"\n"
        self._git(bare, "fast-import", "--quiet", "--force", data=bytes(stream))
        return self._git(bare, "rev-parse", ref)

    def tree_sha(self, project: Project, commit: str, path: str) -> str:
        """The id git gives the folder ``path`` of ``commit``."""
        return self._git(self.bare(project), "rev-parse", f"{commit}:{path}")

    def point(self, project: Project, branch: str, sha: str) -> None:
        """The branch names the commit (a push): the host advertises it."""
        bare = self.bare(project)
        if bare.exists():
            self._git(bare, "update-ref", f"refs/heads/{branch}", sha)
            if branch == project.default_branch:
                self._git(bare, "symbolic-ref", "HEAD", f"refs/heads/{branch}")


class GitLabGitHost(GitHttpHost):
    """``GitHttpHost`` with GitLab's URL shape, credentials, visibility and limits (see the module text)."""

    world: World | None = None

    def __init__(self, root: Path, world: World) -> None:
        super().__init__(root)
        self.world = world
        self.users: list[str] = []  # the Basic user of every request, in order
        self.rate_limit_after: int | None = None  # requests served before the limit answers 429
        self._served = 0
        self.fault: str | None = None  # a key of RECORDED: every request is refused that way until it is cleared

    def _refuse(self, fault: str, *, realm: bool = False) -> web.Response:
        status, body, _line = RECORDED[fault]
        headers = {"WWW-Authenticate": 'Basic realm="GitLab"'} if realm else {}
        return web.Response(status=status, body=body, headers=headers)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        assert self.world is not None
        path = request.path.removeprefix("/")
        full_path = path.split(".git/", 1)[0] if ".git/" in path else path.removesuffix(".git")
        header = request.headers.get("Authorization") or ""
        self._served += 1
        if self.fault is not None:
            self.authorizations.append(header or None)
            self.paths.append(request.path_qs)
            return self._refuse(self.fault, realm=self.fault in {"unauthorized", "no_credentials"})
        if self.rate_limit_after is not None and self._served > self.rate_limit_after:
            self.authorizations.append(header or None)
            self.paths.append(request.path_qs)
            return self._refuse("rate_limited")
        if not header.startswith("Basic "):
            self.authorizations.append(None)
            self.paths.append(request.path_qs)
            return self._refuse("no_credentials", realm=True)
        try:
            user, _, secret = base64.b64decode(header[6:]).decode().partition(":")
        except ValueError:
            return self._refuse("unauthorized", realm=True)
        self.users.append(user)
        token = self.world.tokens.get(secret)
        if token is None or token.revoked:
            self.authorizations.append(header)
            self.paths.append(request.path_qs)
            return self._refuse("unauthorized", realm=True)
        project = self.world.project_by_ref(full_path)
        if project is None or not self.world.can_read_project(token.user, project):
            self.authorizations.append(header)
            self.paths.append(request.path_qs)
            return self._refuse("not_found")
        if not self.world.can_read_code(token.user, project):
            self.authorizations.append(header)
            self.paths.append(request.path_qs)
            return self._refuse("forbidden")
        return await super()._handle(request)
