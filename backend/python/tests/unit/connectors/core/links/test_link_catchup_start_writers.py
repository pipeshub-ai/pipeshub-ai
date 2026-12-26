"""Every writer of ``lastSyncStartedAtTimestamp`` carries the link-keys stamp, or only compares or reads the field.

The link catch-up reads a start that is not its stamp as a run of a build without link writes (``link_catchup``). A
link-aware writer that leaves the stamp off opens a false window at every start it writes. A writer that stamps over
an unstamped start erases the debt that start owes. So a new place that names the field fails here until it is listed:
as a carrier (it calls ``carried_stamp``, or takes the run start's ``start_fields``), or as a compare or read.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

APP = Path(__file__).resolve().parents[5] / "app"
FIELD = "lastSyncStartedAtTimestamp"

# (file under app/, enclosing function) -> what it does with the field.
CARRIERS = {
    ("connectors/core/sync/sync_runner.py", "write_app_status"): "start_fields",
    ("connectors/core/sync/resume_claim.py", "begin_licence"): "carried_stamp",
    ("services/messaging/kafka/handlers/entity.py", "_link_connector.mark"): "carried_stamp",
}
NOT_WRITES = {
    ("connectors/api/router.py", "stop_connector_sync"): "the expected start of a compare-and-set",
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "unless_synced_since"): "a stamp read",
    ("connectors/core/registry/connector_registry.py", "_build_connector_info"): "an API projection",
    ("connectors/core/sync/resume_claim.py", "owe_catch_up_on_live_run"): "the expected start of a compare-and-set",
    ("connectors/core/sync/resume_claim.py", "_queue_rounds"): "the expected start of the queue write's compare-and-set: it writes no start",
    ("connectors/core/sync/sync_runner.py", "_reissue_pending_resync"): "the expected start of a compare-and-set",
    ("connectors/core/sync/sync_runner.py", "_store_idle"): "the expected start of a compare-and-set",
    ("connectors/core/sync/sync_runner.py", "record_stop"): "the expected start of a compare-and-set",
    ("connectors/core/sync/sync_runner.py", "repair_stale_sync"): "the expected start of a compare-and-set",
    ("connectors/core/sync/sync_runner.py", "_touch_while_running"): "the expected start of a compare-and-set",
    ("connectors/core/sync/sync_runner.py", "run_sync_task"): "the run's mark: the expected start of its writes",
    ("connectors_main.py", "_correct_one"): "the expected start of a compare-and-set",
    ("schema/arango/documents.py", ""): "the app schema",
}


@functools.cache
def _trees(*names: str) -> list[tuple[str, ast.AST]]:
    """The parsed files under app/ whose text names any of ``names``. Parsing all of app/ takes longer than a test's
    timeout on a loaded machine, and a file that does not hold a name has no node that names it."""
    out = []
    for path in sorted(APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8-sig")
        if any(name in text for name in names):
            out.append((path.relative_to(APP).as_posix(), ast.parse(text)))
    return out


def _is_field(node: ast.AST | None) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "LAST_SYNC_STARTED_AT") or (
        isinstance(node, ast.Constant) and node.value == FIELD)


@functools.cache
def _places() -> dict[tuple[str, str], ast.AST]:
    """Each function under app/ that names the field as a dict key or assigns it by subscript, with its node."""
    found: dict[tuple[str, str], ast.AST] = {}
    for rel, tree in _trees("LAST_SYNC_STARTED_AT", FIELD):
        stack: list[ast.AST] = []

        def visit(node: ast.AST, rel: str = rel, stack: list[ast.AST] = stack, tree: ast.AST = tree) -> None:
            fn = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            if fn:
                stack.append(node)
            hit = (isinstance(node, ast.Dict) and any(_is_field(k) for k in node.keys)) or (
                isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_field(node.slice))
            if hit:
                name = ".".join(f.name for f in stack)  # type: ignore[attr-defined]
                found.setdefault((rel, name), stack[-1] if stack else tree)
            for child in ast.iter_child_nodes(node):
                visit(child)
            if fn:
                stack.pop()

        visit(tree)
    return found


def test_every_place_that_names_the_start_field_is_a_known_carrier_compare_or_read() -> None:
    unknown = sorted(set(_places()) - set(CARRIERS) - set(NOT_WRITES))
    assert not unknown, (
        f"{unknown} write or compare {FIELD}. A write of a new start carries the link-keys stamp "
        "(link_catchup.carried_stamp); then list it in CARRIERS, or in NOT_WRITES when it only compares or reads.")
    gone = sorted((set(CARRIERS) | set(NOT_WRITES)) - set(_places()))
    assert not gone, f"{gone} no longer name {FIELD}: take them off the lists"


def test_each_carrier_carries_the_stamp() -> None:
    places = _places()
    for place, how in CARRIERS.items():
        names = {n.id for n in ast.walk(places[place]) if isinstance(n, ast.Name)} | {
            n.attr for n in ast.walk(places[place]) if isinstance(n, ast.Attribute)}
        assert how in names, f"{place} writes {FIELD} without {how}"


def test_every_run_start_write_passes_the_run_starts_stamp() -> None:
    """``write_app_status`` carries only what its caller hands it: a run start hands it ``run_start_fields``'s."""
    starts = []
    for path, tree in _trees("write_app_status"):
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None))
                    == "write_app_status"):
                continue
            kw = {k.arg: k.value for k in node.keywords}
            if isinstance(kw.get("run_started"), ast.Constant) and kw["run_started"].value is False:
                continue
            if "run_started" not in kw:
                continue
            starts.append(node)
            assert "start_fields" in kw, f"{path}:{node.lineno} starts a run without the link-keys stamp"
    assert starts, "no run start write found: the guard reads the wrong tree"
