"""Shared link code names no connector and no site.

A site's address shapes and its connector types belong to its address scheme
(``connectors.core.registry.address_families``). Shared code that names one grows a
branch per connector, and a connector added later is silently left out of it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from app.config.constants.arangodb import Connectors

BACKEND = Path(__file__).resolve().parents[4]
DATA_PROCESSOR = BACKEND / "app" / "connectors" / "core" / "base" / "data_processor"
PROCESSOR = DATA_PROCESSOR / "data_source_entities_processor.py"

# The shared modules that store references and link keys and join records by them.
LINK_MODULES = tuple(DATA_PROCESSOR / f"{name}.py" for name in (
    "record_links", "record_refs", "link_phase1", "link_phase2", "link_jobs", "link_events",
))

# The processor's methods that hand records' links to those modules.
PROCESSOR_LINK_METHODS = frozenset({
    "_run_link_work",
    "_sync_transaction",
    "_delete_transaction",
    "_handle_related_external_records",
})

# The patterns and lists that lived in shared code before the schemes held them.
MOVED_TO_SCHEMES = frozenset({
    "_GITHUB_PATH",
    "_GITHUB_PR_TABS",
    "_is_github_host",
    "_JIRA_PATH",
    "_CONFLUENCE_PATH",
    "_ISSUE_KEY",
    "ISSUE_KEY_CONNECTORS",
    "ADDRESS_LINK_HOLDER_CONNECTORS",
})

# Site and connector words, and the path shapes of the registered families.
_SITE_WORDS = (
    "github", "gitlab", "jira", "confluence", "atlassian", "slack", "linear", "zendesk",
    "/browse/", "/pages/", "/pull/", "/issues/",
)
_CONNECTOR_VALUES = frozenset(c.value.casefold() for c in Connectors)


def _docstrings(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                found.add(id(body[0].value))
    return found


def naming(tree: ast.AST) -> list[str]:
    """Each place ``tree`` names a connector or a site, outside docstrings."""
    skip = _docstrings(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            text = node.value.casefold()
            if text in _CONNECTOR_VALUES or any(word in text for word in _SITE_WORDS):
                found.append(f"line {node.lineno}: literal {node.value!r}")
        elif isinstance(node, ast.Name) and node.id == Connectors.__name__:
            found.append(f"line {node.lineno}: {Connectors.__name__}")
        name = None
        if isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.alias):
            name = node.asname or node.name
        # A path shape ("/pages/") is a site's only in a literal: as part of a name ("MAX_PAGES") it is a word.
        if name and (name in MOVED_TO_SCHEMES or any(word in name.casefold() for word in _SITE_WORDS if "/" not in word)):
            found.append(f"line {getattr(node, 'lineno', '?')}: name {name}")
    return found


def _processor_link_code() -> list[ast.AST]:
    tree = ast.parse(PROCESSOR.read_text())
    processor = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "DataSourceEntitiesProcessor"
    )
    parts: list[ast.AST] = []
    for node in processor.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in PROCESSOR_LINK_METHODS:
            parts.append(node)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in MOVED_TO_SCHEMES for t in targets):
                parts.append(node)
    return parts


# The generic family's name and the label of a reference to it, which happen to equal connector values.
_GENERIC_WORDS = ("literal 'web'", "literal 'unknown'")


@pytest.mark.parametrize("module", LINK_MODULES, ids=lambda p: p.stem)
def test_the_link_modules_name_no_connector_or_site(module: Path) -> None:
    found = [hit for hit in naming(ast.parse(module.read_text())) if not hit.endswith(_GENERIC_WORDS)]
    assert found == []


def test_the_processors_link_methods_name_no_connector_or_site() -> None:
    parts = _processor_link_code()
    names = {getattr(p, "name", None) for p in parts}
    assert PROCESSOR_LINK_METHODS <= names, PROCESSOR_LINK_METHODS - names
    found = [f"{getattr(p, 'name', 'class attribute')}: {hit}" for p in parts for hit in naming(p)]
    assert found == []


def test_the_guard_finds_what_it_forbids() -> None:
    planted = '''
"""Docstrings may say Jira and GitHub."""
ISSUE_KEY_CONNECTORS = [Connectors.JIRA.value]
_PATH = "/browse/"
SITE = "SLACK WORKSPACE"
def _is_github_host(host): ...
'''
    found = "\n".join(naming(ast.parse(planted)))
    for expected in ("ISSUE_KEY_CONNECTORS", "Connectors", "'/browse/'", "'SLACK WORKSPACE'", "_is_github_host"):
        assert expected in found
    assert "Docstrings" not in found
