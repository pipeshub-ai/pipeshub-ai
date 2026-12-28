"""``Node.opens`` is the oracle's R12, and no helper of the test model spells that rule for itself: one that did would miss the
access limit and describe a connector limited to its creator as open to everyone in it."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from . import oracle
from .graph import Namespace, compile_world
from .model import Gate, Node, Principal, World
from .scope_layer import oracle_scopes


@pytest.mark.parametrize("app_type", ["DRIVE", "CONFLUENCE", "KB"])
@pytest.mark.parametrize("limit", [None, "CREATOR", "ORG"])
@pytest.mark.parametrize("model", [None, "RECORD_LEVEL", "APP_LEVEL"])
def test_the_model_opens_an_app_exactly_as_the_oracle_does(model: str | None, limit: str | None, app_type: str) -> None:
    app = Node("A", "app", model=model, access_limit=limit, created_by="u", app_type=app_type)
    world = World(principals=(Principal("u"),), nodes=(app, Node("r", "record", connector="A", belongs=("A",))), gates=(Gate("u", "A"),))
    ns = Namespace("mo")
    graph = compile_world(world, "mo")
    store = oracle.Store(graph)
    admitted = oracle.verdict(store, oracle.viewer(store, ns.id("u"), ns.org), ns.id("r")).admitted      # no grant: only R12 can admit it
    scopes = oracle_scopes(graph, ns.id("u"), ns.org)
    assert ns.id("A") in scopes.gated_apps
    assert app.opens is admitted is (ns.id("A") in scopes.open_apps)


def test_no_other_helper_spells_the_rule() -> None:
    spelled = re.compile(r"""(?:model|permissionModel["']\)) *(?:==|!=) *["']APP_LEVEL""")
    here = Path(__file__).parent
    found = {str(p.relative_to(here)) for p in here.rglob("*.py") if spelled.search(p.read_text(encoding="utf-8"))}
    # The oracle has its own on purpose. The last two ask which model is stored, not whether the app opens.
    assert found == {"oracle.py", "model.py", "test_access_limit_flip.py", "test_access_limit_nobody_gains.py"}
