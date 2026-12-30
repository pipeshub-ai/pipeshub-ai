"""Dashboards are off, and no setting, flag or environment variable turns them on."""

from __future__ import annotations

import ast
import inspect

from app.modules.dashboards import availability


def test_dashboards_are_off() -> None:
    assert availability.DASHBOARDS_AVAILABLE is False


def test_the_switch_is_a_literal_in_code() -> None:
    tree = ast.parse(inspect.getsource(availability))
    values = [
        node.value
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and any(
            isinstance(t, ast.Name) and t.id == "DASHBOARDS_AVAILABLE"
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
    ]
    assert [isinstance(v, ast.Constant) and v.value is False for v in values] == [True]
