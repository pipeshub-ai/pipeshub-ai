"""``tests/support/search_route_guard.py`` in a real pytest run (a subprocess, outside tests/ so no conftest).

Each crafted integration test runs a search whose store serves the container filter, through one of the shapes a source read
misses: an alias import, a module attribute, a helper module, a conftest fixture, the membership flag set through a constant or
far from its value, mocked served containers, a declaration only in a comment, a search through an HTTP route, a file named
``*_test.py``, a fixture that turns the switch on, a search that finishes in a fixture's teardown. Every one fails. The controls
pass: a declared test either way (a fixture, setting the constant in the body, a scoped patch), a store that declines, a unit test;
and the guard's own read of a test double changes neither its call count nor its side-effect list.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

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
    "search_finished_in_teardown": ("test_teardown_task.py", """
        import asyncio
        import pytest
        from helpers import make, search
        @pytest.fixture
        async def later():
            holder = {}
            yield holder
            await holder["task"]
        async def test_it(later):
            async def go():
                await asyncio.sleep(0.05)
                await search(make())
            later["task"] = asyncio.get_running_loop().create_task(go())
    """),
    "thread_joined_in_teardown": ("test_teardown_thread.py", """
        import asyncio, threading, time
        import pytest
        from helpers import make, search
        @pytest.fixture
        def worker():
            box = {}
            yield box
            box["t"].join()
        def test_it(worker):
            def go():
                time.sleep(0.2)
                asyncio.run(search(make()))
            worker["t"] = threading.Thread(target=go)
            worker["t"].start()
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
def run(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    root = tmp_path_factory.mktemp("route_guard")
    (root / "helpers.py").write_text(HELPERS)
    (root / "conftest.py").write_text(CONFTEST)
    (root / "pytest.ini").write_text(
        "[pytest]\nasyncio_mode = auto\npython_files = test_*.py *_test.py\nmarkers =\n    integration: needs services\n"
    )
    for file_name, body in {**FLAGGED, **PASSING}.values():
        (root / file_name).write_text(INTEGRATION + textwrap.dedent(body))
    (root / UNIT[0]).write_text(textwrap.dedent(UNIT[1]))
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.support.search_route_guard", "-p", "no:cacheprovider", "-p", "no:randomly",
         "-rA", "-q", str(root)],
        capture_output=True, text=True, cwd=root, timeout=230, check=False,
        env={**{k: v for k, v in os.environ.items() if k != "PYTEST_ADDOPTS"}, "PYTHONPATH": f"{_PYTHON_ROOT}{os.pathsep}{root}"},
    )
    outcomes: dict[str, str] = {}
    for outcome, path in re.findall(r"^(PASSED|FAILED|ERROR) (\S+?)::test_it", done.stdout, re.M):
        name = path.rsplit("/", 1)[-1]
        # a test that passed its call and erred at teardown reports both lines: the error is its outcome
        outcomes[name] = outcome if outcome != "PASSED" or name not in outcomes else outcomes[name]
    outcomes["_stdout"] = done.stdout[-6000:]
    return outcomes


@pytest.mark.timeout(240)
@pytest.mark.parametrize("shape", sorted(FLAGGED))
def test_an_undeclared_search_on_a_serving_store_fails(run: dict[str, str], shape: str) -> None:
    assert run.get(FLAGGED[shape][0]) in {"FAILED", "ERROR"}, run["_stdout"]
    assert "requests neither container_filter_on" in run["_stdout"]


@pytest.mark.timeout(240)
@pytest.mark.parametrize("case", sorted(PASSING))
def test_a_declared_test_or_a_declining_store_passes(run: dict[str, str], case: str) -> None:
    assert run.get(PASSING[case][0]) == "PASSED", run["_stdout"]


@pytest.mark.timeout(240)
def test_a_unit_test_is_not_watched(run: dict[str, str]) -> None:
    assert run.get(UNIT[0]) == "PASSED", run["_stdout"]
