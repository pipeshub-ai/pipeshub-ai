"""Every path that leaves an app-only message out has stored the lowered ``appMessagesSkippedFrom`` by the time
``_note_app_skip`` returns, and no handler on the way swallows a failed write: a bound held only in memory is lost on
the first early exit, and a later recovery would clear the mark with those messages never read."""

from __future__ import annotations

import ast
from pathlib import Path

import app.connectors.sources.slack.common.full_sync_keep as keep_module
import app.connectors.sources.slack.team.connector as team_module

SLACK = Path(team_module.__file__).resolve().parents[1]
FILES = [Path(team_module.__file__), *sorted((SLACK / "common").glob("*.py"))]
# ``AppSkipBoundNotStoredError`` is a RuntimeError, so a handler of any of these would take it.
WIDE = {"Exception", "BaseException", "RuntimeError"}


def _defs() -> dict[str, list[ast.AST]]:
    defs: dict[str, list[ast.AST]] = {}
    for path in FILES:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defs.setdefault(node.name, []).append(node)
    return defs


def _self_calls(node: ast.AST) -> set[str]:
    return {n.func.attr for n in ast.walk(node) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and isinstance(n.func.value, ast.Name) and n.func.value.id == "self"}


def _reaching(defs: dict[str, list[ast.AST]]) -> set[str]:
    reach = {"_note_app_skip"}
    grew = True
    while grew:
        grew = False
        for name, nodes in defs.items():
            if name not in reach and any(_self_calls(n) & reach for n in nodes):
                reach.add(name)
                grew = True
    return reach


def _names(handler: ast.ExceptHandler) -> set[str]:
    if handler.type is None:
        return {"BaseException"}
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {t.id for t in types if isinstance(t, ast.Name)}


def test_the_bound_is_written_where_the_skip_is_noted() -> None:
    note = next(n for n in _defs()["_note_app_skip"] if isinstance(n, ast.AsyncFunctionDef))
    assert "lower_app_messages_skipped_from" in {n.attr for n in ast.walk(note) if isinstance(n, ast.Attribute)}
    assert not hasattr(team_module.SlackConnector, "_store_app_skip_bound")


def test_every_note_is_awaited() -> None:
    for path in FILES:
        tree = ast.parse(path.read_text())
        awaited = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Await)}
        for call in ast.walk(tree):
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "_note_app_skip":
                assert id(call) in awaited, f"{path.name}:{call.lineno} calls _note_app_skip without awaiting it"


def test_no_handler_between_a_skip_site_and_the_run_swallows_a_failed_write() -> None:
    defs = _defs()
    reach = _reaching(defs)
    # The skip sites and the run's entry points are all found, so the check below is not vacuous.
    assert {"_process_burst", "_process_single", "_pending_parent_skipped", "_scan_channel_thread_growth",
            "_retry_pending_thread", "sync_channel_messages", "_sync_thread_growth", "run_sync"} <= reach
    swallowed = []
    for name in sorted(reach):
        for fn in defs[name]:
            for node in ast.walk(fn):
                if not isinstance(node, ast.Try) or not set().union(*(_self_calls(s) for s in node.body)) & reach:
                    continue
                for handler in node.handlers:
                    caught = _names(handler)
                    if keep_module.AppSkipBoundNotStoredError.__name__ in caught:
                        break
                    if caught & WIDE:
                        swallowed.append(f"{name}:{handler.lineno}")
                        break
    assert swallowed == []
