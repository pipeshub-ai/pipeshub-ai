"""The behaviour fakes answer every processor call the Slack connectors make, the way the real processor takes it.

A call the connectors gain without the fakes (#9665's ``start_chat_author_backfill``) otherwise fails every
behaviour test with an ``AttributeError`` far from its cause. The calls are read from the connectors' source, so a
new one fails here, by name and call site, until the fakes answer it.
"""

from __future__ import annotations

import ast
import inspect
from dataclasses import dataclass
from pathlib import Path

import pytest
from slack_behaviour_fakes import FakeSlackStore
from slack_behaviour_setup import (
    ALICE,
    PERSONAL_CONNECTOR_ID,
    WORKSPACE_CONNECTOR_ID,
    personal_connector,
    standard_workspace,
    workspace_connector,
)
from test_slack_personal_full_sync_coverage_behaviour import KeepingSlackStore

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)

SLACK_SOURCES = Path(__file__).resolve().parents[6] / "app" / "connectors" / "sources" / "slack"
PROCESSOR_ATTR = "data_entities_processor"
FAKES = (FakeSlackStore, KeepingSlackStore)


@dataclass(frozen=True)
class ProcessorUse:
    name: str
    where: str
    # An attribute only read (``org_id``) is an instance field, not on the class.
    call: bool
    # None when the call spreads *args or **kwargs, or the attribute is only read.
    positional: int | None
    keywords: tuple[str, ...] | None


def _is_processor(node: ast.expr, aliases: set[str]) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == PROCESSOR_ATTR:
        return True
    return isinstance(node, ast.Name) and node.id in aliases


def _aliases(tree: ast.AST) -> set[str]:
    """Local names bound to the processor (``processor = self.data_entities_processor``)."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_processor(node.value, set()):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    return names


def _uses() -> list[ProcessorUse]:
    found: list[ProcessorUse] = []
    for path in sorted(SLACK_SOURCES.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        aliases = _aliases(tree)
        called: set[int] = set()
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if not _is_processor(node.func.value, aliases):
                continue
            called.add(id(node.func))
            spreads = any(isinstance(a, ast.Starred) for a in node.args) or any(k.arg is None for k in node.keywords)
            found.append(ProcessorUse(
                node.func.attr, f"{path.relative_to(SLACK_SOURCES)}:{node.lineno}", True,
                None if spreads else len(node.args),
                None if spreads else tuple(k.arg for k in node.keywords if k.arg),
            ))
        found.extend(
            ProcessorUse(node.attr, f"{path.relative_to(SLACK_SOURCES)}:{node.lineno}", False, None, None)
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and id(node) not in called and _is_processor(node.value, aliases)
        )
    return found


USES = _uses()


def test_the_scan_sees_the_connectors_processor_calls() -> None:
    names = {u.name for u in USES}
    assert {"on_new_records", "start_chat_author_backfill", "full_sync_running"} <= names, sorted(names)


@pytest.mark.parametrize("fake", FAKES, ids=lambda f: f.__name__)
def test_every_processor_use_exists_on_the_fake(fake: type) -> None:
    store = fake()
    missing = sorted({f"{u.name} ({u.where})" for u in USES if not hasattr(store, u.name)})
    assert not missing, f"{fake.__name__} lacks what the Slack connectors use on the processor: {missing}"


@pytest.mark.parametrize("fake", FAKES, ids=lambda f: f.__name__)
def test_every_processor_call_binds_on_the_fake_as_on_the_real_processor(fake: type) -> None:
    store = fake()
    wrong: list[str] = []
    for use in (u for u in USES if u.call):
        real = getattr(DataSourceEntitiesProcessor, use.name, None)
        mine = getattr(store, use.name, None)
        if real is None:
            wrong.append(f"{use.name} ({use.where}): not on DataSourceEntitiesProcessor")
            continue
        if mine is None:
            continue
        if inspect.iscoroutinefunction(real) != inspect.iscoroutinefunction(mine):
            wrong.append(f"{use.name}: async on one side only")
        if use.positional is None or use.keywords is None:
            continue
        args, kwargs = [None] * use.positional, dict.fromkeys(use.keywords)
        for label, target, extra in (("real processor", real, [None]), (fake.__name__, mine, [])):
            try:
                inspect.signature(target).bind(*extra, *args, **kwargs)
            except TypeError as exc:
                wrong.append(f"{use.name} ({use.where}) does not bind on the {label}: {exc}")
    assert not wrong, wrong


@pytest.mark.parametrize(
    ("make", "connector_id"),
    [(workspace_connector, WORKSPACE_CONNECTOR_ID), (personal_connector, PERSONAL_CONNECTOR_ID)],
    ids=["workspace", "personal"],
)
async def test_each_sync_starts_the_chat_author_backfill_for_its_connector(slack, checkpoints, make, connector_id) -> None:
    standard_workspace(slack)
    slack.auth_user_id = ALICE  # the personal connector syncs as a person
    store = KeepingSlackStore()
    connector, _ = await make(store, checkpoints)

    await connector.run_sync()
    await connector.run_sync()

    assert store.chat_author_backfills == [connector_id, connector_id]
