"""The simulated GitHub's repositories as real git repositories, served over smart HTTP.

With a mirror attached (``GitHub.git_mirror``), every simulator commit is also made in a bare repository under ``root`` with
``git fast-import``, and the simulator's commit id is the real one, so the commit id the REST API answers is one a git fetch finds.
``GitHttpHost`` (``tests/support/git_host``) serves ``root`` with ``git http-backend``. Nothing here is GitHub's behaviour: it is
the git half the connector's git mode reads, built from the same tree the REST half serves.
"""

from __future__ import annotations

import itertools
import os
import subprocess
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from tests.integration.github_teams.sim.model import Repo

_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


class GitMirror:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._n = itertools.count(1)

    def bare(self, repo: Repo) -> Path:
        return self.root / f"{repo.full_name}.git"

    def _git(self, bare: Path, *args: str, data: bytes | None = None) -> str:
        done = subprocess.run(["git", f"--git-dir={bare}", *args], input=data, capture_output=True, env=_ENV, check=False)
        if done.returncode:
            raise RuntimeError(f"git {' '.join(args)}: {done.stderr.decode(errors='replace')}")
        return done.stdout.decode().strip()

    def commit(self, repo: Repo, tree: dict[str, bytes], parent: str | None, when: int, message: str) -> str:
        bare = self.bare(repo)
        if not bare.exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(bare)], env=_ENV, check=True)
            for key in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
                self._git(bare, "config", key, "true")
        ref = f"refs/mirror/{next(self._n)}"
        text = message.encode()
        stream = bytearray(f"commit {ref}\ncommitter sim <sim@example.test> {when} +0000\ndata {len(text)}\n".encode() + text + b"\n")
        if parent:
            stream += f"from {parent}\n".encode()
        stream += b"deleteall\n"
        for path, data in tree.items():
            stream += f"M 100644 inline {path}\ndata {len(data)}\n".encode() + data + b"\n"
        stream += b"\n"
        self._git(bare, "fast-import", "--quiet", "--force", data=bytes(stream))
        return self._git(bare, "rev-parse", ref)
