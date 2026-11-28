"""R3-7 / R4-3: the guards the stack tests run under refuse and RECORD a connection to a public address, from the test process
and from a git child, by address and by name; loopback is let through; a swallowed exception does not hide a violation."""

from __future__ import annotations

import contextlib
import socket
import subprocess

import pytest

from tests.support.no_outbound import (
    OutboundConnection,
    Violations,
    git_guard,
    refuse_public,
)


def test_a_public_address_is_refused_recorded_and_loopback_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    violations = refuse_public(monkeypatch)
    with pytest.raises(OutboundConnection):
        socket.socket().connect(("140.82.112.3", 443))
    with pytest.raises(OutboundConnection):
        socket.socket().connect_ex(("8.8.8.8", 53))
    with contextlib.suppress(Exception):  # the shape of product code that swallows what it is given
        socket.socket().connect(("8.8.4.4", 53))
    assert len(violations.all()) == 3, "an exception caught by the code under test must not hide the violation"
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.socket()
    client.connect(server.getsockname())  # loopback: allowed
    client.close()
    server.close()
    assert len(violations.all()) == 3


def test_a_name_is_judged_by_the_address_it_resolves_to(monkeypatch: pytest.MonkeyPatch) -> None:
    violations = refuse_public(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(socket.AF_INET, 0, 0, "", ("140.82.113.3", 0))])
    with pytest.raises(OutboundConnection):
        socket.socket().connect(("github.com", 443))
    assert violations.all() == ["socket connect to github.com"]


def test_a_git_child_that_is_given_a_public_url_is_refused_and_recorded(tmp_path) -> None:
    violations = Violations()
    git = git_guard(tmp_path, violations)
    done = subprocess.run([git, "ls-remote", "https://github.com/acme/widgets.git"], capture_output=True, check=False, timeout=30)
    assert done.returncode == 128 and b"refused by the test guard" in done.stderr
    done = subprocess.run([git, "-c", "remote.origin.url=https://203.0.113.9/x.git", "fetch", "origin"], capture_output=True, check=False, timeout=30)
    assert done.returncode == 128
    assert violations.all() == ["git child asked for github.com", "git child asked for 203.0.113.9"]


def test_a_git_child_that_is_given_a_loopback_url_is_let_through(tmp_path) -> None:
    violations = Violations()
    git = git_guard(tmp_path, violations)
    done = subprocess.run([git, "ls-remote", "https://localhost:9/x.git"], capture_output=True, check=False, timeout=60)
    assert done.returncode != 128 or b"refused by the test guard" not in done.stderr
    assert violations.all() == []
