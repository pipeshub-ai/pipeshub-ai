"""What the durable loop's wrap-up needs to know about a PipesHub run (``harness_core.kernel.durable.wrap``): which
tools save a file and which calls tried to. ``requested_by`` names the files for the stopped-early card."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final, cast

from harness_core.engines.outcome.deliverable import requested_files
from harness_core.kernel.durable.wrap import SaveAttempt, WrapRules

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.agent_loop_lib.tools.registry import ToolRegistry
    from app.harness.assembly.context import RunContext
    from harness_core.contracts.generated.run_spec import RunSpec

_SAVE_PATHS: Final = frozenset(
    f"/tools/artifacts/{name}" for name in ("save_artifact", "update_artifact", "promote_artifact")
)
# Code writes to the output folder, whose files become the run's artifacts.
_CODE_TOOL: Final = "run_code"
_OUTPUT_FOLDER: Final = "OUTPUT_DIR"
_STAGED: Final = "STAGING"


def requested_by(spec: RunSpec, run: RunContext) -> tuple[str, ...]:
    """The files the run's request asked for by name; a sub-agent owes its parent an answer, not a file."""
    return () if run.sub_agent is not None else requested_files(run.query)


def _result(content: str) -> dict[str, object]:
    try:
        result = json.loads(content)
    except ValueError:
        return {}
    return cast("dict[str, object]", result) if isinstance(result, dict) else {}


def _registered(name: str, result: Mapping[str, object]) -> tuple[str, ...]:
    """The files the call's own result says are registered and shown: a script's ``artifacts``, a save tool's
    artifact. A staged one is not shown to the person, so it is no file yet."""
    listed = result.get("artifacts") if name == _CODE_TOOL else [result]
    found: list[str] = []
    for item in cast("list[object]", listed) if isinstance(listed, list) else []:
        if not isinstance(item, dict):
            continue
        entry = cast("dict[str, object]", item)
        if entry.get("artifact_id") and entry.get("name") and entry.get("visibility") != _STAGED:
            found.append(str(entry["name"]))
    return tuple(found)


def wrap_rules(registry: ToolRegistry, *, pricing_model: str) -> WrapRules:
    def saves(name: str) -> bool:
        return name == _CODE_TOOL or (registry.path_for_name(name) or "") in _SAVE_PATHS

    def attempt(name: str, args: Mapping[str, object], status: str, content: str) -> SaveAttempt | None:
        if not saves(name):
            return None
        result = _result(content)
        files = _registered(name, result)
        # A file the run produced and the store did not take is lost, whatever the program's exit code says.
        if result.get("artifact_errors"):
            return SaveAttempt(False, files)
        failed = status != "ok" or result.get("exit_code", 0) != 0 or result.get("success", True) is False
        if failed:
            # A script that never names the output folder computes something: its failure is not a failed save.
            computes = name == _CODE_TOOL and _OUTPUT_FOLDER not in str(args.get("code", ""))
            return None if computes and not files else SaveAttempt(False, files)
        return SaveAttempt(True, files) if files else None

    return WrapRules(
        saves=saves,
        attempt=attempt,
        can_save=any(saves(name) for name in registry.names()),
        pricing_model=pricing_model,
    )


__all__ = ["requested_by", "wrap_rules"]
