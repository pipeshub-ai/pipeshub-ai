"""`pytest tests/e2e/custom_source --address standin`, or with the address of a running PipesHub and the files orgs.py wrote.

Without an address this stops with an error. A run of the whole `tests/` folder also loads this file, so it imports
nothing of its own at the top; that run collects nothing here.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

    from orgs import Org, Source
    from standin import Standin
    from world import Install, World

HERE = Path(__file__).parent


def pytest_ignore_collect(config: pytest.Config) -> bool | None:
    """Another suite's run (its root is not this folder) must neither run this one nor report it as skipped."""
    return True if config.rootpath != HERE else None


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("custom source")
    group.addoption("--address", help="a running PipesHub, such as http://localhost:3000, or: standin")
    group.addoption("--spec", type=Path, help="the OpenAPI file that describes the push API; left out: the one of this repository")
    group.addoption("--org-file", type=Path, help="written by orgs.py")
    group.addoption("--second-org-file", type=Path, help="the same for another org, on this install or on another one")
    group.addoption("--second-address", help="when the second org is on another install")
    group.addoption("--restart-command", help="restarts a PipesHub service of the test install (scenario 7, random run)")
    group.addoption("--random-minutes", type=float, default=0, help="length of the random run; the stand-in does 150 changes without it")
    group.addoption("--seed", type=int, help="repeats the choices of an earlier random run")
    group.addoption("--files-as-notes", action="store_true", help="for an install that takes no files yet: every file is sent as a note")
    group.addoption("--evidence", help="folder for every request and answer, with secrets blanked out")


def pytest_configure(config: pytest.Config) -> None:
    if config.rootpath != HERE:
        return
    address = config.getoption("--address")
    if not address:
        raise pytest.UsageError("Give --address: the PipesHub to test, or standin. This suite never picks one, and never skips.")
    if address != "standin" and not (config.getoption("--org-file") and config.getoption("--second-org-file")):
        raise pytest.UsageError("A running PipesHub needs --org-file and --second-org-file, made by orgs.py.")


@pytest.fixture(scope="session")
def install(pytestconfig: pytest.Config) -> Iterator[Install]:
    import evidence
    from published import SPEC, Published
    from world import on_standin, running

    given = pytestconfig.getoption
    try:
        published = Published(given("--spec") or SPEC)
    except ValueError as e:
        pytest.exit(str(e), returncode=4)
    if given("--evidence"):
        evidence.start(given("--evidence"))
    if given("--address") != "standin":
        yield running(given("--address"), given("--org-file"), given("--second-address") or given("--address"),
                      given("--second-org-file"), given("--restart-command"), published)
        return
    made = on_standin(published)
    yield made
    if made.standin:
        made.standin.stop()


@pytest.fixture(autouse=True)
def as_described(install: Install) -> Iterator[None]:
    """The stand-in must keep to the published description, or a test on it says nothing about the real contract."""
    yield
    if install.standin:
        drift, install.standin.drift = install.standin.drift, []
        assert not drift, drift[:3]


@pytest.fixture
def standin(install: Install) -> Iterator[Standin]:
    """For the tests of the client and of the checks themselves: only the stand-in can be broken on purpose."""
    if install.standin is None:
        pytest.fail("This test breaks the server on purpose: run it with --address standin")
    yield install.standin
    install.standin.faults.clear()
    install.standin.leak.clear()
    install.standin.store_down = 0
    install.standin.combine_all = True
    install.standin.groups_offered = False


@pytest.fixture
def org(install: Install) -> Iterator[Org]:
    yield install.first
    if install.standin:
        install.standin.leak.clear()
    install.first.clean_up()


def pytest_report_header(config: pytest.Config) -> str | None:
    if config.rootpath == HERE and config.getoption("--files-as-notes"):
        return "FILES ARE SENT AS NOTES: this run says nothing about files"
    return None


@pytest.fixture
def source(org: Org, request: pytest.FixtureRequest) -> Source:
    """A new source for every scenario, removed afterwards."""
    return org.new_source(request.node.name[:40])


@pytest.fixture
def world(install: Install, source: Source, pytestconfig: pytest.Config) -> World:
    from world import make_world

    made = make_world(install, source)
    made.crm.files_as_notes = pytestconfig.getoption("--files-as-notes")
    return made
