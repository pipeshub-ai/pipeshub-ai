"""One simulated GitLab per test, synced into each integration graph store.

Needs the graph stack from deployment/docker-compose/integration/docker-compose.integration.graph-db.yml
(see tests/integration/real_graph.py); without it every test here skips.
"""

import logging
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

logging.getLogger("neo4j").setLevel(logging.ERROR)
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
logging.getLogger("urllib3").setLevel(logging.ERROR)
os.environ.setdefault("SECRET_KEY", "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")

from tests.integration.gitlab_simulated.glsim.model import Behaviour  # noqa: E402
from tests.integration.gitlab_simulated.helpers import allow_the_simulator  # noqa: E402
from tests.integration.gitlab_simulated.world import World, acme  # noqa: E402


def pytest_collection_modifyitems(items) -> None:
    for item in items:
        if "gitlab_simulated" in str(item.fspath):
            item.add_marker(pytest.mark.integration)
            item.add_marker(pytest.mark.timeout(900))
            # CI picks a leg by the store id in a test's name (``-k neo4j``); a test with no store has none, so the marker selects it.
            if "world" not in getattr(item, "fixturenames", ()):
                item.add_marker(pytest.mark.graph_free)


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """``BOTH_TRASH_MODES = True`` in a module runs each of its tests with the trash off and on (the default of a world is
    ``GITLAB_SIM_TRASH``: off unless set)."""
    if "trash" in metafunc.fixturenames and getattr(metafunc.module, "BOTH_TRASH_MODES", False):
        metafunc.parametrize("trash", [False, True], ids=["trash-off", "trash-on"])


@pytest.fixture
def trash(request) -> bool | None:
    return None


@pytest.fixture(params=["neo4j", "arango"])
async def world(request, monkeypatch, trash) -> AsyncIterator[World]:
    allow_the_simulator(monkeypatch)
    # The API path is what most of these tests are about; ``@pytest.mark.git`` runs a test with git listing on (the world's git host).
    monkeypatch.setenv("GITLAB_GIT_MODE", "auto" if request.node.get_closest_marker("git") else "api")
    marker = request.node.get_closest_marker("behaviour")
    behaviour = Behaviour(**marker.kwargs) if marker else Behaviour()
    personal = request.node.get_closest_marker("personal") is not None
    # Nothing is wiped: each test's people live on a domain of their own.
    domain = f"acme-{uuid.uuid4().hex[:8]}.example"
    git = request.node.get_closest_marker("git") is not None
    w = await World.create(request.param, monkeypatch, behaviour=behaviour, personal=personal, domain=domain, soft_delete=trash, git=git)
    yield w
    gaps = list(dict.fromkeys(w.gl.gaps))
    await w.destroy()
    assert not gaps, "the simulator does not model something the connector used:\n  " + "\n  ".join(gaps)


@pytest.fixture
async def org(world) -> dict[str, Any]:
    """The standard instance with matching PipesHub users, configured on its one project."""
    people = acme(world.gl, world.domain)
    for name in ("maya", "dev", "rita", "pat", "gus", "olga"):
        await world.add_pipeshub_user(people[name].email)
    await world.add_pipeshub_user(world.email("carol"))  # a PipesHub user with no GitLab account
    world.configure(people["project"])
    return people


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", "behaviour(**fields): simulator behaviour switches for this test")
    config.addinivalue_line("markers", "personal: run the GitLab Personal connector")
    config.addinivalue_line("markers", "git: list and diff the repository through the simulated git host")
    config.addinivalue_line("markers", "graph_free: uses no graph store; the Neo4j CI leg runs it, once")
