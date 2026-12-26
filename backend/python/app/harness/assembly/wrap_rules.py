"""What the durable loop's wrap-up needs to know about a PipesHub run (``harness_core.kernel.durable.wrap``): which
tools save a file and which calls tried to. ``requested_by`` names the files for the stopped-early card."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from harness_core.engines.outcome.deliverable import requested_files
from harness_core.kernel.durable.wrap import WrapRules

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


def requested_by(spec: RunSpec, run: RunContext) -> tuple[str, ...]:
    """The files the run's request asked for by name; a sub-agent owes its parent an answer, not a file."""
    return () if run.sub_agent is not None else requested_files(run.query)


def _succeeded(content: str) -> bool:
    """Whether a save's own result reports success: a script's exit code, a save tool's ``success``."""
    try:
        result = json.loads(content)
    except ValueError:
        return True
    if not isinstance(result, dict):
        return True
    return result.get("exit_code", 0) == 0 and result.get("success", True) is not False


def wrap_rules(registry: ToolRegistry, *, pricing_model: str) -> WrapRules:
    def saves(name: str) -> bool:
        return name == _CODE_TOOL or (registry.path_for_name(name) or "") in _SAVE_PATHS

    def attempt(name: str, args: Mapping[str, object], status: str, content: str) -> bool | None:
        # A script that never names the output folder computes something: its failure is not a failed save.
        if not saves(name) or (name == _CODE_TOOL and _OUTPUT_FOLDER not in str(args.get("code", ""))):
            return None
        return status == "ok" and _succeeded(content)

    return WrapRules(
        saves=saves,
        attempt=attempt,
        can_save=any(saves(name) for name in registry.names()),
        pricing_model=pricing_model,
    )


__all__ = ["requested_by", "wrap_rules"]
