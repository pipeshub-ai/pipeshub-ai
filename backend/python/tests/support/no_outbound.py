"""Guards that keep a test off every public address, in the test process and in the git children it starts.

The stack and git-mode tests talk to a simulator and to loopback servers; a test that reaches a real host (github.com, with the
simulator's token) depends on the internet and on what that host answers. Two guards, both **recorded**, because product code
catches broad exceptions and an exception alone can be swallowed:

* ``refuse_public`` patches ``socket.socket.connect`` / ``connect_ex`` of the test process (a name is resolved first, so a
  hostname is judged by the address it resolves to);
* ``git_guard`` is a ``git`` the connector is given as its ``git_bin``: it refuses any URL argument whose host is not
  loopback and appends the attempt to a file. The connector's git runs with an environment built from nothing (no proxy
  variable reaches it), so the binary, not the environment, is the seam.

``Violations`` collects both; a fixture asserts it is empty at teardown, whoever caught what in between.
"""

from __future__ import annotations

import ipaddress
import shutil
import socket
import stat
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


class OutboundConnection(AssertionError):
    """A test tried to reach a public address."""


@dataclass
class Violations:
    seen: list[str] = field(default_factory=list)
    git_log: Path | None = None

    def all(self) -> list[str]:
        found = list(self.seen)
        if self.git_log is not None and self.git_log.exists():
            found += self.git_log.read_text().splitlines()
        return found


def _is_public(host: str) -> bool:
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, None)]
        except OSError:
            return False  # does not resolve: nothing can be reached
    return any(a.is_global for a in addresses)


def refuse_public(monkeypatch: pytest.MonkeyPatch, violations: Violations | None = None) -> Violations:
    violations = violations if violations is not None else Violations()
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(address: object) -> None:
        host = address[0] if isinstance(address, tuple) and address else None
        if isinstance(host, str) and _is_public(host):
            violations.seen.append(f"socket connect to {host}")
            raise OutboundConnection(f"a test connected to the public address {host}")

    def connect(self: socket.socket, address: object) -> None:
        check(address)
        return real_connect(self, address)  # type: ignore[arg-type]

    def connect_ex(self: socket.socket, address: object) -> int:
        check(address)
        return real_connect_ex(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    return violations


_GUARD = '''#!{python}
import os, re, sys
LOCAL = {{"localhost", "127.0.0.1", "::1", "[::1]"}}
for arg in sys.argv[1:]:
    for host in re.findall(r"(?:https?|git|ssh)://(?:[^/@\\s]*@)?(\\[[^\\]]+\\]|[^/:\\s]+)", arg):
        if host.lower() not in LOCAL:
            with open({log!r}, "a") as out:
                out.write("git child asked for " + host + "\\n")
            sys.stderr.write("fatal: refused by the test guard: " + host + "\\n")
            sys.exit(128)
os.execv({git!r}, [{git!r}] + sys.argv[1:])
'''


def git_guard(directory: Path, violations: Violations) -> str:
    """Writes the guard ``git`` into ``directory`` and returns its path (give it to the connector as ``git_bin``)."""
    real = shutil.which("git") or "/usr/bin/git"
    violations.git_log = directory / "git-guard.log"
    path = directory / "git"
    path.write_text(_GUARD.format(python=sys.executable, log=str(violations.git_log), git=real))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)
