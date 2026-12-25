"""``tests/support/search_route_guard.py`` in a real pytest run (a subprocess, outside tests/ so no conftest).

Each crafted integration test runs a search whose store serves the container filter, through one of the shapes a source read
misses: an alias import, a module attribute, a helper module, a conftest fixture, the membership flag set through a constant or
far from its value, mocked served containers, a declaration only in a comment, a search through an HTTP route, a search in a
fixture's setup or teardown, a file named ``*_test.py``, a fixture that turns the switch on. Every one fails, each with the guard's own
message. The controls pass: a declared test either way (a fixture, setting the constant in the body, which also covers its teardown,
or a scoped patch), a store that declines, a unit test; and the guard's own read of a test double changes neither its call count
nor its side-effect list.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

_PYTHON_ROOT = Path(__file__).resolve().parents[2]

HELPERS = '''
from unittest.mock import AsyncMock, MagicMock

import app.modules.retrieval.retrieval_service as rs
from app.services.graph_db.interface.graph_db_provider import AccessibleContainers


class ServingStandIn:
    """A graph whose apps carry the membership flag: it serves containers when every app has its arrays written."""

    def __init__(self, apps):
        self.apps = apps
        self.get_accessible_containers = AsyncMock(side_effect=self._containers)

    async def _containers(self, *_args, **_kwargs):
        if all(a.get("vectorMembershipBackfilled") for a in self.apps):
            return AccessibleContainers(app_ids=frozenset(a["_key"] for a in self.apps))
        return AccessibleContainers(fallback_reason="membership_not_backfilled")


def make(graph=None):
    service = rs.RetrievalService.__new__(rs.RetrievalService)
    service.graph_provider = graph if graph is not None else ServingStandIn([{"_key": "a", "vectorMembershipBackfilled": True}])
    service.logger = MagicMock()
    service._excluded_demo_apps = AsyncMock(return_value=[])
    service._get_user_cached = AsyncMock(return_value={"_key": "u"})
    service._get_accessible_virtual_ids_task = AsyncMock(return_value={"v1": "r1"})
    return service


async def search(service):
    return await service._resolve_search_scope("u", "o", {}, None)
'''

CONFTEST = '''
import pytest

import app.modules.retrieval.retrieval_service as rs
from helpers import ServingStandIn


@pytest.fixture
def container_filter_on(monkeypatch):
    monkeypatch.setattr(rs, "SEARCH_CONTAINER_FILTER", True)


@pytest.fixture
def container_filter_off(monkeypatch):
    monkeypatch.setattr(rs, "SEARCH_CONTAINER_FILTER", False)


@pytest.fixture
def serving_graph():
    return ServingStandIn([{"_key": "a", "vectorMembershipBackfilled": True}])
'''

INTEGRATION = "import pytest\n\npytestmark = pytest.mark.integration\n"

# name -> (file name, body); each body defines one test called ``test_it``.
FLAGGED = {
    "plain_backfilled": ("test_plain.py", """
        from helpers import ServingStandIn, make, search
        async def test_it():
            await search(make(ServingStandIn([{"_key": "a", "vectorMembershipBackfilled": True}])))
    """),
    "alias_import": ("test_alias.py", """
        from helpers import ServingStandIn as SP, make, search
        async def test_it():
            await search(make(SP([{"_key": "a", "vectorMembershipBackfilled": True}])))
    """),
    "module_attr": ("test_module_attr.py", """
        import helpers as h
        async def test_it():
            await h.search(h.make(h.ServingStandIn ([{"_key": "a", "vectorMembershipBackfilled": True}])))
    """),
    "helper_module": ("test_helper_module.py", """
        from helpers import make, search
        async def test_it():
            await search(make())
    """),
    "conftest_fixture": ("test_conftest_fixture.py", """
        from helpers import make, search
        async def test_it(serving_graph):
            await search(make(serving_graph))
    """),
    "flag_via_constant": ("test_constant.py", """
        from helpers import ServingStandIn, make, search
        ON = True
        async def test_it():
            await search(make(ServingStandIn([{"_key": "a", "vectorMembershipBackfilled": ON}])))
    """),
    "flag_far_from_value": ("test_far_value.py", """
        from helpers import ServingStandIn, make, search
        async def test_it():
            app = {"_key": "a"}
            app["vectorMembershipBackfilled"]     =     True
            await search(make(ServingStandIn([app])))
    """),
    "mocked_containers": ("test_mocked.py", """
        from unittest.mock import AsyncMock, MagicMock
        from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
        from helpers import make, search
        async def test_it():
            graph = MagicMock()
            graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(app_ids=frozenset({"a"})))
            await search(make(graph))
    """),
    "declared_only_in_comment": ("test_comment.py", """
        from helpers import make, search
        # no need for container_filter_on here
        async def test_it():
            await search(make())
    """),
    "search_via_http_route": ("test_http_route.py", """
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from helpers import make, search
        app = FastAPI()
        @app.post("/api/v1/search")
        async def route():
            containers, _accessible, _user = await search(make())
            return {"container": containers is not None}
        def test_it():
            assert TestClient(app).post("/api/v1/search", json={"query": "q"}).status_code == 200
    """),
    "search_in_fixture_setup": ("test_fixture_setup.py", """
        import pytest
        from helpers import make, search
        @pytest.fixture
        async def searched():
            return await search(make())
        async def test_it(searched):
            pass
    """),
    "search_in_fixture_teardown": ("test_fixture_teardown.py", """
        import pytest
        from helpers import make, search
        @pytest.fixture
        async def searched_after():
            yield
            await search(make())
        async def test_it(searched_after):
            pass
    """),
    "suffix_named_file": ("suffix_test.py", """
        from helpers import make, search
        async def test_it():
            await search(make())
    """),
    "fixture_turns_the_switch_on": ("test_fixture_on.py", """
        import pytest
        import app.modules.retrieval.retrieval_service as rs
        from helpers import make, search
        @pytest.fixture
        def my_switch(monkeypatch):
            monkeypatch.setattr(rs, "SEARCH_CONTAINER_FILTER", True)
        async def test_it(my_switch):
            await search(make())
    """),
}
PASSING = {
    "declared_on": ("test_declared_on.py", """
        import pytest
        from helpers import make, search
        @pytest.mark.usefixtures("container_filter_on")
        async def test_it():
            containers, _a, _u = await search(make())
            assert containers is not None
    """),
    "declared_off": ("test_declared_off.py", """
        import pytest
        from helpers import make, search
        @pytest.mark.usefixtures("container_filter_off")
        async def test_it():
            containers, _a, _u = await search(make())
            assert containers is None
    """),
    "store_declines": ("test_declines.py", """
        from helpers import ServingStandIn, make, search
        async def test_it():
            await search(make(ServingStandIn([{"_key": "a"}])))
    """),
    "declared_by_setting_the_constant": ("test_declared_constant.py", """
        import app.modules.retrieval.retrieval_service as rs
        from helpers import make, search
        async def test_it(monkeypatch):
            monkeypatch.setattr(rs, "SEARCH_CONTAINER_FILTER", False)
            containers, _a, _u = await search(make())
            assert containers is None
    """),
    "declared_by_a_scoped_patch": ("test_declared_patch.py", """
        from unittest.mock import patch
        import app.modules.retrieval.retrieval_service as rs
        from helpers import make, search
        async def test_it():
            with patch.object(rs, "SEARCH_CONTAINER_FILTER", True):
                containers, _a, _u = await search(make())
            assert containers is not None
    """),
    "declared_in_the_body_covers_teardown": ("test_declared_teardown.py", """
        import pytest
        import app.modules.retrieval.retrieval_service as rs
        from helpers import make, search
        @pytest.fixture
        async def searched_after():
            yield
            await search(make())
        async def test_it(searched_after, monkeypatch):
            monkeypatch.setattr(rs, "SEARCH_CONTAINER_FILTER", False)
    """),
    "a_declining_double_is_not_called": ("test_not_awaited.py", """
        from unittest.mock import AsyncMock, MagicMock
        from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
        from helpers import make, search
        async def test_it():
            graph = MagicMock()
            graph.get_accessible_containers = AsyncMock(return_value=AccessibleContainers(fallback_reason="declined"))
            await search(make(graph))
            graph.get_accessible_containers.assert_not_awaited()
    """),
    "a_side_effect_list_keeps_its_items": ("test_side_effect.py", """
        from unittest.mock import AsyncMock, MagicMock
        from app.services.graph_db.interface.graph_db_provider import AccessibleContainers
        from helpers import make, search
        async def test_it():
            graph = MagicMock()
            graph.get_accessible_containers = AsyncMock(side_effect=[AccessibleContainers(fallback_reason="declined")])
            await search(make(graph))
            assert graph.get_accessible_containers.await_count == 0
            assert (await graph.get_accessible_containers()).fallback_reason == "declined"
    """),
}
UNIT = ("test_unit_not_watched.py", """
    import pytest
    from helpers import make, search
    async def test_it():
        await search(make())
""")


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[str, str]]:
    root = tmp_path_factory.mktemp("route_guard")
    (root / "helpers.py").write_text(HELPERS)
    (root / "conftest.py").write_text(CONFTEST)
    (root / "pytest.ini").write_text(
        "[pytest]\nasyncio_mode = auto\npython_files = test_*.py *_test.py\nmarkers =\n    integration: needs services\n"
    )
    for file_name, body in {**FLAGGED, **PASSING}.values():
        (root / file_name).write_text(INTEGRATION + textwrap.dedent(body))
    (root / UNIT[0]).write_text(textwrap.dedent(UNIT[1]))
    junit = root / "junit.xml"
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.support.search_route_guard", "-p", "no:cacheprovider", "-p", "no:randomly",
         "-q", f"--junitxml={junit}", str(root)],
        capture_output=True, text=True, cwd=root, timeout=170, check=False,
        env={**{k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}, "PYTHONPATH": f"{_PYTHON_ROOT}{os.pathsep}{root}"},
    )
    assert junit.exists(), done.stdout[-4000:] + done.stderr[-4000:]
    return {**_case_results(junit), "_stdout": (done.stdout[-4000:], "")}


def _case_results(junit: Path) -> dict[str, tuple[str, str]]:
    """file name -> (outcome, message) for each case's ``test_it``: its own failure text, not the run's shared output.
    A failure in a fixture's setup or teardown is an error of that phase; a teardown error follows a passed call."""
    results: dict[str, tuple[str, str]] = {}
    for case in ET.parse(junit).getroot().iter("testcase"):
        file_name = case.get("classname", "").rsplit(".", 1)[-1] + ".py"
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        outcome = "PASSED" if problem is None else ("FAILED" if problem.tag == "failure" else "ERROR")
        message = "" if problem is None else f"{problem.get('message', '')}\n{problem.text or ''}"
        if results.get(file_name, ("PASSED", ""))[0] == "PASSED":
            results[file_name] = (outcome, message)
    return results


GUARD_MESSAGE = "requests neither container_filter_on"
SETUP_OR_TEARDOWN = {"search_in_fixture_setup", "search_in_fixture_teardown"}


@pytest.mark.timeout(180)
@pytest.mark.parametrize("shape", sorted(FLAGGED))
def test_an_undeclared_search_on_a_serving_store_fails(run: dict[str, tuple[str, str]], shape: str) -> None:
    outcome, message = run.get(FLAGGED[shape][0], ("MISSING", ""))
    assert outcome == ("ERROR" if shape in SETUP_OR_TEARDOWN else "FAILED"), run["_stdout"][0]
    assert GUARD_MESSAGE in message, message or run["_stdout"][0]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("case", sorted(PASSING))
def test_a_declared_test_or_a_declining_store_passes(run: dict[str, tuple[str, str]], case: str) -> None:
    assert run.get(PASSING[case][0], ("MISSING", ""))[0] == "PASSED", run["_stdout"][0]


@pytest.mark.timeout(180)
def test_a_unit_test_is_not_watched(run: dict[str, tuple[str, str]]) -> None:
    assert run.get(UNIT[0], ("MISSING", ""))[0] == "PASSED", run["_stdout"][0]


def _root_conftest(request: pytest.FixtureRequest) -> Any:  # noqa: ANN401
    path = str(_PYTHON_ROOT / "tests" / "conftest.py")
    return next(p for p in request.config.pluginmanager.get_plugins() if getattr(p, "__file__", None) == path)


def test_retrieval_imported_after_the_default_is_pinned_reads_the_record_scoped_route(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A narrow selection can import retrieval for the first time in a test body or fixture, after the autouse default ran:
    with the switch exported, that import still reads the shipped route."""
    import app.modules.retrieval as package

    # imported first, so there is a module to put back: run alone, this file may be the first to import it
    shipped = importlib.import_module("app.modules.retrieval.retrieval_service")
    monkeypatch.setattr(package, "retrieval_service", shipped)  # restored with sys.modules below
    monkeypatch.delitem(sys.modules, "app.modules.retrieval.retrieval_service")
    monkeypatch.setenv("SEARCH_CONTAINER_FILTER", "on")

    _root_conftest(request).pin_shipped_search_route(monkeypatch)

    assert importlib.import_module("app.modules.retrieval.retrieval_service").SEARCH_CONTAINER_FILTER is False
