"""A test whose world lets a store serve the container filter (the membership arrays written, or the serving planner built)
and that runs a search says which route it means, through ``SEARCH_CONTAINER_FILTER``: the ``container_filter_on`` or
``container_filter_off`` fixture, or the module constant set directly.

Search keeps the record-scoped path unless the deployment turns the container filter on, and the value is read once at import.
A test written for the container route that does not turn the switch on still passes, on the other route, and stops testing
what it names. Integration suites run on few pull requests, so this reads every test file instead of waiting for them to run.

A fast hint only: it reads source, so a helper, an alias or a mocked store gets past it. The check that holds is
``tests/support/search_route_guard.py``, which watches the scope resolver while integration tests run.
"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

from tests.cohesion.support import PYTHON_ROOT

if TYPE_CHECKING:
    from pathlib import Path

# The world can serve containers: an app's arrays are marked written, or the serving planner is built.
SERVES = re.compile(r"vectorMembershipBackfilled\W{1,6}True|ServingPlanner\(")
SEARCHES = re.compile(r"search_with_filters\(|search_lexical\(|allowed_scope\(|scope_for\(|_resolve_search_scope\(|RetrievalService\(")
DECLARES = re.compile(r"\bcontainer_filter_(?:on|off)\b|\bSEARCH_CONTAINER_FILTER\b")
SKIPPED_DIRS = {"venv", ".venv", "node_modules", "site-packages", "__pycache__"}
# Defines the two fixtures; applying them happens in the test file or a nearer conftest.
FIXTURES_HOME = PYTHON_ROOT / "tests" / "conftest.py"


def _declares(path: Path) -> bool:
    """The file names the switch in its code: a fixture request, a fixture parameter, the constant. Comments and docstrings
    do not count, so a test that drops its fixture but keeps the comment explaining it is still caught."""
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return bool(DECLARES.search(text))
    prose = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
            words = node.value
        elif isinstance(node, ast.Name):
            words = node.id
        elif isinstance(node, ast.Attribute):
            words = node.attr
        elif isinstance(node, ast.arg):
            words = node.arg
        else:
            continue
        if DECLARES.search(words):
            return True
    return False


def _declared(path: Path, root: Path, fixtures_home: Path) -> bool:
    if _declares(path):
        return True
    for parent in path.parents:
        conftest = parent / "conftest.py"
        if conftest != fixtures_home and conftest.is_file() and _declares(conftest):
            return True
        if parent == root:
            return False
    return False


def undeclared(root: Path, fixtures_home: Path = FIXTURES_HOME) -> list[str]:
    found = []
    for path in sorted(root.rglob("test_*.py")):
        if SKIPPED_DIRS.intersection(path.relative_to(root).parts):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if SERVES.search(text) and SEARCHES.search(text) and not _declared(path, root, fixtures_home):
            found.append(str(path.relative_to(root)))
    return found


def test_every_test_that_can_take_the_container_route_says_which_route_it_means() -> None:
    assert undeclared(PYTHON_ROOT) == [], (
        "these tests write the membership arrays or build the serving planner and search, but never set "
        "SEARCH_CONTAINER_FILTER: request container_filter_on (the container route) or container_filter_off (the record-id route)"
    )


def test_the_check_flags_an_undeclared_test_and_nothing_else(tmp_path: Path) -> None:
    world = 'await nodes("apps", {"_key": "a", "vectorMembershipBackfilled": True})\n'
    search = "await service.search_with_filters(['q'], 'u', 'o')\n"
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_undeclared.py").write_text(world + search)
    (tmp_path / "tests" / "test_declared.py").write_text('pytestmark = pytest.mark.usefixtures("container_filter_on")\n' + world + search)
    (tmp_path / "tests" / "test_no_search.py").write_text(world)
    (tmp_path / "tests" / "test_no_world.py").write_text(search)
    (tmp_path / "tests" / "test_by_parameter.py").write_text(f"async def test_x(container_filter_off):\n    {world}    {search}")
    # Naming the switch only in a comment or a docstring declares nothing.
    (tmp_path / "tests" / "test_comment_only.py").write_text(
        '"""Uses SEARCH_CONTAINER_FILTER."""\n# needs container_filter_on\n' + world + search,
    )
    (tmp_path / "tests" / "planner").mkdir()
    (tmp_path / "tests" / "planner" / "conftest.py").write_text("monkeypatch.setattr(rs, 'SEARCH_CONTAINER_FILTER', True)\n")
    (tmp_path / "tests" / "planner" / "test_by_conftest.py").write_text("ServingPlanner(graph)\n" + search)
    fixtures_home = tmp_path / "tests" / "conftest.py"
    fixtures_home.write_text("def container_filter_on(): ...\n")  # defining the fixture declares nothing for the tests below it

    (tmp_path / "tests" / "commented").mkdir()
    (tmp_path / "tests" / "commented" / "conftest.py").write_text("# container_filter_on is requested by each test\n")
    (tmp_path / "tests" / "commented" / "test_by_comment_conftest.py").write_text(world + search)

    assert undeclared(tmp_path, fixtures_home) == [
        "tests/commented/test_by_comment_conftest.py", "tests/test_comment_only.py", "tests/test_undeclared.py",
    ]


# Every Compose file that runs the app passes the switch through, so an operator who sets it gets the route they asked for.
COMPOSE_ROOT = PYTHON_ROOT.parent.parent / "deployment" / "docker-compose"
RUNS_THE_APP = re.compile(r"^\s*- (?:GREP_THREADS|FUSION_RECORD_CUT)=", re.MULTILINE)
FORWARDS = re.compile(r"^\s*- SEARCH_CONTAINER_FILTER=\$\{SEARCH_CONTAINER_FILTER:-\}$", re.MULTILINE)


def test_every_compose_file_that_runs_the_app_forwards_the_switch() -> None:
    files = [path for path in sorted(COMPOSE_ROOT.rglob("*.yml")) if RUNS_THE_APP.search(path.read_text(encoding="utf-8"))]
    assert len(files) >= 6, files
    assert [str(path.relative_to(COMPOSE_ROOT)) for path in files if not FORWARDS.search(path.read_text(encoding="utf-8"))] == []
